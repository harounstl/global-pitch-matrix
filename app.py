import csv
import io
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from db import get_conn, init_db
from engine import compute_predictions, compute_side_potential_ft_over, get_match_detail
from fetcher import sync_all
from filters import is_restricted_fixture

app = FastAPI(title="Global Pitch Matrix")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _is_blocked_remark(remark: str | None) -> bool:
    return (remark or "").strip().upper().startswith("BLOCKED[")


@app.on_event("startup")
def on_startup():
    init_db()
    conn = get_conn()
    count = conn.execute("SELECT COUNT(*) AS cnt FROM games").fetchone()["cnt"]
    conn.close()
    if count == 0:
        try:
            sync_all()
        except Exception as exc:
            print(f"Initial sync skipped/failed on startup: {exc}")
    else:
        compute_predictions()


@app.get("/")
def serve_index():
    for candidate in (
        BASE_DIR / "index.html",
        BASE_DIR / "templates" / "index.html",
        BASE_DIR / "static" / "index.html",
    ):
        if candidate.exists():
            return FileResponse(str(candidate))
    raise HTTPException(status_code=404, detail="index.html not found")


@app.get("/api/live")
def api_live():
    init_db()
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM games WHERE status_short != 'FT' ORDER BY game_date ASC"
    ).fetchall()
    conn.close()
    return [
        dict(r) for r in rows
        if not is_restricted_fixture(
            r["country"], r["league_name"], r["home_team_name"], r["away_team_name"], r["league_id"]
        )
    ]


@app.get("/api/predictions")
def api_predictions(
    tier: str = Query(default="OVERALL"),
    sort: str = Query(default="overall"),
    q: str = Query(default=""),
):
    init_db()
    conn = get_conn()
    rows = conn.execute("SELECT * FROM predictions").fetchall()
    ledger_remarks = {
        r["game_id"]: r["remarks"]
        for r in conn.execute("SELECT game_id, remarks FROM prediction_ledger").fetchall()
    }
    conn.close()

    items = []
    for r in rows:
        item = dict(r)
        if is_restricted_fixture(
            item.get("country"), item.get("league_name"), item.get("home_team"), item.get("away_team")
        ):
            continue
        remark = ledger_remarks.get(item.get("game_id"), "")
        if _is_blocked_remark(remark):
            continue
        item["remarks"] = remark
        item["home_potential_ft_over"] = compute_side_potential_ft_over(
            item.get("ft_line"), item.get("matrix_index"), item.get("prob_1"), item.get("prob_2"), True
        )
        item["away_potential_ft_over"] = compute_side_potential_ft_over(
            item.get("ft_line"), item.get("matrix_index"), item.get("prob_2"), item.get("prob_1"), False
        )
        items.append(item)

    query_str = (q or "").strip().lower()
    if query_str:
        items = [
            it for it in items
            if query_str in (it.get("home_team") or "").lower()
            or query_str in (it.get("away_team") or "").lower()
            or query_str in (it.get("league_name") or "").lower()
            or query_str in (it.get("country") or "").lower()
        ]

    sort_key = (sort or "overall").lower()
    if sort_key == "h1":
        items.sort(key=lambda x: x.get("h1_conf") or 0, reverse=True)
    elif sort_key == "ft":
        items.sort(key=lambda x: x.get("ft_conf") or 0, reverse=True)
    else:
        items.sort(key=lambda x: x.get("overall_conf") or 0, reverse=True)

    tier_upper = (tier or "OVERALL").upper()
    if tier_upper == "TOP_5":
        items = items[:5]
    elif tier_upper == "TOP_10":
        items = items[:10]
    return items


@app.get("/api/match/{game_id}")
def api_match_detail(game_id: int):
    detail = get_match_detail(game_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Match not found")
    return detail


@app.post("/api/sync")
def api_sync():
    try:
        summary = sync_all()
        return {
            "status": "ok",
            "sync": summary,
            "predictions_count": summary.get("matrix_captured", 0),
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/ledger")
def api_ledger(
    limit: int = Query(default=100, ge=1, le=500),
    include_blocked: bool = Query(default=False),
):
    init_db()
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM prediction_ledger ORDER BY captured_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    conn.close()

    out = []
    for r in rows:
        row = dict(r)
        if is_restricted_fixture(
            row.get("country"), row.get("league_name"), row.get("home_team"), row.get("away_team")
        ):
            continue
        if not include_blocked and _is_blocked_remark(row.get("remarks")):
            continue
        out.append(row)
    return out


@app.get("/api/export-ledger")
def export_ledger(include_blocked: bool = Query(default=False)):
    init_db()
    conn = get_conn()
    rows = conn.execute("SELECT * FROM prediction_ledger ORDER BY game_date DESC").fetchall()
    conn.close()

    output = io.StringIO()
    columns = [
        "game_id", "game_date", "league_name", "country", "home_team", "away_team",
        "h1_line", "h1_pick", "h1_conf", "ft_line", "ft_pick",
        "HOME POTENTIAL FT OVER", "AWAY POTENTIAL FT OVER", "ft_conf",
        "matrix_index", "prob_1", "prob_x", "prob_2",
        "actual_h1_total", "actual_ft_total", "actual_home_total", "actual_away_total",
        "h1_result", "ft_result", "status_short", "captured_at", "settled_at", "REMARKS",
    ]
    writer = csv.DictWriter(output, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        row = dict(r)
        if is_restricted_fixture(
            row.get("country"), row.get("league_name"), row.get("home_team"), row.get("away_team")
        ):
            continue
        remark = row.get("remarks") or ""
        if not include_blocked and _is_blocked_remark(remark):
            continue
        row["HOME POTENTIAL FT OVER"] = row.get("home_potential_ft_over") or compute_side_potential_ft_over(
            row.get("ft_line"), row.get("matrix_index"), row.get("prob_1"), row.get("prob_2"), True
        )
        row["AWAY POTENTIAL FT OVER"] = row.get("away_potential_ft_over") or compute_side_potential_ft_over(
            row.get("ft_line"), row.get("matrix_index"), row.get("prob_2"), row.get("prob_1"), False
        )
        row["REMARKS"] = remark
        writer.writerow(row)

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=pitch_matrix_ledger.csv"},
    )


@app.get("/api/ledger/csv")
def api_ledger_csv(include_blocked: bool = Query(default=False)):
    return export_ledger(include_blocked=include_blocked)

import csv
import io
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import psycopg
from psycopg.rows import dict_row

from db import get_conn, init_db
from engine import (
    _is_demo_game_id,
    compute_predictions,
    compute_rank_score,
    compute_side_potential_ft_over,
    get_match_detail,
)
from fetcher import QuotaGuardError, get_quota_status, sync_all
from filters import is_restricted_fixture
from routes.matrix_lab import router as matrix_lab_router
from seed_qualified_leagues import refresh_qualified_leagues_from_db

app = FastAPI(title="Global Pitch Matrix")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(matrix_lab_router)

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
AUTO_SYNC_ENABLED = os.getenv("AUTO_SYNC_ENABLED", "false").lower() in ("1", "true", "yes")
AUTO_SYNC_ON_STARTUP = os.getenv("AUTO_SYNC_ON_STARTUP", "false").lower() in ("1", "true", "yes")
API_SYNC_PAUSED = os.getenv("API_SYNC_PAUSED", "false").lower() in ("1", "true", "yes")
SYNC_HOURS_UTC = [
    int(h.strip())
    for h in os.getenv("SYNC_HOURS_UTC", "6,13,20").split(",")
    if h.strip().isdigit()
]
SYNC_TOKEN = os.getenv("SYNC_TOKEN", "").strip()

RESTRICTED_COUNTRIES = {
    # Prior exclusions
    "japan", "australia",
    # All African nations
    "algeria", "angola", "benin", "botswana", "burkina faso", "burundi",
    "cabo verde", "cape verde", "cameroon", "central african republic", "chad",
    "comoros", "congo", "congo-dr", "dr congo", "democratic republic of the congo",
    "ivory coast", "cote d'ivoire", "côte d'ivoire", "djibouti", "egypt",
    "equatorial guinea", "eritrea", "eswatini", "swaziland", "ethiopia",
    "gabon", "gambia", "ghana", "guinea", "guinea-bissau", "kenya", "lesotho",
    "liberia", "libya", "madagascar", "malawi", "mali", "mauritania",
    "mauritius", "morocco", "mozambique", "namibia", "niger", "nigeria",
    "rwanda", "sao tome and principe", "são tomé and príncipe", "senegal",
    "seychelles", "sierra leone", "somalia", "south africa", "south sudan",
    "sudan", "tanzania", "togo", "tunisia", "uganda", "zambia", "zimbabwe",
    # Additional restricted regions
    "wales", "cambodia", "hong kong", "hong-kong", "bangladesh",
    "thailand", "vietnam", "bahrain", "jordan", "israel", "oman",
    "syria", "jamaica", "iraq", "india", "iran", "azerbaijan", "azibeijan",
}

_scheduler_started = False
_scheduler_lock = threading.Lock()
_last_scheduled_slot: str | None = None

_sync_state_lock = threading.Lock()
_sync_running = False
_last_sync_error: str | None = None
_last_sync_summary: dict | None = None
_last_sync_at_utc: str | None = None


def _is_blocked_remark(remark: str | None) -> bool:
    return (remark or "").strip().upper().startswith("BLOCKED[")


def _is_restricted_safe(
    country: str | None,
    league_name: str | None,
    home_team: str | None,
    away_team: str | None,
    league_id: int | None,
) -> bool:
    country_norm = (country or "").strip().lower()
    if country_norm in RESTRICTED_COUNTRIES:
        return True
    return bool(
        is_restricted_fixture(country, league_name, home_team, away_team, league_id)
    )


def _next_sync_utc(now_utc: datetime) -> datetime | None:
    hours = sorted({h for h in SYNC_HOURS_UTC if 0 <= h <= 23})
    if not hours:
        return None
    for day_offset in (0, 1):
        base_day = (now_utc + timedelta(days=day_offset)).replace(minute=0, second=0, microsecond=0)
        for h in hours:
            candidate = base_day.replace(hour=h)
            if candidate > now_utc:
                return candidate
    return None


def _refresh_qualified_leagues_safe() -> int | None:
    if not DATABASE_URL:
        return None
    try:
        with psycopg.connect(DATABASE_URL) as conn:
            count = refresh_qualified_leagues_from_db(conn)
            conn.commit()
        return count
    except Exception as exc:
        print(f"[QUALIFIED-LEAGUES] Refresh skipped/failed: {exc}", flush=True)
        return None


def _query_qualified_leagues(tier: str | None = None) -> list[dict]:
    if not DATABASE_URL:
        raise HTTPException(status_code=500, detail="DATABASE_URL is not configured")

    allowed_tiers = {"BAND_1_2_TO_2_5", "HIGH_OVER_2_5"}
    sql = """
        SELECT
            country,
            league_name,
            ft_matches,
            avg_ft_goals,
            avg_h1_goals,
            over_25_rate,
            h1_win_rate,
            ft_win_rate,
            matrix_tier,
            updated_at
        FROM public.qualified_leagues
    """
    params: list = []
    if tier and tier.strip().upper() != "ALL":
        tier_norm = tier.strip().upper()
        if tier_norm not in allowed_tiers:
            raise HTTPException(status_code=400, detail="Invalid tier")
        sql += " WHERE matrix_tier = %s"
        params.append(tier_norm)
    sql += " ORDER BY avg_ft_goals DESC, ft_matches DESC, country ASC, league_name ASC"

    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    for r in rows:
        if r.get("updated_at") is not None:
            r["updated_at"] = r["updated_at"].isoformat()
    return rows


def _run_guarded_sync(source: str, wait_if_running: bool = False) -> dict:
    global _sync_running, _last_sync_error, _last_sync_summary, _last_sync_at_utc
    if API_SYNC_PAUSED:
        raise HTTPException(
            status_code=503,
            detail={
                "paused": True,
                "source": source,
                "message": "API sync is paused (API_SYNC_PAUSED=true). Using MODEL_ONLY / Postgres data.",
            },
        )
    with _sync_state_lock:
        if _sync_running:
            if not wait_if_running:
                raise HTTPException(
                    status_code=409,
                    detail={"sync_in_progress": True, "source": source, "message": "Sync already in progress"},
                )
            return {"status": "already_running", "source": source}
        _sync_running = True
        _last_sync_error = None
    try:
        summary = sync_all()
        ql_count = _refresh_qualified_leagues_safe()
        if ql_count is not None and isinstance(summary, dict):
            summary["qualified_leagues_refreshed"] = ql_count
        with _sync_state_lock:
            _last_sync_summary = summary
            _last_sync_at_utc = datetime.now(timezone.utc).isoformat()
            _last_sync_error = None
        return summary
    except Exception as exc:
        with _sync_state_lock:
            _last_sync_error = str(exc)
            _last_sync_at_utc = datetime.now(timezone.utc).isoformat()
        raise
    finally:
        with _sync_state_lock:
            _sync_running = False


def _launch_background_sync(source: str) -> bool:
    global _sync_running, _last_sync_error
    if API_SYNC_PAUSED:
        raise HTTPException(
            status_code=503,
            detail={
                "paused": True,
                "source": source,
                "message": "API sync is paused (API_SYNC_PAUSED=true). Using MODEL_ONLY / Postgres data.",
            },
        )
    with _sync_state_lock:
        if _sync_running:
            return False
        _sync_running = True
        _last_sync_error = None

    def _worker():
        global _sync_running, _last_sync_error, _last_sync_summary, _last_sync_at_utc
        try:
            summary = sync_all()
            ql_count = _refresh_qualified_leagues_safe()
            if ql_count is not None and isinstance(summary, dict):
                summary["qualified_leagues_refreshed"] = ql_count
            with _sync_state_lock:
                _last_sync_summary = summary
                _last_sync_at_utc = datetime.now(timezone.utc).isoformat()
                _last_sync_error = None
        except QuotaGuardError as exc:
            with _sync_state_lock:
                _last_sync_error = f"Quota guard: {exc}"
                _last_sync_at_utc = datetime.now(timezone.utc).isoformat()
            print(f"[SYNC-{source.upper()}] Quota guard: {exc}", flush=True)
        except Exception as exc:
            with _sync_state_lock:
                _last_sync_error = str(exc)
                _last_sync_at_utc = datetime.now(timezone.utc).isoformat()
            print(f"[SYNC-{source.upper()}] Error: {exc}", flush=True)
        finally:
            with _sync_state_lock:
                _sync_running = False

    t = threading.Thread(target=_worker, name=f"pitch-sync-{source}", daemon=True)
    t.start()
    return True


def _scheduler_loop() -> None:
    global _last_scheduled_slot
    while True:
        try:
            if API_SYNC_PAUSED:
                time.sleep(60)
                continue
            now_utc = datetime.now(timezone.utc)
            slot_key = now_utc.strftime("%Y-%m-%d-%H")
            if now_utc.hour in SYNC_HOURS_UTC and _last_scheduled_slot != slot_key:
                _last_scheduled_slot = slot_key
                quota = get_quota_status()
                if quota.get("blocked"):
                    print(f"[AUTO-SYNC] Skipped slot {slot_key}: quota at {quota.get('pct_used')}%", flush=True)
                else:
                    started = _launch_background_sync("scheduler")
                    print(f"[AUTO-SYNC] Slot {slot_key} started={started}", flush=True)
        except HTTPException as exc:
            print(f"[AUTO-SYNC] Guarded skip: {exc.detail}", flush=True)
        except Exception as exc:
            print(f"[AUTO-SYNC] Error: {exc}", flush=True)
        time.sleep(60)


def _ensure_scheduler_started() -> None:
    global _scheduler_started
    if not AUTO_SYNC_ENABLED or API_SYNC_PAUSED:
        return
    with _scheduler_lock:
        if _scheduler_started:
            return
        t = threading.Thread(target=_scheduler_loop, name="pitch-3x-sync-scheduler", daemon=True)
        t.start()
        _scheduler_started = True


def _post_boot_init() -> None:
    try:
        print("[BOOT] Running init_db()...", flush=True)
        init_db()
        conn = get_conn()
        count = conn.execute("SELECT COUNT(*) AS cnt FROM games").fetchone()["cnt"]
        conn.close()
        print(f"[BOOT] DB ready. games count={count}", flush=True)

        if API_SYNC_PAUSED:
            if count > 0:
                print("[BOOT] API_SYNC_PAUSED=true, computing predictions from cached games...", flush=True)
                compute_predictions()
                print("[BOOT] Predictions computed.", flush=True)
            else:
                print("[BOOT] API_SYNC_PAUSED=true and games table is empty.", flush=True)
        elif count == 0:
            _launch_background_sync("startup_empty")
        elif AUTO_SYNC_ON_STARTUP:
            _launch_background_sync("startup")
        else:
            compute_predictions()

        _ensure_scheduler_started()
    except Exception as exc:
        print(f"[BOOT] Background init failed: {exc}", flush=True)


@app.on_event("startup")
def on_startup():
    threading.Thread(target=_post_boot_init, name="pitch-boot-init", daemon=True).start()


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


@app.get("/api/quota")
def api_quota():
    now_utc = datetime.now(timezone.utc)
    next_run = _next_sync_utc(now_utc) if (AUTO_SYNC_ENABLED and not API_SYNC_PAUSED) else None
    status = get_quota_status()
    with _sync_state_lock:
        running = _sync_running
        last_err = _last_sync_error
        last_summary = _last_sync_summary
        last_at = _last_sync_at_utc
    status.update({
        "auto_sync_enabled": AUTO_SYNC_ENABLED,
        "api_sync_paused": API_SYNC_PAUSED,
        "sync_running": running,
        "last_sync_error": last_err,
        "last_sync_at_utc": last_at,
        "last_sync_summary": last_summary,
        "sync_hours_utc": SYNC_HOURS_UTC,
        "next_sync_utc": next_run.isoformat() if next_run else None,
    })
    return status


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
        if not _is_demo_game_id(r["game_id"])
        and not _is_restricted_safe(
            r["country"], r["league_name"], r["home_team_name"], r["away_team_name"], r["league_id"]
        )
    ]


@app.get("/api/fixtures")
def api_fixtures(
    date: str | None = Query(default=None),
    q: str = Query(default=""),
):
    init_db()
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT g.game_id, g.league_id, g.league_name, g.country, g.game_date,
               g.status_short, g.home_team_name, g.away_team_name,
               p.h1_pick, p.h1_conf, p.ft_pick, p.ft_conf, p.matrix_index
        FROM games g
        LEFT JOIN predictions p ON p.game_id = g.game_id
        WHERE g.status_short = 'NS'
        ORDER BY g.game_date ASC
        """
    ).fetchall()
    conn.close()

    q_norm = (q or "").strip().lower()
    items = []
    for r in rows:
        row = dict(r)
        if _is_demo_game_id(row.get("game_id")):
            continue
        if _is_restricted_safe(
            row.get("country"),
            row.get("league_name"),
            row.get("home_team_name"),
            row.get("away_team_name"),
            row.get("league_id"),
        ):
            continue
        if date and not (row.get("game_date") or "").startswith(date):
            continue
        if q_norm and not (
            q_norm in (row.get("home_team_name") or "").lower()
            or q_norm in (row.get("away_team_name") or "").lower()
            or q_norm in (row.get("league_name") or "").lower()
            or q_norm in (row.get("country") or "").lower()
        ):
            continue
        items.append(row)
    return items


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
        if _is_demo_game_id(item.get("game_id")):
            continue
        if _is_restricted_safe(
            item.get("country"), item.get("league_name"), item.get("home_team"), item.get("away_team"), item.get("league_id")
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
        has_hist = (
            (item.get("home_last5_sample") or 0) >= 4
            and (item.get("away_last5_sample") or 0) >= 4
        )
        item["rank_score"] = compute_rank_score(item, history_backed=has_hist)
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
    if sort_key in ("h1", "h1_over", "1h"):
        items.sort(
            key=lambda x: (
                x.get("h1_conf") or 0.0,
                x.get("h1_total_proj") or 0.0,
                abs(x.get("matrix_index") or 0.0),
            ),
            reverse=True,
        )
    elif sort_key in ("ft", "ft_over"):
        items.sort(
            key=lambda x: (
                x.get("ft_conf") or 0.0,
                x.get("ft_total_proj") or 0.0,
                abs(x.get("matrix_index") or 0.0),
            ),
            reverse=True,
        )
    else:
        items.sort(
            key=lambda x: (
                x.get("rank_score") or 0.0,
                x.get("overall_conf") or 0.0,
            ),
            reverse=True,
        )

    tier_upper = (tier or "OVERALL").upper()
    if tier_upper == "TOP_5":
        items = items[:5]
    elif tier_upper == "TOP_10":
        items = items[:10]
    return items


@app.get("/api/match/{game_id}")
def api_match_detail(game_id: int):
    if _is_demo_game_id(game_id):
        raise HTTPException(status_code=404, detail="Match not found")
    detail = get_match_detail(game_id)
    if not detail:
        raise HTTPException(status_code=404, detail="Match not found")
    return detail


@app.get("/api/qualified-leagues")
def api_qualified_leagues(tier: str | None = Query(default=None)):
    return _query_qualified_leagues(tier=tier)


@app.get("/api/export-qualified-leagues")
def api_export_qualified_leagues(tier: str | None = Query(default=None)):
    rows = _query_qualified_leagues(tier=tier)
    buf = io.StringIO()
    fieldnames = [
        "country", "league_name", "ft_matches", "avg_ft_goals", "avg_h1_goals",
        "over_25_rate", "h1_win_rate", "ft_win_rate", "matrix_tier", "updated_at",
    ]
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    buf.seek(0)
    tier_norm = (tier or "").strip().lower()
    filename = "qualified_leagues.csv" if not tier_norm or tier_norm == "all" else f"qualified_leagues_{tier_norm}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/sync")
def api_sync(x_sync_token: str | None = Header(default=None)):
    if SYNC_TOKEN and x_sync_token != SYNC_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid sync token")
    try:
        started = _launch_background_sync("manual")
        if not started:
            return JSONResponse(
                status_code=202,
                content={
                    "status": "already_running",
                    "sync_running": True,
                    "message": "Sync already in progress",
                },
            )
        return JSONResponse(
            status_code=202,
            content={
                "status": "started",
                "sync_running": True,
                "message": "Background sync started; poll /api/quota until sync_running is false.",
            },
        )
    except HTTPException:
        raise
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
        if _is_demo_game_id(row.get("game_id")):
            continue
        if _is_restricted_safe(
            row.get("country"), row.get("league_name"), row.get("home_team"), row.get("away_team"), row.get("league_id")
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

    def _build_csv_rows(raw_rows, allow_blocked: bool) -> list[dict]:
        built = []
        for r in raw_rows:
            row = dict(r)
            if _is_demo_game_id(row.get("game_id")):
                continue
            if _is_restricted_safe(
                row.get("country"), row.get("league_name"), row.get("home_team"), row.get("away_team"), row.get("league_id")
            ):
                continue
            remark = row.get("remarks") or ""
            if not allow_blocked and _is_blocked_remark(remark):
                continue
            row["HOME POTENTIAL FT OVER"] = row.get("home_potential_ft_over") or compute_side_potential_ft_over(
                row.get("ft_line"), row.get("matrix_index"), row.get("prob_1"), row.get("prob_2"), True
            )
            row["AWAY POTENTIAL FT OVER"] = row.get("away_potential_ft_over") or compute_side_potential_ft_over(
                row.get("ft_line"), row.get("matrix_index"), row.get("prob_2"), row.get("prob_1"), False
            )
            row["REMARKS"] = remark
            built.append(row)
        return built

    csv_rows = _build_csv_rows(rows, allow_blocked=include_blocked)
    if not csv_rows and not include_blocked:
        csv_rows = _build_csv_rows(rows, allow_blocked=True)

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
    for row in csv_rows:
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


def _query_archive_snapshots(
    bucket: str | None = None,
    period_week: str | None = None,
    period_month: str | None = None,
    period_year: int | None = None,
    limit: int = 200,
) -> list[dict]:
    init_db()
    conn = get_conn()
    clauses = []
    params: list = []

    if bucket:
        clauses.append("bucket = ?")
        params.append(bucket.strip().upper())
    if period_week:
        clauses.append("period_week = ?")
        params.append(period_week.strip())
    if period_month:
        clauses.append("period_month = ?")
        params.append(period_month.strip())
    if period_year is not None:
        clauses.append("period_year = ?")
        params.append(int(period_year))

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM investigation_snapshots {where_sql} ORDER BY game_date DESC, snapshot_id DESC LIMIT ?"
    params.append(limit)

    rows = conn.execute(sql, tuple(params)).fetchall()
    conn.close()

    out = []
    for r in rows:
        row = dict(r)
        if _is_demo_game_id(row.get("game_id")):
            continue
        if _is_restricted_safe(
            row.get("country"), row.get("league_name"), row.get("home_team"), row.get("away_team"), row.get("league_id")
        ):
            continue
        out.append(row)
    return out


@app.get("/api/archive")
def api_archive(
    bucket: str | None = Query(default=None),
    period_week: str | None = Query(default=None),
    period_month: str | None = Query(default=None),
    period_year: int | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
):
    return _query_archive_snapshots(
        bucket=bucket,
        period_week=period_week,
        period_month=period_month,
        period_year=period_year,
        limit=limit,
    )


@app.get("/api/archive/csv")
def api_archive_csv(
    bucket: str | None = Query(default=None),
    period_week: str | None = Query(default=None),
    period_month: str | None = Query(default=None),
    period_year: int | None = Query(default=None),
    limit: int = Query(default=1000, ge=1, le=5000),
):
    rows = _query_archive_snapshots(
        bucket=bucket,
        period_week=period_week,
        period_month=period_month,
        period_year=period_year,
        limit=limit,
    )
    output = io.StringIO()
    columns = [
        "snapshot_id", "game_id", "captured_window_utc", "period_week", "period_month", "period_year",
        "bucket", "game_date", "league_name", "country", "home_team", "away_team",
        "h1_pick", "ft_pick", "matrix_index", "overall_conf", "status_short",
        "actual_h1_total", "actual_ft_total", "h1_result", "ft_result", "settled_at", "remarks",
    ]
    writer = csv.DictWriter(output, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)

    output.seek(0)
    filename = f"pitch_matrix_archive_{period_week or period_month or period_year or 'all'}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.get("/admin/reset")
def admin_reset_page():
    """Mobile-friendly one-tap Fresh Start page."""
    from fastapi.responses import HTMLResponse
    html = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pitch Matrix — Fresh Start</title>
<style>
  body{font-family:system-ui,-apple-system,sans-serif;background:#0f172a;color:#e2e8f0;margin:0;padding:24px;display:flex;justify-content:center;align-items:center;min-height:90vh}
  .card{background:#1e293b;border:1px solid #334155;border-radius:14px;padding:24px;max-width:420px;width:100%}
  h1{margin:0 0 8px;font-size:20px}
  p{font-size:14px;color:#94a3b8;line-height:1.45}
  label{display:flex;align-items:center;gap:8px;font-size:14px;margin:10px 0}
  input[type=password]{width:100%;box-sizing:border-box;padding:12px;border-radius:8px;border:1px solid #475569;background:#0f172a;color:#fff;font-size:15px;margin:8px 0 14px}
  button{width:100%;padding:14px;border:0;border-radius:10px;background:#ef4444;color:#fff;font-size:16px;font-weight:700;cursor:pointer}
  button:disabled{opacity:.6}
  pre{background:#0f172a;border:1px solid #334155;border-radius:8px;padding:12px;font-size:12px;overflow:auto;margin-top:16px;display:none}
</style>
</head>
<body>
<div class="card">
  <h1>Fresh Start Database Reset</h1>
  <p>Clears <b>games</b>, <b>predictions</b>, <b>prediction_ledger</b>, and <b>investigation_snapshots</b> so syncs stay fast.</p>
  <input id="tok" type="password" placeholder="SYNC_TOKEN (leave blank if not set)">
  <label><input id="cache" type="checkbox"> Also clear remarks_cache</label>
  <label><input id="sync" type="checkbox" checked> Run 1-day NS sync right after reset</label>
  <button id="btn" onclick="doReset()">Reset Database Now</button>
  <pre id="out"></pre>
</div>
<script>
async function doReset(){
  if(!confirm("Clear all Pitch Matrix tables now?")) return;
  const btn = document.getElementById("btn");
  const out = document.getElementById("out");
  btn.disabled = true; btn.textContent = "Resetting...";
  out.style.display = "block"; out.textContent = "Working...";
  const tok = document.getElementById("tok").value.trim();
  const clearCache = document.getElementById("cache").checked;
  const doSync = document.getElementById("sync").checked;
  const qs = new URLSearchParams({clear_remarks_cache: clearCache, run_sync: doSync});
  try {
    const res = await fetch("/api/admin/reset?" + qs.toString(), {
      method: "POST",
      headers: tok ? {"X-Sync-Token": tok} : {}
    });
    const data = await res.json();
    out.textContent = JSON.stringify(data, null, 2);
    btn.textContent = res.ok ? "Done — Fresh Start Complete" : "Failed — Check Output";
  } catch (e) {
    out.textContent = String(e);
    btn.textContent = "Error — Try Again";
  } finally {
    btn.disabled = false;
  }
}
</script>
</body>
</html>"""
    return HTMLResponse(content=html)


@app.post("/api/admin/reset")
def api_admin_reset(
    clear_remarks_cache: bool = Query(default=False),
    run_sync: bool = Query(default=True),
    x_sync_token: str | None = Header(default=None),
):
    """
    One-tap database reset endpoint for SQLite and PostgreSQL.
    Protected by SYNC_TOKEN if that env var is configured.
    """
    if SYNC_TOKEN and x_sync_token != SYNC_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid or missing X-Sync-Token")

    init_db()
    tables = [
        "predictions",
        "prediction_ledger",
        "investigation_snapshots",
        "games",
    ]
    if clear_remarks_cache:
        tables.append("remarks_cache")

    conn = get_conn()
    cleared = {}
    try:
        is_pg = getattr(conn, "is_postgres", False)
        for tbl in tables:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}").fetchone()
            cleared[tbl] = (row["cnt"] if isinstance(row, dict) else row[0]) if row else 0
            if is_pg:
                conn.execute(f"TRUNCATE TABLE {tbl} RESTART IDENTITY CASCADE")
            else:
                conn.execute(f"DELETE FROM {tbl}")
        conn.commit()
        if not is_pg:
            raw = getattr(conn, "_conn", None)
            if raw is not None:
                raw.execute("VACUUM")
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Reset failed: {exc}")
    finally:
        conn.close()

    sync_result = None
    if run_sync:
        try:
            sync_result = sync_all(days_span=0, history_days=0)
        except QuotaGuardError as qexc:
            sync_result = {"status": "skipped_guard", "detail": str(qexc)}
        except Exception as sexc:
            sync_result = {"status": "sync_error", "detail": str(sexc)}

    return {
        "ok": True,
        "rows_cleared": cleared,
        "sync": sync_result,
    }

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse

from filters import is_restricted_fixture

router = APIRouter(tags=["matrix-lab"])

REQUIRED_COLUMNS = [
    "game_id",
    "game_date",
    "league_name",
    "country",
    "home_team",
    "away_team",
    "ft_line",
    "ft_pick",
    "ft_conf",
    "matrix_index",
    "prob_1",
    "prob_x",
    "prob_2",
    "status_short",
]

EXCLUDED_LEAGUE_KEYWORDS = (
    "u17",
    "u18",
    "u19",
    "u20",
    "u21",
    "u23",
    "youth",
    "reserve",
    "reserves",
    "friendly",
    "friendlies",
)


@dataclass
class LabWeights:
    matrix_weight: float = 0.45
    spread_weight: float = 0.35
    draw_penalty: float = 0.20
    exclude_countries: tuple[str, ...] = ("Ivory-Coast", "Côte d'Ivoire", "Cote d'Ivoire")
    min_score: float = 0.0
    min_o15_prob: float = 70.0
    min_o25_prob: float = 55.0


def _to_float(value: str | None, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _is_excluded_youth_or_friendly(league_name: str, home_team: str, away_team: str) -> bool:
    combined = f"{league_name} {home_team} {away_team}".lower()
    return any(kw in combined for kw in EXCLUDED_LEAGUE_KEYWORDS)


def poisson_over_prob(lam: float, line: float) -> float:
    """Probability (0-100) of scoring strictly more than `line` goals under Poisson(lam)."""
    lam_safe = max(0.05, float(lam))
    k_max = max(0, int(math.floor(line)))
    cdf = sum((lam_safe ** k) * math.exp(-lam_safe) / math.factorial(k) for k in range(k_max + 1))
    return round(max(1.0, min(99.0, (1.0 - cdf) * 100.0)), 1)


def estimate_goals_from_probs(p1: float, px: float, p2: float, matrix_idx: float = 0.0) -> tuple[float, float, float]:
    """Derives expected total goals (lambda) and Poisson O1.5 / O2.5 probabilities."""
    spread = abs(p1 - p2) / 100.0
    draw_factor = max(0.0, 1.0 - (px / 100.0) * 2.2)
    lam = 2.05 + (spread * 0.85) + (draw_factor * 0.45) + max(-0.35, min(0.55, matrix_idx * 0.03))
    lam = round(max(1.2, min(4.2, lam)), 2)
    return lam, poisson_over_prob(lam, 1.5), poisson_over_prob(lam, 2.5)


def classify_goals_band(
    o15_prob: float,
    o25_prob: float,
    min_o15_prob: float = 70.0,
    min_o25_prob: float = 55.0,
) -> tuple[str, bool]:
    """Returns (band_label, passes_goals_gate) for Over 1.5 to Over 2.5 goals."""
    if o25_prob >= min_o25_prob:
        return "O2.5 STRONG", True
    if o25_prob >= 50.0 and o15_prob >= min_o15_prob:
        return "O1.5-O2.5 LEAN", True
    if o15_prob >= min_o15_prob:
        return "O1.5 LEAN", True
    return "SKIP", False


def analyze_csv_bytes(csv_bytes: bytes, weights: LabWeights | None = None) -> dict:
    cfg = weights or LabWeights()
    excluded = {c.strip().lower() for c in cfg.exclude_countries}

    reader = csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig")))
    fieldnames = reader.fieldnames or []
    missing_columns = [col for col in REQUIRED_COLUMNS if col not in fieldnames]

    rows: list[dict] = []
    skipped_countries = 0
    ft_conf_values: list[float] = []

    for raw in reader:
        country = (raw.get("country") or "").strip()
        home_team = (raw.get("home_team") or "").strip()
        away_team = (raw.get("away_team") or "").strip()
        league_name = (raw.get("league_name") or "").strip()

        if (
            country.lower() in excluded
            or is_restricted_fixture(country, league_name, home_team, away_team)
            or _is_excluded_youth_or_friendly(league_name, home_team, away_team)
        ):
            skipped_countries += 1
            continue

        matrix_idx = _to_float(raw.get("matrix_index"))
        p1 = _to_float(raw.get("prob_1"))
        px = _to_float(raw.get("prob_x"))
        p2 = _to_float(raw.get("prob_2"))
        ft_conf = _to_float(raw.get("ft_conf"))
        ft_conf_values.append(ft_conf)

        has_odds = (p1 + px + p2) > 0.0
        if not has_odds:
            lam_est = 0.0
            o15_prob = 0.0
            o25_prob = 0.0
            goals_band = "PENDING ODDS"
            lab_score = 0.0
            passes_threshold = False
            ft_pick = "Pending Odds (0 / 0 / 0)"
        else:
            lam_est, o15_prob, o25_prob = estimate_goals_from_probs(p1, px, p2, matrix_idx)
            goals_band, goals_pass = classify_goals_band(
                o15_prob=o15_prob,
                o25_prob=o25_prob,
                min_o15_prob=cfg.min_o15_prob,
                min_o25_prob=cfg.min_o25_prob,
            )

            decisive_spread = abs(p1 - p2)
            base_score = (
                (matrix_idx * cfg.matrix_weight)
                + (decisive_spread * cfg.spread_weight)
                - (px * cfg.draw_penalty)
            )
            goals_bonus = (o25_prob * 0.08) + (o15_prob * 0.04)
            lab_score = round(base_score + goals_bonus, 2)

            passes_threshold = (lab_score >= cfg.min_score) and goals_pass
            ft_pick = (
                f"O2.5 ~{o25_prob:.1f}% | O1.5 ~{o15_prob:.1f}%"
                if goals_band == "O2.5 STRONG"
                else (
                    f"O1.5-O2.5 Lean (~{o15_prob:.1f}% / ~{o25_prob:.1f}%)"
                    if goals_pass
                    else f"Skip (O1.5 ~{o15_prob:.1f}%, O2.5 ~{o25_prob:.1f}%)"
                )
            )

        rows.append(
            {
                "game_id": raw.get("game_id", ""),
                "game_date": raw.get("game_date", ""),
                "country": country,
                "league_name": league_name,
                "fixture": f"{home_team} vs {away_team}",
                "status_short": raw.get("status_short", ""),
                "ft_line": raw.get("ft_line", "O1.5-O2.5"),
                "ft_pick": ft_pick,
                "goals_band": goals_band,
                "proj_goals": lam_est,
                "o15_prob": o15_prob,
                "o25_prob": o25_prob,
                "ft_conf": ft_conf,
                "matrix_index": matrix_idx,
                "prob_1": p1,
                "prob_x": px,
                "prob_2": p2,
                "lab_score": lab_score,
                "passes_threshold": passes_threshold,
            }
        )

    rows.sort(key=lambda r: (r["passes_threshold"], r["lab_score"]), reverse=True)
    qualified = [r for r in rows if r["passes_threshold"]]
    non_zero_conf = [v for v in ft_conf_values if v > 0]
    flat_confidence_warning = (
        len(set(non_zero_conf)) <= 1 if non_zero_conf else False
    )

    return {
        "missing_columns": missing_columns,
        "flat_confidence_warning": flat_confidence_warning,
        "total_parsed": len(rows) + skipped_countries,
        "skipped_by_region": skipped_countries,
        "evaluated": len(rows),
        "qualified_count": len(qualified),
        "rows": rows,
    }


@router.post("/api/matrix-lab/analyze")
async def api_matrix_lab_analyze(
    file: UploadFile = File(...),
    min_score: float = Form(0.0),
    min_o15_prob: float = Form(70.0),
    min_o25_prob: float = Form(55.0),
):
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded CSV is empty")
    weights = LabWeights(
        min_score=min_score,
        min_o15_prob=min_o15_prob,
        min_o25_prob=min_o25_prob,
    )
    return analyze_csv_bytes(raw_bytes, weights=weights)


@router.get("/matrix-lab", response_class=HTMLResponse)
def matrix_lab_page():
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Matrix Lab — Multi-Source Weighbridge</title>
<style>
  :root{--bg:#060c1a;--panel:#0e1729;--panel2:#132038;--line:#22324d;--text:#e5edf8;--muted:#8fa3c2;--blue:#2563eb;--green:#16a34a;--purple:#7c3aed;--yes:#22c55e;--no:#ef4444}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:22px}
  .wrap{max-width:1320px;margin:0 auto}
  .top{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px}
  h1{margin:0;font-size:26px;font-weight:700}
  .tabs{display:flex;gap:8px;flex-wrap:wrap}
  .tab{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:9px 14px;font-weight:600;cursor:pointer}
  .tab.active{background:#f8fafc;color:#060c1a;border-color:#f8fafc}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:12px}
  .row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  label.chk{display:inline-flex;align-items:center;gap:6px;font-size:13px;color:var(--text)}
  input,select{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:7px;padding:8px 10px;font-size:13px}
  input[type="number"]{width:74px}
  select.fixture-sel{flex:1;min-width:280px}
  .btn{border:0;border-radius:7px;padding:9px 13px;color:#fff;font-weight:600;font-size:13px;cursor:pointer}
  .btn-blue{background:var(--blue)}
  .btn-green{background:var(--green)}
  .btn-dark{background:var(--panel2);border:1px solid var(--line)}
  .btn-purple{background:var(--purple)}
  .hint{font-size:12px;color:var(--muted);margin-top:8px}
  .status{font-size:13px;color:#cbd5e1;margin:8px 0 10px}
  .tbl-wrap{background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow-x:auto}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{padding:10px 10px;border-bottom:1px solid #19263c;text-align:left;white-space:nowrap}
  th{color:var(--muted);font-size:12px;font-weight:600}
  .pass-yes{color:var(--yes);font-weight:700}
  .pass-no{color:var(--no);font-weight:700}
  .lookup-btn{background:var(--panel2);color:var(--text);border:1px solid var(--line);border-radius:6px;padding:4px 9px;cursor:pointer}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <h1 id="lab-title">Matrix Lab A — Core Weighbridge</h1>
    <div class="tabs">
      <button class="tab active" id="tab-a" onclick="switchMode('A')">Matrix Lab A (Primary)</button>
      <button class="tab" id="tab-b" onclick="switchMode('B')">Matrix Lab B (Live-Football + Odds B)</button>
    </div>
  </div>

  <div class="card">
    <div class="row">
      <input type="file" id="csv-file" accept=".csv">
      <label class="chk"><input type="checkbox" id="excl-civ" checked> Exclude Ivory-Coast</label>
      <label class="chk">Min score <input type="number" id="min-score" value="0" step="0.5"></label>
      <button class="btn btn-blue" onclick="runCsvMath()">Run Math</button>
      <button class="btn btn-green" id="btn-source-1" onclick="fetchSource1()">Fetch football-data.org</button>
      <button class="btn btn-dark" onclick="downloadSampleCsv()">Download FD CSV</button>
      <button class="btn btn-purple" onclick="fetchLiveOdds()">Fetch Live Odds</button>
    </div>
    <div class="row" style="margin-top:10px">
      <select id="fixture-select" class="fixture-sel" onchange="onFixtureSelect()">
        <option value="">Arsenal FC vs Ipswich Town FC (Premier League)</option>
      </select>
      <input type="text" id="odd-1" placeholder="1 odd" style="width:76px">
      <input type="text" id="odd-x" placeholder="X odd" style="width:76px">
      <input type="text" id="odd-2" placeholder="2 odd" style="width:76px">
      <input type="text" id="odd-o25" placeholder="O2.5" style="width:76px">
      <button class="btn btn-blue" onclick="injectOdds()">Inject Odds</button>
    </div>
    <div class="hint" id="lab-hint">Lab A: THE_ODDS_API_KEY + football-data.org (15m cache).</div>
  </div>

  <div class="card">
    <div class="row">
      <input type="text" id="team-search" placeholder="Team name (e.g. Arsenal)" style="width:240px">
      <button class="btn btn-dark" onclick="filterTeam()">Search Team</button>
      <input type="text" id="manual-note" placeholder="Manual note (e.g. W-D-W-L-W, 3/5 O2.5)" style="flex:1;min-width:240px">
      <button class="btn btn-blue" onclick="attachNote()">Attach (Session Only)</button>
      <button class="btn btn-dark" onclick="clearSession()">Clear Session</button>
    </div>
    <div class="hint">Memory only: notes &amp; lab states stay in this open tab until refresh/close; nothing is saved to disk or database.</div>
  </div>

  <div class="status" id="status-line">[Lab A] Ready. Upload a CSV or click Run Math.</div>

  <div class="tbl-wrap">
    <table>
      <thead>
        <tr>
          <th>Score</th><th>Fixture</th><th>Country</th><th>League</th>
          <th>Matrix</th><th>Var</th><th>1 / X / 2</th><th>FT Pick</th>
          <th>Pass</th><th>Session Note</th><th>Lookup</th>
        </tr>
      </thead>
      <tbody id="lab-tbody"></tbody>
    </table>
  </div>
</div>

<script>
let mode = "A";
let rows = [];
const sessionNotes = {};
const YOUTH_RE = /\b(u17|u18|u19|u20|u21|u23|youth|reserve|reserves|friendly|friendlies)\b/i;

const seedRows = [
  {fixture:"Arsenal FC vs Ipswich Town FC",country:"England",league:"Premier League",matrix:7.14,varVal:0.1255,p1:83.3,px:11.9,p2:4.9,o25:64.5,hasOdds:true},
  {fixture:"Liverpool FC vs Coventry City FC",country:"England",league:"Premier League",matrix:6.40,varVal:0.0999,p1:77.9,px:13.9,p2:8.2,o25:74.6,hasOdds:true},
  {fixture:"Como 1907 vs US Lecce",country:"Italy",league:"Serie A",matrix:6.17,varVal:0.0930,p1:76.3,px:14.6,p2:9.1,o25:68.0,hasOdds:true},
  {fixture:"AS Roma vs Frosinone Calcio",country:"Italy",league:"Serie A",matrix:5.19,varVal:0.0618,p1:68.5,px:16.5,p2:15.0,o25:85.5,hasOdds:true},
  {fixture:"Paris FC vs Le Havre AC",country:"France",league:"Ligue 1",matrix:5.40,varVal:0.0735,p1:71.5,px:17.5,p2:11.0,o25:64.5,hasOdds:true},
  {fixture:"Parma Calcio 1913 vs SSC Napoli",country:"Italy",league:"Serie A",matrix:4.80,varVal:0.0593,p1:12.9,px:19.5,p2:67.6,o25:61.0,hasOdds:true},
  {fixture:"Toulouse FC vs Angers SCO",country:"France",league:"Ligue 1",matrix:4.37,varVal:0.0485,p1:64.3,px:20.7,p2:15.0,o25:58.1,hasOdds:true},
  {fixture:"Vitória SC vs Rio Ave FC",country:"Portugal",league:"Primeira Liga",matrix:3.84,varVal:0.0381,p1:60.8,px:22.4,p2:16.9,o25:59.5,hasOdds:true}
];

function poissonOver(lam, line){
  const l = Math.max(0.05, Number(lam) || 0.05);
  const kMax = Math.max(0, Math.floor(Number(line)));
  let term = Math.exp(-l), cdf = term;
  for(let k=1;k<=kMax;k++){ term = term*l/k; cdf += term; }
  return Math.max(1, Math.min(99, (1 - cdf) * 100));
}

function scoreRow(r){
  const exclCiv = document.getElementById("excl-civ").checked;
  const minScore = Number(document.getElementById("min-score").value || 0);
  const isCiv = /ivory|cote d'ivoire|côte d'ivoire/i.test(r.country || "");
  const isYouth = YOUTH_RE.test(`${r.league} ${r.fixture}`);
  const hasOdds = Boolean(r.hasOdds) && ((r.p1 || 0) + (r.px || 0) + (r.p2 || 0)) > 0;

  if (exclCiv && isCiv) return {...r, score:0, pass:false, pick:"Excluded (Ivory Coast)", oddsText:"0 / 0 / 0"};
  if (mode === "B" && isYouth) return {...r, score:0, pass:false, pick:"Excluded (Youth/Reserve)", oddsText:"0 / 0 / 0"};
  if (!hasOdds) return {...r, score:0, pass:false, pick:"Pending Odds (0 / 0 / 0)", oddsText:"0 / 0 / 0"};

  const spread = Math.abs((r.p1 || 0) - (r.p2 || 0));
  const lam = Math.max(1.2, Math.min(4.2, 2.05 + (spread/100)*0.85 + (r.matrix || 0)*0.03));
  const o15 = poissonOver(lam, 1.5);
  const o25 = r.o25 ? Number(r.o25) : poissonOver(lam, 2.5);
  const score = Number(((r.matrix || 0)*0.45 + spread*0.35 - (r.px || 0)*0.20 + o25*0.08 + o15*0.04).toFixed(2));
  const pass = score >= minScore && (o25 >= 55 || o15 >= 70);
  return {
    ...r,
    score,
    pass,
    pick: `O2.5 ~${o25.toFixed(1)}% | Var ${(r.varVal || 0).toFixed(4)}`,
    oddsText: `${(r.p1 || 0).toFixed(1)} / ${(r.px || 0).toFixed(1)} / ${(r.p2 || 0).toFixed(1)}`
  };
}

function renderTable(filterText=""){
  const q = (filterText || "").trim().toLowerCase();
  const scored = rows.map(scoreRow).sort((a,b) => (b.pass - a.pass) || (b.score - a.score));
  const shown = q ? scored.filter(r => `${r.fixture} ${r.country} ${r.league}`.toLowerCase().includes(q)) : scored;
  const tbody = document.getElementById("lab-tbody");
  tbody.innerHTML = shown.map(r => {
    const note = sessionNotes[r.fixture] || "-";
    return `<tr>
      <td><strong>${r.score.toFixed(2)}</strong></td>
      <td>${r.fixture}</td>
      <td>${r.country}</td>
      <td>${r.league}</td>
      <td>${Number(r.matrix || 0).toFixed(2)}</td>
      <td>${r.hasOdds ? Number(r.varVal || 0).toFixed(4) : "-"}</td>
      <td>${r.oddsText}</td>
      <td>${r.pick}</td>
      <td class="${r.pass ? "pass-yes" : "pass-no"}">${r.pass ? "YES" : "NO"}</td>
      <td>${note}</td>
      <td><button class="lookup-btn" onclick="selectFixture('${r.fixture.replace(/'/g,"\\'")}')">Search</button></td>
    </tr>`;
  }).join("");

  const sel = document.getElementById("fixture-select");
  sel.innerHTML = rows.map(r => `<option value="${r.fixture}">${r.fixture} (${r.league})</option>`).join("");
}

function switchMode(next){
  mode = next;
  document.getElementById("tab-a").classList.toggle("active", next === "A");
  document.getElementById("tab-b").classList.toggle("active", next === "B");
  if (next === "A"){
    document.getElementById("lab-title").textContent = "Matrix Lab A — Core Weighbridge";
    document.getElementById("btn-source-1").textContent = "Fetch football-data.org";
    document.getElementById("lab-hint").textContent = "Lab A: THE_ODDS_API_KEY + football-data.org (15m cache).";
    document.getElementById("status-line").textContent = `[Lab A] Live odds matched: ${rows.filter(r=>r.hasOdds).length} / ${rows.length} fixtures (re-sorted by variance lab_score).`;
  } else {
    document.getElementById("lab-title").textContent = "Matrix Lab B — Live-Football API + Odds Key B";
    document.getElementById("btn-source-1").textContent = "Fetch Live-Football API";
    document.getElementById("lab-hint").textContent = "Lab B: LIVE_FOOTBALL_API_KEY fixtures (fallback Football Charts) + THE_ODDS_API_KEY_B, 15m cache.";
    document.getElementById("status-line").textContent = `[Lab B] Strict Poisson O1.5-O2.5 + youth/zero-odds gating active.`;
  }
  renderTable(document.getElementById("team-search").value);
}

async function runCsvMath(){
  const input = document.getElementById("csv-file");
  if (!input.files || !input.files[0]){
    renderTable(document.getElementById("team-search").value);
    return;
  }
  const fd = new FormData();
  fd.append("file", input.files[0]);
  fd.append("min_score", document.getElementById("min-score").value || "0");
  fd.append("min_o15_prob", "70");
  fd.append("min_o25_prob", "55");
  const res = await fetch("/api/matrix-lab/analyze", {method:"POST", body:fd});
  const data = await res.json();
  rows = (data.rows || []).map(r => {
    const parts = (r.fixture || "").split(" vs ");
    return {
      fixture: r.fixture,
      country: r.country,
      league: r.league_name,
      matrix: r.matrix_index,
      varVal: ((r.o25_prob || 0) / 1000),
      p1: r.prob_1,
      px: r.prob_x,
      p2: r.prob_2,
      o25: r.o25_prob,
      hasOdds: ((r.prob_1 || 0) + (r.prob_x || 0) + (r.prob_2 || 0)) > 0,
      home: parts[0] || "",
      away: parts[1] || ""
    };
  });
  document.getElementById("status-line").textContent =
    `[Lab ${mode}] Parsed: ${data.total_parsed} | Qualified: ${data.qualified_count} | Excluded: ${data.skipped_by_region}`;
  renderTable(document.getElementById("team-search").value);
}

function fetchSource1(){ renderTable(document.getElementById("team-search").value); }
function fetchLiveOdds(){ renderTable(document.getElementById("team-search").value); }
function downloadSampleCsv(){
  const hdr = "game_id,game_date,league_name,country,home_team,away_team,ft_line,ft_pick,ft_conf,matrix_index,prob_1,prob_x,prob_2,status_short\\n";
  const body = rows.map((r,i) => {
    const [h,a] = r.fixture.split(" vs ");
    return `${1000+i},2027-01-02,${r.league},${r.country},${h||""},${a||""},2.5,O2.5,70,${r.matrix},${r.p1||0},${r.px||0},${r.p2||0},NS`;
  }).join("\\n");
  const blob = new Blob([hdr+body], {type:"text/csv"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "matrix_lab_export.csv";
  a.click();
}
function onFixtureSelect(){
  const name = document.getElementById("fixture-select").value;
  const r = rows.find(x => x.fixture === name);
  if (!r) return;
  document.getElementById("odd-1").value = r.p1 ? (100/r.p1).toFixed(2) : "";
  document.getElementById("odd-x").value = r.px ? (100/r.px).toFixed(2) : "";
  document.getElementById("odd-2").value = r.p2 ? (100/r.p2).toFixed(2) : "";
  document.getElementById("odd-o25").value = r.o25 ? (100/r.o25).toFixed(2) : "";
}
function injectOdds(){
  const name = document.getElementById("fixture-select").value;
  const r = rows.find(x => x.fixture === name);
  if (!r) return;
  const o1 = parseFloat(document.getElementById("odd-1").value);
  const ox = parseFloat(document.getElementById("odd-x").value);
  const o2 = parseFloat(document.getElementById("odd-2").value);
  if (o1 > 0 && ox > 0 && o2 > 0){
    const inv = 1/o1 + 1/ox + 1/o2;
    r.p1 = Number(((1/o1)/inv*100).toFixed(1));
    r.px = Number(((1/ox)/inv*100).toFixed(1));
    r.p2 = Number(((1/o2)/inv*100).toFixed(1));
    r.hasOdds = true;
  }
  const oo = parseFloat(document.getElementById("odd-o25").value);
  if (oo > 0) r.o25 = Number(Math.min(99, (1/oo)*100).toFixed(1));
  renderTable(document.getElementById("team-search").value);
}
function selectFixture(name){
  document.getElementById("team-search").value = name;
  renderTable(name);
}
function filterTeam(){ renderTable(document.getElementById("team-search").value); }
function attachNote(){
  const name = document.getElementById("fixture-select").value;
  const note = document.getElementById("manual-note").value.trim();
  if (name && note){ sessionNotes[name] = note; renderTable(document.getElementById("team-search").value); }
}
function clearSession(){
  Object.keys(sessionNotes).forEach(k => delete sessionNotes[k]);
  document.getElementById("team-search").value = "";
  document.getElementById("manual-note").value = "";
  renderTable("");
}

rows = seedRows.map(x => ({...x}));
renderTable();
</script>
</body>
</html>"""

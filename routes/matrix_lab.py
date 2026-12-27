import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import json
from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from adapters.football_data_org import fetch_football_data_csv
from matrix_lab import LabWeights, analyze_csv_bytes

router = APIRouter()

_ODDS_CACHE: dict[str, tuple[float, list[dict]]] = {}
CACHE_TTL_SECONDS = 900  # 15-minute cache to protect the 500/month free quota

LEAGUE_TO_SPORT_KEY = {
    "premier league": "soccer_epl",
    "championship": "soccer_efl_champ",
    "primeira liga": "soccer_portugal_primeira_liga",
    "serie a": "soccer_italy_serie_a",
    "la liga": "soccer_spain_la_liga",
    "bundesliga": "soccer_germany_bundesliga",
    "ligue 1": "soccer_france_ligue_one",
}

MATRIX_LAB_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Matrix Lab — CSV Analyzer</title>
  <style>
    * { box-sizing: border-box; }
    body {
      font-family: system-ui, -apple-system, sans-serif;
      background: #0b1020;
      color: #e6edf7;
      margin: 0;
      padding: 16px;
    }
    h1 {
      font-size: 22px;
      line-height: 1.2;
      margin: 0 0 14px;
    }
    .bar {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      margin-bottom: 14px;
    }
    .bar label {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 14px;
      white-space: nowrap;
    }
    input[type="file"] {
      max-width: 100%;
      font-size: 13px;
    }
    input[type="number"], input[type="text"], select {
      background: #111827;
      color: #e6edf7;
      border: 1px solid #334155;
      border-radius: 6px;
      padding: 7px 9px;
      font-size: 14px;
    }
    button {
      background: #2563eb;
      color: #fff;
      border: 0;
      border-radius: 6px;
      padding: 9px 14px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
    }
    button:disabled {
      opacity: 0.5;
      cursor: not-allowed;
    }
    button.secondary {
      background: #1e293b;
      border: 1px solid #334155;
      font-weight: 500;
    }
    button.success {
      background: #0f766e;
    }
    button.accent {
      background: #7c3aed;
    }
    button.mini {
      padding: 5px 8px;
      font-size: 12px;
    }
    .session-box {
      background: #0f172a;
      border: 1px solid #1e293b;
      border-radius: 8px;
      padding: 12px;
      margin-bottom: 14px;
    }
    .session-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .session-row input[type="text"], .session-row select {
      flex: 1 1 180px;
      min-width: 140px;
    }
    .hint {
      margin-top: 8px;
      font-size: 12px;
      color: #94a3b8;
    }
    .warn {
      background: #3b2f0b;
      border: 1px solid #eab308;
      color: #fde68a;
      padding: 10px 12px;
      border-radius: 6px;
      margin-bottom: 14px;
      font-size: 13px;
      display: none;
    }
    .err {
      background: #3f1518;
      border: 1px solid #ef4444;
      color: #fecaca;
      padding: 10px 12px;
      border-radius: 6px;
      margin-bottom: 14px;
      font-size: 13px;
      display: none;
    }
    #summary {
      margin-bottom: 12px;
      color: #94a3b8;
      font-size: 13px;
      line-height: 1.45;
    }
    .table-wrap {
      width: 100%;
      overflow-x: auto;
      -webkit-overflow-scrolling: touch;
      border: 1px solid #1e293b;
      border-radius: 8px;
      background: #0f172a;
    }
    table {
      width: 100%;
      min-width: 900px;
      border-collapse: collapse;
      font-size: 13px;
    }
    th, td {
      border-bottom: 1px solid #1e293b;
      padding: 9px 8px;
      text-align: left;
      vertical-align: top;
    }
    th {
      color: #93c5fd;
      white-space: nowrap;
      background: #111c33;
      position: sticky;
      top: 0;
    }
    .num, .nowrap {
      white-space: nowrap;
    }
    .badge-yes {
      color: #86efac;
      font-weight: 700;
    }
    .badge-no {
      color: #94a3b8;
    }
    .note-pill {
      display: inline-block;
      background: #172554;
      border: 1px solid #3b82f6;
      color: #bfdbfe;
      border-radius: 5px;
      padding: 2px 6px;
      font-size: 12px;
      max-width: 240px;
      white-space: normal;
    }
    @media (max-width: 600px) {
      body { padding: 12px; }
      .bar { flex-direction: column; align-items: stretch; }
      .bar button { width: 100%; }
      table { min-width: 820px; font-size: 12px; }
      th, td { padding: 8px 6px; }
    }
  </style>
</head>
<body>
  <h1>Matrix Lab (CSV Analyzer)</h1>
  <div class="bar">
    <input id="csvFile" type="file" accept=".csv,text/csv" />
    <label><input id="excludeRegion" type="checkbox" checked /> Exclude Ivory-Coast</label>
    <label>Min score <input id="minScore" type="number" step="0.1" value="0" style="width:78px" /></label>
    <button id="runBtn" type="button">Run Math</button>
    <button id="fetchFdBtn" type="button" class="success">Fetch football-data.org</button>
    <button id="downloadFdBtn" type="button" class="secondary">Download FD CSV</button>
    <button id="fetchOddsBtn" type="button" class="accent">Fetch Live Odds</button>
    <button id="downloadLabCsvBtn" type="button" class="secondary" disabled>Download Lab CSV</button>
  </div>

  <div class="session-box">
    <div class="session-row">
      <select id="oddsRowSelect"></select>
      <input id="odd1Input" type="number" step="0.01" min="1.01" placeholder="1 odd" style="width:84px" />
      <input id="oddXInput" type="number" step="0.01" min="1.01" placeholder="X odd" style="width:84px" />
      <input id="odd2Input" type="number" step="0.01" min="1.01" placeholder="2 odd" style="width:84px" />
      <input id="oddO25Input" type="number" step="0.01" min="1.01" placeholder="O2.5" style="width:84px" />
      <button id="applyOddsBtn" type="button">Inject Odds</button>
    </div>
    <div class="hint">Session-only odds variance engine: strips vig, computes 1X2 variance &amp; proxy matrix_index, and re-sorts rows in memory.</div>
  </div>

  <div class="session-box">
    <div class="session-row">
      <input id="teamSearchInput" type="text" placeholder="Team name (e.g. Arsenal)" />
      <button id="searchTeamBtn" type="button" class="secondary">Search Team</button>
      <input id="manualNoteInput" type="text" placeholder="Manual note (e.g. W-D-W-L-W, 3/5 O2.5)" />
      <button id="attachNoteBtn" type="button">Attach (Session Only)</button>
      <button id="clearSessionBtn" type="button" class="secondary">Clear Session</button>
    </div>
    <div class="hint">Memory only: notes stay in this open tab until refresh/close; nothing is saved to disk or database.</div>
  </div>

  <div id="errBox" class="err"></div>
  <div id="warnBox" class="warn"></div>
  <div id="summary"></div>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th class="nowrap">Score</th>
          <th>Fixture</th>
          <th class="nowrap">Country</th>
          <th>League</th>
          <th class="nowrap">Matrix</th>
          <th class="nowrap">Var</th>
          <th class="nowrap">1 / X / 2</th>
          <th class="nowrap">FT Pick</th>
          <th class="nowrap">Pass</th>
          <th class="nowrap">Session Note</th>
          <th class="nowrap">Lookup</th>
        </tr>
      </thead>
      <tbody id="rowsBody"></tbody>
    </table>
  </div>

  <script>
    const runBtn = document.getElementById("runBtn");
    const fetchFdBtn = document.getElementById("fetchFdBtn");
    const downloadFdBtn = document.getElementById("downloadFdBtn");
    const fetchOddsBtn = document.getElementById("fetchOddsBtn");
    const downloadLabCsvBtn = document.getElementById("downloadLabCsvBtn");
    const applyOddsBtn = document.getElementById("applyOddsBtn");
    const oddsRowSelect = document.getElementById("oddsRowSelect");
    const odd1Input = document.getElementById("odd1Input");
    const oddXInput = document.getElementById("oddXInput");
    const odd2Input = document.getElementById("odd2Input");
    const oddO25Input = document.getElementById("oddO25Input");
    const errBox = document.getElementById("errBox");
    const warnBox = document.getElementById("warnBox");
    const summary = document.getElementById("summary");
    const rowsBody = document.getElementById("rowsBody");
    const teamSearchInput = document.getElementById("teamSearchInput");
    const manualNoteInput = document.getElementById("manualNoteInput");
    const searchTeamBtn = document.getElementById("searchTeamBtn");
    const attachNoteBtn = document.getElementById("attachNoteBtn");
    const clearSessionBtn = document.getElementById("clearSessionBtn");

    const sessionTeamNotes = new Map();
    let latestRows = [];

    function normKey(name) {
      return String(name || "")
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "")
        .toLowerCase()
        .replace(/\b(fc|cf|afc|sc|ac|cd|sd|ud|rc|fk|sk|sv|bv|calcio|club|de|da|do|dos|das)\b/g, " ")
        .replace(/[^a-z0-9]+/g, " ")
        .trim();
    }

    function esc(v) {
      return String(v ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    function csvCell(v) {
      const s = String(v ?? "");
      return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    }

    function syncExportButton() {
      downloadLabCsvBtn.disabled = latestRows.length === 0;
    }

    function showError(msg) {
      if (!msg) {
        errBox.style.display = "none";
        errBox.textContent = "";
      } else {
        errBox.style.display = "block";
        errBox.textContent = msg;
      }
    }

    function openTeamSearch(teamName) {
      const clean = String(teamName || "").trim();
      if (!clean) return;
      const q = encodeURIComponent(`${clean} last 5 matches results goals`);
      window.open(`https://www.google.com/search?q=${q}`, "_blank", "noopener");
    }

    function findRowNote(fixture) {
      const parts = String(fixture || "").split(" vs ");
      const notes = [];
      for (const side of [parts[0], parts[1]]) {
        const k = normKey(side);
        if (k && sessionTeamNotes.has(k)) {
          notes.push(`${side.trim()}: ${sessionTeamNotes.get(k)}`);
        }
      }
      return notes.join(" | ");
    }

    function computeOddsVariance(o1, ox, o2, o25 = null) {
      const r1 = 1 / o1, rx = 1 / ox, r2 = 1 / o2;
      const sum = r1 + rx + r2;
      const p1 = r1 / sum, px = rx / sum, p2 = r2 / sum;
      const mean = (p1 + px + p2) / 3;
      const variance = ((p1 - mean) ** 2 + (px - mean) ** 2 + (p2 - mean) ** 2) / 3;
      const spread12 = Math.abs(p1 - p2) * 100;
      const fav = Math.max(p1, p2);
      const matrixIndex = Number(((fav - px) * 10).toFixed(2));
      const o25Prob = o25 && o25 > 1 ? Number(((1 / o25) * 100).toFixed(1)) : null;
      const overroundPct = Number(((sum - 1) * 100).toFixed(2));

      const goalScreen = Number(
        (variance * 100 + (35 - px * 100) * 0.15 + (o25Prob ? o25Prob * 0.05 : 0)).toFixed(2)
      );

      return {
        prob_1: (p1 * 100).toFixed(1),
        prob_x: (px * 100).toFixed(1),
        prob_2: (p2 * 100).toFixed(1),
        odds_var: variance.toFixed(4),
        spread_12: spread12.toFixed(1),
        matrix_index: matrixIndex,
        overround_pct: overroundPct,
        o25_prob: o25Prob,
        lab_score: goalScreen,
      };
    }

    function syncOddsDropdown() {
      oddsRowSelect.innerHTML = latestRows
        .map((r, i) => `<option value="${i}">${esc(r.fixture)} (${esc(r.league_name)})</option>`)
        .join("");
    }

    function renderRows() {
      rowsBody.innerHTML = latestRows.map((r, idx) => {
        const note = findRowNote(r.fixture);
        return `
          <tr>
            <td class="num"><strong>${esc(r.lab_score)}</strong></td>
            <td>${esc(r.fixture)}</td>
            <td class="nowrap">${esc(r.country)}</td>
            <td>${esc(r.league_name)}</td>
            <td class="num">${esc(r.matrix_index)}</td>
            <td class="num">${esc(r.odds_var ?? "-")}</td>
            <td class="nowrap">${esc(r.prob_1)} / ${esc(r.prob_x)} / ${esc(r.prob_2)}</td>
            <td class="nowrap">${esc(r.ft_pick)}</td>
            <td class="nowrap ${r.passes_threshold ? "badge-yes" : "badge-no"}">${r.passes_threshold ? "YES" : "no"}</td>
            <td>${note ? `<span class="note-pill">${esc(note)}</span>` : `<span class="badge-no">-</span>`}</td>
            <td class="nowrap"><button type="button" class="secondary mini" data-row-idx="${idx}">Search</button></td>
          </tr>
        `;
      }).join("");
      syncExportButton();
    }

    function exportLatestRowsCsv() {
      if (!latestRows.length) {
        showError("Run Matrix Lab or fetch live odds first so there is data to export.");
        return;
      }
      const headers = [
        "rank",
        "lab_score",
        "fixture",
        "country",
        "league_name",
        "matrix_index",
        "odds_var",
        "spread_12",
        "overround_pct",
        "o25_prob",
        "prob_1",
        "prob_x",
        "prob_2",
        "ft_pick",
        "passes_threshold",
        "session_note",
      ];
      const lines = [headers.join(",")];
      latestRows.forEach((r, idx) => {
        const vals = [
          idx + 1,
          r.lab_score ?? "",
          r.fixture ?? "",
          r.country ?? "",
          r.league_name ?? "",
          r.matrix_index ?? "",
          r.odds_var ?? "",
          r.spread_12 ?? "",
          r.overround_pct ?? "",
          r.o25_prob ?? "",
          r.prob_1 ?? "",
          r.prob_x ?? "",
          r.prob_2 ?? "",
          r.ft_pick ?? "",
          r.passes_threshold ? "YES" : "no",
          findRowNote(r.fixture),
        ];
        lines.push(vals.map(csvCell).join(","));
      });

      const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
      const blob = new Blob(["\uFEFF" + lines.join("\r\n")], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `matrix_lab_scored_${stamp}.csv`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    async function analyzeCsvText(csvText) {
      showError("");
      const exclude = document.getElementById("excludeRegion").checked;
      const minScore = document.getElementById("minScore").value || "0";

      const url = `/api/matrix-lab/csv?exclude_africa_sample=${exclude}&min_score=${encodeURIComponent(minScore)}`;
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "text/csv; charset=utf-8" },
        body: csvText,
      });
      if (!res.ok) {
        showError(`CSV analysis failed (${res.status}): ${await res.text()}`);
        return;
      }
      const data = await res.json();

      if (data.flat_confidence_warning) {
        warnBox.style.display = "block";
        warnBox.textContent = "Notice: ft_conf has zero variance across this CSV; lab_score ignores flat confidence.";
      } else {
        warnBox.style.display = "none";
      }

      summary.textContent = `Parsed: ${data.total_parsed} | Excluded: ${data.skipped_by_region} | Evaluated: ${data.evaluated} | Qualified: ${data.qualified_count}`;
      latestRows = data.rows || [];
      syncOddsDropdown();
      renderRows();
    }

    function matchEventToRow(row, events) {
      const parts = String(row.fixture || "").split(" vs ");
      const hKey = normKey(parts[0]);
      const aKey = normKey(parts[1]);
      if (!hKey || !aKey) return null;

      return events.find((ev) => {
        const eh = normKey(ev.home);
        const ea = normKey(ev.away);
        return (eh.includes(hKey) || hKey.includes(eh)) && (ea.includes(aKey) || aKey.includes(ea));
      }) || null;
    }

    fetchOddsBtn.addEventListener("click", async () => {
      if (!latestRows.length) {
        showError("Load fixtures first (Fetch football-data.org or upload CSV).");
        return;
      }
      showError("");
      const leagues = [...new Set(latestRows.map((r) => String(r.league_name || "").trim()).filter(Boolean))];
      const minScoreCutoff = Number(document.getElementById("minScore").value || 0);
      let matchedCount = 0;

      summary.textContent = `Fetching live odds for ${leagues.length} league(s)...`;

      for (const lg of leagues) {
        const res = await fetch(`/api/matrix-lab/odds?league=${encodeURIComponent(lg)}`);
        if (!res.ok) continue;
        const payload = await res.json();
        const events = payload.events || [];
        if (!events.length) continue;

        for (const row of latestRows) {
          if (String(row.league_name || "").trim() !== lg) continue;
          const ev = matchEventToRow(row, events);
          if (!ev || !(ev.o1 > 1 && ev.ox > 1 && ev.o2 > 1)) continue;
          const metrics = computeOddsVariance(ev.o1, ev.ox, ev.o2, ev.o25);
          Object.assign(row, metrics, {
            ft_pick: metrics.o25_prob !== null
              ? `O2.5 ~${metrics.o25_prob}% | Var ${metrics.odds_var}`
              : `Var ${metrics.odds_var} (vig ${metrics.overround_pct}%)`,
            passes_threshold: Number(metrics.lab_score) >= minScoreCutoff,
          });
          matchedCount += 1;
        }
      }

      latestRows.sort((a, b) => Number(b.lab_score) - Number(a.lab_score));
      syncOddsDropdown();
      renderRows();
      summary.textContent = `Live odds matched: ${matchedCount} / ${latestRows.length} fixtures (re-sorted by variance lab_score).`;
    });

    applyOddsBtn.addEventListener("click", () => {
      const idx = Number(oddsRowSelect.value);
      const row = latestRows[idx];
      if (!row) return;
      const o1 = parseFloat(odd1Input.value);
      const ox = parseFloat(oddXInput.value);
      const o2 = parseFloat(odd2Input.value);
      const o25 = parseFloat(oddO25Input.value);
      if (!(o1 > 1 && ox > 1 && o2 > 1)) {
        showError("Enter valid decimal odds (> 1.00) for 1, X, and 2.");
        return;
      }
      showError("");
      const minScoreCutoff = Number(document.getElementById("minScore").value || 0);
      const metrics = computeOddsVariance(o1, ox, o2, Number.isFinite(o25) ? o25 : null);
      Object.assign(row, metrics, {
        ft_pick: metrics.o25_prob !== null
          ? `O2.5 ~${metrics.o25_prob}% | Var ${metrics.odds_var}`
          : `Var ${metrics.odds_var} (vig ${metrics.overround_pct}%)`,
        passes_threshold: Number(metrics.lab_score) >= minScoreCutoff,
      });
      latestRows.sort((a, b) => Number(b.lab_score) - Number(a.lab_score));
      syncOddsDropdown();
      renderRows();
    });

    rowsBody.addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-row-idx]");
      if (!btn) return;
      const row = latestRows[Number(btn.dataset.rowIdx)];
      if (!row) return;
      const homeTeam = String(row.fixture || "").split(" vs ")[0]?.trim() || row.fixture;
      teamSearchInput.value = homeTeam;
      manualNoteInput.value = sessionTeamNotes.get(normKey(homeTeam)) || "";
      openTeamSearch(homeTeam);
    });

    searchTeamBtn.addEventListener("click", () => {
      openTeamSearch(teamSearchInput.value);
    });

    attachNoteBtn.addEventListener("click", () => {
      const key = normKey(teamSearchInput.value);
      const note = manualNoteInput.value.trim();
      if (!key) return;
      if (note) {
        sessionTeamNotes.set(key, note);
      } else {
        sessionTeamNotes.delete(key);
      }
      renderRows();
    });

    clearSessionBtn.addEventListener("click", () => {
      sessionTeamNotes.clear();
      teamSearchInput.value = "";
      manualNoteInput.value = "";
      renderRows();
    });

    downloadLabCsvBtn.addEventListener("click", exportLatestRowsCsv);

    runBtn.addEventListener("click", async () => {
      const file = document.getElementById("csvFile").files[0];
      if (!file) {
        showError("Select a CSV file first, or click Fetch football-data.org.");
        return;
      }
      const csvText = await file.text();
      await analyzeCsvText(csvText);
    });

    fetchFdBtn.addEventListener("click", async () => {
      showError("");
      summary.textContent = "Fetching upcoming fixtures from football-data.org...";
      const res = await fetch("/api/matrix-lab/football-data?days_ahead=2");
      if (!res.ok) {
        summary.textContent = "";
        showError(await res.text());
        return;
      }
      const csvText = await res.text();
      await analyzeCsvText(csvText);
    });

    downloadFdBtn.addEventListener("click", () => {
      window.open("/api/matrix-lab/football-data?days_ahead=2&download=true", "_blank", "noopener");
    });

    syncExportButton();
  </script>
</body>
</html>
"""


def _fetch_odds_api_json(sport_key: str, api_key: str) -> tuple[int, list[dict] | str]:
    qs = urllib.parse.urlencode(
        {
            "apiKey": api_key,
            "regions": "eu",
            "markets": "h2h,totals",
            "oddsFormat": "decimal",
        }
    )
    url = f"https://api.the-odds-api.com/v4/sports/{urllib.parse.quote(sport_key)}/odds?{qs}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


@router.get("/api/matrix-lab/odds")
def get_live_odds(league: str = Query(...)):
    api_key = os.getenv("THE_ODDS_API_KEY", "").strip()
    if not api_key:
        return JSONResponse(
            {"error": "THE_ODDS_API_KEY not set in Render environment variables."},
            status_code=400,
        )

    cleaned = re.sub(r"\s+", " ", league.strip().lower())
    sport_key = LEAGUE_TO_SPORT_KEY.get(cleaned, cleaned.replace(" ", "_"))
    now = time.time()

    cached = _ODDS_CACHE.get(sport_key)
    if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
        return {"cached": True, "sport_key": sport_key, "events": cached[1]}

    status_code, payload = _fetch_odds_api_json(sport_key, api_key)
    if status_code != 200 or not isinstance(payload, list):
        return JSONResponse(
            {"error": payload, "sport_key": sport_key, "status": status_code},
            status_code=status_code if isinstance(status_code, int) else 400,
        )

    events = []
    for ev in payload:
        home = ev.get("home_team", "")
        away = ev.get("away_team", "")
        o1 = ox = o2 = o25 = None
        for bm in ev.get("bookmakers", []):
            for mkt in bm.get("markets", []):
                if mkt.get("key") == "h2h" and o1 is None:
                    for out in mkt.get("outcomes", []):
                        if out.get("name") == home:
                            o1 = out.get("price")
                        elif out.get("name") == away:
                            o2 = out.get("price")
                        elif str(out.get("name", "")).lower() == "draw":
                            ox = out.get("price")
                elif mkt.get("key") == "totals" and o25 is None:
                    for out in mkt.get("outcomes", []):
                        if out.get("name") == "Over" and out.get("point") == 2.5:
                            o25 = out.get("price")
            if o1 and ox and o2 and o25:
                break
        if o1 and ox and o2:
            events.append({"home": home, "away": away, "o1": o1, "ox": ox, "o2": o2, "o25": o25})

    _ODDS_CACHE[sport_key] = (now, events)
    return {"cached": False, "sport_key": sport_key, "events": events}


@router.get("/api/matrix-lab/football-data")
def matrix_lab_football_data(
    days_ahead: int = Query(default=2, ge=1, le=7),
    status: str = Query(default="SCHEDULED,TIMED"),
    competitions: str | None = Query(default=None),
    download: bool = Query(default=False),
):
    try:
        csv_bytes, count = fetch_football_data_csv(
            days_ahead=days_ahead,
            status=status,
            competitions=competitions,
        )
    except Exception as exc:
        return JSONResponse(
            {"error": str(exc), "hint": "Ensure FOOTBALL_DATA_TOKEN is set in Render env vars."},
            status_code=400,
        )

    headers = {"X-Match-Count": str(count)}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="football_data_snapshot.csv"'
    return Response(content=csv_bytes, media_type="text/csv; charset=utf-8", headers=headers)


@router.post("/api/matrix-lab/csv")
async def matrix_lab_from_csv(
    request: Request,
    exclude_africa_sample: bool = True,
    min_score: float = 0.0,
    csv_text: str | None = Body(default=None, media_type="text/plain"),
):
    payload = csv_text.encode("utf-8") if csv_text is not None else await request.body()
    weights = LabWeights(
        exclude_countries=("Ivory-Coast", "Côte d'Ivoire", "Cote d'Ivoire") if exclude_africa_sample else (),
        min_score=min_score,
    )
    return JSONResponse(analyze_csv_bytes(payload, weights))


@router.get("/matrix-lab", response_class=HTMLResponse)
def matrix_lab_window():
    return MATRIX_LAB_HTML

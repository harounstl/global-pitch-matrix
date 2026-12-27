from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from adapters.football_data_org import fetch_football_data_csv
from matrix_lab import LabWeights, analyze_csv_bytes

router = APIRouter()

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
    input[type="number"], input[type="text"] {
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
    button.secondary {
      background: #1e293b;
      border: 1px solid #334155;
      font-weight: 500;
    }
    button.success {
      background: #0f766e;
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
    .session-row input[type="text"] {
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
      min-width: 820px;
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
      table { min-width: 760px; font-size: 12px; }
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
        .replace(/[\\u0300-\\u036f]/g, "")
        .toLowerCase()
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
            <td class="nowrap">${esc(r.prob_1)} / ${esc(r.prob_x)} / ${esc(r.prob_2)}</td>
            <td class="nowrap">${esc(r.ft_pick)}</td>
            <td class="nowrap ${r.passes_threshold ? "badge-yes" : "badge-no"}">${r.passes_threshold ? "YES" : "no"}</td>
            <td>${note ? `<span class="note-pill">${esc(note)}</span>` : `<span class="badge-no">-</span>`}</td>
            <td class="nowrap"><button type="button" class="secondary mini" data-row-idx="${idx}">Search</button></td>
          </tr>
        `;
      }).join("");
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
      renderRows();
    }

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
  </script>
</body>
</html>
"""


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
        return JSONResponse({"error": str(exc), "hint": "Ensure FOOTBALL_DATA_TOKEN is set in Render env vars."}, status_code=400)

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

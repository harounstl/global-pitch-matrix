from fastapi import APIRouter, Body, Request
from fastapi.responses import HTMLResponse, JSONResponse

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
    input[type="number"] {
      background: #111827;
      color: #e6edf7;
      border: 1px solid #334155;
      border-radius: 6px;
      padding: 6px 8px;
      font-size: 14px;
    }
    button {
      background: #2563eb;
      color: #fff;
      border: 0;
      border-radius: 6px;
      padding: 9px 16px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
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
      min-width: 680px;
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
    @media (max-width: 600px) {
      body { padding: 12px; }
      .bar { flex-direction: column; align-items: stretch; }
      button { width: 100%; }
      table { min-width: 620px; font-size: 12px; }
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
  </div>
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
        </tr>
      </thead>
      <tbody id="rowsBody"></tbody>
    </table>
  </div>
  <script>
    const runBtn = document.getElementById("runBtn");
    const warnBox = document.getElementById("warnBox");
    const summary = document.getElementById("summary");
    const rowsBody = document.getElementById("rowsBody");

    function esc(v) {
      return String(v ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    runBtn.addEventListener("click", async () => {
      const file = document.getElementById("csvFile").files[0];
      if (!file) return;
      const csvText = await file.text();
      const exclude = document.getElementById("excludeRegion").checked;
      const minScore = document.getElementById("minScore").value || "0";

      const url = `/api/matrix-lab/csv?exclude_africa_sample=${exclude}&min_score=${encodeURIComponent(minScore)}`;
      const res = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "text/csv; charset=utf-8" },
        body: csvText,
      });
      const data = await res.json();

      if (data.flat_confidence_warning) {
        warnBox.style.display = "block";
        warnBox.textContent = "Notice: ft_conf has zero variance across this CSV; lab_score ignores flat confidence.";
      } else {
        warnBox.style.display = "none";
      }

      summary.textContent = `Parsed: ${data.total_parsed} | Excluded: ${data.skipped_by_region} | Evaluated: ${data.evaluated} | Qualified: ${data.qualified_count}`;
      rowsBody.innerHTML = (data.rows || []).map(r => `
        <tr>
          <td class="num"><strong>${esc(r.lab_score)}</strong></td>
          <td>${esc(r.fixture)}</td>
          <td class="nowrap">${esc(r.country)}</td>
          <td>${esc(r.league_name)}</td>
          <td class="num">${esc(r.matrix_index)}</td>
          <td class="nowrap">${esc(r.prob_1)} / ${esc(r.prob_x)} / ${esc(r.prob_2)}</td>
          <td class="nowrap">${esc(r.ft_pick)}</td>
          <td class="nowrap ${r.passes_threshold ? "badge-yes" : "badge-no"}">${r.passes_threshold ? "YES" : "no"}</td>
        </tr>
      `).join("");
    });
  </script>
</body>
</html>
"""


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

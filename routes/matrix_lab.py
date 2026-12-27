from fastapi import APIRouter, File, UploadFile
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
    body { font-family: system-ui, -apple-system, sans-serif; background: #0b1020; color: #e6edf7; margin: 0; padding: 20px; }
    .bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 14px; }
    button { background: #2563eb; color: #fff; border: 0; border-radius: 6px; padding: 8px 14px; cursor: pointer; }
    .warn { background: #3b2f0b; border: 1px solid #eab308; color: #fde68a; padding: 10px 12px; border-radius: 6px; margin-bottom: 14px; display: none; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { border-bottom: 1px solid #1e293b; padding: 8px 6px; text-align: left; }
    th { color: #93c5fd; }
  </style>
</head>
<body>
  <h1>Matrix Lab (CSV Analyzer)</h1>
  <div class="bar">
    <input id="csvFile" type="file" accept=".csv,text/csv" />
    <label><input id="excludeRegion" type="checkbox" checked /> Exclude Ivory-Coast</label>
    <label>Min score <input id="minScore" type="number" step="0.1" value="0" style="width:72px" /></label>
    <button id="runBtn" type="button">Run Math</button>
  </div>
  <div id="warnBox" class="warn"></div>
  <div id="summary" style="margin-bottom:12px;color:#94a3b8;"></div>
  <div style="overflow-x:auto;">
    <table>
      <thead>
        <tr>
          <th>Score</th><th>Fixture</th><th>Country</th><th>League</th>
          <th>Matrix</th><th>1 / X / 2</th><th>FT Pick</th><th>Pass</th>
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

    runBtn.addEventListener("click", async () => {
      const file = document.getElementById("csvFile").files[0];
      if (!file) return;
      const exclude = document.getElementById("excludeRegion").checked;
      const minScore = document.getElementById("minScore").value || "0";
      const formData = new FormData();
      formData.append("file", file);

      const url = `/api/matrix-lab/csv?exclude_africa_sample=${exclude}&min_score=${encodeURIComponent(minScore)}`;
      const res = await fetch(url, { method: "POST", body: formData });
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
          <td><strong>${r.lab_score}</strong></td>
          <td>${r.fixture}</td>
          <td>${r.country}</td>
          <td>${r.league_name}</td>
          <td>${r.matrix_index}</td>
          <td>${r.prob_1} / ${r.prob_x} / ${r.prob_2}</td>
          <td>${r.ft_pick}</td>
          <td>${r.passes_threshold ? "YES" : "no"}</td>
        </tr>
      `).join("");
    });
  </script>
</body>
</html>
"""


@router.post("/api/matrix-lab/csv")
async def matrix_lab_from_csv(
    file: UploadFile = File(...),
    exclude_africa_sample: bool = True,
    min_score: float = 0.0,
):
    payload = await file.read()
    weights = LabWeights(
        exclude_countries=("Ivory-Coast",) if exclude_africa_sample else (),
        min_score=min_score,
    )
    return JSONResponse(analyze_csv_bytes(payload, weights))


@router.get("/matrix-lab", response_class=HTMLResponse)
def matrix_lab_window():
    return MATRIX_LAB_HTML

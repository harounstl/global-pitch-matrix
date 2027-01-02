from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from filters import is_restricted_fixture

try:
    from adapters.football_data_org import fetch_football_data_csv as _adapter_fetch_fd_csv
except Exception:  # pragma: no cover
    _adapter_fetch_fd_csv = None

router = APIRouter()

_ODDS_CACHE: dict[str, tuple[float, list[dict]]] = {}
_FC_CACHE: dict[str, tuple[float, list[dict]]] = {}
_LFA_CACHE: dict[str, tuple[float, list[dict]]] = {}
CACHE_TTL_SECONDS = 900  # 15-minute cache to protect free quotas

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

LEAGUE_TO_SPORT_KEY = {
    "premier league": "soccer_epl",
    "premier": "soccer_epl",
    "epl": "soccer_epl",
    "championship": "soccer_efl_champ",
    "efl championship": "soccer_efl_champ",
    "primeira liga": "soccer_portugal_primeira_liga",
    "liga portugal": "soccer_portugal_primeira_liga",
    "liga portugal 2": "soccer_portugal_primeira_liga",
    "serie a": "soccer_italy_serie_a",
    "serie b": "soccer_italy_serie_b",
    "la liga": "soccer_spain_la_liga",
    "laliga": "soccer_spain_la_liga",
    "primera division": "soccer_spain_la_liga",
    "segunda division": "soccer_spain_segunda_division",
    "bundesliga": "soccer_germany_bundesliga",
    "ligue 1": "soccer_france_ligue_one",
    "ligue 2": "soccer_france_ligue_two",
    "eredivisie": "soccer_netherlands_eredivisie",
    "premiership": "soccer_spl",
    "scottish premiership": "soccer_spl",
    "super lig": "soccer_turkey_super_league",
    "super cup": "soccer_turkey_super_league",
}

COUNTRY_LEAGUE_TO_SPORT_KEY = {
    ("england", "premier league"): "soccer_epl",
    ("england", "premier"): "soccer_epl",
    ("england", "championship"): "soccer_efl_champ",
    ("italy", "serie a"): "soccer_italy_serie_a",
    ("italy", "serie b"): "soccer_italy_serie_b",
    ("spain", "la liga"): "soccer_spain_la_liga",
    ("spain", "laliga"): "soccer_spain_la_liga",
    ("spain", "primera division"): "soccer_spain_la_liga",
    ("spain", "segunda division"): "soccer_spain_segunda_division",
    ("france", "ligue 1"): "soccer_france_ligue_one",
    ("france", "ligue 2"): "soccer_france_ligue_two",
    ("germany", "bundesliga"): "soccer_germany_bundesliga",
    ("portugal", "primeira liga"): "soccer_portugal_primeira_liga",
    ("portugal", "premier league"): "soccer_portugal_primeira_liga",
    ("portugal", "liga portugal 2"): "soccer_portugal_primeira_liga",
    ("netherlands", "eredivisie"): "soccer_netherlands_eredivisie",
    ("scotland", "premiership"): "soccer_spl",
    ("turkey", "super lig"): "soccer_turkey_super_league",
}

UNSUPPORTED_LEAGUE_MARKERS = (
    "serie c",
    "eccellenza",
    "non league",
    "national league",
    "rfef",
    "tercera",
    "autonomicas",
    "premier intermediate",
    "division 1",
    "2. division",
    "beker",
    "paranaense",
    "pernambucano",
    "cearense",
    "goiano",
    "mineiro",
    "emir cup",
    "tt premier",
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


def _to_float(value: object, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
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


def estimate_goals_from_probs(
    p1: float, px: float, p2: float, matrix_idx: float = 0.0
) -> tuple[float, float, float]:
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

    text = csv_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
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
            o15_prob = 0.0
            o25_prob = 0.0
            lab_score = 0.0
            passes_threshold = False
            ft_pick = (raw.get("ft_pick") or "").strip() or "Pending Odds (0 / 0 / 0)"
        else:
            _, o15_prob, o25_prob = estimate_goals_from_probs(p1, px, p2, matrix_idx)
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
                "country": country or "World",
                "league_name": league_name or "Unknown",
                "fixture": f"{home_team} vs {away_team}",
                "status_short": raw.get("status_short", "NS"),
                "ft_line": raw.get("ft_line", "2.5"),
                "ft_pick": ft_pick,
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
    flat_confidence_warning = len(set(non_zero_conf)) <= 1 if non_zero_conf else False

    return {
        "missing_columns": missing_columns,
        "flat_confidence_warning": flat_confidence_warning,
        "total_parsed": len(rows) + skipped_countries,
        "skipped_by_region": skipped_countries,
        "evaluated": len(rows),
        "qualified_count": len(qualified),
        "rows": rows,
    }


MATRIX_LAB_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Matrix Lab — Multi-Source Analyzer</title>
  <style>
    * { box-sizing: border-box; }
    body {
      font-family: system-ui, -apple-system, sans-serif;
      background: #0b1020;
      color: #e6edf7;
      margin: 0;
      padding: 16px;
    }
    .top-header {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 14px;
    }
    h1 {
      font-size: 22px;
      line-height: 1.2;
      margin: 0;
    }
    .lab-tabs {
      display: inline-flex;
      gap: 8px;
      flex-wrap: wrap;
    }
    .lab-tab {
      background: #111827;
      color: #cbd5e1;
      border: 1px solid #334155;
      border-radius: 8px;
      padding: 8px 14px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }
    .lab-tab.active {
      background: #1d4ed8;
      border-color: #60a5fa;
      color: #fff;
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
  <div class="top-header">
    <h1 id="labTitle">Matrix Lab A — Core Weighbridge</h1>
    <div class="lab-tabs" role="tablist" aria-label="Matrix Lab Instances">
      <button id="tabLabA" type="button" class="lab-tab active" role="tab" aria-selected="true">Matrix Lab A (Primary)</button>
      <button id="tabLabB" type="button" class="lab-tab" role="tab" aria-selected="false">Matrix Lab B (Live-Football + Odds B)</button>
    </div>
  </div>

  <div class="bar">
    <input id="csvFile" type="file" accept=".csv,text/csv" />
    <label><input id="excludeRegion" type="checkbox" checked /> Exclude Ivory-Coast</label>
    <label><input id="matchedOnly" type="checkbox" /> Matched only</label>
    <label><input id="bypassCache" type="checkbox" /> Force refresh</label>
    <label>Min score <input id="minScore" type="number" step="0.1" value="0" style="width:78px" /></label>
    <button id="runBtn" type="button">Run Math</button>
    <button id="fetchFdBtn" type="button" class="success">Fetch football-data.org</button>
    <button id="fetchLfaBtn" type="button" class="success" style="display:none">Fetch Live-Football API</button>
    <button id="fetchFcBtn" type="button" class="secondary" style="display:none">Fetch Football Charts</button>
    <button id="downloadFdBtn" type="button" class="secondary">Download FD CSV</button>
    <button id="fetchOddsBtn" type="button" class="accent">Fetch Live Odds</button>
    <button id="exportCsvBtn" type="button" class="secondary">Export CSV</button>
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
    <div id="engineHint" class="hint">Lab A: THE_ODDS_API_KEY + football-data.org (15m cache).</div>
  </div>

  <div class="session-box">
    <div class="session-row">
      <input id="teamSearchInput" type="text" placeholder="Team name (e.g. Arsenal)" />
      <button id="searchTeamBtn" type="button" class="secondary">Search Team</button>
      <input id="manualNoteInput" type="text" placeholder="Manual note (e.g. W-D-W-L-W, 3/5 O2.5)" />
      <button id="attachNoteBtn" type="button">Attach (Session Only)</button>
      <button id="clearSessionBtn" type="button" class="secondary">Clear Session</button>
    </div>
    <div class="hint">Memory only: notes &amp; lab states stay in this open tab until refresh/close; nothing is saved to disk or database.</div>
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
    const tabLabA = document.getElementById("tabLabA");
    const tabLabB = document.getElementById("tabLabB");
    const labTitle = document.getElementById("labTitle");
    const engineHint = document.getElementById("engineHint");
    const matchedOnlyEl = document.getElementById("matchedOnly");
    const bypassCacheEl = document.getElementById("bypassCache");
    const runBtn = document.getElementById("runBtn");
    const fetchFdBtn = document.getElementById("fetchFdBtn");
    const fetchLfaBtn = document.getElementById("fetchLfaBtn");
    const fetchFcBtn = document.getElementById("fetchFcBtn");
    const downloadFdBtn = document.getElementById("downloadFdBtn");
    const fetchOddsBtn = document.getElementById("fetchOddsBtn");
    const exportCsvBtn = document.getElementById("exportCsvBtn");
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

    function createLabState(key) {
      return {
        key,
        notes: new Map(),
        rows: [],
        summaryText: "",
        warningText: "",
        errorText: "",
      };
    }

    const labStates = {
      A: createLabState("A"),
      B: createLabState("B"),
    };
    let activeLab = "A";

    function currentState() {
      return labStates[activeLab];
    }

    function normKey(name) {
      return String(name || "")
        .normalize("NFD")
        .replace(/[\\u0300-\\u036f]/g, "")
        .toLowerCase()
        .replace(/\\b(fc|cf|afc|sc|ac|cd|sd|ud|rc|fk|sk|sv|bv|calcio|club|de|da|do|dos|das|utd|united|city|town|rovers|albion|athletic|ath|sporting|olympique|st|saint|inter|real|atletico|vitoria)\\b/g, " ")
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

    function isRowMatched(r) {
      const totalProb = Number(r.prob_1 || 0) + Number(r.prob_x || 0) + Number(r.prob_2 || 0);
      return Number(r.lab_score || 0) > 0 && totalProb > 0;
    }

    function visibleRows() {
      const rows = currentState().rows;
      if (!matchedOnlyEl.checked) return rows;
      return rows.filter(isRowMatched);
    }

    function showError(msg) {
      const st = currentState();
      st.errorText = msg || "";
      if (!msg) {
        errBox.style.display = "none";
        errBox.textContent = "";
      } else {
        errBox.style.display = "block";
        errBox.textContent = msg;
      }
    }

    function showWarning(msg) {
      const st = currentState();
      st.warningText = msg || "";
      if (!msg) {
        warnBox.style.display = "none";
        warnBox.textContent = "";
      } else {
        warnBox.style.display = "block";
        warnBox.textContent = msg;
      }
    }

    function setSummary(msg) {
      const st = currentState();
      st.summaryText = msg || "";
      summary.textContent = st.summaryText;
    }

    function openTeamSearch(teamName) {
      const clean = String(teamName || "").trim();
      if (!clean) return;
      const q = encodeURIComponent(`${clean} last 5 matches results goals`);
      window.open(`https://www.google.com/search?q=${q}`, "_blank", "noopener");
    }

    function findRowNote(fixture) {
      const st = currentState();
      const parts = String(fixture || "").split(" vs ");
      const notes = [];
      for (const side of [parts[0], parts[1]]) {
        const k = normKey(side);
        if (k && st.notes.has(k)) {
          notes.push(`${side.trim()}: ${st.notes.get(k)}`);
        }
      }
      return notes.join(" | ");
    }

    function poissonOverProb(lam, line) {
      const lamSafe = Math.max(0.05, Number(lam));
      const kMax = Math.max(0, Math.floor(line));
      let term = Math.exp(-lamSafe);
      let cdf = term;
      for (let k = 1; k <= kMax; k += 1) {
        term = (term * lamSafe) / k;
        cdf += term;
      }
      return Math.round(Math.max(1.0, Math.min(99.0, (1.0 - cdf) * 100.0)) * 10) / 10;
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

      const drawFactor = Math.max(0.0, 1.0 - px * 2.2);
      const lam = Math.max(1.2, Math.min(4.2, 2.05 + (spread12 / 100) * 0.85 + drawFactor * 0.45 + Math.max(-0.35, Math.min(0.55, matrixIndex * 0.03))));
      const o15Prob = poissonOverProb(lam, 1.5);
      const estO25Prob = o25Prob ?? poissonOverProb(lam, 2.5);
      const goalsGate = estO25Prob >= 55.0 || (estO25Prob >= 50.0 && o15Prob >= 70.0) || o15Prob >= 70.0;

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
        goals_gate: goalsGate,
        lab_score: goalScreen,
      };
    }

    function syncOddsDropdown() {
      const rows = currentState().rows;
      oddsRowSelect.innerHTML = rows
        .map((r, i) => `<option value="${i}">${esc(r.fixture)} (${esc(r.league_name)})</option>`)
        .join("");
    }

    function renderRows() {
      const rows = visibleRows();
      rowsBody.innerHTML = rows.map((r) => {
        const idx = currentState().rows.indexOf(r);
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
    }

    function csvCell(v) {
      const s = String(v ?? "");
      return /[",\\n\\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    }

    exportCsvBtn.addEventListener("click", () => {
      const rows = visibleRows();
      if (!rows.length) {
        showError("No rows to export.");
        return;
      }
      const headers = [
        "lab_score", "fixture", "country", "league_name", "matrix_index",
        "odds_var", "prob_1", "prob_x", "prob_2", "ft_pick", "passes_threshold", "session_note"
      ];
      const lines = [headers.join(",")];
      for (const r of rows) {
        lines.push([
          r.lab_score, r.fixture, r.country, r.league_name, r.matrix_index,
          r.odds_var ?? "", r.prob_1, r.prob_x, r.prob_2, r.ft_pick,
          r.passes_threshold ? "YES" : "no", findRowNote(r.fixture)
        ].map(csvCell).join(","));
      }
      const blob = new Blob([lines.join("\\n") + "\\n"], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `matrix_${activeLab.toLowerCase()}_export.csv`;
      a.click();
      URL.revokeObjectURL(url);
    });

    matchedOnlyEl.addEventListener("change", renderRows);

    function applyTabChrome() {
      const isB = activeLab === "B";
      tabLabA.classList.toggle("active", !isB);
      tabLabB.classList.toggle("active", isB);
      tabLabA.setAttribute("aria-selected", String(!isB));
      tabLabB.setAttribute("aria-selected", String(isB));

      labTitle.textContent = isB
        ? "Matrix Lab B — Live-Football API + Odds Key B"
        : "Matrix Lab A — Core Weighbridge";
      fetchLfaBtn.style.display = isB ? "inline-block" : "none";
      fetchFcBtn.style.display = isB ? "inline-block" : "none";
      fetchFdBtn.style.display = isB ? "none" : "inline-block";
      downloadFdBtn.style.display = isB ? "none" : "inline-block";
      engineHint.textContent = isB
        ? "Lab B: LIVE_FOOTBALL_API_KEY fixtures (fallback Football Charts) + THE_ODDS_API_KEY_B, 15m cache."
        : "Lab A: THE_ODDS_API_KEY + football-data.org (15m cache).";

      const st = currentState();
      showError(st.errorText);
      showWarning(st.warningText);
      summary.textContent = st.summaryText;
      syncOddsDropdown();
      renderRows();
    }

    tabLabA.addEventListener("click", () => {
      activeLab = "A";
      applyTabChrome();
    });

    tabLabB.addEventListener("click", () => {
      activeLab = "B";
      applyTabChrome();
    });

    async function analyzeCsvText(csvText, sourceLabel = "CSV") {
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
        showWarning("Notice: ft_conf has zero variance across this CSV; lab_score ignores flat confidence.");
      } else {
        showWarning("");
      }

      const st = currentState();
      st.rows = data.rows || [];
      syncOddsDropdown();
      renderRows();
      setSummary(`[Lab ${activeLab} · ${sourceLabel}] Parsed: ${data.total_parsed} | Excluded: ${data.skipped_by_region} | Evaluated: ${data.evaluated} | Qualified: ${data.qualified_count}`);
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
      const st = currentState();
      if (!st.rows.length) {
        showError("Load fixtures first (Fetch fixtures or upload CSV).");
        return;
      }
      showError("");
      const pool = activeLab === "B" ? "b" : "a";
      const refresh = bypassCacheEl.checked ? "&refresh=1" : "";
      const pairs = [...new Map(
        st.rows.map((r) => {
          const lg = String(r.league_name || "").trim();
          const ct = String(r.country || "").trim();
          return [`${ct}::${lg}`, { league: lg, country: ct }];
        })
      ).values()].filter((p) => p.league);
      const minScoreCutoff = Number(document.getElementById("minScore").value || 0);
      let matchedCount = 0;
      let skippedLeagues = 0;
      let lastError = "";

      setSummary(`[Lab ${activeLab}] Fetching live odds (${pool.toUpperCase()} key) for ${pairs.length} league(s)...`);

      for (const p of pairs) {
        const res = await fetch(
          `/api/matrix-lab/odds?league=${encodeURIComponent(p.league)}&country=${encodeURIComponent(p.country)}&pool=${pool}${refresh}`
        );
        if (!res.ok) {
          skippedLeagues += 1;
          try {
            const errPayload = await res.json();
            lastError = String(errPayload.error || res.status);
          } catch {
            lastError = `HTTP ${res.status}`;
          }
          continue;
        }
        const payload = await res.json();
        const events = payload.events || [];
        if (!events.length) {
          skippedLeagues += 1;
          continue;
        }

        for (const row of st.rows) {
          if (
            String(row.league_name || "").trim() !== p.league ||
            String(row.country || "").trim() !== p.country
          ) {
            continue;
          }
          const ev = matchEventToRow(row, events);
          if (!ev || !(ev.o1 > 1 && ev.ox > 1 && ev.o2 > 1)) continue;
          const metrics = computeOddsVariance(ev.o1, ev.ox, ev.o2, ev.o25);
          Object.assign(row, metrics, {
            ft_pick: metrics.o25_prob !== null
              ? `O2.5 ~${metrics.o25_prob}% | Var ${metrics.odds_var}`
              : `Var ${metrics.odds_var} (vig ${metrics.overround_pct}%)`,
            passes_threshold: Number(metrics.lab_score) >= minScoreCutoff && metrics.goals_gate,
          });
          matchedCount += 1;
        }
      }

      st.rows.sort((a, b) => (Number(b.passes_threshold) - Number(a.passes_threshold)) || (Number(b.lab_score) - Number(a.lab_score)));
      syncOddsDropdown();
      renderRows();
      if (matchedCount === 0 && lastError) {
        showError(`Odds API error (${pool.toUpperCase()}): ${lastError}`);
      }
      setSummary(`[Lab ${activeLab}] Live odds matched: ${matchedCount} / ${st.rows.length} fixtures | Skipped/empty leagues: ${skippedLeagues}.`);
    });

    applyOddsBtn.addEventListener("click", () => {
      const st = currentState();
      const idx = Number(oddsRowSelect.value);
      const row = st.rows[idx];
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
        passes_threshold: Number(metrics.lab_score) >= minScoreCutoff && metrics.goals_gate,
      });
      st.rows.sort((a, b) => (Number(b.passes_threshold) - Number(a.passes_threshold)) || (Number(b.lab_score) - Number(a.lab_score)));
      syncOddsDropdown();
      renderRows();
    });

    rowsBody.addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-row-idx]");
      if (!btn) return;
      const row = currentState().rows[Number(btn.dataset.rowIdx)];
      if (!row) return;
      const homeTeam = String(row.fixture || "").split(" vs ")[0]?.trim() || row.fixture;
      teamSearchInput.value = homeTeam;
      manualNoteInput.value = currentState().notes.get(normKey(homeTeam)) || "";
      openTeamSearch(homeTeam);
    });

    searchTeamBtn.addEventListener("click", () => {
      openTeamSearch(teamSearchInput.value);
    });

    attachNoteBtn.addEventListener("click", () => {
      const st = currentState();
      const key = normKey(teamSearchInput.value);
      const note = manualNoteInput.value.trim();
      if (!key) return;
      if (note) {
        st.notes.set(key, note);
      } else {
        st.notes.delete(key);
      }
      renderRows();
    });

    clearSessionBtn.addEventListener("click", () => {
      const st = currentState();
      st.notes.clear();
      teamSearchInput.value = "";
      manualNoteInput.value = "";
      renderRows();
    });

    runBtn.addEventListener("click", async () => {
      const file = document.getElementById("csvFile").files[0];
      if (!file) {
        showError("Select a CSV file first, or click a Fetch button.");
        return;
      }
      const csvText = await file.text();
      await analyzeCsvText(csvText, "CSV");
    });

    fetchFdBtn.addEventListener("click", async () => {
      showError("");
      setSummary("Fetching upcoming fixtures from football-data.org...");
      const res = await fetch("/api/matrix-lab/football-data?days_ahead=2");
      if (!res.ok) {
        setSummary("");
        showError(await res.text());
        return;
      }
      const csvText = await res.text();
      await analyzeCsvText(csvText, "football-data.org");
    });

    fetchLfaBtn.addEventListener("click", async () => {
      showError("");
      const refresh = bypassCacheEl.checked ? "&refresh=1" : "";
      setSummary("Fetching matches from Live-Football API...");
      const res = await fetch(`/api/matrix-lab/live-football/csv?days_ahead=2${refresh}`);
      if (!res.ok) {
        setSummary("");
        showError(await res.text());
        return;
      }
      const csvText = await res.text();
      await analyzeCsvText(csvText, "Live-Football API");
    });

    fetchFcBtn.addEventListener("click", async () => {
      showError("");
      setSummary("Fetching upcoming fixtures from Football Charts...");
      const res = await fetch("/api/matrix-lab/football-charts/csv?days_ahead=3");
      if (!res.ok) {
        setSummary("");
        showError(await res.text());
        return;
      }
      const csvText = await res.text();
      await analyzeCsvText(csvText, "Football Charts");
    });

    downloadFdBtn.addEventListener("click", () => {
      window.open("/api/matrix-lab/football-data?days_ahead=2&download=true", "_blank", "noopener");
    });

    applyTabChrome();
  </script>
</body>
</html>
"""


def _resolve_odds_api_key(pool: str) -> str:
    pool_norm = (pool or "a").strip().lower()
    if pool_norm == "b":
        key_b = os.getenv("THE_ODDS_API_KEY_B", "").strip()
        if key_b:
            return key_b
    return os.getenv("THE_ODDS_API_KEY", "").strip()


def _resolve_sport_key(league: str, country: str = "") -> str | None:
    cleaned_league = re.sub(r"\s+", " ", (league or "").strip().lower())
    cleaned_country = re.sub(r"\s+", " ", (country or "").strip().lower())

    if not cleaned_league:
        return None
    if any(marker in cleaned_league for marker in UNSUPPORTED_LEAGUE_MARKERS):
        return None
    if (cleaned_country, cleaned_league) in COUNTRY_LEAGUE_TO_SPORT_KEY:
        return COUNTRY_LEAGUE_TO_SPORT_KEY[(cleaned_country, cleaned_league)]
    if cleaned_league in LEAGUE_TO_SPORT_KEY:
        return LEAGUE_TO_SPORT_KEY[cleaned_league]
    return cleaned_league.replace(" ", "_")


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


def _csv_escape(val: object) -> str:
    s = str(val or "")
    if any(ch in s for ch in (",", '"', "\n", "\r")):
        return '"' + s.replace('"', '""') + '"'
    return s


def _fetch_live_football_matches_for_date(
    api_key: str, day_str: str, refresh: bool = False
) -> tuple[int, list[dict] | str]:
    cache_key = f"matches:{day_str}"
    now = time.time()
    cached = _LFA_CACHE.get(cache_key)
    if not refresh and cached and (now - cached[0]) < CACHE_TTL_SECONDS:
        return 200, cached[1]

    qs = urllib.parse.urlencode({"api_key": api_key, "date": day_str, "lang": "en"})
    url = f"https://live-football-api.com/api/v1/matches?{qs}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return 400, str(exc)

    if not isinstance(payload, dict) or not payload.get("success"):
        msg = payload.get("message") if isinstance(payload, dict) else str(payload)
        return 400, msg or "Live-Football API returned unsuccessful response."

    data = payload.get("data") or {}
    matches = data.get("matches") if isinstance(data, dict) else []
    if not isinstance(matches, list):
        matches = []
    _LFA_CACHE[cache_key] = (now, matches)
    return 200, matches


@router.get("/api/matrix-lab/live-football/csv")
def get_live_football_csv(
    days_ahead: int = Query(default=2, ge=0, le=5),
    refresh: bool = Query(default=False),
):
    api_key = (
        os.getenv("LIVE_FOOTBALL_API_KEY", "").strip()
        or os.getenv("FOOTBALL_CHARTS_API_KEY", "").strip()
    )
    if not api_key:
        return JSONResponse(
            {"error": "LIVE_FOOTBALL_API_KEY not set in environment variables."},
            status_code=400,
        )

    lines = ["game_date,country,league_name,home_team,away_team,ft_conf"]
    count = 0
    seen_ids: set[str] = set()
    today = date.today()

    for offset in range(days_ahead + 1):
        day_str = (today + timedelta(days=offset)).isoformat()
        status_code, result = _fetch_live_football_matches_for_date(api_key, day_str, refresh=refresh)
        if status_code != 200 or not isinstance(result, list):
            if count == 0:
                return JSONResponse(
                    {"error": result, "status": status_code, "date": day_str},
                    status_code=status_code if isinstance(status_code, int) else 400,
                )
            continue

        for m in result:
            mid = str(m.get("id") or "")
            if mid and mid in seen_ids:
                continue
            if mid:
                seen_ids.add(mid)

            home = (m.get("home") or {}).get("name") or ""
            away = (m.get("away") or {}).get("name") or ""
            if not home or not away:
                continue
            league = (m.get("league") or {}).get("name") or "Unknown"
            country = (m.get("league") or {}).get("country") or "World"
            if is_restricted_fixture(country, league, home, away) or _is_excluded_youth_or_friendly(league, home, away):
                continue
            lines.append(
                ",".join(
                    [
                        _csv_escape(day_str),
                        _csv_escape(country),
                        _csv_escape(league),
                        _csv_escape(home),
                        _csv_escape(away),
                        "0",
                    ]
                )
            )
            count += 1

    csv_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    return Response(content=csv_bytes, media_type="text/csv; charset=utf-8", headers={"X-Match-Count": str(count)})


def _fetch_football_charts_leagues(api_key: str) -> list[dict]:
    now = time.time()
    cached = _FC_CACHE.get("leagues")
    if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
        return cached[1]

    req = urllib.request.Request(
        "https://api.football-charts.com/api/v1/leagues/",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    leagues = data if isinstance(data, list) else data.get("leagues") or data.get("results") or []
    _FC_CACHE["leagues"] = (now, leagues)
    return leagues


@router.get("/api/matrix-lab/football-charts/csv")
def get_football_charts_csv(days_ahead: int = Query(default=3, ge=1, le=14)):
    api_key = os.getenv("FOOTBALL_CHARTS_API_KEY", "").strip()
    if not api_key:
        return JSONResponse(
            {"error": "FOOTBALL_CHARTS_API_KEY not set in environment variables."},
            status_code=400,
        )
    try:
        leagues = _fetch_football_charts_leagues(api_key)
    except urllib.error.HTTPError as exc:
        return JSONResponse(
            {"error": exc.read().decode("utf-8", errors="replace"), "status": exc.code},
            status_code=exc.code,
        )
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    lines = ["game_date,country,league_name,home_team,away_team,ft_conf"]
    count = 0
    for lg in leagues[:8]:
        slug = lg.get("slug") or lg.get("code") or lg.get("id")
        if not slug:
            continue
        league_name = lg.get("name") or str(slug)
        country = lg.get("country") or "Europe"
        cache_key = f"fixtures:{slug}"
        now = time.time()
        cached = _FC_CACHE.get(cache_key)
        if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
            matches = cached[1]
        else:
            url = f"https://api.football-charts.com/api/v1/leagues/{urllib.parse.quote(str(slug))}/matches/"
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                method="GET",
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except Exception:
                continue
            matches = payload if isinstance(payload, list) else payload.get("matches") or payload.get("results") or []
            _FC_CACHE[cache_key] = (now, matches)

        for m in matches:
            status = str(m.get("status") or "").upper()
            if status in ("FINISHED", "FT", "CANCELLED", "POSTPONED"):
                continue
            home = m.get("home_team") or m.get("home") or ""
            away = m.get("away_team") or m.get("away") or ""
            if not home or not away:
                continue
            if is_restricted_fixture(country, league_name, home, away) or _is_excluded_youth_or_friendly(league_name, home, away):
                continue
            game_date = str(m.get("date") or m.get("kickoff") or "")[:10]
            lines.append(
                ",".join(
                    [
                        _csv_escape(game_date),
                        _csv_escape(country),
                        _csv_escape(league_name),
                        _csv_escape(home),
                        _csv_escape(away),
                        "0",
                    ]
                )
            )
            count += 1

    csv_bytes = ("\n".join(lines) + "\n").encode("utf-8")
    return Response(content=csv_bytes, media_type="text/csv; charset=utf-8", headers={"X-Match-Count": str(count)})


@router.get("/api/matrix-lab/odds")
def get_live_odds(
    league: str = Query(...),
    country: str = Query(default=""),
    pool: str = Query(default="a"),
    refresh: bool = Query(default=False),
):
    api_key = _resolve_odds_api_key(pool)
    if not api_key:
        return JSONResponse(
            {"error": "THE_ODDS_API_KEY (or THE_ODDS_API_KEY_B for Lab B) not set in environment variables."},
            status_code=400,
        )

    sport_key = _resolve_sport_key(league, country)
    if not sport_key:
        return {"cached": False, "pool": pool, "sport_key": None, "skipped": True, "events": []}

    cache_key = f"{(pool or 'a').strip().lower()}:{sport_key}"
    now = time.time()

    cached = _ODDS_CACHE.get(cache_key)
    if not refresh and cached and (now - cached[0]) < CACHE_TTL_SECONDS:
        return {"cached": True, "pool": pool, "sport_key": sport_key, "events": cached[1]}

    status_code, payload = _fetch_odds_api_json(sport_key, api_key)
    if status_code != 200 or not isinstance(payload, list):
        return JSONResponse(
            {"error": payload, "pool": pool, "sport_key": sport_key, "status": status_code},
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

    _ODDS_CACHE[cache_key] = (now, events)
    return {"cached": False, "pool": pool, "sport_key": sport_key, "events": events}


def _fallback_football_data_csv(days_ahead: int, status: str, competitions: str | None) -> tuple[bytes, int]:
    token = (os.getenv("FOOTBALL_DATA_TOKEN") or os.getenv("FOOTBALL_DATA_API_KEY") or "").strip()
    if not token:
        raise RuntimeError("FOOTBALL_DATA_TOKEN / FOOTBALL_DATA_API_KEY not set in environment variables.")

    date_from = date.today().isoformat()
    date_to = (date.today() + timedelta(days=days_ahead)).isoformat()
    params = {"dateFrom": date_from, "dateTo": date_to}
    if status:
        params["status"] = status
    if competitions:
        params["competitions"] = competitions

    url = f"https://api.football-data.org/v4/matches?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={"X-Auth-Token": token, "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    matches = payload.get("matches", []) if isinstance(payload, dict) else []
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=REQUIRED_COLUMNS)
    writer.writeheader()
    count = 0
    for m in matches:
        country = ((m.get("area") or {}).get("name") or "World").strip()
        league = ((m.get("competition") or {}).get("name") or "Unknown").strip()
        home = ((m.get("homeTeam") or {}).get("name") or "").strip()
        away = ((m.get("awayTeam") or {}).get("name") or "").strip()
        if not home or not away:
            continue
        if is_restricted_fixture(country, league, home, away) or _is_excluded_youth_or_friendly(league, home, away):
            continue
        writer.writerow(
            {
                "game_id": m.get("id", ""),
                "game_date": m.get("utcDate", ""),
                "league_name": league,
                "country": country,
                "home_team": home,
                "away_team": away,
                "ft_line": "2.5",
                "ft_pick": "",
                "ft_conf": "0",
                "matrix_index": "0",
                "prob_1": "0",
                "prob_x": "0",
                "prob_2": "0",
                "status_short": m.get("status", "NS"),
            }
        )
        count += 1
    return buf.getvalue().encode("utf-8"), count


@router.get("/api/matrix-lab/football-data")
def matrix_lab_football_data(
    days_ahead: int = Query(default=2, ge=1, le=7),
    status: str = Query(default="SCHEDULED,TIMED"),
    competitions: str | None = Query(default=None),
    download: bool = Query(default=False),
):
    try:
        if _adapter_fetch_fd_csv is not None:
            csv_bytes, count = _adapter_fetch_fd_csv(
                days_ahead=days_ahead,
                status=status,
                competitions=competitions,
            )
        else:
            csv_bytes, count = _fallback_football_data_csv(
                days_ahead=days_ahead,
                status=status,
                competitions=competitions,
            )
    except Exception as exc:
        return JSONResponse(
            {
                "error": str(exc),
                "hint": "Ensure FOOTBALL_DATA_TOKEN or FOOTBALL_DATA_API_KEY is set in Render env vars.",
            },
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

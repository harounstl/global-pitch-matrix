const NOTIF_KEY = "gpm_temp_log_24h";
const TTL_24H_MS = 24 * 60 * 60 * 1000;

let activeView = "FIXTURES";
let currentTier = "TOP_5";
let qualifiedTier = "BAND_1_2_TO_2_5";
let currentSort = "overall";
let searchQuery = "";
let fixtureDateFilter = "";
let selectedFixtureCountry = "ALL";
let selectedFixtureLeague = "ALL";
let cachedPredictions = [];
let cachedFixtures = [];
let cachedQualified = [];
let activeDrawerGameId = null;
let activeDrawerSnapshot = null;
let syncPollTimer = null;
const followedMatches = new Set();

const EAT_OFFSET_HOURS = 3;

function formatEatTime(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (isNaN(d.getTime())) {
    const m = isoStr.match(/T(\d{2}:\d{2})/);
    return m ? `${m[1]} EAT` : isoStr;
  }
  const utcMs = d.getTime() + d.getTimezoneOffset() * 60000;
  const eatDate = new Date(utcMs + EAT_OFFSET_HOURS * 3600000);
  const hh = String(eatDate.getHours()).padStart(2, "0");
  const mm = String(eatDate.getMinutes()).padStart(2, "0");
  return `${hh}:${mm} EAT`;
}

function formatEatDateTime(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (isNaN(d.getTime())) return isoStr;
  const utcMs = d.getTime() + d.getTimezoneOffset() * 60000;
  const eatDate = new Date(utcMs + EAT_OFFSET_HOURS * 3600000);
  const yyyy = eatDate.getFullYear();
  const mm = String(eatDate.getMonth() + 1).padStart(2, "0");
  const dd = String(eatDate.getDate()).padStart(2, "0");
  const hh = String(eatDate.getHours()).padStart(2, "0");
  const min = String(eatDate.getMinutes()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd} | ${hh}:${min} EAT`;
}

function formatEatDayKey(isoStr) {
  if (!isoStr) return "TBD";
  const d = new Date(isoStr);
  if (isNaN(d.getTime())) return isoStr.slice(0, 10) || "TBD";
  const utcMs = d.getTime() + d.getTimezoneOffset() * 60000;
  const eatDate = new Date(utcMs + EAT_OFFSET_HOURS * 3600000);
  return `${eatDate.getFullYear()}-${String(eatDate.getMonth() + 1).padStart(2, "0")}-${String(eatDate.getDate()).padStart(2, "0")}`;
}

function formatIndex(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "-";
  const num = Number(val);
  return num > 0 ? `+${num.toFixed(2)}` : num.toFixed(2);
}

function formatPct(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "-";
  return `${Number(val)}%`;
}

function initials(name = "") {
  return name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map(w => w[0].toUpperCase())
    .join("") || "FC";
}

function normalizeKey(val, fallback) {
  const s = (val || "").trim();
  return s || fallback;
}

function escapeAttr(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/</g, "&lt;");
}

function setSyncButtonState(running, label) {
  const btn = document.getElementById("sync-btn");
  if (!btn) return;
  btn.disabled = Boolean(running);
  btn.textContent = label || (running ? "Syncing..." : "Sync");
}

async function pollSyncUntilDone() {
  clearInterval(syncPollTimer);
  syncPollTimer = setInterval(async () => {
    try {
      const res = await fetch("/api/quota");
      if (!res.ok) return;
      const q = await res.json();
      const badge = document.getElementById("last-sync");
      if (q.sync_running) {
        setSyncButtonState(true, "Syncing...");
        if (badge) badge.textContent = "Syncing...";
        return;
      }

      clearInterval(syncPollTimer);
      syncPollTimer = null;
      setSyncButtonState(false, "Sync");

      if (q.last_sync_error) {
        if (badge) badge.textContent = "Sync Error";
        alert(`Sync finished with error: ${q.last_sync_error}`);
      } else if (badge && q.last_sync_at_utc) {
        badge.textContent = `Synced • ${formatEatTime(q.last_sync_at_utc)}`;
      }

      await Promise.all([
        fetchLive(),
        fetchPredictions(),
        fetchFixtures(),
        fetchQualifiedLeagues(),
      ]);
    } catch (err) {
      console.error("Sync poll error:", err);
    }
  }, 3000);
}

async function triggerManualSync() {
  setSyncButtonState(true, "Syncing...");
  try {
    const res = await fetch("/api/sync", { method: "POST" });
    const data = await res.json().catch(() => ({}));
    if (res.status === 503) {
      setSyncButtonState(false, "Paused");
      alert(data?.detail?.message || "API sync is paused on the server.");
      return;
    }
    if (res.status === 401) {
      setSyncButtonState(false, "Sync");
      alert("SYNC_TOKEN is enabled on the server. Clear it on Render or pass X-Sync-Token.");
      return;
    }
    if (!res.ok && res.status !== 202) {
      throw new Error(data?.detail || `HTTP ${res.status}`);
    }
    pollSyncUntilDone();
  } catch (err) {
    console.error("Manual sync error:", err);
    setSyncButtonState(false, "Sync");
    alert(`Sync failed: ${err.message}`);
  }
}

async function checkInitialSyncStatus() {
  try {
    const res = await fetch("/api/quota");
    if (!res.ok) return;
    const q = await res.json();
    const badge = document.getElementById("last-sync");
    if (q.sync_running) {
      setSyncButtonState(true, "Syncing...");
      pollSyncUntilDone();
    } else if (q.api_sync_paused) {
      setSyncButtonState(false, "Paused");
      if (badge) badge.textContent = "Paused";
    } else if (q.last_sync_at_utc && badge) {
      badge.textContent = `Synced • ${formatEatTime(q.last_sync_at_utc)}`;
    }
  } catch (err) {
    console.error("Quota status check error:", err);
  }
}

function loadNotifs() {
  try {
    const raw = JSON.parse(localStorage.getItem(NOTIF_KEY) || "[]");
    const now = Date.now();
    const fresh = raw.filter(item => item && (now - item.savedAt) < TTL_24H_MS);
    if (fresh.length !== raw.length) {
      localStorage.setItem(NOTIF_KEY, JSON.stringify(fresh));
    }
    return fresh;
  } catch {
    return [];
  }
}

function saveNotif(entry) {
  if (!entry || entry.game_id == null) return;
  const items = loadNotifs().filter(i => i.game_id !== entry.game_id);
  const now = Date.now();
  items.unshift({
    ...entry,
    latestSnapshot: entry.latestSnapshot || entry.note || "Tracked fixture",
    savedAt: entry.savedAt || now,
  });
  localStorage.setItem(NOTIF_KEY, JSON.stringify(items.slice(0, 60)));
  renderNotifs();
}

function removeNotif(gameId) {
  const items = loadNotifs().filter(i => i.game_id !== gameId);
  localStorage.setItem(NOTIF_KEY, JSON.stringify(items));
  renderNotifs();
}

function renderNotifs() {
  const items = loadNotifs();
  const countEl = document.getElementById("notif-count");
  const listEl = document.getElementById("notif-list");
  if (countEl) countEl.textContent = items.length;
  if (!listEl) return;

  if (!items.length) {
    listEl.innerHTML = `<p class="q-line">No captured fixtures in the last 24 hours. Entries auto-expire after 24h.</p>`;
    return;
  }

  listEl.innerHTML = items.map(i => {
    const hrsLeft = Math.max(0.1, ((TTL_24H_MS - (Date.now() - i.savedAt)) / 3600000)).toFixed(1);
    const snapText = i.latestSnapshot || i.note || "Tracked";
    const pctSummary = (i.prob_1 != null && i.prob_2 != null)
      ? ` • 1:${i.prob_1}% X:${i.prob_x ?? 27}% 2:${i.prob_2}%`
      : "";
    return `
      <div class="last8-row" style="justify-content: space-between; cursor: pointer;" onclick="openMatchDetail(${i.game_id})">
        <div>
          <strong>${escapeAttr(i.home_team)}</strong> vs <strong>${escapeAttr(i.away_team)}</strong>
          <small class="q-line">(${escapeAttr(i.kickoff || "")})</small>
          <div class="q-line">${escapeAttr(snapText)}${escapeAttr(pctSummary)}</div>
        </div>
        <span>
          <small class="q-line" style="margin-right:8px;">${hrsLeft}h left</small>
          <button type="button" class="follow-btn" onclick="event.stopPropagation(); removeNotif(${i.game_id})">&times;</button>
        </span>
      </div>
    `;
  }).join("");
}

function captureSeenPredictions(items = []) {
  if (!Array.isArray(items) || !items.length) return;
  const current = loadNotifs();
  const byId = new Map(current.map(item => [item.game_id, item]));
  const now = Date.now();

  for (const p of items) {
    if (!p || p.game_id == null) continue;
    const existing = byId.get(p.game_id);
    const snapshotNote = `IDX ${formatIndex(p.matrix_index)} | 1H O ${Number(p.h1_line ?? 0).toFixed(1)} (${p.h1_conf ?? 0}%) | FT O ${Number(p.ft_line ?? 0).toFixed(1)} (${p.ft_conf ?? 0}%)`;

    byId.set(p.game_id, {
      game_id: p.game_id,
      home_team: p.home_team,
      away_team: p.away_team,
      kickoff: formatEatTime(p.game_date),
      note: existing ? existing.note : snapshotNote,
      latestSnapshot: snapshotNote,
      matrix_index: p.matrix_index,
      prob_1: p.prob_1,
      prob_x: p.prob_x,
      prob_2: p.prob_2,
      ft_conf: p.ft_conf,
      status_short: p.status_short || "NS",
      savedAt: existing ? existing.savedAt : now,
      autoCaptured: true,
    });
  }

  const merged = Array.from(byId.values())
    .filter(item => (now - item.savedAt) < TTL_24H_MS)
    .sort((a, b) => b.savedAt - a.savedAt)
    .slice(0, 60);

  localStorage.setItem(NOTIF_KEY, JSON.stringify(merged));
  const countEl = document.getElementById("notif-count");
  if (countEl) countEl.textContent = merged.length;
}

function captureSeenLive(games = []) {
  if (!Array.isArray(games) || !games.length) return;
  const current = loadNotifs();
  const byId = new Map(current.map(item => [item.game_id, item]));
  const now = Date.now();

  for (const g of games) {
    if (!g || g.game_id == null) continue;
    const existing = byId.get(g.game_id);
    const scoreStr = (g.home_total !== null && g.away_total !== null)
      ? `${g.home_total} : ${g.away_total} (${g.status_short || ""})`
      : `${g.status_short || "NS"} • ${formatEatTime(g.game_date)}`;
    const liveNote = existing?.latestSnapshot
      ? `${existing.latestSnapshot} • Live: ${scoreStr}`
      : `Fixture captured • ${scoreStr}`;

    byId.set(g.game_id, {
      game_id: g.game_id,
      home_team: g.home_team_name,
      away_team: g.away_team_name,
      kickoff: formatEatTime(g.game_date),
      note: existing ? existing.note : liveNote,
      latestSnapshot: liveNote,
      matrix_index: existing?.matrix_index ?? null,
      prob_1: existing?.prob_1 ?? null,
      prob_x: existing?.prob_x ?? null,
      prob_2: existing?.prob_2 ?? null,
      ft_conf: existing?.ft_conf ?? null,
      status_short: g.status_short || "NS",
      savedAt: existing ? existing.savedAt : now,
      autoCaptured: true,
    });
  }

  const merged = Array.from(byId.values())
    .filter(item => (now - item.savedAt) < TTL_24H_MS)
    .sort((a, b) => b.savedAt - a.savedAt)
    .slice(0, 60);

  localStorage.setItem(NOTIF_KEY, JSON.stringify(merged));
  const countEl = document.getElementById("notif-count");
  if (countEl) countEl.textContent = merged.length;
}

function updateSyncBadge(games = []) {
  const badge = document.getElementById("last-sync");
  if (!badge || syncPollTimer) return;
  const stamp = games.find(g => g.last_synced_at || g.updated_at)?.last_synced_at;
  if (stamp) badge.textContent = `Cached • ${formatEatTime(stamp)}`;
}

function syncQualifiedCsvHref() {
  const link = document.getElementById("export-qualified-link");
  if (!link) return;
  link.href = qualifiedTier === "ALL"
    ? "/api/export-qualified-leagues"
    : `/api/export-qualified-leagues?tier=${encodeURIComponent(qualifiedTier)}`;
}

async function fetchLive() {
  try {
    const res = await fetch("/api/live");
    const games = await res.json();
    captureSeenLive(games);
    updateSyncBadge(games);
    const grid = document.getElementById("live-grid");
    if (!grid) return;
    if (!games.length) {
      grid.innerHTML = `<div class="live-card"><div class="live-meta"><span>No active or upcoming fixtures</span></div></div>`;
      return;
    }
    grid.innerHTML = games.slice(0, 6).map(g => {
      const isLive = ["1H", "HT", "2H", "ET", "BT", "P", "LIVE"].includes(g.status_short);
      const hScore = g.home_total !== null && g.home_total !== undefined ? g.home_total : "-";
      const aScore = g.away_total !== null && g.away_total !== undefined ? g.away_total : "-";
      const halfLine = `1H: ${g.home_q1 ?? "-"}-${g.away_q1 ?? "-"} | 2H: ${g.home_q3 ?? "-"}-${g.away_q3 ?? "-"}`;
      return `
        <div class="live-card ${isLive ? "is-live" : ""}" onclick="openMatchDetail(${g.game_id})" style="cursor:pointer;">
          <div class="live-meta">
            <span>${escapeAttr(g.country || "")} &bull; ${escapeAttr(g.league_name || "")}</span>
            <span class="status-tag ${isLive ? "live" : ""}">${escapeAttr(g.status_short || "NS")}</span>
          </div>
          <div class="team-row">
            <span>${escapeAttr(g.home_team_name)}</span>
            <span class="score">${hScore}</span>
          </div>
          <div class="team-row">
            <span>${escapeAttr(g.away_team_name)}</span>
            <span class="score">${aScore}</span>
          </div>
          <div class="q-line">${isLive ? halfLine : `Kick-off: ${formatEatTime(g.game_date)}`}</div>
        </div>
      `;
    }).join("");
  } catch (err) {
    console.error("Live fetch error:", err);
  }
}

async function fetchPredictions(tier = currentTier, sort = currentSort) {
  try {
    const res = await fetch(`/api/predictions?tier=${encodeURIComponent(tier)}&sort=${encodeURIComponent(sort)}`);
    cachedPredictions = await res.json();
    captureSeenPredictions(cachedPredictions);
    renderPredictions();
  } catch (err) {
    console.error("Predictions fetch error:", err);
  }
}

async function fetchFixtures() {
  try {
    const params = new URLSearchParams();
    if (fixtureDateFilter) params.set("date", fixtureDateFilter);
    if (searchQuery.trim()) params.set("q", searchQuery.trim());
    const res = await fetch(`/api/fixtures?${params.toString()}`);
    cachedFixtures = await res.json();
    renderFixturesCalendar();
  } catch (err) {
    console.error("Fixtures fetch error:", err);
  }
}

async function fetchQualifiedLeagues() {
  syncQualifiedCsvHref();
  const el = document.getElementById("qualified-list");
  try {
    const qs = qualifiedTier === "ALL" ? "" : `?tier=${encodeURIComponent(qualifiedTier)}`;
    const res = await fetch(`/api/qualified-leagues${qs}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    cachedQualified = await res.json();
    renderQualifiedLeagues();
  } catch (err) {
    console.error("Qualified leagues fetch error:", err);
    if (el) {
      el.innerHTML = `<div class="pred-card"><p class="q-line">Unable to load qualified leagues right now.</p></div>`;
    }
  }
}

function getFilteredFixturesBase() {
  let items = [...cachedFixtures];
  if (fixtureDateFilter) {
    items = items.filter(f => formatEatDayKey(f.game_date) === fixtureDateFilter);
  }
  if (searchQuery.trim()) {
    const q = searchQuery.trim().toLowerCase();
    items = items.filter(
      f =>
        (f.home_team_name || "").toLowerCase().includes(q) ||
        (f.away_team_name || "").toLowerCase().includes(q) ||
        (f.league_name || "").toLowerCase().includes(q) ||
        (f.country || "").toLowerCase().includes(q)
    );
  }
  return items;
}

function renderFixturesCalendar() {
  const el = document.getElementById("fixtures-calendar-list");
  if (!el) return;

  const baseItems = getFilteredFixturesBase();
  if (!baseItems.length) {
    el.innerHTML = `<div class="pred-card"><p class="q-line">No scheduled (NS) fixtures found for this filter.</p></div>`;
    return;
  }

  const countryCounts = new Map();
  for (const f of baseItems) {
    const c = normalizeKey(f.country, "International");
    countryCounts.set(c, (countryCounts.get(c) || 0) + 1);
  }
  const sortedCountries = Array.from(countryCounts.entries())
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));

  if (selectedFixtureCountry !== "ALL" && !countryCounts.has(selectedFixtureCountry)) {
    selectedFixtureCountry = "ALL";
    selectedFixtureLeague = "ALL";
  }

  const countryItems = selectedFixtureCountry === "ALL"
    ? baseItems
    : baseItems.filter(f => normalizeKey(f.country, "International") === selectedFixtureCountry);

  const leagueCounts = new Map();
  for (const f of countryItems) {
    const l = normalizeKey(f.league_name, "League");
    leagueCounts.set(l, (leagueCounts.get(l) || 0) + 1);
  }
  const sortedLeagues = Array.from(leagueCounts.entries())
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));

  if (selectedFixtureLeague !== "ALL" && !leagueCounts.has(selectedFixtureLeague)) {
    selectedFixtureLeague = "ALL";
  }

  const visibleMatches = selectedFixtureLeague === "ALL"
    ? countryItems
    : countryItems.filter(f => normalizeKey(f.league_name, "League") === selectedFixtureLeague);

  const dayGroups = new Map();
  for (const g of visibleMatches) {
    const day = formatEatDayKey(g.game_date);
    if (!dayGroups.has(day)) dayGroups.set(day, []);
    dayGroups.get(day).push(g);
  }

  const railHtml = `
    <aside class="analytics-card country-rail" aria-label="Countries">
      <button type="button" class="country-btn ${selectedFixtureCountry === "ALL" ? "active" : ""}" data-country="ALL">
        <span>All</span>
        <small>${baseItems.length}</small>
      </button>
      ${sortedCountries.map(([country, count]) => `
        <button type="button" class="country-btn ${selectedFixtureCountry === country ? "active" : ""}" data-country="${escapeAttr(country)}">
          <span>${escapeAttr(country)}</span>
          <small>${count}</small>
        </button>
      `).join("")}
    </aside>
  `;

  const leaguesHtml = `
    <div class="league-chips" aria-label="Leagues">
      <button type="button" class="league-chip ${selectedFixtureLeague === "ALL" ? "active" : ""}" data-league="ALL">
        <span>All Leagues</span>
        <small>${countryItems.length}</small>
      </button>
      ${sortedLeagues.map(([league, count]) => `
        <button type="button" class="league-chip ${selectedFixtureLeague === league ? "active" : ""}" data-league="${escapeAttr(league)}">
          <span>${escapeAttr(league)}</span>
          <small>${count}</small>
        </button>
      `).join("")}
    </div>
  `;

  const matchesHtml = Array.from(dayGroups.entries()).map(([day, games]) => `
    <div class="analytics-card" style="margin-bottom: 14px;">
      <div class="section-head">
        <h3>${day} (EAT)</h3>
        <span class="q-line">${games.length} NS</span>
      </div>
      ${games.map(g => `
        <div class="pred-card" data-game-id="${g.game_id}">
          <div class="pred-league">${escapeAttr(g.country || "")} &bull; ${escapeAttr(g.league_name || "")}</div>
          <div class="pred-time">${formatEatTime(g.game_date)}</div>
          <div class="pred-teams">
            <div class="pred-team-name">${escapeAttr(g.home_team_name)}</div>
            <div class="pred-team-name">${escapeAttr(g.away_team_name)}</div>
          </div>
          <div class="conf-box">
            <div class="conf-main">NS</div>
          </div>
        </div>
      `).join("")}
    </div>
  `).join("");

  el.innerHTML = `
    <div class="fixtures-browser">
      ${railHtml}
      <div class="fixtures-main">
        ${leaguesHtml}
        ${matchesHtml}
      </div>
    </div>
  `;
}

function renderPredictions() {
  const list = document.getElementById("predictions-list");
  if (!list) return;
  let items = [...cachedPredictions];

  if (searchQuery.trim()) {
    const q = searchQuery.trim().toLowerCase();
    items = items.filter(
      p =>
        (p.home_team || "").toLowerCase().includes(q) ||
        (p.away_team || "").toLowerCase().includes(q) ||
        (p.league_name || "").toLowerCase().includes(q) ||
        (p.country || "").toLowerCase().includes(q)
    );
  }

  if (currentSort === "h1") {
    items.sort((a, b) => (b.h1_conf || 0) - (a.h1_conf || 0));
  } else if (currentSort === "ft") {
    items.sort((a, b) => (b.ft_conf || 0) - (a.ft_conf || 0));
  } else {
    items.sort((a, b) => (b.overall_conf || 0) - (a.overall_conf || 0));
  }

  if (currentTier === "TOP_5") {
    items = items.slice(0, 5);
  } else if (currentTier === "TOP_10") {
    items = items.slice(0, 10);
  }

  if (!items.length) {
    list.innerHTML = `<div class="pred-card"><p class="q-line">No matching predictions found.</p></div>`;
    return;
  }

  list.innerHTML = items.map(p => {
    const isFollowed = followedMatches.has(p.game_id);
    const idxText = formatIndex(p.matrix_index);
    const p1Text = formatPct(p.prob_1);
    const pxText = formatPct(p.prob_x);
    const p2Text = formatPct(p.prob_2);
    return `
      <div class="pred-card" onclick="openMatchDetail(${p.game_id})">
        <div class="pred-league" style="grid-column: 1 / -1; display:flex; justify-content:space-between; align-items:center;">
          <span>${escapeAttr(p.country || "")} &bull; ${escapeAttr(p.league_name || "")}</span>
          <button
            type="button"
            class="follow-btn ${isFollowed ? "active" : ""}"
            onclick="event.stopPropagation(); toggleFollow(${p.game_id}, this)"
          >${isFollowed ? "&#9733; Following" : "&#9734; Follow"}</button>
        </div>

        <div class="pred-time">${formatEatTime(p.game_date)}</div>

        <div class="pred-teams">
          <div class="pred-team-name">${escapeAttr(p.home_team)}</div>
          <div class="pred-team-name">${escapeAttr(p.away_team)}</div>
          <div class="picks-row">
            <span class="pick-chip h1">${escapeAttr(p.h1_pick)} (${p.h1_conf}%)</span>
            <span class="pick-chip ft">${escapeAttr(p.ft_pick)} (${p.ft_conf}%)</span>
          </div>
        </div>

        <div class="conf-box">
          <div class="conf-main">INDEX: ${idxText}</div>
          <div class="conf-sub">1: ${p1Text} &bull; X: ${pxText} &bull; 2: ${p2Text}</div>
        </div>
      </div>
    `;
  }).join("");
}

function renderQualifiedLeagues() {
  const el = document.getElementById("qualified-list");
  if (!el) return;

  let items = [...cachedQualified];
  if (searchQuery.trim()) {
    const q = searchQuery.trim().toLowerCase();
    items = items.filter(
      r =>
        (r.league_name || "").toLowerCase().includes(q) ||
        (r.country || "").toLowerCase().includes(q)
    );
  }

  if (!items.length) {
    el.innerHTML = `<div class="pred-card"><p class="q-line">No qualified leagues match this filter.</p></div>`;
    return;
  }

  el.innerHTML = items.map(r => {
    const avgFt = Number(r.avg_ft_goals ?? 0).toFixed(2);
    const avgH1 = r.avg_h1_goals != null ? Number(r.avg_h1_goals).toFixed(2) : "-";
    return `
      <div class="pred-card">
        <div class="pred-league">${escapeAttr(r.country || "")} &bull; ${escapeAttr(r.league_name || "")}</div>
        <div class="pred-time">${escapeAttr(r.matrix_tier || "")}</div>
        <div class="pred-teams">
          <div class="pred-team-name">Avg FT: ${avgFt} (${r.ft_matches} FT) &bull; Avg 1H: ${avgH1}</div>
          <div class="q-line">O2.5: ${r.over_25_rate}% &bull; 1H W: ${r.h1_win_rate}% &bull; FT W: ${r.ft_win_rate}%</div>
        </div>
        <div class="conf-box">
          <div class="conf-main">${avgFt}</div>
        </div>
      </div>
    `;
  }).join("");
}

function setActiveView(viewName) {
  activeView = viewName;
  document.querySelectorAll("#primary-tabs .tab-btn").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });

  const views = {
    FIXTURES: document.getElementById("fixtures-view"),
    PREDICTIONS: document.getElementById("predictions-view"),
    QUALIFIED: document.getElementById("qualified-view"),
  };

  Object.entries(views).forEach(([key, el]) => {
    if (el) el.classList.toggle("hidden", key !== viewName);
  });

  if (viewName === "FIXTURES") {
    renderFixturesCalendar();
  } else if (viewName === "PREDICTIONS") {
    renderPredictions();
  } else if (viewName === "QUALIFIED") {
    fetchQualifiedLeagues();
  }
}

function toggleFollow(gameId, btnEl) {
  if (followedMatches.has(gameId)) {
    followedMatches.delete(gameId);
  } else {
    followedMatches.add(gameId);
  }
  if (btnEl) {
    const active = followedMatches.has(gameId);
    btnEl.classList.toggle("active", active);
    btnEl.innerHTML = active ? "&#9733; Following" : "&#9734; Follow";
  }
  if (activeDrawerGameId === gameId) {
    syncDrawerFollowButton(gameId);
  }
}

function syncDrawerFollowButton(gameId) {
  const btn = document.getElementById("drawer-follow-btn");
  if (!btn) return;
  const active = followedMatches.has(gameId);
  btn.classList.toggle("active", active);
  btn.innerHTML = active ? "&#9733; Following" : "&#9734; Follow match";
}

function renderLast8List(containerId, matches = []) {
  const el = document.getElementById(containerId);
  if (!el) return;
  if (!matches || !matches.length) {
    el.innerHTML = `<div class="q-line">No recent finished matches in history.</div>`;
    return;
  }
  el.innerHTML = matches.map(m => `
    <div class="last8-row">
      <span class="last8-date">${escapeAttr(m.date_short || "")}</span>
      <span class="last8-opp" title="${escapeAttr(m.opponent || "")}">${escapeAttr(m.opponent || "")}</span>
      <span class="last8-score ${m.won ? "win" : "loss"}">${escapeAttr(m.score_str || "")}</span>
    </div>
  `).join("");
}

function renderFormDots(containerId, dots = []) {
  const el = document.getElementById(containerId);
  if (!el) return;
  el.innerHTML = (dots || []).map(won => `<span class="dot-badge ${won ? "w" : "l"}"></span>`).join("");
}

function poissonOverProb(lam, line) {
  const l = Math.max(0.05, Number(lam) || 0.05);
  const kMax = Math.max(0, Math.floor(Number(line)));
  let term = Math.exp(-l);
  let cdf = term;
  for (let k = 1; k <= kMax; k++) {
    term = (term * l) / k;
    cdf += term;
  }
  return Math.max(1, Math.min(99, Math.round((1 - cdf) * 100)));
}

function calcOverProb(line, mean, _std) {
  if (mean === null || mean === undefined || Number.isNaN(Number(mean))) return 50;
  return poissonOverProb(Number(mean), Number(line));
}

function renderUoSliders(uo) {
  const container = document.getElementById("drawer-uo-sliders");
  if (!container) return;
  if (!uo || !uo.total) {
    container.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
        <p class="q-line" style="margin:0;">No prior match or H2H history yet. Follow or log this fixture in your 24h panel.</p>
        <button type="button" class="btn-primary" onclick="logActiveDrawerTo24h()">Log to 24h panel</button>
      </div>
    `;
    return;
  }

  const rows = [
    { key: "total", title: "Total Goals", data: uo.total },
    { key: "home", title: uo.home.label, data: uo.home },
    { key: "away", title: uo.away.label, data: uo.away },
  ];

  container.innerHTML = rows.map(r => {
    const line = Number(r.data.line);
    const mean = Number(r.data.mean);
    const std = Number(r.data.std || 1.15);
    const overPct = calcOverProb(line, mean, std);
    const underPct = 100 - overPct;
    const minVal = 0.5;
    const maxVal = r.key === "total" ? 6.5 : 4.5;

    return `
      <div class="uo-block" data-key="${r.key}" data-mean="${mean}" data-std="${std}">
        <div class="uo-head">
          <span class="uo-title">${escapeAttr(r.title)}</span>
          <span class="uo-proj">Proj: ${mean.toFixed(2)}</span>
        </div>
        <div class="uo-controls">
          <button type="button" class="step-btn" onclick="stepUoLine('${r.key}', -0.5)">&minus;</button>
          <input
            type="range"
            class="uo-slider"
            id="uo-slider-${r.key}"
            min="${minVal}"
            max="${maxVal}"
            step="0.5"
            value="${line}"
            oninput="onUoSliderChange('${r.key}', this.value)"
          />
          <button type="button" class="step-btn" onclick="stepUoLine('${r.key}', 0.5)">+</button>
          <span class="uo-line-val" id="uo-line-${r.key}">${line.toFixed(1)}</span>
          <span class="uo-pill under" id="uo-under-${r.key}">U ${underPct}%</span>
          <span class="uo-pill over" id="uo-over-${r.key}">O ${overPct}%</span>
        </div>
      </div>
    `;
  }).join("");
}

function onUoSliderChange(key, val) {
  const block = document.querySelector(`.uo-block[data-key="${key}"]`);
  if (!block) return;
  const line = parseFloat(val);
  const mean = parseFloat(block.dataset.mean);
  const std = parseFloat(block.dataset.std);
  const overPct = calcOverProb(line, mean, std);
  const underPct = 100 - overPct;

  document.getElementById(`uo-line-${key}`).textContent = line.toFixed(1);
  document.getElementById(`uo-under-${key}`).textContent = `U ${underPct}%`;
  document.getElementById(`uo-over-${key}`).textContent = `O ${overPct}%`;
}

function stepUoLine(key, delta) {
  const slider = document.getElementById(`uo-slider-${key}`);
  if (!slider) return;
  const nextVal = Math.max(
    parseFloat(slider.min),
    Math.min(parseFloat(slider.max), parseFloat(slider.value) + delta)
  );
  slider.value = nextVal;
  onUoSliderChange(key, nextVal);
}

function logActiveDrawerTo24h() {
  if (!activeDrawerSnapshot) return;
  saveNotif(activeDrawerSnapshot);
}

async function openMatchDetail(gameId) {
  activeDrawerGameId = gameId;
  syncDrawerFollowButton(gameId);

  const backdrop = document.getElementById("detail-backdrop");
  backdrop.classList.remove("hidden");
  document.getElementById("drawer-tip-pill").textContent = "Loading matrix analytics...";

  try {
    const res = await fetch(`/api/match/${gameId}`);
    if (!res.ok) throw new Error("Match detail not found");
    const d = await res.json();

    const sampleMin = d.history_sample_min ?? 0;
    const modeLabel = d.has_history
      ? "Live Model (4+ FT)"
      : `Seeded (${sampleMin}/4 FT${d.league_history_sample ? ` • Lg ${d.league_history_sample}` : ""})`;

    const dtFormatted = formatEatDateTime(d.game_date);
    activeDrawerSnapshot = {
      game_id: d.game_id,
      home_team: d.home_team,
      away_team: d.away_team,
      kickoff: formatEatTime(d.game_date),
      note: `IDX ${formatIndex(d.matrix_index)} | ${d.ft_pick || "Tracked"}`,
      latestSnapshot: `IDX ${formatIndex(d.matrix_index)} • ${d.ft_pick || ""} (${d.ft_conf ?? 0}%) • ${modeLabel}`,
      matrix_index: d.matrix_index,
      prob_1: d.prob_1,
      prob_x: d.prob_x,
      prob_2: d.prob_2,
      ft_conf: d.ft_conf,
      history_sample_min: sampleMin,
    };

    document.getElementById("drawer-league").textContent = `${d.country || ""} - ${d.league_name || ""}`;
    document.getElementById("drawer-meta").textContent = dtFormatted;
    document.getElementById("drawer-home-badge").textContent = initials(d.home_team);
    document.getElementById("drawer-away-badge").textContent = initials(d.away_team);
    document.getElementById("drawer-home-name").textContent = d.home_team;
    document.getElementById("drawer-away-name").textContent = d.away_team;
    document.getElementById("drawer-last8-home-name").textContent = d.home_team;
    document.getElementById("drawer-last8-away-name").textContent = d.away_team;

    const hasScore = d.home_total !== null && d.home_total !== undefined && d.away_total !== null && d.away_total !== undefined;
    document.getElementById("drawer-score").textContent = hasScore ? `${d.home_total} : ${d.away_total}` : "- : -";
    document.getElementById("drawer-status").textContent = d.has_history
      ? (d.status_long || d.status_short || "Scheduled")
      : `${modeLabel} • ${d.status_short || "NS"}`;

    const tipPill = document.getElementById("drawer-tip-pill");
    const idxLabel = `IDX ${formatIndex(d.matrix_index)}`;
    const winPctLabel = `1:${formatPct(d.prob_1)} X:${formatPct(d.prob_x)} 2:${formatPct(d.prob_2)}`;
    if (d.ft_pick && d.ft_conf !== null && d.ft_conf !== undefined) {
      tipPill.textContent = `${idxLabel} • ${winPctLabel} • ${d.ft_pick} (${d.ft_conf}%) • ${modeLabel}`;
    } else {
      tipPill.textContent = `${idxLabel} • ${winPctLabel} • ${modeLabel}`;
    }

    document.getElementById("drawer-index").textContent = formatIndex(d.matrix_index);
    document.getElementById("drawer-prob1").textContent = formatPct(d.prob_1);
    document.getElementById("drawer-probx").textContent = formatPct(d.prob_x);
    document.getElementById("drawer-prob2").textContent = formatPct(d.prob_2);

    const fh = d.calc_form_home;
    const fa = d.calc_form_away;
    document.getElementById("drawer-form-home").textContent = fh !== null && fh !== undefined ? Number(fh).toFixed(2) : "-";
    document.getElementById("drawer-form-away").textContent = fa !== null && fa !== undefined ? Number(fa).toFixed(2) : "-";
    const formDiff = (fh || 0) - (fa || 0);
    const formPct = Math.max(8, Math.min(92, 50 + formDiff * 5.0));
    document.getElementById("drawer-form-bar").style.width = `${formPct}%`;

    const ph = d.team_power_home;
    const pa = d.team_power_away;
    document.getElementById("drawer-power-home").textContent = ph !== null && ph !== undefined ? Number(ph).toFixed(2) : "-";
    document.getElementById("drawer-power-away").textContent = pa !== null && pa !== undefined ? Number(pa).toFixed(2) : "-";
    const powerDiff = (ph || 0) - (pa || 0);
    const powerPct = Math.max(8, Math.min(92, 50 + powerDiff * 3.0));
    document.getElementById("drawer-power-bar").style.width = `${powerPct}%`;

    renderUoSliders(d.under_over);
    renderFormDots("drawer-home-dots", d.home_form_dots);
    renderFormDots("drawer-away-dots", d.away_form_dots);
    renderLast8List("drawer-home-last8", d.home_last8);
    renderLast8List("drawer-away-last8", d.away_last8);
  } catch (err) {
    console.error("Match detail error:", err);
    document.getElementById("drawer-tip-pill").textContent = "Unable to load match details";
  }
}

function closeMatchDetail() {
  activeDrawerGameId = null;
  document.getElementById("detail-backdrop").classList.add("hidden");
}

document.getElementById("sync-btn")?.addEventListener("click", triggerManualSync);

document.querySelectorAll("#primary-tabs .tab-btn").forEach(btn => {
  btn.addEventListener("click", () => setActiveView(btn.dataset.view));
});

document.querySelectorAll("#prediction-tier-tabs .tab-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#prediction-tier-tabs .tab-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    currentTier = btn.dataset.tier;
    renderPredictions();
  });
});

document.querySelectorAll("#qualified-tier-tabs .tab-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#qualified-tier-tabs .tab-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    qualifiedTier = btn.dataset.qtier;
    fetchQualifiedLeagues();
  });
});

document.getElementById("sort-select").addEventListener("change", e => {
  currentSort = e.target.value;
  renderPredictions();
});

document.getElementById("search-input").addEventListener("input", e => {
  searchQuery = e.target.value;
  if (activeView === "FIXTURES") {
    renderFixturesCalendar();
  } else if (activeView === "PREDICTIONS") {
    renderPredictions();
  } else {
    renderQualifiedLeagues();
  }
});

document.getElementById("fixture-date-input").addEventListener("change", e => {
  fixtureDateFilter = e.target.value || "";
  selectedFixtureLeague = "ALL";
  renderFixturesCalendar();
});

document.getElementById("fixture-clear-date-btn").addEventListener("click", () => {
  fixtureDateFilter = "";
  selectedFixtureLeague = "ALL";
  document.getElementById("fixture-date-input").value = "";
  renderFixturesCalendar();
});

document.getElementById("fixtures-calendar-list").addEventListener("click", e => {
  const countryBtn = e.target.closest(".country-btn");
  if (countryBtn) {
    selectedFixtureCountry = countryBtn.dataset.country || "ALL";
    selectedFixtureLeague = "ALL";
    renderFixturesCalendar();
    return;
  }
  const leagueBtn = e.target.closest(".league-chip");
  if (leagueBtn) {
    selectedFixtureLeague = leagueBtn.dataset.league || "ALL";
    renderFixturesCalendar();
    return;
  }
  const card = e.target.closest(".pred-card[data-game-id]");
  if (card) {
    openMatchDetail(Number(card.dataset.gameId));
  }
});

document.getElementById("notif-toggle-btn").addEventListener("click", () => {
  document.getElementById("notif-panel").classList.toggle("hidden");
  renderNotifs();
});

document.getElementById("clear-notif-btn").addEventListener("click", () => {
  localStorage.removeItem(NOTIF_KEY);
  renderNotifs();
});

document.getElementById("drawer-close-btn").addEventListener("click", closeMatchDetail);
document.getElementById("detail-backdrop").addEventListener("click", e => {
  if (e.target.id === "detail-backdrop") closeMatchDetail();
});
document.getElementById("drawer-follow-btn").addEventListener("click", () => {
  if (activeDrawerGameId !== null) toggleFollow(activeDrawerGameId);
});
document.getElementById("drawer-log24-btn").addEventListener("click", logActiveDrawerTo24h);

renderNotifs();
syncQualifiedCsvHref();
setActiveView("FIXTURES");
checkInitialSyncStatus();
fetchLive();
fetchPredictions();
fetchFixtures();
setInterval(fetchLive, 60000);
setInterval(fetchPredictions, 120000);
setInterval(fetchFixtures, 180000);

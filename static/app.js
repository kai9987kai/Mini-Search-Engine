const form = document.getElementById("search-form");
const input = document.getElementById("search-input");
const resultsEl = document.getElementById("results");
const statusEl = document.getElementById("status");
const template = document.getElementById("result-template");
const sourceFilterEl = document.getElementById("source-filter");
const sortOrderEl = document.getElementById("sort-order");
const pageSizeEl = document.getElementById("page-size");
const pagerEl = document.getElementById("pager");
const prevPageBtn = document.getElementById("prev-page");
const nextPageBtn = document.getElementById("next-page");
const pageLabelEl = document.getElementById("page-label");
const suggestionsEl = document.getElementById("search-suggestions");

const state = {
  query: "",
  source: "all",
  sort: "relevance",
  limit: 12,
  offset: 0,
  stats: null,
  lastPayload: null,
};

let currentTerms = [];
let searchRequestSeq = 0;
let suggestRequestSeq = 0;
let suggestTimer = null;

function escapeHtml(str) {
  return str
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function highlight(text, terms) {
  if (!terms.length) return escapeHtml(text);
  const pattern = terms
    .filter(Boolean)
    .map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"))
    .join("|");
  if (!pattern) return escapeHtml(text);

  const re = new RegExp(`(${pattern})`, "gi");
  let out = "";
  let lastIndex = 0;
  for (const match of text.matchAll(re)) {
    const idx = match.index ?? 0;
    out += escapeHtml(text.slice(lastIndex, idx));
    out += `<mark>${escapeHtml(match[0])}</mark>`;
    lastIndex = idx + match[0].length;
  }
  out += escapeHtml(text.slice(lastIndex));
  return out;
}

function setBusy(isBusy) {
  resultsEl.setAttribute("aria-busy", String(isBusy));
}

function setStatus(text) {
  statusEl.textContent = text;
}

function resultCountLabel(total) {
  if (total === 0) return "No matches";
  if (total === 1) return "1 match";
  return `${total} matches`;
}

function statsSummary(stats) {
  if (!stats) return "";
  return `Indexed ${stats.documents} docs | ${stats.vocabulary} terms`;
}

function readControlsIntoState() {
  state.query = input.value;
  state.source = sourceFilterEl.value || "all";
  state.sort = sortOrderEl.value || "relevance";
  state.limit = Number.parseInt(pageSizeEl.value || "12", 10) || 12;
}

function applyStateToControls() {
  input.value = state.query;
  sourceFilterEl.value = ["all", "local", "web"].includes(state.source) ? state.source : "all";
  sortOrderEl.value = ["relevance", "title", "source"].includes(state.sort) ? state.sort : "relevance";
  pageSizeEl.value = ["5", "12", "20"].includes(String(state.limit)) ? String(state.limit) : "12";
}

function syncUrl() {
  const nextUrl = new URL(window.location.href);
  if (state.query.trim()) nextUrl.searchParams.set("q", state.query.trim());
  else nextUrl.searchParams.delete("q");

  if (state.source !== "all") nextUrl.searchParams.set("source", state.source);
  else nextUrl.searchParams.delete("source");

  if (state.sort !== "relevance") nextUrl.searchParams.set("sort", state.sort);
  else nextUrl.searchParams.delete("sort");

  if (state.limit !== 12) nextUrl.searchParams.set("limit", String(state.limit));
  else nextUrl.searchParams.delete("limit");

  if (state.offset > 0) nextUrl.searchParams.set("offset", String(state.offset));
  else nextUrl.searchParams.delete("offset");

  history.replaceState(null, "", nextUrl);
}

function searchUrl() {
  const url = new URL("/api/search", window.location.origin);
  url.searchParams.set("q", state.query);
  url.searchParams.set("limit", String(state.limit));
  url.searchParams.set("offset", String(state.offset));
  url.searchParams.set("source", state.source);
  url.searchParams.set("sort", state.sort);
  return url;
}

function renderPager(payload) {
  const hasQuery = Boolean(payload.query && payload.query.trim());
  if (!hasQuery || payload.total === 0) {
    pagerEl.hidden = true;
    return;
  }

  const page = Math.floor((payload.offset || 0) / (payload.limit || 1)) + 1;
  const pageCount = Math.max(1, Math.ceil(payload.total / (payload.limit || 1)));
  pageLabelEl.textContent = `Page ${page} of ${pageCount}`;
  prevPageBtn.disabled = (payload.offset || 0) <= 0;
  nextPageBtn.disabled = !payload.has_more;
  pagerEl.hidden = false;
}

function renderResults(payload) {
  state.lastPayload = payload;
  state.stats = payload.stats || state.stats;
  currentTerms = payload.query_terms || [];
  resultsEl.innerHTML = "";
  renderPager(payload);

  const facets = payload.facets?.source_kind || { local: 0, web: 0 };
  const baseStats = payload.stats ? statsSummary(payload.stats) : statsSummary(state.stats);

  if (!payload.query?.trim()) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML =
      "<h2>Start searching</h2><p>The index is ready. Enter a query to see ranked results and snippets.</p>";
    resultsEl.append(empty);
    setStatus(baseStats || "Index ready");
    return;
  }

  const shownFrom = payload.total === 0 ? 0 : payload.offset + 1;
  const shownTo = payload.offset + payload.returned;
  const sourceSummary = `Local ${facets.local} | Web ${facets.web}`;
  const rangeSummary = payload.total ? `Showing ${shownFrom}-${shownTo}` : "Showing 0";
  setStatus(`${resultCountLabel(payload.total)} | ${rangeSummary} | ${sourceSummary} | ${baseStats}`);

  if (!payload.results.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML = "<h2>No results</h2><p>Try broader keywords, fewer exclusions, or a different phrase.</p>";
    resultsEl.append(empty);
    return;
  }

  const frag = document.createDocumentFragment();
  payload.results.forEach((item, index) => {
    const node = template.content.firstElementChild.cloneNode(true);
    const title = node.querySelector(".result-title");
    const score = node.querySelector(".result-score");
    const location = node.querySelector(".result-location");
    const snippet = node.querySelector(".result-snippet");
    const kind = node.querySelector(".result-kind");
    const titleHit = node.querySelector(".result-title-hit");
    const phraseHit = node.querySelector(".result-phrase-hit");

    title.textContent = item.title;
    title.href = item.link;
    if (item.source_kind === "local") {
      title.removeAttribute("target");
      title.removeAttribute("rel");
    }
    score.textContent = `score ${item.score}`;
    location.textContent = item.location;
    snippet.innerHTML = highlight(item.snippet || "", currentTerms);
    kind.textContent = item.source_kind;

    titleHit.hidden = !item.title_hit;
    phraseHit.hidden = !(item.phrase_hits > 0);

    node.style.animationDelay = `${index * 35}ms`;
    frag.append(node);
  });

  resultsEl.append(frag);
}

async function fetchJson(url) {
  const res = await fetch(url, { headers: { Accept: "application/json" } });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

async function runSearch({ resetOffset = false } = {}) {
  readControlsIntoState();
  if (resetOffset) state.offset = 0;
  setBusy(true);
  const reqId = ++searchRequestSeq;

  try {
    const payload = await fetchJson(searchUrl());
    if (reqId !== searchRequestSeq) return;
    renderResults(payload);
    syncUrl();
  } catch (err) {
    if (reqId !== searchRequestSeq) return;
    pagerEl.hidden = true;
    setStatus("Search request failed");
    resultsEl.innerHTML = "";
    const failure = document.createElement("div");
    failure.className = "empty-state";
    failure.innerHTML = `<h2>Request failed</h2><p>${escapeHtml(String(err))}</p>`;
    resultsEl.append(failure);
  } finally {
    if (reqId === searchRequestSeq) setBusy(false);
  }
}

function populateSuggestions(payload) {
  suggestionsEl.innerHTML = "";
  for (const suggestion of payload.suggestions || []) {
    const option = document.createElement("option");
    option.value = suggestion.value;
    suggestionsEl.append(option);
  }
}

async function fetchSuggestions() {
  const q = input.value;
  const reqId = ++suggestRequestSeq;
  try {
    const url = new URL("/api/suggest", window.location.origin);
    url.searchParams.set("q", q);
    url.searchParams.set("limit", "8");
    const payload = await fetchJson(url);
    if (reqId !== suggestRequestSeq) return;
    populateSuggestions(payload);
  } catch {
    if (reqId !== suggestRequestSeq) return;
    suggestionsEl.innerHTML = "";
  }
}

function scheduleSuggestions() {
  if (suggestTimer) clearTimeout(suggestTimer);
  suggestTimer = setTimeout(fetchSuggestions, 140);
}

function loadStateFromUrl() {
  const params = new URL(window.location.href).searchParams;
  state.query = params.get("q") || "";
  state.source = params.get("source") || "all";
  state.sort = params.get("sort") || "relevance";
  state.limit = Number.parseInt(params.get("limit") || "12", 10) || 12;
  state.offset = Math.max(0, Number.parseInt(params.get("offset") || "0", 10) || 0);
}

async function init() {
  loadStateFromUrl();
  applyStateToControls();

  try {
    const stats = await fetchJson("/api/stats");
    state.stats = stats;
    setStatus(statsSummary(stats));
  } catch {
    setStatus("Failed to load index stats");
  }

  scheduleSuggestions();
  await runSearch();
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  runSearch({ resetOffset: true });
});

input.addEventListener("input", () => {
  state.query = input.value;
  scheduleSuggestions();
});

sourceFilterEl.addEventListener("change", () => {
  runSearch({ resetOffset: true });
});

sortOrderEl.addEventListener("change", () => {
  runSearch({ resetOffset: true });
});

pageSizeEl.addEventListener("change", () => {
  runSearch({ resetOffset: true });
});

prevPageBtn.addEventListener("click", () => {
  if (!state.lastPayload) return;
  state.offset = Math.max(0, (state.lastPayload.offset || 0) - (state.lastPayload.limit || state.limit));
  runSearch();
});

nextPageBtn.addEventListener("click", () => {
  if (!state.lastPayload || !state.lastPayload.has_more) return;
  state.offset = (state.lastPayload.offset || 0) + (state.lastPayload.limit || state.limit);
  runSearch();
});

window.addEventListener("keydown", (event) => {
  if (event.key === "/" && document.activeElement !== input) {
    event.preventDefault();
    input.focus();
    input.select();
  }
});

init();

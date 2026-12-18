import { setRollingNumber, switchThemeWithMotion } from "./theme-motion.js?v=2";

const els = {
  metrics: document.getElementById("rfpMetrics"),
  rows: document.getElementById("rfpRows"),
  count: document.getElementById("rfpCount"),
  search: document.getElementById("rfpSearch"),
  status: document.getElementById("rfpStatus"),
  focus: document.getElementById("rfpFocus"),
  region: document.getElementById("rfpRegion"),
  source: document.getElementById("rfpSource"),
  competitorOnly: document.getElementById("rfpCompetitorOnly"),
  updated: document.getElementById("rfpUpdated"),
  sources: document.getElementById("rfpSources"),
  themeToggle: document.getElementById("themeToggle"),
};

const STATUS_LABELS = { open: "Open", planned: "Planned", awarded: "Awarded", closed: "Closed", cancelled: "Cancelled", unknown: "Unconfirmed" };
const STATUS_ORDER = Object.keys(STATUS_LABELS);
const FOCUS_LABELS = { eff: "EFF", planning: "Flight planning", efb: "EFB", adjacent: "Adjacent" };
const FOCUS_ORDER = Object.keys(FOCUS_LABELS);
const focusOf = (item) => (FOCUS_LABELS[item.focus] ? item.focus : "adjacent");
const DAY = 86_400_000;
const dateFormat = new Intl.DateTimeFormat("en-GB", { day: "2-digit", month: "short", year: "numeric", timeZone: "UTC" });
let snapshot = { items: [], sources: [] };

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function safeUrl(value) {
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

function utcDay(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(value || "");
  return match ? Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])) : null;
}

function today() {
  const now = new Date();
  return Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate());
}

function daysUntil(value) {
  const day = utcDay(value);
  return day === null ? null : Math.round((day - today()) / DAY);
}

function formatDate(value) {
  const day = utcDay(value);
  return day === null ? "" : dateFormat.format(new Date(day));
}

function formatValue(value) {
  if (!value?.amount) return "—";
  try {
    return new Intl.NumberFormat("en-GB", { style: "currency", currency: value.currency || "EUR", notation: "compact", maximumFractionDigits: 1 }).format(value.amount);
  } catch {
    return `${new Intl.NumberFormat("en-GB", { notation: "compact" }).format(value.amount)} ${escapeHtml(value.currency || "")}`;
  }
}

function deadlineCell(item) {
  const days = daysUntil(item.deadline);
  if (days === null) return `<span class="rfp-deadline muted">Not stated</span>`;
  const urgency = item.status === "open" && days <= 14 ? " is-urgent" : "";
  const relative = item.status !== "open" ? "" : days === 0 ? "Today" : days === 1 ? "Tomorrow" : `In ${days} days`;
  return `<span class="rfp-deadline${urgency}"><strong>${escapeHtml(formatDate(item.deadline))}</strong>${relative ? `<small>${relative}</small>` : ""}</span>`;
}

function byUrgency(first, second) {
  const rank = (item) => {
    const index = STATUS_ORDER.indexOf(item.status);
    return index < 0 ? STATUS_ORDER.length : index;
  };
  return rank(first) - rank(second)
    || FOCUS_ORDER.indexOf(focusOf(first)) - FOCUS_ORDER.indexOf(focusOf(second))
    || (first.status === "open" ? (utcDay(first.deadline) ?? Infinity) - (utcDay(second.deadline) ?? Infinity) : 0)
    || (utcDay(second.published) ?? 0) - (utcDay(first.published) ?? 0);
}

function filtered() {
  const query = els.search.value.trim().toLowerCase();
  return snapshot.items.filter((item) => {
    if (els.status.value !== "all" && item.status !== els.status.value) return false;
    if (els.focus.value !== "all" && focusOf(item) !== els.focus.value) return false;
    if (els.region.value !== "all" && item.region !== els.region.value) return false;
    if (els.source.value !== "all" && item.source !== els.source.value) return false;
    if (els.competitorOnly.checked && !item.competitors?.length) return false;
    if (!query) return true;
    return [item.title, item.buyer, item.country, item.summary, item.source_label, item.supplier, ...(item.competitors || []), ...(item.matched_terms || [])]
      .join(" ").toLowerCase().includes(query);
  });
}

function renderMetrics() {
  const items = snapshot.items;
  const open = items.filter((item) => item.status === "open");
  const closingSoon = open.filter((item) => {
    const days = daysUntil(item.deadline);
    return days !== null && days <= 30;
  });
  const yearAgo = today() - 365 * DAY;
  const awarded = items.filter((item) => item.status === "awarded" && (utcDay(item.published) ?? 0) >= yearAgo);
  const cards = [
    ["Open notices", open.length, "Accepting responses", { status: "open" }, ""],
    ["Closing ≤ 30 days", closingSoon.length, "Deadline approaching", { status: "open" }, "metric-recent"],
    ["EFF notices", items.filter((item) => focusOf(item) === "eff").length, "Flight folder, briefing, OFP", { focus: "eff" }, "metric-focus"],
    ["Flight planning", items.filter((item) => focusOf(item) === "planning").length, "Planning and dispatch", { focus: "planning" }, ""],
    ["Awards · 12 months", awarded.length, "Contract award notices", { status: "awarded" }, ""],
  ];
  els.metrics.innerHTML = cards.map(([label, , hint, filter, extra], index) => `<button type="button" class="metric ${extra}" data-metric-status="${filter.status || "all"}" data-metric-focus="${filter.focus || "all"}"><p class="label">${label}</p><p class="value" id="rfpMetric${index}">0</p><p class="hint">${hint}</p></button>`).join("");
  cards.forEach(([, value], index) => setRollingNumber(document.getElementById(`rfpMetric${index}`), value));
}

function renderRows() {
  const items = filtered();
  els.count.textContent = `${items.length} of ${snapshot.items.length} notices`;
  if (!items.length) {
    els.rows.innerHTML = `<p class="rfp-empty">${snapshot.items.length ? "No notices match these filters." : "No procurement notices captured yet."}</p>`;
    return;
  }
  els.rows.innerHTML = items.map((item) => {
    const url = safeUrl(item.url);
    const title = url
      ? `<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(item.title)}</a>`
      : escapeHtml(item.title);
    const meta = [item.buyer, item.country, item.source_label, item.published ? `Published ${formatDate(item.published)}` : "", item.supplier ? `Awarded to ${item.supplier}` : ""]
      .filter(Boolean).map(escapeHtml).join(" · ");
    const chips = [
      `<span class="rfp-focus rfp-focus-${focusOf(item)}">${FOCUS_LABELS[focusOf(item)]}</span>`,
      ...(item.competitors || []).map((name) => `<span class="chip competitor">${escapeHtml(name)}</span>`),
      ...(item.matched_terms || []).map((term) => `<span class="chip">${escapeHtml(term)}</span>`),
    ].join("");
    const status = STATUS_LABELS[item.status] ? item.status : "unknown";
    return `<div class="rfp-row" role="row">
      <span role="cell"><span class="rfp-status rfp-status-${status}">${STATUS_LABELS[status]}</span></span>
      <span role="cell" class="rfp-notice"><span class="rfp-title">${title}</span><small>${meta}</small></span>
      <span role="cell">${deadlineCell(item)}</span>
      <span role="cell" class="rfp-value">${formatValue(item.value)}</span>
      <span role="cell" class="rfp-chips">${chips}</span>
    </div>`;
  }).join("");
}

function fillSelect(select, values, labels = new Map()) {
  const current = select.value;
  select.replaceChildren(select.options[0], ...values.map((value) => new Option(labels.get(value) || value, value)));
  select.value = values.includes(current) ? current : "all";
}

function renderSources() {
  const parts = (snapshot.sources || []).map((source) => {
    const detail = source.status === "ok" ? (source.portals ? `${source.portals.ok || 0}/${source.portals.portals} readable · ${source.count}` : `${source.count}`) : source.status === "skipped" ? "not configured" : "unavailable";
    return `<span class="rfp-source rfp-source-${escapeHtml(source.status)}">${escapeHtml(source.label)} · ${escapeHtml(detail)}</span>`;
  });
  els.sources.innerHTML = parts.join("") || "No source report";
}

function render() {
  renderMetrics();
  renderRows();
}

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const light = theme === "light";
  els.themeToggle.setAttribute("aria-label", light ? "Switch to dark mode" : "Switch to light mode");
  els.themeToggle.querySelector(".theme-icon").textContent = light ? "◐" : "☼";
  els.themeToggle.querySelector(".theme-label").textContent = light ? "Dark mode" : "Light mode";
  localStorage.setItem("ct-theme", theme);
}

async function boot() {
  const response = await fetch("data/rfps.json", { cache: "no-store" });
  if (response.status === 404) {
    snapshot = { items: [], sources: [] };
  } else if (!response.ok) {
    throw new Error("Could not load procurement notices.");
  } else {
    snapshot = await response.json();
  }
  snapshot.items = Array.isArray(snapshot.items) ? snapshot.items.sort(byUrgency) : [];
  const sourceLabels = new Map((snapshot.items || []).map((item) => [item.source, item.source_label.split(" · ")[0]]));
  fillSelect(els.region, [...new Set(snapshot.items.map((item) => item.region).filter(Boolean))].sort());
  fillSelect(els.source, [...sourceLabels.keys()].sort(), sourceLabels);
  if (snapshot.generated_at) els.updated.textContent = `Updated ${formatDate(snapshot.generated_at)}`;
  renderSources();
  render();
  [els.search, els.status, els.focus, els.region, els.source, els.competitorOnly].forEach((control) => control.addEventListener(control === els.search ? "input" : "change", renderRows));
  els.metrics.addEventListener("click", (event) => {
    const button = event.target.closest("[data-metric-status]");
    if (!button) return;
    els.status.value = button.dataset.metricStatus;
    els.focus.value = button.dataset.metricFocus;
    renderRows();
  });
}

setTheme(localStorage.getItem("ct-theme") === "light" ? "light" : "dark");
els.themeToggle.addEventListener("click", () => switchThemeWithMotion(setTheme, els.themeToggle));
boot().catch((error) => {
  els.rows.innerHTML = `<p class="rfp-empty">${escapeHtml(error.message)}</p>`;
});

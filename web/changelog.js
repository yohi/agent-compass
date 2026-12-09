"use strict";

const CHANGELOG_BASE = "https://yohi.github.io/agent-compass/";
const CHANGELOG_REPOSITORY = "https://github.com/yohi/agent-compass";
const CHANGELOG_FILE = "api/v1/changelog.json";
const changelogElement = id => document.getElementById(id);
let changelogLanguage = document.documentElement.lang === "en" ? "en" : "ja";
let changelogFilter = "all";
let changelogEntries = [];
let changelogStatus = "verifying";
const CHANGELOG_TIMEZONE_KEY = "agent-compass-timezone";
const CHANGELOG_THEME_KEY = "agent-compass-theme";
let changelogTimezone = readChangelogTimezone();
let changelogTheme = readChangelogTheme();

const changelogText = (ja, en) => changelogLanguage === "ja" ? ja : en;
function readChangelogTheme() {
  try {
    const value = localStorage.getItem(CHANGELOG_THEME_KEY);
    return value === "light" || value === "dark" ? value : null;
  } catch {
    return null;
  }
}
function systemChangelogTheme() {
  try {
    return matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  } catch {
    return "light";
  }
}
function activeChangelogTheme() {
  return changelogTheme || systemChangelogTheme();
}
function applyChangelogTheme(theme) {
  if (theme) document.documentElement.dataset.theme = theme;
  else delete document.documentElement.dataset.theme;
}
function renderChangelogThemeControl() {
  const dark = activeChangelogTheme() === "dark";
  const button = changelogElement("theme-toggle");
  button.type = "button";
  button.textContent = changelogText(dark ? "ライト" : "ダーク", dark ? "Light" : "Dark");
  button.setAttribute("aria-label", dark
    ? changelogText("ライトモードに切り替え", "Switch to light mode")
    : changelogText("ダークモードに切り替え", "Switch to dark mode"));
  button.setAttribute("aria-pressed", String(dark));
}
function watchSystemChangelogTheme() {
  try {
    const query = matchMedia("(prefers-color-scheme: dark)");
    const onChange = () => {
      if (!changelogTheme) renderChangelogThemeControl();
    };
    if (typeof query.addEventListener === "function") {
      query.addEventListener("change", onChange);
    } else if (typeof query.addListener === "function") {
      query.addListener(onChange);
    }
  } catch {
    // System theme observation is optional; the explicit toggle remains available.
  }
}
function readChangelogTimezone() {
  try {
    return localStorage.getItem(CHANGELOG_TIMEZONE_KEY) === "JST" ? "JST" : "UTC";
  } catch {
    return "UTC";
  }
}

function formatKnowledgeDate(value) {
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return "";
  const timeZone = changelogTimezone === "JST" ? "Asia/Tokyo" : "UTC";
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }).formatToParts(date).map(part => [part.type, part.value]));
  const seconds = parts.second === "00" ? "" : ":" + parts.second;
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}${seconds} ${changelogTimezone}`;
}

function renderTimezoneControl() {
  const button = changelogElement("timezone-toggle");
  button.type = "button";
  button.setAttribute("role", "switch");
  button.setAttribute("aria-label", changelogText("表示タイムゾーン", "Display time zone"));
  button.setAttribute("aria-checked", String(changelogTimezone === "JST"));
}

const changelogEl = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
};

function safeHttps(value) {
  if (typeof value !== "string" || value.length > 2048) return null;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || !url.hostname || url.username || url.password
        || (url.port && url.port !== "443")) return null;
    return url.href;
  } catch {
    return null;
  }
}

function appendSafeLink(parent, label, value) {
  const url = safeHttps(value);
  if (!url) return false;
  const link = changelogEl("a", label);
  link.setAttribute("href", url);
  link.setAttribute("rel", "noopener noreferrer");
  parent.append(link);
  return true;
}

function changelogDate(entry) {
  if (entry.timeline === "software") {
    return typeof entry.release_label === "string" ? entry.release_label : "";
  }
  if (typeof entry.commit_utc !== "string"
      || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(entry.commit_utc)) {
    return "";
  }
  return formatKnowledgeDate(entry.commit_utc);
}

function timelineSortValue(entry) {
  if (entry.timeline === "software") {
    if (entry.release_date && /^\d{4}-\d{2}-\d{2}$/.test(entry.release_date)) {
      return entry.release_date + "T00:00:00Z";
    }
    return "";
  }
  return typeof entry.commit_utc === "string" ? entry.commit_utc : "";
}

function changeLabel(entry) {
  if (entry.timeline === "software") {
    return changelogText("ソフトウェア", "Software");
  }
  const labels = {
    added: ["追加", "Added"],
    updated: ["更新", "Updated"],
    retired: ["終了", "Retired"],
    withdrawn: ["撤回", "Withdrawn"],
    inspection_metadata: ["確認メタデータ", "Inspection metadata"],
  };
  const pair = labels[entry.change_type] || ["変更", "Changed"];
  return changelogText(pair[0], pair[1]);
}

function appendFieldDetails(parent, entry) {
  if (!entry.before && !entry.after) return;
  const details = changelogEl("details", undefined, "changelog-details");
  details.append(changelogEl(
    "summary",
    changelogText("レコードの差分", "Record fields"),
  ));
  for (const [label, value] of [
    [changelogText("変更前", "Before"), entry.before],
    [changelogText("変更後", "After"), entry.after],
  ]) {
    if (!value || typeof value !== "object") continue;
    const section = changelogEl("section", undefined, "change-fields");
    section.append(changelogEl("h4", label));
    const pre = changelogEl("pre", JSON.stringify(value, null, 2));
    section.append(pre);
    details.append(section);
  }
  parent.append(details);
}

function renderEntry(entry) {
  const row = changelogEl("li", undefined, "changelog-entry");
  const article = changelogEl("article", undefined, "changelog-record");
  const header = changelogEl("header", undefined, "changelog-record-head");
  const timeline = entry.timeline === "knowledge"
    ? changelogText("ナレッジ", "Knowledge")
    : changelogText("ソフトウェア", "Software");
  header.append(changelogEl("span", timeline, "timeline-tag"));
  header.append(changelogEl("span", changeLabel(entry), "change-tag"));
  if (entry.timeline === "software" && typeof entry.version === "string") {
    header.append(changelogEl("span", entry.version, "version-tag"));
  }
  const date = changelogDate(entry);
  if (date) {
    const time = changelogEl("time", date, "changelog-date");
    if (entry.timeline === "knowledge") time.setAttribute("datetime", entry.commit_utc);
    else if (entry.release_date) time.setAttribute("datetime", entry.release_date);
    header.append(time);
  }
  article.append(header);

  const summaryValue = entry.summary && typeof entry.summary === "object"
    ? (entry.summary[changelogLanguage] || entry.summary.en)
    : entry.summary;
  if (typeof summaryValue === "string") {
    article.append(changelogEl("p", summaryValue, "changelog-summary"));
    if (changelogLanguage === "ja" && entry.summary_language === "en") {
      article.append(changelogEl("p", "原文（英語）", "muted"));
    }
  }
  if (entry.timeline === "knowledge" && typeof entry.record_id === "string") {
    article.append(changelogEl(
      "p",
      entry.record_type + " · " + entry.record_id,
      "changelog-record-id",
    ));
    const references = changelogEl("div", undefined, "changelog-references");
    const commit = typeof entry.commit === "string"
      && /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(entry.commit)
      ? CHANGELOG_REPOSITORY + "/commit/" + entry.commit
      : null;
    if (commit) {
      appendSafeLink(
        references,
        changelogText("コミット " + entry.commit.slice(0, 12), "Commit " + entry.commit.slice(0, 12)),
        commit,
      );
    }
    const pr = entry.pull_request;
    if (pr && Number.isSafeInteger(pr.number) && pr.number > 0
        && pr.url === CHANGELOG_REPOSITORY + "/pull/" + pr.number) {
      appendSafeLink(references, "PR #" + pr.number, pr.url);
    }
    if (Array.isArray(entry.source_links)) {
      for (const source of entry.source_links) {
        if (!source || typeof source !== "object") continue;
        const label = [source.publisher, source.id].filter(value => typeof value === "string").join(" · ");
        if (!label) continue;
        if (!appendSafeLink(references, label, source.url)) {
          references.append(changelogEl("span", label, "invalid-reference"));
        }
      }
    }
    if (references.children.length) article.append(references);
    appendFieldDetails(article, entry);
  }
  row.append(article);
  return row;
}

function visibleEntries() {
  return changelogEntries
    .filter(entry => changelogFilter === "all" || entry.timeline === changelogFilter)
    .slice()
    .sort((left, right) => {
      const a = timelineSortValue(left), b = timelineSortValue(right);
      return a === b ? (left.id < right.id ? 1 : -1) : (a < b ? 1 : -1);
    });
}

function renderChangelog() {
  for (const node of document.querySelectorAll("[data-ja][data-en]")) {
    const text = node.getAttribute("data-" + changelogLanguage);
    if (text !== null) node.textContent = text;
  }
  for (const [filter, id] of [
    ["all", "filter-all"],
    ["knowledge", "filter-knowledge"],
    ["software", "filter-software"],
  ]) {
    const button = changelogElement(id);
    button.type = "button";
    button.setAttribute("aria-pressed", String(changelogFilter === filter));
  }
  const group = document.querySelector(".filter-buttons");
  if (group) {
    group.setAttribute(
      "aria-label",
      changelogText("変更履歴の絞り込み", "Changelog filter"),
    );
  }
  const list = changelogElement("changelog-list");
  list.setAttribute(
    "aria-label",
    changelogText("コミット済み変更", "Committed changes"),
  );
  const rows = visibleEntries();
  list.replaceChildren(...rows.map(renderEntry));
  if (!rows.length && changelogEntries.length) {
    list.append(changelogEl(
      "li",
      changelogText("該当する変更履歴はありません。", "No matching changes."),
      "muted",
    ));
  }
  document.documentElement.lang = changelogLanguage;
  changelogElement("language").type = "button";
  changelogElement("language").textContent = changelogLanguage === "ja" ? "EN" : "日本語";
  renderChangelogThemeControl();
  renderTimezoneControl();
  const status = changelogElement("changelog-status");
  const labels = {
    verifying: ["履歴を確認しています。", "Verifying changelog…"],
    complete: ["", ""],
    incomplete: [
      "Git履歴が不完全です。表示範囲は限定されています。",
      "Git history is incomplete; this preview is bounded.",
    ],
    failed: [
      "変更履歴を検証できません。後でもう一度お試しください。",
      "Verified changelog unavailable. Please try again later.",
    ],
  };
  status.textContent = changelogText(...labels[changelogStatus]);
}

async function loadChangelog() {
  changelogStatus = "verifying";
  renderChangelog();
  const manifestResponse = await fetch("./api/v1/manifest.json", {cache: "no-store"});
  if (!manifestResponse.ok) throw new Error("manifest unavailable");
  const manifest = await manifestResponse.json();
  const identity = manifest?.files?.[CHANGELOG_FILE];
  if (manifest.schema_version !== 1 || manifest.base_url !== CHANGELOG_BASE
      || !identity || !Number.isSafeInteger(identity.bytes) || identity.bytes < 0
      || !/^[a-f0-9]{64}$/.test(identity.sha256)) {
    throw new Error("manifest schema invalid");
  }
  const response = await fetch("./" + CHANGELOG_FILE, {cache: "no-store"});
  if (!response.ok) throw new Error("changelog unavailable");
  const bytes = await response.arrayBuffer();
  const digest = Array.from(
    new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
    value => value.toString(16).padStart(2, "0"),
  ).join("");
  if (bytes.byteLength !== identity.bytes || digest !== identity.sha256) {
    throw new Error("changelog identity mismatch");
  }
  const data = JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(bytes));
  if (data.schema_version !== 1 || !Array.isArray(data.entries)
      || typeof data.history_complete !== "boolean") {
    throw new Error("changelog schema invalid");
  }
  changelogEntries = data.entries.filter(entry => entry
    && typeof entry.id === "string"
    && ["knowledge", "software"].includes(entry.timeline));
  changelogStatus = data.history_complete ? "complete" : "incomplete";
  renderChangelog();
}

changelogElement("language").addEventListener("click", () => {
  changelogLanguage = changelogLanguage === "ja" ? "en" : "ja";
  renderChangelog();
});
changelogElement("theme-toggle").addEventListener("click", () => {
  changelogTheme = activeChangelogTheme() === "dark" ? "light" : "dark";
  applyChangelogTheme(changelogTheme);
  try {
    localStorage.setItem(CHANGELOG_THEME_KEY, changelogTheme);
  } catch {
    // This page can still switch modes when browser storage is unavailable.
  }
  renderChangelogThemeControl();
});
changelogElement("timezone-toggle").addEventListener("click", () => {
  changelogTimezone = changelogTimezone === "UTC" ? "JST" : "UTC";
  try {
    localStorage.setItem(CHANGELOG_TIMEZONE_KEY, changelogTimezone);
  } catch {
    // This page can still switch modes when browser storage is unavailable.
  }
  renderChangelog();
});
applyChangelogTheme(changelogTheme);
watchSystemChangelogTheme();
for (const [filter, id] of [
  ["all", "filter-all"],
  ["knowledge", "filter-knowledge"],
  ["software", "filter-software"],
]) {
  changelogElement(id).addEventListener("click", () => {
    changelogFilter = filter;
    renderChangelog();
  });
}
loadChangelog().catch(() => {
  changelogEntries = [];
  changelogStatus = "failed";
  renderChangelog();
});

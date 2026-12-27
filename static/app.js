const THEME_KEY = "theme";
const darkMedia = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
function currentTheme() {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "dark" || saved === "light") return saved;
  } catch (e) {}
  return darkMedia && darkMedia.matches ? "dark" : "light";
}
function applyTheme(theme) {
  const isDark = theme === "dark";
  document.documentElement.dataset.theme = isDark ? "dark" : "light";
  const btn = document.getElementById("theme-toggle");
  if (btn) {
    btn.setAttribute("aria-pressed", String(isDark));
    btn.textContent = isDark ? "Light mode" : "Dark mode";
    btn.title = isDark ? "Switch to light mode" : "Switch to dark mode";
  }
}
applyTheme(currentTheme());
document.getElementById("theme-toggle").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  try { localStorage.setItem(THEME_KEY, next); } catch (e) {}
  applyTheme(next);
});
if (darkMedia && darkMedia.addEventListener) {
  darkMedia.addEventListener("change", () => {
    try { if (localStorage.getItem(THEME_KEY)) return; } catch (e) {}
    applyTheme(currentTheme());
  });
}
const MACHINE_KEY = "machine";
const CLI_KEY = "clis";
const CLIS = ["grok", "codex", "agy"];
const CLI_LABEL = {grok: "Grok", codex: "Codex", agy: "Agy"};
const expanded = new Set();
let lastData = null;
let renaming = null;
let armedDelete = null;
let note = "";
let machineFilter = "both";
let cliFilter = new Set(CLIS);
const VIEW_KEY = "agent-sessions-view";
const SORTS = ["newest", "oldest", "messages", "title"];
const GROUPS = ["directory", "flat"];
const AGES = ["all", "today", "7d", "30d", "old"];
const selected = new Set();
const collapsedGroups = new Set();
const seededGroups = new Set();
let sortMode = "newest";
let groupMode = "directory";
let ageFilter = "all";
let daysFilter = null;
let daysOp = "older";
let selectMode = false;
let bulkArmed = false;
let bulkBusy = false;
let jumpOpen = true;
const DENSITY_KEY = "agent-sessions-density";
const HOW_KEY = "agent-sessions-how";
const CHUNK = 120;
let density = "comfortable";
let recentLimit = CHUNK;
let showAllRecent = false;
let lastPickKey = "";
let drag = null;
let swallowClick = false;
let interactUntil = 0;
let toastTimer = 0;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function ago(iso) {
  if (!iso) return "";
  const s = (Date.now() - Date.parse(iso)) / 1000;
  if (!Number.isFinite(s) || s < 0) return "";
  if (s < 45) return "just now";
  if (s < 3600) return Math.floor(s / 60) + "m";
  if (s < 86400) return Math.floor(s / 3600) + "h";
  return Math.floor(s / 86400) + "d";
}

function painting() {
  if (renaming) return false;
  const sel = document.getSelection();
  if (!sel || sel.isCollapsed) return true;
  const app = document.getElementById("app");
  return !(sel.anchorNode && app.contains(sel.anchorNode));
}

function cliOf(row) {
  return CLIS.includes(row.cli) ? row.cli : "grok";
}

function keyOf(row) {
  return cliOf(row) + ":" + row.id;
}

let grokCorpusRev = "";
let grokCorpus = new Map();
let corpusLoading = false;
let corpusRetryAt = 0;

function matches(row, q) {
  if (!q) return true;
  const fields = [row.host, row.title, row.cwd, row.group, row.tty, row.terminal, row.id, row.last_turn, row.you_asked, row.recap, row.model, CLI_LABEL[cliOf(row)], cliOf(row)]
    .join("\n").toLowerCase();
  if (fields.includes(q)) return true;
  if (cliOf(row) !== "grok") return false;
  const body = grokCorpus.get(row.id);
  return Boolean(body && body.includes(q));
}

async function refreshGrokCorpus(rev) {
  if (corpusLoading || Date.now() < corpusRetryAt) return;
  corpusLoading = true;
  try {
    const res = await fetch("/api/grok-corpus", { cache: "no-store" });
    if (!res.ok) {
      corpusRetryAt = Date.now() + 30000;
      return;
    }
    const data = await res.json();
    const next = new Map();
    const texts = data.texts || {};
    for (const id of Object.keys(texts)) {
      if (texts[id]) next.set(id, String(texts[id]).toLowerCase());
    }
    grokCorpus = next;
    if (data.complete !== false) {
      grokCorpusRev = data.rev || rev;
      corpusRetryAt = 0;
    } else {
      corpusRetryAt = Date.now() + 30000;
    }
    if (lastData && !pauseLabel()) render(lastData);
  } catch (err) {
    // Title and ask search still work. Try the chat index again later.
    corpusRetryAt = Date.now() + 30000;
  } finally {
    corpusLoading = false;
  }
}

function hostOf(row) {
  return row.host || "this machine";
}

function machineKind(row) {
  const host = String(row.host || "").toLowerCase();
  const localHost = String(lastData && lastData.local_host || "").toLowerCase();
  if (row.local === true || (localHost && host === localHost)) return "desktop";
  if (host.includes("laptop") || (localHost && host && host !== localHost)) return "laptop";
  return "";
}

function onMachine(row) {
  if (machineFilter === "both") return true;
  return machineKind(row) === machineFilter;
}

function onCli(row) {
  return cliFilter.has(cliOf(row));
}

function visible(row) {
  return onMachine(row) && onCli(row);
}

function toolWord() {
  const on = CLIS.filter((cli) => cliFilter.has(cli));
  if (on.length === CLIS.length) return "";
  return on.map((cli) => CLI_LABEL[cli]).join(" + ");
}

function whereText(row) {
  const bits = [];
  if (machineKind(row) !== "desktop" && machineKind(row) !== "laptop") bits.push(hostOf(row));
  if (!row.alive) {
    bits.push(row.pid ? ("stale | pid " + row.pid) : "stale");
    return bits.join(" | ");
  }
  if (row.tty) bits.push(row.tty);
  if (row.ssh) bits.push("ssh");
  if (row.tmux) bits.push("tmux");
  if (row.zellij) bits.push("zellij");
  if (row.terminal) bits.push(row.terminal);
  if (row.pid) bits.push("pid " + row.pid);
  return bits.join(" | ");
}

function line(label, text) {
  const p = el("p", "line");
  p.append(el("span", "label", label), document.createTextNode(text));
  return p;
}

async function post(path, body) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || "request failed");
  return data;
}

function actions(row) {
  const box = el("div", "actions");
  if (renaming === keyOf(row)) {
    const form = el("form", "rename-form");
    const input = document.createElement("input");
    input.className = "rename";
    input.value = row.title || "";
    input.setAttribute("aria-label", "Session title");
    const save = el("button", "btn primary", "Save");
    save.type = "submit";
    const cancel = el("button", "btn", "Cancel");
    cancel.type = "button";
    cancel.addEventListener("click", () => { renaming = null; render(lastData); });
    form.append(input, save, cancel);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      try {
        await post("/api/rename", { id: row.id, host: row.host, cli: cliOf(row), title: input.value });
        renaming = null;
        note = "Renamed.";
        await tick(true);
      } catch (err) {
        note = err.message;
        render(lastData);
      }
    });
    box.append(form);
  } else if (cliOf(row) === "grok") {
    const ren = el("button", "btn", "Rename");
    ren.type = "button";
    ren.addEventListener("click", () => {
      renaming = keyOf(row);
      armedDelete = null;
      render(lastData);
      const field = document.querySelector(".rename");
      if (field) { field.focus(); field.select(); }
    });
    box.append(ren);
  }
  const del = el("button", "btn danger", armedDelete === keyOf(row) ? "Delete forever" : "Delete");
  del.type = "button";
  if (row.alive) {
    del.disabled = true;
    del.title = "Quit that session in its terminal before deleting.";
  }
  del.addEventListener("click", async () => {
    if (row.alive) return;
    if (armedDelete !== keyOf(row)) { armedDelete = keyOf(row); render(lastData); return; }
    try {
      await post("/api/delete", { id: row.id, host: row.host, cli: cliOf(row) });
      armedDelete = null;
      expanded.delete(keyOf(row));
      selected.delete(keyOf(row));
      note = "Deleted.";
      await tick(true);
    } catch (err) {
      armedDelete = null;
      note = err.message;
      render(lastData);
    }
  });
  box.append(del);
  if (row.alive) box.append(el("span", "fine", "Quit that terminal before delete."));
  return box;
}

function details(row) {
  const box = el("div", "detail");
  if (row.recap) box.append(line("Recap", row.recap));
  box.append(el("div", "id", row.id));
  const resume = el("div", "resume");
  resume.append(el("code", null, row.resume));
  const copy = el("button", "copy", "Copy resume");
  copy.type = "button";
  copy.addEventListener("click", async (event) => {
    event.stopPropagation();
    try {
      await navigator.clipboard.writeText(row.resume);
      copy.textContent = "copied";
    } catch (err) {
      copy.textContent = "select the command";
    }
    setTimeout(() => { copy.textContent = "Copy resume"; }, 1200);
  });
  resume.append(copy);
  box.append(resume);
  return box;
}

function toggle(id) {
  if (expanded.has(id)) expanded.delete(id);
  else expanded.add(id);
  if (lastData) render(lastData);
}

function card(row, isOpen) {
  const classes = ["card"];
  if (row.alive) classes.push("live");
  else if (isOpen) classes.push("stale");
  if (!row.alive && selected.has(keyOf(row))) classes.push("selected");
  if (expanded.has(keyOf(row))) classes.push("open-detail");
  const art = el("article", classes.join(" "));
  art.tabIndex = 0;
  art.dataset.key = keyOf(row);
  art.dataset.resume = row.resume || "";
  art.dataset.closed = row.alive ? "0" : "1";
  const head = el("button", "head");
  head.type = "button";
  const top = el("div", "where");
  const place = el("span", "place");
  place.append(el("span", "dot"), el("span", "badge cli-" + cliOf(row), CLI_LABEL[cliOf(row)]));
  const kind = machineKind(row);
  if (kind === "desktop" || kind === "laptop") place.append(el("span", "pill host-" + kind, kind));
  if (isOpen) place.append(el("span", "where-bits", whereText(row)));
  else place.append(el("span", "title", row.title || "Untitled session"));
  const when = isOpen ? (row.opened_at ? "open " + ago(row.opened_at) : "") : ago(row.updated_at);
  top.append(place, el("time", null, when));
  head.append(top);
  if (isOpen && row.cwd) head.append(el("div", "cwd", hostOf(row) + " | " + row.cwd));
  else if (row.group && row.cwd) head.append(el("div", "cwd", row.cwd));
  if (isOpen) head.append(el("div", "title", row.title || "Untitled session"));
  head.addEventListener("click", (event) => {
    if (swallowClick) {
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    if (!row.alive && (event.shiftKey || event.ctrlKey || event.altKey || event.metaKey || (selectMode && pointInGutter(event, art)))) {
      event.preventDefault();
      event.stopPropagation();
      applyPick(keyOf(row), event.shiftKey);
      return;
    }
    toggle(keyOf(row));
  });
  const rowline = el("div", "card-row");
  if (!row.alive) {
    const gutter = el("span", "pick-gutter");
    const pick = document.createElement("input");
    pick.type = "checkbox";
    pick.className = "pick";
    pick.checked = selected.has(keyOf(row));
    pick.setAttribute("aria-label", "Select " + (row.title || "session"));
    pick.addEventListener("click", (event) => {
      event.stopPropagation();
      event.preventDefault();
      if (swallowClick) return;
      applyPick(keyOf(row), event.shiftKey);
    });
    gutter.addEventListener("click", (event) => {
      if (event.target === pick) return;
      event.stopPropagation();
      event.preventDefault();
      if (swallowClick) return;
      applyPick(keyOf(row), event.shiftKey);
    });
    gutter.append(pick);
    rowline.append(gutter);
  }
  rowline.append(head);
  art.append(rowline);
  function onCardPointerDown(event) {
    if (!shouldStartDrag(event, art)) return;
    beginDrag(event, keyOf(row));
  }
  art.addEventListener("pointerdown", onCardPointerDown);
  art.addEventListener("mousedown", onCardPointerDown);
  art.addEventListener("pointerenter", () => {
    if (!drag || !drag.painting || row.alive) return;
    drag.lastKey = keyOf(row);
    paintDrag(keyOf(row));
  });
  art.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && event.target === art) {
      event.preventDefault();
      toggle(keyOf(row));
    }
  });
  const body = el("div", "card-body");
  if (row.you_asked) body.append(line("You", row.you_asked));
  if (row.last_turn) body.append(line("Last", row.last_turn));
  const bits = [row.model, row.effort, row.stats || (row.messages ? row.messages + " msgs" : "")].filter(Boolean);
  if (bits.length) body.append(el("div", "meta", bits.join(" | ")));
  if (row.note) body.append(el("div", "note", row.note));
  if (isOpen && !row.alive) body.append(el("div", "note", "That process is gone. The session is not actually open."));
  if (expanded.has(keyOf(row))) body.append(details(row));
  if (body.childNodes.length) art.append(body);
  art.append(actions(row));
  return art;
}

const DAY = 86400000;

function stamp(row) {
  const t = Date.parse(row.updated_at || row.opened_at || "");
  return Number.isFinite(t) ? t : 0;
}

function volume(row) {
  const n = Number(row.messages);
  if (Number.isFinite(n) && n > 0) return n;
  const match = String(row.stats || "").match(/([0-9]+)/);
  return match ? Number(match[1]) : 0;
}

function parseDays(raw) {
  if (raw == null || raw === "") return null;
  const n = Number(raw);
  if (!Number.isFinite(n) || n < 0 || n > 3650) return null;
  return Math.floor(n);
}

function daysPhrase() {
  const op = daysOp === "newer" ? "<=" : ">=";
  return op + " " + daysFilter + "d old";
}

function passesAge(row) {
  if (daysFilter != null) {
    const stamped = stamp(row);
    if (!stamped) return daysOp !== "newer";
    const ageMs = Date.now() - stamped;
    const limit = daysFilter * DAY;
    if (daysOp === "newer") return ageMs <= limit;
    return ageMs >= limit;
  }
  if (ageFilter === "all") return true;
  const t = stamp(row);
  if (!t) return ageFilter === "old";
  const age = Date.now() - t;
  if (ageFilter === "today") {
    const start = new Date();
    start.setHours(0, 0, 0, 0);
    return t >= start.getTime();
  }
  if (ageFilter === "7d") return age <= 7 * DAY;
  if (ageFilter === "30d") return age <= 30 * DAY;
  if (ageFilter === "old") return age > 30 * DAY;
  return true;
}

function olderThan(row, days) {
  const t = stamp(row);
  return Boolean(t) && Date.now() - t > days * DAY;
}

function isSmallOrUntitled(row) {
  const title = String(row.title || "").trim().toLowerCase();
  if (!title || title === "untitled" || title === "untitled session") return true;
  return volume(row) <= 1;
}

function sortRows(rows) {
  const copy = rows.slice();
  copy.sort((a, b) => {
    if (sortMode === "oldest") return stamp(a) - stamp(b);
    if (sortMode === "messages") return volume(b) - volume(a) || stamp(b) - stamp(a);
    if (sortMode === "title") return (a.title || "").localeCompare(b.title || "", undefined, { sensitivity: "base" }) || stamp(b) - stamp(a);
    return stamp(b) - stamp(a);
  });
  return copy;
}

function currentQuery() {
  return document.getElementById("q").value.trim().toLowerCase();
}

function groupPath(row) {
  return row.group || row.cwd || "(unknown directory)";
}

function groupKey(row) {
  return hostOf(row) + " | " + groupPath(row);
}

function seedConsolidated(section, rows) {
  if (section !== "recent") return;
  for (const row of rows) {
    if (!row.group) continue;
    const id = collapseId(section, groupKey(row));
    if (seededGroups.has(id)) continue;
    seededGroups.add(id);
    collapsedGroups.add(id);
  }
}

function collapseId(section, key) {
  return section + "||" + key;
}

function groupDomId(section, key) {
  let h = 2166136261;
  const text = section + "||" + key;
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return "g-" + section + "-" + (h >>> 0).toString(36);
}

function emptyMessage(pool, kind) {
  const tools = toolWord();
  const which = tools ? tools + " " : "";
  if (pool.length) return "Nothing matches.";
  if (daysFilter != null) return "Nothing " + daysPhrase() + ".";
  if (ageFilter !== "all") return "Nothing in this age.";
  if (machineFilter === "desktop") return kind === "open" ? "No desktop " + which + "session is open." : "No recent desktop " + which + "sessions.";
  if (machineFilter === "laptop") return kind === "open" ? "No laptop " + which + "session is open." : "No recent laptop " + which + "sessions.";
  return kind === "open" ? "No " + (which || "") + "session is open." : "No recent " + (which || "") + "sessions.";
}

function paintMeta(data) {
  const openPool = (data.open || []).filter((row) => visible(row) && passesAge(row));
  const recentPool = (data.recent || []).filter((row) => visible(row) && passesAge(row));
  const nOpen = openPool.filter((row) => row.alive).length;
  const hosts = (data.hosts || []).join(" + ") || "this machine";
  const where = machineFilter === "both" ? hosts : machineFilter;
  const tools = toolWord() || "Grok + Codex + Agy";
  const ageLabels = { all: "", today: "today", "7d": "7d", "30d": "30d", old: ">30d" };
  const ageText = daysFilter != null ? daysPhrase() : (ageLabels[ageFilter] || "");
  const ageBit = ageText ? " / " + ageText : "";
  const scope = tools + " / " + where + ageBit;
  document.getElementById("meta").textContent = nOpen + " open | " + recentPool.length + " recent | " + selected.size + " selected | " + scope;
  const openNode = document.getElementById("stat-open");
  const recentNode = document.getElementById("stat-recent");
  const selectedNode = document.getElementById("stat-selected");
  const scopeNode = document.getElementById("stat-scope");
  if (openNode) openNode.textContent = String(nOpen);
  if (recentNode) recentNode.textContent = String(recentPool.length);
  if (selectedNode) selectedNode.textContent = String(selected.size);
  if (scopeNode) scopeNode.textContent = scope;
}

function renderRows(parent, rows, isOpen, section, universe) {
  const full = universe || rows;
  if (groupMode !== "directory") {
    for (const row of rows) parent.append(card(row, isOpen));
    return;
  }
  const show = new Set(rows);
  const groups = new Map();
  const order = [];
  for (const row of full) {
    const key = groupKey(row);
    if (!groups.has(key)) {
      groups.set(key, []);
      order.push(key);
    }
    groups.get(key).push(row);
  }
  for (const key of order) {
    const items = groups.get(key);
    const visibleItems = items.filter((row) => show.has(row));
    if (!visibleItems.length) continue;
    const wrap = el("div", "dir-group");
    wrap.id = groupDomId(section, key);
    const id = collapseId(section, key);
    const collapsed = collapsedGroups.has(id);
    const bar = el("div", "group-bar");
    const selectable = items.filter((row) => !row.alive);
    const picked = selectable.filter((row) => selected.has(keyOf(row))).length;
    const box = document.createElement("input");
    box.type = "checkbox";
    box.className = "pick group-pick";
    box.disabled = selectable.length === 0;
    box.checked = selectable.length > 0 && picked === selectable.length;
    box.indeterminate = picked > 0 && picked < selectable.length;
    box.setAttribute("aria-label", "Select all in group");
    box.title = "Select all in group";
    box.addEventListener("click", (event) => {
      event.stopPropagation();
      event.preventDefault();
      if (bulkBusy || !selectable.length) return;
      const turnOn = picked !== selectable.length;
      for (const row of selectable) {
        if (turnOn) selected.add(keyOf(row));
        else selected.delete(keyOf(row));
      }
      bulkArmed = false;
      if (turnOn && selectable.length) selectMode = true;
      lastPickKey = selectable.length ? keyOf(selectable[selectable.length - 1]) : lastPickKey;
      if (lastData) render(lastData);
    });
    const head = el("button", "group-head");
    head.type = "button";
    head.setAttribute("aria-expanded", String(!collapsed));
    head.append(el("span", "chev", collapsed ? "+" : "-"));
    head.append(el("span", "group-label", key));
    head.append(el("span", "badge", String(items.length)));
    if (visibleItems.length !== items.length) {
      head.title = visibleItems.length + " shown | " + items.length + " in this project";
    }
    head.addEventListener("click", () => {
      if (collapsedGroups.has(id)) collapsedGroups.delete(id);
      else collapsedGroups.add(id);
      if (lastData) render(lastData);
    });
    bar.append(box, head);
    wrap.append(bar);
    if (!collapsed) {
      for (const row of visibleItems) wrap.append(card(row, isOpen));
    }
    parent.append(wrap);
  }
}

function sessionCards() {
  return [...document.querySelectorAll("#app article.card")];
}

function focusedCard() {
  const node = document.activeElement;
  if (!node || !node.closest) return null;
  return node.closest("article.card");
}

function paintJump(openRows, recentRows) {
  document.getElementById("count-open").textContent = String(openRows.length);
  document.getElementById("count-recent").textContent = String(recentRows.length);
  const list = document.getElementById("jump-list");
  list.replaceChildren();
  const counts = new Map();
  for (const row of openRows.concat(recentRows)) {
    const key = groupKey(row);
    counts.set(key, (counts.get(key) || 0) + 1);
  }
  const keys = [...counts.keys()].sort((a, b) => a.localeCompare(b));
  if (!keys.length) {
    list.append(el("span", "fine", "No projects in this view."));
    return;
  }
  for (const key of keys) {
    const btn = el("button", "btn jump-chip");
    btn.type = "button";
    const short = key.length > 72 ? key.slice(0, 71) + "..." : key;
    btn.append(el("span", "jump-name", short));
    btn.append(el("span", "badge", String(counts.get(key))));
    btn.title = key;
    btn.addEventListener("click", () => jumpGroup(key));
    list.append(btn);
  }
}

function recentWindow(total) {
  if (showAllRecent) return total;
  return Math.min(recentLimit, total);
}

function render(data) {
  const restore = focusedCard() ? focusedCard().dataset.key : "";
  const q = currentQuery();
  const app = document.getElementById("app");
  app.replaceChildren();
  paintMeta(data);

  const openPool = (data.open || []).filter((row) => visible(row) && passesAge(row));
  const openRows = sortRows(openPool.filter((row) => matches(row, q)));
  const openSec = el("section");
  openSec.id = "open-now";
  openSec.append(el("h2", null, "Open now | " + openRows.length));
  if (!openRows.length) openSec.append(el("p", "empty", emptyMessage(openPool, "open")));
  else renderRows(openSec, openRows, true, "open", openRows);
  app.append(openSec);

  const recentPool = (data.recent || []).filter((row) => visible(row) && passesAge(row));
  const recentRows = sortRows(recentPool.filter((row) => matches(row, q)));
  const shownCount = recentWindow(recentRows.length);
  const shown = recentRows.slice(0, shownCount);
  seedConsolidated("recent", recentRows);
  const recentSec = el("section");
  recentSec.id = "recent";
  recentSec.append(el("h2", null, "Recent | " + recentRows.length));
  if (!recentRows.length) recentSec.append(el("p", "empty", emptyMessage(recentPool, "recent")));
  else renderRows(recentSec, shown, false, "recent", recentRows);
  if (shown.length < recentRows.length) {
    const more = el("div", "more-row");
    const left = recentRows.length - shown.length;
    const step = Math.min(CHUNK, left);
    more.append(el("span", "fine", "Showing " + shown.length + " of " + recentRows.length));
    const showMore = el("button", "btn", "Show " + step + " more");
    showMore.type = "button";
    showMore.addEventListener("click", () => {
      recentLimit = shown.length + CHUNK;
      showAllRecent = false;
      if (lastData) render(lastData);
    });
    const showAll = el("button", "btn", "Show all");
    showAll.type = "button";
    showAll.addEventListener("click", () => {
      showAllRecent = true;
      if (lastData) render(lastData);
    });
    more.append(showMore, showAll);
    recentSec.append(more);
  }
  app.append(recentSec);

  paintJump(openRows, recentRows);
  updateBulk();
  updateLivePill();
  if (restore) {
    const again = sessionCards().find((node) => node.dataset.key === restore);
    if (again) again.focus({ preventScroll: true });
  }
}

function jumpGroup(key) {
  if (groupMode !== "directory") groupMode = "directory";
  collapsedGroups.delete(collapseId("open", key));
  collapsedGroups.delete(collapseId("recent", key));
  syncViewState();
  if (lastData) {
    const q = currentQuery();
    const recentRows = sortRows((lastData.recent || []).filter((row) => visible(row) && passesAge(row) && matches(row, q)));
    let last = -1;
    recentRows.forEach((row, index) => {
      if (groupKey(row) === key) last = index;
    });
    if (last >= 0 && !showAllRecent && last >= recentLimit) recentLimit = last + 1;
    render(lastData);
  }
  const node = document.getElementById(groupDomId("recent", key)) || document.getElementById(groupDomId("open", key));
  if (node) {
    node.scrollIntoView({ behavior: "smooth", block: "start" });
    return;
  }
  const cwd = key.split(" | ").slice(1).join(" | ");
  const field = document.getElementById("q");
  if (cwd && cwd !== "(unknown directory)" && field.value !== cwd) {
    field.value = cwd;
    resetRecentWindow();
    syncViewState();
    if (lastData) render(lastData);
    const again = document.getElementById(groupDomId("recent", key)) || document.getElementById(groupDomId("open", key));
    if (again) again.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

function pauseLabel() {
  if (drag || bulkBusy || selected.size > 0 || selectMode) return "Paused while selecting";
  if (renaming) return "Paused";
  const active = document.activeElement;
  if (isTyping(active) && active.id !== "q") return "Paused";
  if (Date.now() < interactUntil) return "Paused";
  return "";
}

function updateLivePill() {
  const pill = document.getElementById("live-pill");
  if (!pill) return;
  const label = pauseLabel();
  pill.textContent = label || "Live";
  pill.classList.toggle("on", !label);
  pill.classList.toggle("paused", Boolean(label));
}

function setBanner(text, isError) {
  const banner = document.getElementById("note");
  if (!banner) return;
  banner.textContent = text || "";
  banner.classList.toggle("error", Boolean(isError && text));
}

function showToast(text) {
  note = text;
  setBanner(text, false);
  const toast = document.getElementById("toast");
  if (!toast) return;
  toast.hidden = false;
  toast.textContent = text;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 4500);
}

function applyHomeLink(data) {
  const link = document.getElementById("home-link");
  if (!link) return;
  const url = typeof data.home_url === "string" ? data.home_url.trim() : "";
  const valid = /^(https?:\/\/|\/)/i.test(url) && !url.startsWith("//");
  link.setAttribute("href", valid ? url : "/");
  link.hidden = !valid;
}

async function tick(force) {
  const manual = force === true;
  try {
    const res = await fetch("/api/sessions", { cache: "no-store" });
    const data = await res.json();
    lastData = data;
    if (data.grok_search_rev && data.grok_search_rev !== grokCorpusRev) refreshGrokCorpus(data.grok_search_rev);
    applyHomeLink(data);
    const toast = document.getElementById("toast");
    if (toast && !toast.hidden && note) setBanner(note, false);
    else setBanner(note || data.peers_error || "", !note && Boolean(data.peers_error));
    if (manual || (painting() && !pauseLabel())) render(data);
    else updateLivePill();
  } catch (err) {
    document.getElementById("meta").textContent = "refresh failed";
    const scopeNode = document.getElementById("stat-scope");
    if (scopeNode) scopeNode.textContent = "refresh failed";
    setBanner("Could not refresh sessions.", true);
    const app = document.getElementById("app");
    if (app && !lastData) app.replaceChildren(el("p", "empty", "Could not load sessions. Refresh to try again."));
  }
}

function applyMachineButtons() {
  document.querySelectorAll("[data-machine]").forEach((btn) => {
    const on = btn.dataset.machine === machineFilter;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-pressed", String(on));
  });
}

function chooseMachine(next) {
  if (next !== "desktop" && next !== "laptop" && next !== "both") next = "both";
  machineFilter = next;
  try { localStorage.setItem(MACHINE_KEY, next); } catch (e) {}
  const url = new URL(location.href);
  if (next === "both") url.searchParams.delete("machine");
  else url.searchParams.set("machine", next);
  history.replaceState(null, "", url);
  applyMachineButtons();
  resetRecentWindow();
  if (lastData) render(lastData);
}

function initialMachine() {
  const fromUrl = new URLSearchParams(location.search).get("machine");
  if (fromUrl === "desktop" || fromUrl === "laptop" || fromUrl === "both") return fromUrl;
  try {
    const saved = localStorage.getItem(MACHINE_KEY);
    if (saved === "desktop" || saved === "laptop" || saved === "both") return saved;
  } catch (e) {}
  return "both";
}

function parseClis(raw) {
  if (!raw) return null;
  const parts = raw.split(",").map((item) => item.trim().toLowerCase()).filter((item) => CLIS.includes(item));
  return parts.length ? new Set(parts) : null;
}

function initialClis() {
  const fromUrl = parseClis(new URLSearchParams(location.search).get("cli"));
  if (fromUrl) return fromUrl;
  try {
    const saved = parseClis(localStorage.getItem(CLI_KEY));
    if (saved) return saved;
  } catch (e) {}
  return new Set(CLIS);
}

function applyCliButtons() {
  document.querySelectorAll("[data-cli]").forEach((btn) => {
    const on = cliFilter.has(btn.dataset.cli);
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-pressed", String(on));
  });
}

function chooseCli(cli) {
  if (!CLIS.includes(cli)) return;
  const next = new Set(cliFilter);
  if (next.has(cli)) {
    if (next.size === 1) return;
    next.delete(cli);
  } else {
    next.add(cli);
  }
  cliFilter = next;
  try { localStorage.setItem(CLI_KEY, CLIS.filter((item) => cliFilter.has(item)).join(",")); } catch (e) {}
  const url = new URL(location.href);
  if (cliFilter.size === CLIS.length) url.searchParams.delete("cli");
  else url.searchParams.set("cli", CLIS.filter((item) => cliFilter.has(item)).join(","));
  history.replaceState(null, "", url);
  applyCliButtons();
  resetRecentWindow();
  if (lastData) render(lastData);
}

function storedView() {
  try {
    const raw = JSON.parse(localStorage.getItem(VIEW_KEY) || "{}");
    return raw && typeof raw === "object" ? raw : {};
  } catch (e) {
    return {};
  }
}

function initialView() {
  const params = new URLSearchParams(location.search);
  const saved = storedView();
  const sort = params.get("sort") || saved.sort || "newest";
  const group = params.get("group") || saved.group || "directory";
  let age = params.get("age") || saved.age || "all";
  if (!AGES.includes(age)) age = "all";
  const q = params.has("q") ? (params.get("q") || "") : (saved.q || "");
  let days = null;
  if (params.has("days")) days = parseDays(params.get("days"));
  else if (!params.has("age")) days = parseDays(saved.days);
  if (params.has("age") && !params.has("days")) days = null;
  if (days != null) age = "all";
  const opRaw = params.get("daysOp") || saved.daysOp || "older";
  return {
    sort: SORTS.includes(sort) ? sort : "newest",
    group: GROUPS.includes(group) ? group : "directory",
    age: age,
    q: q,
    days: days,
    daysOp: opRaw === "newer" ? "newer" : "older",
  };
}

function syncViewState() {
  const q = document.getElementById("q").value;
  try {
    localStorage.setItem(VIEW_KEY, JSON.stringify({
      sort: sortMode,
      group: groupMode,
      age: ageFilter,
      q: q,
      days: daysFilter,
      daysOp: daysOp,
    }));
  } catch (e) {}
  const url = new URL(location.href);
  function put(name, value, fallback) {
    if (!value || value === fallback) url.searchParams.delete(name);
    else url.searchParams.set(name, value);
  }
  put("sort", sortMode, "newest");
  put("group", groupMode, "directory");
  put("age", ageFilter, "all");
  put("q", q, "");
  if (daysFilter == null) {
    url.searchParams.delete("days");
    url.searchParams.delete("daysOp");
  } else {
    url.searchParams.set("days", String(daysFilter));
    url.searchParams.set("daysOp", daysOp);
  }
  history.replaceState(null, "", url);
}

function applyViewControls() {
  document.getElementById("sort").value = sortMode;
  document.getElementById("age").value = ageFilter;
  const daysOpInput = document.getElementById("days-op");
  const daysInput = document.getElementById("days-old");
  if (daysOpInput) daysOpInput.value = daysOp === "newer" ? "newer" : "older";
  if (daysInput && document.activeElement !== daysInput) {
    daysInput.value = daysFilter == null ? "" : String(daysFilter);
  }
  document.querySelectorAll("[data-group]").forEach((btn) => {
    const on = btn.dataset.group === groupMode;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-pressed", String(on));
  });
  const selectBtn = document.getElementById("select-mode");
  selectBtn.classList.toggle("on", selectMode);
  selectBtn.setAttribute("aria-pressed", String(selectMode));
  selectBtn.textContent = selectMode ? "Done" : "Select";
  document.getElementById("expand-all").disabled = groupMode !== "directory";
  document.getElementById("collapse-all").disabled = groupMode !== "directory";
  document.getElementById("jump-list").hidden = !jumpOpen;
  document.getElementById("jump-toggle").setAttribute("aria-expanded", String(jumpOpen));
  applyDensityButtons();
}

function selectionSummary() {
  const counts = { grok: 0, codex: 0, agy: 0 };
  const seen = new Set();
  for (const row of allRows()) {
    const key = keyOf(row);
    if (!selected.has(key) || seen.has(key)) continue;
    seen.add(key);
    counts[cliOf(row)] += 1;
  }
  const parts = [selected.size + " selected"];
  for (const cli of CLIS) {
    if (counts[cli]) parts.push(counts[cli] + " " + CLI_LABEL[cli]);
  }
  return parts.join(" | ");
}

function updateBulk() {
  const n = selected.size;
  const bar = document.getElementById("bulk");
  bar.hidden = !(n > 0 || selectMode);
  document.body.classList.toggle("bulk-on", !bar.hidden);
  bar.setAttribute("aria-busy", bulkBusy ? "true" : "false");
  document.getElementById("bulk-count").textContent = selectionSummary();
  const statSel = document.getElementById("stat-selected");
  if (statSel) statSel.textContent = String(n);
  const del = document.getElementById("bulk-delete");
  if (bulkBusy) del.textContent = "Deleting " + n + "...";
  else del.textContent = bulkArmed ? ("Confirm delete " + n + " forever") : ("Delete " + n + " selected");
  del.disabled = n === 0 || bulkBusy;
  document.getElementById("bulk-cancel").hidden = !bulkArmed || bulkBusy;
  document.querySelectorAll("#bulk .btn").forEach((btn) => {
    if (btn === del) return;
    if (btn.id === "bulk-cancel") return;
    btn.disabled = bulkBusy || ((btn.id === "bulk-copy") && n === 0);
  });
  applyViewControls();
  updateLivePill();
}

function allRows() {
  if (!lastData) return [];
  return (lastData.open || []).concat(lastData.recent || []);
}

function resetRecentWindow() {
  recentLimit = CHUNK;
  showAllRecent = false;
}

function filteredRows() {
  if (!lastData) return [];
  const q = currentQuery();
  const openRows = sortRows((lastData.open || []).filter((row) => visible(row) && passesAge(row) && matches(row, q)));
  const recentRows = sortRows((lastData.recent || []).filter((row) => visible(row) && passesAge(row) && matches(row, q)));
  return openRows.concat(recentRows);
}

function closedCardKeys() {
  return sessionCards().filter((node) => node.dataset.closed === "1").map((node) => node.dataset.key);
}

function pointInGutter(event, art) {
  const gutter = art.querySelector(".pick-gutter");
  if (!gutter) return false;
  const rect = gutter.getBoundingClientRect();
  return event.clientX >= rect.left - 4 && event.clientX <= rect.right + 12
    && event.clientY >= rect.top - 4 && event.clientY <= rect.bottom + 4;
}

function shouldStartDrag(event, art) {
  if (bulkBusy || !art || art.dataset.closed !== "1") return false;
  if (event.button != null && event.button !== 0) return false;
  const target = event.target;
  if (!target || !target.closest) return false;
  if (target.closest(".actions, form, .group-pick")) return false;
  if (target.closest(".pick-gutter")) return true;
  const mod = event.shiftKey || event.ctrlKey || event.altKey || event.metaKey;
  if (mod && target.closest("article.card") === art) return true;
  if (selectMode && pointInGutter(event, art)) return true;
  return false;
}

function beginDrag(event, key) {
  if (drag) return;
  drag = {
    pointerId: event.pointerId,
    startKey: key,
    targetOn: !selected.has(key),
    x: event.clientX,
    y: event.clientY,
    painting: false,
    snapshot: null,
    lastKey: key,
  };
  const app = document.getElementById("app");
  if (app) app.classList.add("drag-selecting");
}

function cardAtPoint(x, y) {
  const hit = document.elementFromPoint(x, y);
  const direct = hit && hit.closest ? hit.closest("article.card") : null;
  if (direct && direct.dataset.closed === "1") return direct;
  const nodes = sessionCards().filter((node) => node.dataset.closed === "1");
  for (const node of nodes) {
    const rect = node.getBoundingClientRect();
    if (y >= rect.top && y <= rect.bottom) return node;
  }
  return null;
}

function syncPickDom() {
  for (const node of sessionCards()) {
    if (node.dataset.closed !== "1") continue;
    const on = selected.has(node.dataset.key);
    node.classList.toggle("selected", on);
    const pick = node.querySelector(".card-row .pick");
    if (pick) pick.checked = on;
  }
  document.querySelectorAll(".dir-group").forEach((wrap) => {
    const picks = [...wrap.querySelectorAll("article.card .pick")];
    const box = wrap.querySelector(".group-pick");
    if (!box || !picks.length) return;
    const on = picks.filter((pick) => pick.checked).length;
    box.checked = on === picks.length;
    box.indeterminate = on > 0 && on < picks.length;
  });
}

function paintDrag(currentKey) {
  if (!drag) return;
  const order = closedCardKeys();
  if (!drag.snapshot) {
    drag.snapshot = new Map();
    for (const item of order) drag.snapshot.set(item, selected.has(item));
    if (!drag.snapshot.has(drag.startKey)) drag.snapshot.set(drag.startKey, selected.has(drag.startKey));
  }
  const a = order.indexOf(drag.startKey);
  let b = order.indexOf(currentKey);
  if (a < 0) return;
  if (b < 0) b = a;
  const lo = Math.min(a, b);
  const hi = Math.max(a, b);
  const range = new Set();
  for (let i = lo; i <= hi; i++) range.add(order[i]);
  for (const [item, was] of drag.snapshot) {
    const on = range.has(item) ? drag.targetOn : was;
    if (on) selected.add(item);
    else selected.delete(item);
  }
  lastPickKey = order[b] || drag.startKey;
  bulkArmed = false;
  if (drag.targetOn || selected.size) selectMode = true;
  syncPickDom();
  if (lastData) paintMeta(lastData);
  updateBulk();
}

function dragPointerMove(event) {
  if (!drag) return;
  if (drag.pointerId != null && event.pointerId != null && event.pointerId !== drag.pointerId) return;
  const dx = event.clientX - drag.x;
  const dy = event.clientY - drag.y;
  if (!drag.painting) {
    if (dx * dx + dy * dy < 9) return;
    drag.painting = true;
  }
  const hit = cardAtPoint(event.clientX, event.clientY);
  const current = hit ? hit.dataset.key : drag.lastKey;
  drag.lastKey = current;
  paintDrag(current);
  if (event.cancelable) event.preventDefault();
}

function endDrag() {
  if (!drag) return;
  const painting = drag.painting;
  drag = null;
  const app = document.getElementById("app");
  if (app) app.classList.remove("drag-selecting");
  if (painting) {
    swallowClick = true;
    setTimeout(() => { swallowClick = false; }, 0);
  }
}

function finishSelect() {
  if (bulkBusy) return;
  selectMode = true;
  bulkArmed = false;
  updateBulk();
  if (lastData) render(lastData);
}

function selectMatching(pred) {
  const rows = filteredRows().filter((row) => !row.alive && pred(row));
  for (const row of rows) selected.add(keyOf(row));
  if (rows.length) lastPickKey = keyOf(rows[rows.length - 1]);
  finishSelect();
}

function selectVisible() {
  selectMatching(() => true);
}

function selectOlder(days) {
  selectMatching((row) => olderThan(row, days));
}

function selectSmall() {
  selectMatching(isSmallOrUntitled);
}

function invertSelection() {
  for (const row of filteredRows()) {
    if (row.alive) continue;
    const key = keyOf(row);
    if (selected.has(key)) selected.delete(key);
    else selected.add(key);
  }
  finishSelect();
}

function applyPick(key, shift) {
  if (bulkBusy) return;
  const order = closedCardKeys();
  if (!order.includes(key)) return;
  const turningOn = !selected.has(key);
  const keys = new Set([key]);
  if (shift && lastPickKey && order.includes(lastPickKey)) {
    const a = order.indexOf(lastPickKey);
    const b = order.indexOf(key);
    const lo = Math.min(a, b);
    const hi = Math.max(a, b);
    for (let i = lo; i <= hi; i++) keys.add(order[i]);
  }
  for (const item of keys) {
    if (turningOn) selected.add(item);
    else selected.delete(item);
  }
  lastPickKey = key;
  bulkArmed = false;
  if (turningOn || selected.size) selectMode = true;
  if (lastData) render(lastData);
}

function toggleFocusedSelection() {
  const cardNode = focusedCard();
  if (!cardNode || cardNode.dataset.closed !== "1") return;
  applyPick(cardNode.dataset.key, false);
}

function clearSelection() {
  selected.clear();
  bulkArmed = false;
  lastPickKey = "";
  updateBulk();
  if (lastData) render(lastData);
}

function itemKey(item) {
  const cli = CLIS.includes(item.cli) ? item.cli : "grok";
  return cli + ":" + item.id;
}

async function runBulkDelete() {
  const items = [];
  const seen = new Set();
  for (const row of filteredRows().concat(allRows())) {
    const key = keyOf(row);
    if (row.alive || !selected.has(key) || seen.has(key)) continue;
    seen.add(key);
    items.push({ id: row.id, host: row.host, cli: cliOf(row) });
  }
  if (!items.length) return;
  let deleted = 0;
  let failed = 0;
  let last = lastData;
  const size = 80;
  try {
    for (let i = 0; i < items.length; i += size) {
      const part = items.slice(i, i + size);
      const del = document.getElementById("bulk-delete");
      if (del) del.textContent = "Deleting " + Math.min(i + part.length, items.length) + " / " + items.length + "...";
      const data = await post("/api/delete-bulk", { items: part });
      deleted += Number(data.deleted) || 0;
      const failedItems = data.failed || [];
      failed += failedItems.length;
      const failedKeys = new Set(failedItems.map(itemKey));
      for (const item of part) {
        if (failedKeys.has(itemKey(item))) continue;
        const key = itemKey(item);
        expanded.delete(key);
        selected.delete(key);
      }
      last = data;
    }
  } catch (err) {
    bulkArmed = false;
    if (last) lastData = last;
    const detail = err && err.message ? " | " + err.message : "";
    showToast("Deleted " + deleted + " | " + failed + " failed" + detail);
    if (lastData) render(lastData);
    return;
  }
  bulkArmed = false;
  if (!selected.size) selectMode = false;
  lastData = last;
  showToast("Deleted " + deleted + " | " + failed + " failed");
  render(last);
}

async function copySelectedResumes() {
  const lines = [];
  const seen = new Set();
  for (const row of filteredRows().concat(allRows())) {
    const key = keyOf(row);
    if (!selected.has(key) || seen.has(key)) continue;
    seen.add(key);
    if (row.resume) lines.push(row.resume);
  }
  if (!lines.length) {
    showToast("No resume commands.");
    return;
  }
  try {
    await navigator.clipboard.writeText(lines.join("\n"));
    showToast("Copied " + lines.length + " resume commands.");
  } catch (err) {
    showToast("Could not copy.");
  }
}

function clearTransient() {
  if (bulkBusy) return;
  const field = document.getElementById("q");
  if (field.value) field.value = "";
  selected.clear();
  renaming = null;
  armedDelete = null;
  bulkArmed = false;
  selectMode = false;
  syncViewState();
  updateBulk();
  if (lastData) render(lastData);
}

function isTyping(node) {
  if (!node || !node.tagName) return false;
  const tag = node.tagName;
  if (tag === "TEXTAREA" || tag === "SELECT") return true;
  if (tag === "INPUT") {
    const type = (node.type || "text").toLowerCase();
    return type !== "checkbox" && type !== "button" && type !== "radio" && type !== "submit";
  }
  return Boolean(node.isContentEditable);
}

function moveFocus(delta) {
  const cards = sessionCards();
  if (!cards.length) return;
  const current = focusedCard();
  let idx = cards.indexOf(current);
  if (idx < 0) idx = delta > 0 ? -1 : 0;
  idx = Math.max(0, Math.min(cards.length - 1, idx + delta));
  cards[idx].focus();
  cards[idx].scrollIntoView({ block: "nearest" });
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    showToast("Copied resume command.");
  } catch (err) {
    showToast("Could not copy.");
  }
}

function initialDensity() {
  const fromUrl = new URLSearchParams(location.search).get("density");
  if (fromUrl === "compact" || fromUrl === "comfortable") return fromUrl;
  try {
    const saved = localStorage.getItem(DENSITY_KEY);
    if (saved === "compact" || saved === "comfortable") return saved;
  } catch (e) {}
  return "comfortable";
}

function applyDensityButtons() {
  document.querySelectorAll("button[data-density]").forEach((btn) => {
    const on = btn.dataset.density === density;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-pressed", String(on));
  });
}

function chooseDensity(next) {
  density = next === "compact" ? "compact" : "comfortable";
  if (density === "compact") document.documentElement.dataset.density = "compact";
  else delete document.documentElement.dataset.density;
  try { localStorage.setItem(DENSITY_KEY, density); } catch (e) {}
  const url = new URL(location.href);
  if (density === "comfortable") url.searchParams.delete("density");
  else url.searchParams.set("density", density);
  history.replaceState(null, "", url);
  applyDensityButtons();
}

const view = initialView();
sortMode = view.sort;
groupMode = view.group;
ageFilter = view.age;
daysFilter = view.days;
daysOp = view.daysOp;
document.getElementById("q").value = view.q;
document.getElementById("q").addEventListener("input", () => {
  resetRecentWindow();
  syncViewState();
  if (lastData) render(lastData);
});
machineFilter = initialMachine();
cliFilter = initialClis();
chooseDensity(initialDensity());
applyMachineButtons();
applyCliButtons();
const how = document.getElementById("how");
try { how.open = localStorage.getItem(HOW_KEY) === "open"; } catch (e) {}
how.addEventListener("toggle", () => {
  try { localStorage.setItem(HOW_KEY, how.open ? "open" : "closed"); } catch (e) {}
});
function markInteract() {
  interactUntil = Date.now() + 2000;
  updateLivePill();
}
document.addEventListener("click", (event) => {
  if (!swallowClick) return;
  swallowClick = false;
  event.preventDefault();
  event.stopPropagation();
}, true);
document.addEventListener("selectstart", (event) => {
  if (!drag) return;
  event.preventDefault();
});
window.addEventListener("pointermove", dragPointerMove);
window.addEventListener("mousemove", dragPointerMove);
window.addEventListener("pointerup", endDrag);
window.addEventListener("mouseup", endDrag);
window.addEventListener("pointercancel", endDrag);
window.addEventListener("blur", endDrag);
document.addEventListener("pointerdown", markInteract, true);
document.addEventListener("keydown", markInteract, true);
document.addEventListener("wheel", markInteract, { capture: true, passive: true });
syncViewState();
updateBulk();
document.querySelectorAll("[data-machine]").forEach((btn) => {
  btn.addEventListener("click", () => chooseMachine(btn.dataset.machine));
});
document.querySelectorAll("[data-cli]").forEach((btn) => {
  btn.addEventListener("click", () => chooseCli(btn.dataset.cli));
});
document.querySelectorAll("[data-group]").forEach((btn) => {
  btn.addEventListener("click", () => {
    if (!GROUPS.includes(btn.dataset.group)) return;
    groupMode = btn.dataset.group;
    resetRecentWindow();
    syncViewState();
    if (lastData) render(lastData);
  });
});
document.querySelectorAll("button[data-density]").forEach((btn) => {
  btn.addEventListener("click", () => chooseDensity(btn.dataset.density));
});
document.getElementById("sort").addEventListener("change", () => {
  const value = document.getElementById("sort").value;
  sortMode = SORTS.includes(value) ? value : "newest";
  resetRecentWindow();
  syncViewState();
  if (lastData) render(lastData);
});
document.getElementById("age").addEventListener("change", () => {
  const value = document.getElementById("age").value;
  ageFilter = AGES.includes(value) ? value : "all";
  daysFilter = null;
  const daysInput = document.getElementById("days-old");
  if (daysInput) daysInput.value = "";
  resetRecentWindow();
  syncViewState();
  if (lastData) render(lastData);
});
document.getElementById("days-old").addEventListener("input", () => {
  const field = document.getElementById("days-old");
  const raw = field.value.trim();
  const next = parseDays(raw);
  if (raw !== "" && next == null) return;
  daysFilter = next;
  if (next != null) {
    ageFilter = "all";
    document.getElementById("age").value = "all";
  }
  resetRecentWindow();
  syncViewState();
  if (lastData) render(lastData);
});
document.getElementById("days-op").addEventListener("change", () => {
  daysOp = document.getElementById("days-op").value === "newer" ? "newer" : "older";
  syncViewState();
  if (lastData) render(lastData);
});
document.getElementById("jump-open").addEventListener("click", () => {
  const node = document.getElementById("open-now");
  if (node) node.scrollIntoView({ behavior: "smooth", block: "start" });
});
document.getElementById("jump-recent").addEventListener("click", () => {
  const node = document.getElementById("recent");
  if (node) node.scrollIntoView({ behavior: "smooth", block: "start" });
});
document.getElementById("jump-toggle").addEventListener("click", () => {
  jumpOpen = !jumpOpen;
  applyViewControls();
});
document.getElementById("expand-all").addEventListener("click", () => {
  collapsedGroups.clear();
  if (lastData) render(lastData);
});
document.getElementById("collapse-all").addEventListener("click", () => {
  if (!lastData) return;
  const q = currentQuery();
  for (const row of (lastData.open || [])) {
    if (visible(row) && passesAge(row) && matches(row, q)) collapsedGroups.add(collapseId("open", groupKey(row)));
  }
  for (const row of (lastData.recent || [])) {
    if (visible(row) && passesAge(row) && matches(row, q)) collapsedGroups.add(collapseId("recent", groupKey(row)));
  }
  render(lastData);
});
document.getElementById("select-mode").addEventListener("click", () => {
  if (bulkBusy) return;
  selectMode = !selectMode;
  if (!selectMode) bulkArmed = false;
  updateBulk();
});
document.getElementById("refresh").addEventListener("click", () => { tick(true); });
document.getElementById("select-visible").addEventListener("click", selectVisible);
document.getElementById("select-7").addEventListener("click", () => selectOlder(7));
document.getElementById("select-old").addEventListener("click", () => selectOlder(30));
document.getElementById("select-small").addEventListener("click", selectSmall);
document.getElementById("select-invert").addEventListener("click", invertSelection);
document.getElementById("clear-select").addEventListener("click", clearSelection);
document.getElementById("bulk-copy").addEventListener("click", () => { copySelectedResumes(); });
document.getElementById("bulk-cancel").addEventListener("click", () => {
  if (bulkBusy) return;
  bulkArmed = false;
  updateBulk();
});
document.getElementById("bulk-delete").addEventListener("click", async () => {
  if (bulkBusy || !selected.size) return;
  if (!bulkArmed) {
    bulkArmed = true;
    updateBulk();
    return;
  }
  bulkBusy = true;
  updateBulk();
  try {
    await runBulkDelete();
  } catch (err) {
    bulkArmed = false;
    showToast(err.message || "Delete failed");
    if (lastData) render(lastData);
  } finally {
    bulkBusy = false;
    updateBulk();
  }
});
document.getElementById("to-top").addEventListener("click", () => {
  window.scrollTo({ top: 0, behavior: "smooth" });
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    if (isTyping(event.target) && event.target.blur) event.target.blur();
    event.preventDefault();
    clearTransient();
    return;
  }
  if (isTyping(event.target)) return;
  if (event.key === "/") {
    event.preventDefault();
    const field = document.getElementById("q");
    field.focus();
    field.select();
  } else if (event.key === "j" || event.key === "k") {
    event.preventDefault();
    moveFocus(event.key === "j" ? 1 : -1);
  } else if ((event.key === "x" || event.key === "X") && !event.metaKey && !event.ctrlKey && !event.altKey) {
    const cardNode = focusedCard();
    if (!cardNode) return;
    event.preventDefault();
    toggleFocusedSelection();
  } else if ((event.key === "a" || event.key === "A") && !event.metaKey && !event.ctrlKey && !event.altKey) {
    event.preventDefault();
    selectVisible();
  } else if (event.key === "c" && !event.metaKey && !event.ctrlKey && !event.altKey) {
    const cardNode = focusedCard();
    if (!cardNode) return;
    event.preventDefault();
    copyText(cardNode.dataset.resume || "");
  }
});
tick(true);
setInterval(() => tick(false), 2000);

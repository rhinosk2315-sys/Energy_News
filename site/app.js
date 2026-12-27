/* News Signal – static front end. Loads headlines.json + sources_status.json produced by the collector. */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const slug = s => String(s).toLowerCase().replace(/&/g, "").replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  const PAGE = 150;

  let DATA = null, STATUS = null, ITEMS = [], NAMES = {}, filtered = [], shown = 0, HAS_CO = false;
  const state = { q: "", d: "7d", from: "", to: "", co: "", sec: new Set(), top: new Set(), src: new Set() };

  // ───────── state <-> URL hash ─────────
  function readHash() {
    const h = new URLSearchParams(location.hash.slice(1) || safeGet("ns:last") || "");
    state.q = h.get("q") || "";
    state.d = h.get("d") || "7d";
    state.from = h.get("from") || ""; state.to = h.get("to") || "";
    state.co = h.get("co") === "1" ? "1" : "";
    for (const k of ["sec", "top", "src"]) state[k] = new Set((h.get(k) || "").split(",").filter(Boolean));
  }
  function writeHash() {
    const h = new URLSearchParams();
    if (state.q) h.set("q", state.q);
    if (state.d !== "7d") h.set("d", state.d);
    if (state.co) h.set("co", "1");
    if (state.d === "custom") { if (state.from) h.set("from", state.from); if (state.to) h.set("to", state.to); }
    for (const k of ["sec", "top", "src"]) if (state[k].size) h.set(k, [...state[k]].join(","));
    const s = h.toString();
    history.replaceState(null, "", s ? "#" + s : location.pathname + location.search);
    safeSet("ns:last", s);
  }
  function safeGet(k) { try { return localStorage.getItem(k); } catch { return null; } }
  function safeSet(k, v) { try { localStorage.setItem(k, v); } catch { } }

  // ───────── data ─────────
  // Read the data straight from the repo's `data` branch (updated by every collector run), so the page does not
  // depend on how often GitHub Pages redeploys. The copy bundled with the site is the fallback.
  const RAW = (() => {
    const m = location.hostname.match(/^([^.]+)\.github\.io$/), r = location.pathname.split("/")[1];
    return m && r ? `https://raw.githubusercontent.com/${m[1]}/${r}/data/` : null;
  })();
  async function getJSON(name, required) {
    const t = Math.floor(Date.now() / 60000);          // one fresh copy per minute
    if (RAW) {
      try { const r = await fetch(RAW + name + "?t=" + t, { cache: "no-store" }); if (r.ok) return await r.json(); } catch { }
    }
    const r = await fetch(name + "?t=" + t);
    if (r.ok) return r.json();
    if (required) throw r.status;
    return null;
  }
  async function load(initial) {
    try {
      const [d, s] = await Promise.all([
        getJSON("headlines.json", true),
        getJSON("sources_status.json", false).catch(() => null),
      ]);
      if (!initial && DATA && d.generated_at === DATA.generated_at) { STATUS = s || STATUS; renderStatus(); return; }
      if (!initial && window.scrollY > 300) {           // don't yank the list while someone is reading
        pending = [d, s]; $("#updated").textContent = "New headlines · tap to load"; return;
      }
      apply(d, s, initial);
    } catch (e) {
      if (!initial && DATA) return;                       // keep showing what we have
      $("#list").innerHTML = `<div class="empty">No headlines yet. The first collection run creates them — check the Actions tab of the repository.<br><small>(${esc(e)})</small></div>`;
      $("#updated").textContent = "No data";
    }
  }
  let pending = null;
  function apply(d, s, initial) {
    DATA = d; STATUS = s;
    prepare();
    if (initial || !$("#topicSeg").children.length) buildTopicSeg();
    render(initial);
    renderStatus();
  }

  function prepare() {
    NAMES = {};
    for (const s of DATA.taxonomy.sectors) { NAMES[s.id] = s.name; for (const u of s.subsectors) NAMES[u.id] = u.name; }
    for (const t of DATA.taxonomy.topics) { NAMES[t.id] = t.name; for (const u of t.subtopics) NAMES[u.id] = u.name; }
    HAS_CO = DATA.items.some(it => "company" in it);
    $("#scopeSeg").hidden = !HAS_CO;
    ITEMS = DATA.items.map(it => {
      const tagIds = [...it.sectors, ...it.subsectors, ...it.topics, ...it.subtopics];
      const tags = new Set();
      for (const id of tagIds) { for (const p of id.split("/")) { tags.add(slug(p)); } tags.add(slug(NAMES[id] || id)); }
      return Object.assign(it, {
        _t: Date.parse(it.published),
        _hay: (it.title + " " + (it.summary || "") + " " + (it.preview || "") + " " + it.publisher + " " + (it.tickers || []).join(" ")).toLowerCase(),
        _tags: [...tags],
        _tk: (it.tickers || []).map(t => t.toLowerCase()),
      });
    });
  }

  // ───────── filtering ─────────
  function parseQuery(q) {
    const out = [];
    const re = /(-?)"([^"]+)"|(-?)(\S+)/g; let m;
    while ((m = re.exec(q))) {
      const neg = !!(m[1] || m[3]); let v = (m[2] ?? m[4]).toLowerCase(); let kind = "word";
      if (m[2] == null) {
        if (v.startsWith("#") && v.length > 1) { kind = "tag"; v = slug(v.slice(1)); }
        else if (v.startsWith("$") && v.length > 1) { kind = "ticker"; v = v.slice(1); }
        else if (v.startsWith("@") && v.length > 1) { kind = "source"; v = v.slice(1); }
        else if (/^[a-z-]+:[a-z0-9.]+$/.test(v)) kind = "ticker";
      }
      if (v) out.push({ neg, kind, v });
    }
    return out;
  }
  function matchToken(it, t) {
    switch (t.kind) {
      case "tag": return it._tags.some(g => g === t.v || g.startsWith(t.v) || g.split("-").includes(t.v));
      case "ticker": return it._tk.some(k => k === t.v || k.endsWith(":" + t.v));
      case "source": return it.publisher.toLowerCase().replace(/\s+/g, "").includes(t.v.replace(/\s+/g, ""));
      default: return it._hay.includes(t.v);
    }
  }
  function dateRange() {
    const now = Date.now(), day = 864e5;
    if (state.d === "custom") {
      const f = state.from ? Date.parse(state.from + "T00:00:00") : -Infinity;
      const t = state.to ? Date.parse(state.to + "T23:59:59") : Infinity;
      return [f, t];
    }
    const n = { "1d": 1, "3d": 3, "7d": 7 }[state.d];
    return n ? [now - n * day, Infinity] : [-Infinity, Infinity];
  }
  const facet = {
    sec: it => !state.sec.size || it.sectors.some(s => state.sec.has(s)) || it.subsectors.some(s => state.sec.has(s)),
    top: it => !state.top.size || it.topics.some(s => state.top.has(s)) || it.subtopics.some(s => state.top.has(s)),
    src: it => !state.src.size || state.src.has(it.publisher),
  };
  function base() {
    const [f, t] = dateRange(); const toks = parseQuery(state.q);
    const coOnly = state.co && HAS_CO;   // company news only (needs the "company" flag from the data file)
    return ITEMS.filter(it => it._t >= f && it._t <= t && (!coOnly || it.company) && toks.every(k => matchToken(it, k) !== k.neg));
  }

  // ───────── rendering ─────────
  function render(resetScroll) {
    const b = base();
    filtered = b.filter(it => facet.sec(it) && facet.top(it) && facet.src(it));
    buildTrees(b);
    renderChips();
    syncControls();
    const n = filtered.length;
    $("#count").textContent = `${n.toLocaleString()} headline${n === 1 ? "" : "s"}`;
    const fc = state.sec.size + state.top.size + state.src.size;
    $("#filterCount").textContent = fc || "";
    shown = 0; $("#list").innerHTML = "";
    if (!n) $("#list").innerHTML = `<div class="empty">No headlines match. Try a wider date range or fewer filters.</div>`;
    more();
    if (resetScroll && window.scrollY > 200) window.scrollTo({ top: 0 });
  }

  function hl(text) {
    let s = esc(text);
    const words = parseQuery(state.q).filter(t => !t.neg && t.kind === "word" && t.v.length > 1).map(t => t.v);
    if (!words.length) return s;
    const re = new RegExp("(" + words.map(w => esc(w).replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "gi");
    return s.replace(re, "<mark>$1</mark>");
  }
  function dayLabel(t) {
    const d = new Date(t), today = new Date(); today.setHours(0, 0, 0, 0);
    const diff = Math.round((today - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 864e5);
    if (diff === 0) return "Today"; if (diff === 1) return "Yesterday";
    return d.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric", year: d.getFullYear() !== today.getFullYear() ? "numeric" : undefined });
  }
  function timeLabel(t) { return new Date(t).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }); }

  function card(it) {
    const tags = [];
    for (const s of it.subsectors) { const sec = s.split("/")[0]; tags.push(`<button class="tag" style="--c:var(--${sec}, var(--other))" data-f="sec" data-v="${esc(s)}">${esc(NAMES[s] || s)}</button>`); }
    const subs = it.subtopics.filter(s => !s.startsWith("other/") || it.topics.includes("other"));
    if (subs.length) for (const s of subs) { const top = s.split("/")[0]; tags.push(`<button class="tag" style="--c:var(--${top}, var(--other))" data-f="top" data-v="${esc(s)}">${esc(NAMES[s] || s)}</button>`); }
    else for (const t of it.topics) tags.push(`<button class="tag" style="--c:var(--${t}, var(--other))" data-f="top" data-v="${esc(t)}">${esc(NAMES[t] || t)}</button>`);
    for (const t of it.tickers || []) tags.push(`<button class="tag tk" data-f="q" data-v="${esc(t)}">${esc(t)}</button>`);
    const grp = it.group === "Press Release Wire" ? "PR" : it.group === "Company IR" ? "IR" : "";
    return `<article class="card">
      <div class="meta"><span class="pub">${esc(it.publisher)}</span>${grp ? `<span class="grp">${grp}</span>` : ""}<span>${timeLabel(it._t)}</span></div>
      <h2><a href="${esc(it.url)}" target="_blank" rel="noopener noreferrer">${hl(it.title)}</a></h2>
      ${it.preview || it.summary ? `<p class="sum">${hl(it.preview || it.summary)}</p>` : ""}
      <div class="tags">${tags.join("")}</div></article>`;
  }

  function more() {
    if (shown >= filtered.length) { $("#more").textContent = filtered.length ? "End of results" : ""; return; }
    const list = $("#list"); let html = "";
    let lastDay = shown ? dayLabel(filtered[shown - 1]._t) : null;
    const end = Math.min(filtered.length, shown + PAGE);
    for (let i = shown; i < end; i++) {
      const it = filtered[i], dl = dayLabel(it._t);
      if (dl !== lastDay) { html += `<div class="day">${esc(dl)}</div>`; lastDay = dl; }
      html += card(it);
    }
    list.insertAdjacentHTML("beforeend", html);
    shown = end;
    $("#more").textContent = shown < filtered.length ? "Loading more…" : "End of results";
  }
  new IntersectionObserver(es => { if (es[0].isIntersecting && DATA) more(); }, { rootMargin: "600px" }).observe($("#more"));

  function countBy(items, fn) { const m = new Map(); for (const it of items) for (const k of fn(it)) m.set(k, (m.get(k) || 0) + 1); return m; }

  function buildTrees(b) {
    const forSec = b.filter(it => facet.top(it) && facet.src(it));
    const forTop = b.filter(it => facet.sec(it) && facet.src(it));
    const forSrc = b.filter(it => facet.sec(it) && facet.top(it));
    const cs = countBy(forSec, it => [...it.sectors, ...it.subsectors]);
    const ct = countBy(forTop, it => [...it.topics, ...it.subtopics]);
    const cp = countBy(forSrc, it => [it.publisher]);
    $("#fSectors").innerHTML = DATA.taxonomy.sectors.map(s => group("sec", s.id, s.name, cs, s.subsectors, `var(--${s.id}, var(--other))`)).join("");
    $("#fTopics").innerHTML = DATA.taxonomy.topics.map(t => group("top", t.id, t.name, ct, t.subtopics, `var(--${t.id}, var(--other))`)).join("");
    const groups = {}, known = new Set();
    for (const s of DATA.sources) { if (s.name === "Google News") continue; (groups[s.group] ||= new Set()).add(s.name); known.add(s.name); }
    for (const it of ITEMS) if (!known.has(it.publisher)) (groups["Other publishers (via Google News)"] ||= new Set()).add(it.publisher);
    $("#fSources").innerHTML = Object.entries(groups).map(([g, names]) => {
      const kids = [...names].sort().map(n => ({ id: n, name: n }));
      return `<details${g.startsWith("Other publishers") && !kids.some(k => state.src.has(k.id)) ? "" : " open"}><summary><span class="caret">▶</span><span class="muted small">${esc(g)} (${kids.length})</span></summary><div class="kids">${kids.map(k => box("src", k.id, k.name, cp.get(k.id) || 0)).join("")}</div></details>`;
    }).join("");
  }
  function group(f, id, name, counts, kids, color) {
    const open = kids.some(k => state[f].has(k.id)) ? " open" : "";
    return `<details${open}><summary><span class="caret">▶</span>${box(f, id, name, counts.get(id) || 0, color)}</summary>
      <div class="kids">${kids.map(k => box(f, k.id, k.name, counts.get(k.id) || 0)).join("")}</div></details>`;
  }
  function box(f, id, name, n, color) {
    return `<label onclick="event.stopPropagation()"><input type="checkbox" data-f="${f}" value="${esc(id)}"${state[f].has(id) ? " checked" : ""}>${color ? `<i class="dot" style="background:${color}"></i>` : ""}<span>${esc(name)}</span><em>${n}</em></label>`;
  }

  function renderChips() {
    const chips = [];
    for (const f of ["sec", "top", "src"]) for (const v of state[f]) chips.push(`<span class="chip">${esc(NAMES[v] || v)}<button data-rm="${f}" data-v="${esc(v)}" aria-label="Remove">✕</button></span>`);
    if (state.q) chips.push(`<span class="chip">“${esc(state.q)}”<button data-rm="q" aria-label="Clear search">✕</button></span>`);
    $("#chips").innerHTML = chips.join("");
  }
  function buildTopicSeg() {
    $("#topicSeg").innerHTML = `<button data-t="">All topics</button>` + DATA.taxonomy.topics.map(t => `<button data-t="${esc(t.id)}">${esc(t.name)}</button>`).join("");
  }
  function syncControls() {
    for (const b of $("#dateSeg").children) b.classList.toggle("on", b.dataset.d === state.d);
    for (const b of $("#scopeSeg").children) b.classList.toggle("on", (b.dataset.co || "") === state.co);
    const one = state.top.size === 1 ? [...state.top][0] : (state.top.size ? null : "");
    for (const b of $("#topicSeg").children) b.classList.toggle("on", b.dataset.t === one);
    $("#customDates").hidden = state.d !== "custom";
    $("#dFrom").value = state.from; $("#dTo").value = state.to;
    if (document.activeElement !== $("#q")) $("#q").value = state.q;
  }

  function ago(iso) {
    const m = Math.round((Date.now() - Date.parse(iso)) / 6e4);
    if (m < 1) return "just now"; if (m < 60) return `${m} min ago`;
    const h = Math.round(m / 60); if (h < 48) return `${h} h ago`;
    return `${Math.round(h / 24)} days ago`;
  }
  function renderStatus() {
    $("#updated").textContent = pending ? "New headlines · tap to load" : "Updated " + ago(DATA.generated_at);
    const dot = $("#statusDot"); dot.className = "";
    const stale = Date.now() - Date.parse(DATA.generated_at) > 3 * 36e5;
    if (STATUS) {
      const bad = STATUS.sources.filter(s => s.ok === false).length, tot = STATUS.sources.length;
      dot.classList.add(stale || bad > tot / 2 ? "bad" : bad ? "warn" : "ok");
      $("#statusSummary").textContent = `${tot - bad} of ${tot} feeds worked on the last run (${ago(STATUS.generated_at)}). Keeping ${DATA.retention_days} days · ${DATA.items.length.toLocaleString()} headlines stored.`;
      const L = STATUS.learned;
      const learnedHtml = L ? `<div class="learned"><strong>Self-learning watchlist:</strong> ${L.count.toLocaleString()} ${L.count === 1 ? "company" : "companies"} learned from energy press releases` +
        `${L.new_this_run ? ` (${L.new_this_run} new on the last run)` : ""}; ${L.headlines_kept_by_learning} stored ${L.headlines_kept_by_learning === 1 ? "headline was" : "headlines were"} kept only because ${L.headlines_kept_by_learning === 1 ? "it names" : "they name"} a learned company.` +
        (L.recent && L.recent.length ? `<div class="small muted">Recently learned: ${L.recent.slice(0, 10).map(e => esc(e.name) + (e.tickers && e.tickers[0] ? ` (${esc(e.tickers[0])})` : "")).join(", ")}</div>` : "") + `</div>` : "";
      $("#statusTable").innerHTML = learnedHtml + `<table class="st"><thead><tr><th>Feed</th><th class="n">Fetched</th><th class="n">New</th><th>Last success</th></tr></thead><tbody>` +
        STATUS.sources.map(s => `<tr><td><span class="pill" style="background:${s.ok ? "#22a35a" : "#d63b3b"}"></span><strong>${esc(s.name)}</strong> <span class="muted small">${esc(s.id)}${s.skipped ? " · checked on a slower schedule" : ""}</span>${s.error ? `<span class="err">${s.skipped ? "Last check failed (will retry on its next scheduled check): " : ""}${esc(s.error)}</span>` : ""}</td><td class="n">${s.fetched ?? 0}</td><td class="n">${s.skipped ? "–" : (s.new ?? 0)}</td><td class="small">${s.last_success ? ago(s.last_success) : "never"}</td></tr>`).join("") + `</tbody></table>`;
    } else dot.classList.add(stale ? "bad" : "ok");
  }

  // ───────── events ─────────
  function update(reset = true) { writeHash(); render(reset); }
  let qTimer;
  $("#q").addEventListener("input", e => { clearTimeout(qTimer); qTimer = setTimeout(() => { state.q = e.target.value.trim(); update(); }, 180); });
  $("#scopeSeg").addEventListener("click", e => { const c = e.target.dataset.co; if (c == null) return; state.co = c; update(); });
  $("#dateSeg").addEventListener("click", e => { const d = e.target.dataset.d; if (!d) return; state.d = d; update(); });
  $("#topicSeg").addEventListener("click", e => { const t = e.target.dataset.t; if (t == null) return; state.top = new Set(t ? [t] : []); update(); });
  $("#dFrom").addEventListener("change", e => { state.from = e.target.value; update(); });
  $("#dTo").addEventListener("change", e => { state.to = e.target.value; update(); });
  $("#panel").addEventListener("change", e => {
    const i = e.target; if (!i.dataset.f) return;
    const set = state[i.dataset.f];
    if (i.checked) {
      set.add(i.value);
      if (i.value.includes("/")) set.delete(i.value.split("/")[0]);                // sub-item narrows its parent
      else for (const v of [...set]) if (v.startsWith(i.value + "/")) set.delete(v); // parent replaces its sub-items
    } else set.delete(i.value);
    update(false);
  });
  $("#list").addEventListener("click", e => {
    const t = e.target.closest(".tag"); if (!t) return;
    if (t.dataset.f === "q") state.q = t.dataset.v;
    else { state[t.dataset.f].add(t.dataset.v); }
    update();
  });
  $("#chips").addEventListener("click", e => {
    const b = e.target.closest("button[data-rm]"); if (!b) return;
    if (b.dataset.rm === "q") state.q = ""; else state[b.dataset.rm].delete(b.dataset.v);
    update();
  });
  $("#clearAll").addEventListener("click", () => { state.sec.clear(); state.top.clear(); state.src.clear(); state.q = ""; update(); });
  const panel = $("#panel"), back = $("#backdrop");
  const openPanel = () => { panel.classList.add("open"); back.hidden = false; };
  const closePanel = () => { panel.classList.remove("open"); back.hidden = true; };
  $("#filterBtn").addEventListener("click", openPanel);
  $("#closePanel").addEventListener("click", closePanel);
  $("#applyPanel").addEventListener("click", () => { closePanel(); window.scrollTo({ top: 0 }); });
  back.addEventListener("click", closePanel);
  $("#statusBtn").addEventListener("click", () => {
    if (pending) { const [d, s] = pending; pending = null; apply(d, s, true); return; }
    $("#statusDlg").showModal();
  });
  $("#helpBtn").addEventListener("click", () => $("#helpDlg").showModal());
  document.querySelectorAll("dialog").forEach(d => d.addEventListener("click", e => { if (e.target === d || e.target.closest("[data-close]")) d.close(); }));
  $("#shareBtn").addEventListener("click", async () => {
    writeHash();
    try { await navigator.clipboard.writeText(location.href); $("#shareBtn").textContent = "Link copied"; }
    catch { prompt("Copy this link:", location.href); }
    setTimeout(() => $("#shareBtn").textContent = "Copy link to this view", 1800);
  });
  window.addEventListener("hashchange", () => { readHash(); render(true); });
  document.addEventListener("keydown", e => { if (e.key === "/" && document.activeElement.tagName !== "INPUT") { e.preventDefault(); $("#q").focus(); } });
  // check for new headlines every 5 minutes while the page is visible
  setInterval(() => { if (document.visibilityState === "visible") load(false); }, 5 * 60e3);
  setInterval(() => { if (DATA) renderStatus(); }, 60e3);

  readHash();
  load(true);
})();

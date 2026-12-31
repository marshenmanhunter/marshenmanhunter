/* pricewatch web page. Plain JavaScript, no outside libraries, nothing loaded from the internet. */
"use strict";

// ---------- tiny helpers ----------

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "html") throw new Error("no raw html");
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const SVGNS = "http://www.w3.org/2000/svg";
function s(tag, attrs, ...kids) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined) el.setAttribute(k, v);
  for (const kid of kids.flat()) if (kid) el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  return el;
}
const $ = (sel) => document.querySelector(sel);
// replaceChildren, but accepts nested lists and skips null/false.
function render(el, ...kids) {
  el.replaceChildren(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));
}

let CURRENCY = "USD";
function money(v, opts) {
  if (v === null || v === undefined || isNaN(v)) return "n/a";
  const whole = opts && opts.whole;
  try {
    return new Intl.NumberFormat(undefined, { style: "currency", currency: CURRENCY,
      minimumFractionDigits: whole ? 0 : 2, maximumFractionDigits: whole ? 0 : 2 }).format(v);
  } catch (e) { return v.toFixed(2); }
}
function pct(v, signed) {
  if (v === null || v === undefined || isNaN(v)) return "n/a";
  const t = (v * 100).toFixed(Math.abs(v) < 0.1 ? 1 : 0) + "%";
  return signed && v > 0 ? "+" + t : t;
}
function parseTs(ts) {
  if (!ts) return null;
  if (typeof ts === "number") return new Date(ts * 1000);
  return new Date(/[zZ]|[+-]\d\d:\d\d$/.test(ts) ? ts : ts + "Z");
}
function ago(ts) {
  const d = parseTs(ts);
  if (!d) return "never";
  const sec = (Date.now() - d.getTime()) / 1000;
  if (sec < 60) return "just now";
  if (sec < 3600) return Math.round(sec / 60) + " min ago";
  if (sec < 86400) return Math.round(sec / 3600) + " h ago";
  return Math.round(sec / 86400) + " days ago";
}
function until(epoch) {
  if (!epoch) return "";
  const sec = epoch - Date.now() / 1000;
  if (sec <= 30) return "any moment";
  if (sec < 3600) return "in " + Math.round(sec / 60) + " min";
  return "in " + (sec / 3600).toFixed(1) + " h";
}
function when(ts) {
  const d = parseTs(ts);
  return d ? d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "";
}
function dayLabel(d) { return d.toLocaleDateString(undefined, { month: "short", day: "numeric" }); }

function toast(msg, bad) {
  const t = h("div", { class: "t" + (bad ? " bad" : "") }, msg);
  $("#toast").append(t);
  setTimeout(() => t.remove(), bad ? 7000 : 3500);
}

async function api(method, path, body) {
  const opt = { method, headers: { "X-Pricewatch": "1" } };
  if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
  const r = await fetch(path, opt);
  if (r.status === 401 && path !== "/api/login") { showLogin(); throw new Error("login required"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}

async function busy(btn, label, fn) {
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = label;
  try { return await fn(); } finally { btn.disabled = false; btn.textContent = old; }
}

// ---------- global state + status bar ----------

let STATE = null;
let BUILD;  // revision this page loaded with
let updatePoll = null;
let lastScanSeen = null;
const onStateChange = [];
let formDirty = false;  // typed but not saved: do not reload the page under it
let updatedNotice = false;
document.addEventListener("input", (e) => { if (e.target.closest("#app")) formDirty = true; });

async function refreshState() {
  try {
    STATE = await api("GET", "/api/state");
  } catch (e) { return; }
  CURRENCY = STATE.currency || "USD";
  const rev = STATE.update ? STATE.update.current : null;
  if (BUILD === undefined) BUILD = rev;
  else if (rev && rev !== BUILD) {  // an update just finished
    if (!formDirty) { location.reload(); return; }
    if (!updatedNotice) { updatedNotice = true; toast("pricewatch was updated. Save your changes, then reload the page.", true); }
  }
  renderStatus();
  renderBanner();
  const sig = JSON.stringify(STATE.items.map((i) => [i.key, i.last && i.last.id, i.last_error_ts]));
  if (lastScanSeen !== null && sig !== lastScanSeen) onStateChange.forEach((f) => f());
  lastScanSeen = sig;
}

function renderStatus() {
  const st = STATE;
  const el = $("#status");
  el.replaceChildren();
  let dot = "ok", text;
  if (st.phase === "scanning") { dot = "busy"; text = "Scanning " + (st.current_item || "") + "..."; }
  else if (!st.setup_ok) { dot = "bad"; text = "Not scanning"; }  // the banner says why
  else text = "Next scan " + until(st.next_full_at);
  el.append(h("span", {}, h("span", { class: "dot " + dot }), text));
  el.append(h("span", { class: "num" + (st.calls_today >= st.call_limit * 0.8 ? " badge warn" : ""), title: "eBay stops answering at about " + st.call_limit.toLocaleString() + " calls a day. Scan less often or fetch fewer pages to use fewer." },
    (st.calls_today || 0).toLocaleString() + " of " + st.call_limit.toLocaleString() + " eBay calls today"));
  const b = h("button", { class: "primary", onclick: async () => {
    await busy(b, "Queued", () => api("POST", "/api/scan"));
    toast("Scan started. Results appear here as each item finishes.");
    setTimeout(refreshState, 800);
  } }, "Scan all");
  if (!st.setup_ok) b.disabled = true;
  el.append(b);
}

function watchUpdate() {
  if (updatePoll) return;
  updatePoll = setInterval(refreshState, 3000);
  setTimeout(() => { clearInterval(updatePoll); updatePoll = null; }, 300000);
}

async function installUpdate(btn) {
  if (!(await confirmModal("Update pricewatch now?", "The app restarts on the new version. Scanning pauses for about a minute. Your items, history and settings stay. If the new version fails to start, the old one comes back on its own.", "Update now"))) return;
  try {
    await busy(btn, "Downloading...", () => api("POST", "/api/update/install"));
    toast("Updating. The page comes back on its own in about a minute.");
    watchUpdate();
    refreshState();
  } catch (e) { toast(e.message, true); }
}

function renderBanner() {
  const st = STATE, el = $("#banner");
  el.replaceChildren();
  let msg = null, cls = "warn";
  if (st.config_error) { msg = "config.yaml has a problem: " + st.config_error; cls = "bad"; }
  else if (!st.has_keys) msg = "Add your eBay keys to start scanning.";
  else if (st.problem_kind === "bad_keys") { msg = "eBay rejected your keys. Open Settings to check them."; cls = "bad"; }
  else if (st.problem && st.phase !== "scanning") msg = st.problem;
  const up = st.update;
  if (!msg && up && up.installing) {
    el.append(h("div", { class: "banner" }, h("div", { class: "box good" }, h("span", {}, "Updating pricewatch. The page comes back on its own in about a minute."))));
    watchUpdate();
    return;
  }
  if (!msg && up && up.last_result && !up.last_result.ok && Date.now() / 1000 - up.last_result.ts < 86400) {
    msg = "The last update failed, so the old version kept running: " + up.last_result.message.replace(/^update failed, kept the old version: /, "");
  }
  if (!msg && up && up.available) {
    const b = up.can_install ? h("button", { class: "primary", onclick: (e) => installUpdate(e.target) }, "Update now") : null;
    el.append(h("div", { class: "banner" }, h("div", { class: "box good" },
      h("span", {}, "A new version of pricewatch is ready."), h("span", { class: "actions" }, b,
        location.hash.startsWith("#/settings") ? null : h("a", { class: "btn", href: "#/settings" }, up.can_install ? "What's new" : "How to update")))));
    return;
  }
  if (!msg) return;
  el.append(h("div", { class: "banner" }, h("div", { class: "box " + cls },
    h("span", {}, msg), location.hash.startsWith("#/settings") ? null : h("a", { class: "btn", href: "#/settings" }, "Open Settings"))));
}

// ---------- charts ----------

const tip = () => $("#tip");
function showTip(evt, title, rows) {
  const t = tip();
  t.replaceChildren(h("div", { class: "t" }, title), ...rows.map(([k, v, color]) =>
    h("div", { class: "r" }, h("span", {}, color ? h("span", { class: "swatch " + color }) : null, k), h("b", { class: "num" }, v))));
  t.hidden = false;
  const pad = 14, w = t.offsetWidth, hh = t.offsetHeight;
  let x = evt.clientX + pad, y = evt.clientY + pad;
  if (x + w > innerWidth - 8) x = evt.clientX - w - pad;
  if (y + hh > innerHeight - 8) y = evt.clientY - hh - pad;
  t.style.left = x + "px"; t.style.top = y + "px";
}
function hideTip() { tip().hidden = true; }

function niceTicks(lo, hi, n) {
  if (lo === hi) { lo -= 1; hi += 1; }
  const span = hi - lo, raw = span / n;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((st) => span / st <= n) || 10 * mag;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(6));
  return out;
}

function sparkline(points, soldPoints) {
  const W = 300, H = 44, P = 3;
  const svg = s("svg", { class: "spark", viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", "aria-hidden": "true" });
  const all = points.concat(soldPoints || []);
  if (all.length < 2) {
    svg.append(s("text", { x: 0, y: 28, fill: "var(--text-secondary)", "font-size": 12 }, points.length ? "trend appears after a second day of scans" : "no scans yet"));
    return svg;
  }
  const ts = all.map((p) => new Date(p[0]).getTime()), vs = all.map((p) => p[1]);
  const t0 = Math.min(...ts), t1 = Math.max(...ts), v0 = Math.min(...vs), v1 = Math.max(...vs);
  const x = (t) => P + (t1 === t0 ? (W - 2 * P) / 2 : ((t - t0) / (t1 - t0)) * (W - 2 * P));
  const y = (v) => H - P - (v1 === v0 ? (H - 2 * P) / 2 : ((v - v0) / (v1 - v0)) * (H - 2 * P));
  const line = (pts, color) => {
    if (pts.length < 2) return null;
    const d = pts.map((p, i) => (i ? "L" : "M") + x(new Date(p[0]).getTime()).toFixed(1) + " " + y(p[1]).toFixed(1)).join(" ");
    return s("path", { d, fill: "none", stroke: color, "stroke-width": 2, "vector-effect": "non-scaling-stroke", "stroke-linejoin": "round", "stroke-linecap": "round" });
  };
  svg.append(line(points, "var(--series-1)"));
  if (soldPoints) svg.append(line(soldPoints, "var(--series-2)"));
  return svg;
}

/* Line chart: asking median with its middle-half band, likely-sold median, edit markers.
   One y-axis. Crosshair tooltip. Direct labels at line ends plus a legend. */
function priceChart(runs, events, soldMin) {
  const wrap = h("div", { class: "chart" });
  const ok = runs.filter((r) => !r.error);
  const ask = ok.filter((r) => r.median != null).map((r) => ({ t: parseTs(r.ts).getTime(), v: r.median, lo: r.p25, hi: r.p75, r }));
  const sold = ok.filter((r) => r.sold_median != null && (r.sold_n || 0) >= soldMin).map((r) => ({ t: parseTs(r.ts).getTime(), v: r.sold_median, r }));
  if (ask.length + sold.length < 2) {
    wrap.append(h("div", { class: "empty-chart" }, ask.length ? "The chart fills in after the next scan." : "No price data in this range yet."));
    return wrap;
  }
  requestAnimationFrame(() => drawChart(wrap, ask, sold, events));
  return wrap;
}

function drawChart(wrap, ask, sold, events) {
  const W = Math.max(320, wrap.clientWidth), H = 280;
  const M = { l: 62, r: W < 520 ? 96 : 116, t: 12, b: 28 };
  const all = ask.concat(sold);
  const t0 = Math.min(...all.map((p) => p.t)), t1 = Math.max(...all.map((p) => p.t));
  const vals = [];
  ask.forEach((p) => { vals.push(p.v); if (p.lo != null) vals.push(p.lo); if (p.hi != null) vals.push(p.hi); });
  sold.forEach((p) => vals.push(p.v));
  let v0 = Math.min(...vals), v1 = Math.max(...vals);
  const padv = (v1 - v0) * 0.06 || v1 * 0.05 || 1;
  v0 -= padv; v1 += padv;
  let ticks = niceTicks(v0, v1, 6);
  const step = ticks.length > 1 ? ticks[1] - ticks[0] : 1;
  v0 = Math.floor(v0 / step) * step; v1 = Math.ceil(v1 / step) * step;
  if (v0 < 0) v0 = 0;
  ticks = niceTicks(v0, v1, 6);
  const x = (t) => M.l + (t1 === t0 ? (W - M.l - M.r) / 2 : ((t - t0) / (t1 - t0)) * (W - M.l - M.r));
  const y = (v) => M.t + (1 - (v - v0) / (v1 - v0)) * (H - M.t - M.b);

  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img",
    "aria-label": "Price over time: asking median and likely-sold median. The scan history tab has the same numbers as a table." });
  const g = s("g", { class: "axis" });
  ticks.forEach((v) => {
    g.append(s("line", { class: "gridline", x1: M.l, x2: W - M.r, y1: y(v), y2: y(v) }));
    g.append(s("text", { x: M.l - 8, y: y(v) + 4, "text-anchor": "end" }, money(v, { whole: v1 - v0 > 50 })));
  });
  const days = (t1 - t0) / 864e5;
  const nx = Math.max(2, Math.min(7, Math.floor((W - M.l - M.r) / 90)));
  for (let i = 0; i <= nx; i++) {
    const t = t0 + ((t1 - t0) * i) / nx;
    const d = new Date(t);
    const lab = days < 2 ? d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }) : dayLabel(d);
    g.append(s("text", { x: x(t), y: H - 8, "text-anchor": i === 0 ? "start" : i === nx ? "end" : "middle" }, lab));
  }
  g.append(s("line", { class: "baseline", x1: M.l, x2: W - M.r, y1: H - M.b, y2: H - M.b }));
  svg.append(g);

  (events || []).forEach((e) => {
    const t = parseTs(e.ts).getTime();
    if (t < t0 || t > t1 || ["edit", "search_changed", "rename", "merge"].indexOf(e.kind) < 0) return;
    svg.append(s("line", { class: "event-line", x1: x(t), x2: x(t), y1: M.t, y2: H - M.b }, s("title", {}, when(e.ts) + ": " + e.message)));
  });

  const band = ask.filter((p) => p.lo != null && p.hi != null);
  if (band.length > 1) {
    const d = band.map((p, i) => (i ? "L" : "M") + x(p.t) + " " + y(p.hi)).join(" ") + " " +
      band.slice().reverse().map((p) => "L" + x(p.t) + " " + y(p.lo)).join(" ") + " Z";
    svg.append(s("path", { d, fill: "var(--series-1-band)", stroke: "none" }));
  }
  const path = (pts, color) => s("path", {
    d: pts.map((p, i) => (i ? "L" : "M") + x(p.t).toFixed(1) + " " + y(p.v).toFixed(1)).join(" "),
    fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" });
  if (ask.length > 1) svg.append(path(ask, "var(--series-1)"));
  if (sold.length > 1) svg.append(path(sold, "var(--series-2)"));
  if (ask.length === 1) svg.append(s("circle", { cx: x(ask[0].t), cy: y(ask[0].v), r: 4, fill: "var(--series-1)" }));
  if (sold.length === 1) svg.append(s("circle", { cx: x(sold[0].t), cy: y(sold[0].v), r: 4, fill: "var(--series-2)" }));

  // direct labels at line ends, nudged apart when close
  const ends = [];
  if (ask.length) ends.push({ y: y(ask[ask.length - 1].v), text: "Asking " + money(ask[ask.length - 1].v, { whole: true }) });
  if (sold.length) ends.push({ y: y(sold[sold.length - 1].v), text: "Sold " + money(sold[sold.length - 1].v, { whole: true }) });
  if (ends.length === 2 && Math.abs(ends[0].y - ends[1].y) < 16) {
    const mid = (ends[0].y + ends[1].y) / 2, up = ends[0].y <= ends[1].y ? 0 : 1;
    ends[up].y = mid - 8; ends[1 - up].y = mid + 8;
  }
  ends.forEach((e) => svg.append(s("text", { class: "end-label", x: W - M.r + 8, y: e.y + 4 }, e.text)));

  const cross = s("line", { class: "cross", y1: M.t, y2: H - M.b, visibility: "hidden" });
  const dotA = s("circle", { r: 5, fill: "var(--series-1)", stroke: "var(--surface-1)", "stroke-width": 2, visibility: "hidden" });
  const dotS = s("circle", { r: 5, fill: "var(--series-2)", stroke: "var(--surface-1)", "stroke-width": 2, visibility: "hidden" });
  svg.append(cross, dotA, dotS);
  const hit = s("rect", { x: M.l, y: M.t, width: W - M.l - M.r, height: H - M.t - M.b, fill: "transparent" });
  const nearest = (pts, t) => pts.reduce((b, p) => (!b || Math.abs(p.t - t) < Math.abs(b.t - t) ? p : b), null);
  hit.addEventListener("mousemove", (evt) => {
    const rect = svg.getBoundingClientRect();
    const px = ((evt.clientX - rect.left) / rect.width) * W;
    const t = t0 + ((px - M.l) / (W - M.l - M.r)) * (t1 - t0);
    const a = nearest(ask, t), so = nearest(sold, t);
    const ref = a && (!so || Math.abs(a.t - t) <= Math.abs(so.t - t)) ? a : so;
    cross.setAttribute("x1", x(ref.t)); cross.setAttribute("x2", x(ref.t)); cross.setAttribute("visibility", "visible");
    const rows = [];
    const near = (p) => p && Math.abs(p.t - ref.t) < 3600e3 * 3;
    if (near(a)) {
      dotA.setAttribute("cx", x(a.t)); dotA.setAttribute("cy", y(a.v)); dotA.setAttribute("visibility", "visible");
      rows.push(["Asking median", money(a.v), "s1"]);
      if (a.lo != null) rows.push(["Middle half", money(a.lo, { whole: true }) + " to " + money(a.hi, { whole: true })]);
      rows.push(["Clean listings", String(a.r.sample_size ?? "")]);
    } else dotA.setAttribute("visibility", "hidden");
    if (near(so)) {
      dotS.setAttribute("cx", x(so.t)); dotS.setAttribute("cy", y(so.v)); dotS.setAttribute("visibility", "visible");
      rows.push(["Likely-sold median", money(so.v), "s2"]);
      rows.push(["Sales counted", String(so.r.sold_n)]);
    } else dotS.setAttribute("visibility", "hidden");
    showTip(evt, when(new Date(ref.t).toISOString()), rows);
  });
  hit.addEventListener("mouseleave", () => { [cross, dotA, dotS].forEach((e) => e.setAttribute("visibility", "hidden")); hideTip(); });
  svg.append(hit);
  wrap.replaceChildren(svg);
}

function miniHistory(points) {
  const W = 560, H = 120, M = { l: 56, r: 10, t: 8, b: 22 };
  if (points.length < 2) return h("p", { class: "muted" }, points.length ? "Price unchanged since first seen at " + money(points[0].total) + "." : "No price history.");
  const ts = points.map((p) => parseTs(p.ts).getTime()), vs = points.map((p) => p.total);
  const t0 = Math.min(...ts), t1 = Math.max(...ts) + 1, lo = Math.min(...vs) * 0.97, hi = Math.max(...vs) * 1.03;
  const x = (t) => M.l + ((t - t0) / (t1 - t0)) * (W - M.l - M.r), y = (v) => M.t + (1 - (v - lo) / (hi - lo)) * (H - M.t - M.b);
  let d = "";
  points.forEach((p, i) => { const tx = x(ts[i]), ty = y(p.total); d += i ? ` H${tx} V${ty}` : `M${tx} ${ty}`; });
  d += ` H${W - M.r}`;
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart", role: "img", "aria-label": "Price history of this listing" },
    s("g", { class: "axis" },
      ...niceTicks(lo, hi, 3).map((v) => [s("line", { class: "gridline", x1: M.l, x2: W - M.r, y1: y(v), y2: y(v) }), s("text", { x: M.l - 6, y: y(v) + 4, "text-anchor": "end" }, money(v, { whole: true }))]),
      s("text", { x: M.l, y: H - 4 }, dayLabel(new Date(t0))), s("text", { x: W - M.r, y: H - 4, "text-anchor": "end" }, dayLabel(new Date(t1)))),
    s("path", { d, fill: "none", stroke: "var(--series-1)", "stroke-width": 2 }));
  return h("div", { class: "chart" }, svg);
}

// ---------- shared pieces ----------

function listingRow(l, extra, key) {
  const thumb = l.image_url ? h("img", { class: "thumb", src: l.image_url, alt: "", loading: "lazy", referrerpolicy: "no-referrer" }) : h("div", { class: "thumb" });
  const meta = [];
  if (l.condition) meta.push(h("span", {}, l.condition));
  if (l.seller_score != null) meta.push(h("span", {}, "Seller " + l.seller_score + (l.seller_pct != null ? " (" + l.seller_pct + "%)" : "")));
  (extra || []).forEach((e) => meta.push(e));
  const price = l.last_total ?? l.total;
  const priceBits = [h("div", { class: "p num" }, money(price))];
  if (l.shipping) priceBits.push(h("div", { class: "small muted num" }, money(l.price) + " + " + money(l.shipping) + " ship"));
  else if (l.shipping === 0) priceBits.push(h("div", { class: "small muted" }, "free shipping"));
  if (key && l.item_id) priceBits.push(h("button", { class: "link small", onclick: () => listingModal(key, l.item_id) }, "price history"));
  return h("div", { class: "listing" }, thumb,
    h("div", { class: "main" }, h("a", { class: "ttl", href: l.url, target: "_blank", rel: "noopener noreferrer" }, l.title), h("div", { class: "meta" }, meta)),
    h("div", { class: "price" }, priceBits));
}

async function listingModal(key, id) {
  const data = await api("GET", `/api/items/${key}/listings/${encodeURIComponent(id)}`);
  const l = data.listing;
  const bg = h("div", { class: "modal-bg", onclick: (e) => { if (e.target === bg) bg.remove(); } },
    h("div", { class: "modal" },
      h("div", { class: "head" }, h("h2", {}, l.title), h("button", { onclick: () => bg.remove() }, "Close")),
      h("p", { class: "muted small" }, "First seen " + when(l.first_seen) + " at " + money(l.first_total) + ". Lowest " + money(l.min_total ?? l.last_total) + ". Now " + money(l.last_total) + "." +
        (l.gone_at ? " Gone " + when(l.gone_at) + (l.gone_reason ? " (" + l.gone_reason + ")" : " (likely sold)") + "." : "")),
      miniHistory(data.history),
      h("p", {}, h("a", { href: l.url, target: "_blank", rel: "noopener noreferrer" }, "Open on eBay"))));
  document.body.append(bg);
}

function confirmModal(title, text, okLabel, danger) {
  return new Promise((resolve) => {
    const close = (v) => { bg.remove(); resolve(v); };
    const bg = h("div", { class: "modal-bg" }, h("div", { class: "modal" },
      h("h2", {}, title), h("p", {}, text),
      h("div", { class: "actions" }, h("button", { class: danger ? "danger" : "primary", onclick: () => close(true) }, okLabel), h("button", { onclick: () => close(false) }, "Cancel"))));
    document.body.append(bg);
  });
}

function statusText(item) {
  const last = item.last;
  if (!item.enabled) return h("span", { class: "badge" }, "Paused");
  if (!last) return h("span", { class: "badge" }, "Waiting for first scan");
  if (item.baseline === "asking") return h("span", { class: "badge good" }, "Alerting vs asking prices");
  const n = last.sold_n || 0;
  if (n >= item.sold_min_sample) return h("span", { class: "badge good" }, "Alerting vs likely-sold");
  if (!last.complete) return h("span", { class: "badge warn" }, "Sold tracking paused: raise pages to fetch");
  return h("span", { class: "badge warn" }, "Learning: " + n + " of " + item.sold_min_sample + " sales seen");
}

// ---------- pages ----------

let pageTimer = null;
let currentRender = null;

function setNav(name) {
  document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("on", a.dataset.nav === name));
}

async function pageHome(app) {
  setNav("home");
  const st = STATE || (await api("GET", "/api/state"));
  const items = st.items;
  const active = items.filter((i) => i.enabled).length;
  render(app, 
    h("div", { class: "head" }, h("div", {}, h("h1", {}, "Watched items"),
      h("div", { class: "muted small" }, items.length + " items, " + active + " active. Scans every " + st.interval + " min.")),
      h("div", { class: "actions" }, h("a", { class: "btn primary", href: "#/add" }, "+ Add item"))),
    h("div", { class: "summary-line" },
      h("span", {}, "Expected eBay calls per day ", h("b", { class: "num" }, "about " + (st.calls_est_day || 0).toLocaleString())),
      st.archived ? h("a", { href: "#/archived" }, st.archived + " archived") : null),
    h("div", { class: "grid" }, items.map(itemCard), h("a", { class: "card add-card", href: "#/add" }, "+ Add an item to watch")));
}

function itemCard(it) {
  const last = it.last;
  const soldOk = last && (last.sold_n || 0) >= it.sold_min_sample;
  const headline = soldOk ? last.sold_median : last && last.median;
  const delta = it.change_7d;
  const act = (label, aria, call, done) => {
    const b = h("button", { "aria-label": aria, onclick: async () => {
      try { await busy(b, "...", call); toast(done); await refreshState(); route(); } catch (e) { toast(e.message, true); }
    } }, label);
    return b;
  };
  const card = h("div", { class: "card item-card" + (it.enabled ? "" : " paused") },
    h("div", {}, h("a", { class: "title", href: "#/item/" + it.key }, it.name), h("div", { class: "q" }, "\u201c" + it.query + "\u201d")),
    h("div", {},
      h("div", { class: "big num" }, headline != null ? money(headline) : "n/a"),
      h("div", { class: "small muted" }, soldOk ? "likely-sold median (" + last.sold_n + " sales, " : "asking median" + (last ? " (" : ""),
        last ? (last.sample_size + " listings now)") : "")),
    sparkline(it.spark, it.sold_spark),
    h("div", { class: "kv" },
      last && last.median != null && soldOk ? h("span", {}, "Asking ", h("b", { class: "num" }, money(last.median))) : null,
      last && last.p25 != null ? h("span", {}, "Middle half ", h("b", { class: "num" }, money(last.p25, { whole: true }) + " to " + money(last.p75, { whole: true }))) : null,
      delta != null ? h("span", {}, "7 days ", h("b", { class: "num " + (delta > 0 ? "delta-up" : delta < 0 ? "delta-down" : "") }, pct(delta, true))) : null),
    h("div", { class: "kv" },
      statusText(it),
      it.outlier_count ? h("span", { class: "badge good" }, it.outlier_count + " below market") : null,
      it.last_error ? h("span", { class: "badge bad", title: it.last_error }, "Last scan failed") : null),
    it.cheapest ? h("div", { class: "small" },
      h("div", {}, h("span", { class: "muted" }, "Cheapest now "), h("b", { class: "num" }, money(it.cheapest.last_total)), it.cheapest.condition ? h("span", { class: "muted" }, " \u00b7 " + it.cheapest.condition) : null),
      h("div", { class: "muted one-line", title: it.cheapest.title }, it.cheapest.title)) : null,
    h("div", { class: "small muted" }, last ? "Scanned " + ago(last.ts) : (it.enabled ? "First scan soon" : ""),
      it.enabled && it.next_scan_at ? ", next " + until(it.next_scan_at) : "",
      it.every ? " (every " + it.every + " min)" : ""),
    h("div", { class: "actions card-actions" },
      it.enabled ? act("Scan", "Scan " + it.name + " now", () => api("POST", `/api/items/${it.key}/scan`), "Scanning " + it.name + ".") : null,
      act(it.enabled ? "Pause" : "Resume", (it.enabled ? "Pause " : "Resume ") + it.name, () => api("POST", `/api/items/${it.key}/enabled`, { enabled: !it.enabled }), it.enabled ? "Paused. History is kept." : "Resumed. Scanning now."),
      h("a", { class: "btn", href: "#/edit/" + it.key, "aria-label": "Edit " + it.name }, "Edit")));
  return card;
}

let itemRange = 30;
let itemTab = null;  // the tab you picked. Until then: below market, or cheapest when nothing is

async function pageItem(app, key) {
  setNav("home");
  const d = await api("GET", `/api/items/${key}?days=${itemRange || ""}`);
  CURRENCY = d.currency || CURRENCY;
  const ok = d.runs.filter((r) => !r.error);
  const last = ok[ok.length - 1];
  const lastAny = d.runs[d.runs.length - 1];
  const soldOk = last && (last.sold_n || 0) >= d.sold_min_sample;

  const actions = h("div", { class: "actions" });
  if (d.watched) {
    const scanBtn = h("button", { class: "primary", onclick: async () => {
      await busy(scanBtn, "Queued", () => api("POST", `/api/items/${key}/scan`));
      toast("Scanning " + d.name + ". This page updates when it finishes.");
    } }, "Scan this item");
    actions.append(scanBtn,
      h("a", { class: "btn", href: "#/edit/" + key }, "Edit"),
      h("button", { onclick: async () => {
        await api("POST", `/api/items/${key}/enabled`, { enabled: !d.enabled });
        toast(d.enabled ? "Paused. History is kept." : "Resumed. Scanning now.");
        await refreshState(); route();
      } }, d.enabled ? "Pause" : "Resume"));
  }
  actions.append(h("a", { class: "btn", href: d.ebay_url, target: "_blank", rel: "noopener noreferrer" }, "eBay search"),
    h("a", { class: "btn", href: `/api/items/${key}/export.csv` }, "Export CSV"));
  if (d.watched) actions.append(h("button", { class: "danger", onclick: async () => {
    if (!(await confirmModal("Stop watching " + d.name + "?", "Scanning stops. Its price history stays and appears under Archived, where you can restore it.", "Stop watching", true))) return;
    await api("DELETE", `/api/items/${key}`);
    toast("Moved to Archived.");
    await refreshState(); location.hash = "#/";
  } }, "Remove"));

  const tiles = h("div", { class: "tiles" },
    tile("Asking median", last ? money(last.median) : "n/a", last ? last.sample_size + " clean listings" : ""),
    tile("Likely-sold median", last && last.sold_median != null ? money(last.sold_median) : "n/a",
      last ? (last.sold_n || 0) + " sales in " + d.sold_window_days + " days" + (soldOk ? "" : " (" + d.sold_min_sample + " needed)") : ""),
    tile("Middle half", last && last.p25 != null ? money(last.p25, { whole: true }) + " to " + money(last.p75, { whole: true }) : "n/a", "half of listings sit here"),
    tile("Lowest clean", last ? money(last.min) : "n/a", last ? "of " + (last.total_available ?? "?") + " matching" : ""),
    tile("Gap", last && soldOk && last.median ? pct(last.median / last.sold_median - 1, true) : "n/a", "asking vs likely-sold"),
    tile("Scans", String(d.run_count), d.first_scan ? "since " + when(d.first_scan) : ""));

  const warnings = [];
  if (lastAny && lastAny.error) warnings.push(h("div", { class: "box bad small" }, "Last scan failed " + ago(lastAny.ts) + ": " + lastAny.error));
  if (last && last.warnings) last.warnings.filter((w) => !w.startsWith("learning")).forEach((w) => warnings.push(h("div", { class: "box warn small" }, w)));
  if (!d.watched) warnings.push(h("div", { class: "box warn small" }, "You no longer watch this item. Its history stays here. Restore it from Archived."));

  const seg = h("div", { class: "seg" }, [[7, "7d"], [30, "30d"], [90, "90d"], [0, "All"]].map(([v, lab]) =>
    h("button", { class: itemRange === v ? "on" : "", onclick: () => { itemRange = v; route(); } }, lab)));
  const chartCard = h("div", { class: "card" },
    h("div", { class: "chart-head" },
      h("div", { class: "legend-inline" },
        h("span", {}, h("span", { class: "swatch s1" }), "Asking median"),
        h("span", {}, h("span", { class: "swatch band" }), "Middle half of asking prices"),
        h("span", {}, h("span", { class: "swatch s2" }), "Likely-sold median"),
        h("span", { class: "muted" }, "Dashed line: settings changed")),
      seg),
    priceChart(d.runs, d.events, d.sold_min_sample));

  const tabs = [
    ["outliers", "Below market", d.outliers.length],
    ["cheapest", "Cheapest now", d.cheapest.length],
    ["drops", "Price drops", d.drops.length],
    ["sold", "Likely sold", d.sold.length],
    ["excluded", "Filtered out", d.excluded.length],
    ["history", "Scan history", d.runs.length],
    ["changes", "Changes and alerts", d.events.length + d.alerts.length],
  ];
  const body = h("div", { class: "card" });
  let tab = itemTab || (d.outliers.length || !d.cheapest.length ? "outliers" : "cheapest");
  const tabBar = h("div", { class: "tabs" }, tabs.map(([id, lab, n]) =>
    h("button", { class: tab === id ? "on" : "", onclick: () => { tab = itemTab = id; renderTab(); tabBar.querySelectorAll("button").forEach((b, i) => b.classList.toggle("on", tabs[i][0] === id)); } },
      lab, h("span", { class: "count" }, n))));
  function renderTab() { render(body, tabContent(tab, d, key, last)); }
  renderTab();

  render(app, 
    h("div", { class: "head" }, h("div", {},
      h("div", { class: "small" }, h("a", { href: "#/" }, "\u2190 All items")),
      h("h1", {}, d.name, " ", d.enabled ? null : h("span", { class: "badge" }, d.watched ? "Paused" : "Archived")),
      h("div", { class: "muted small" }, "Search \u201c" + (d.settings.query || "") + "\u201d" + (last ? ". Last scan " + ago(last.ts) : "") +
        (d.enabled ? ". Scans every " + (d.every || d.default_every) + " min" + (d.every ? " (own schedule)" : "") + (d.next_scan_at ? ", next " + until(d.next_scan_at) : "") : ""))), actions),
    warnings.length ? h("div", { class: "stack mb16" }, warnings) : null,
    tiles, chartCard, tabBar, body);
}

function tile(label, value, sub) {
  return h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value num" }, value), h("div", { class: "sub" }, sub));
}

function tabContent(tab, d, key, last) {
  const empty = (t) => [h("p", { class: "muted" }, t)];
  if (tab === "outliers") {
    if (!d.outliers.length) return empty(last ? "No listing sits far enough below the market right now." : "Appears after the first scan.");
    const learning = last && last.learning;
    return [
      learning ? h("div", { class: "box warn small mb8" },
        "Learning period: these are measured against asking prices, which run high. Alerts start once " + d.sold_min_sample +
        " sales are seen. To alert now, edit the item and pick \u201cAlert right away\u201d.") : null,
      ...d.outliers.map((c) => listingRow(c, [
        h("span", { class: "badge " + (c.kind === "deal" ? "good" : "warn") }, c.kind === "deal" ? "Deal" : "Check carefully"),
        h("span", {}, pct(c.pct_below) + " below " + (c.baseline_label || "median") + " " + money(c.baseline, { whole: true })),
        c.alerted ? h("span", { class: "badge good" }, "Alert sent") : null,
        ...(c.flags || []).map((f) => h("span", { class: "badge warn" }, f)),
      ], key)),
    ];
  }
  if (tab === "cheapest") return d.cheapest.length ? d.cheapest.map((l) => listingRow(l, [h("span", {}, "Listed " + ago(l.first_seen))], key)) : empty("No listings yet.");
  if (tab === "drops") return d.drops.length ? d.drops.map((l) => listingRow(l, [
    h("span", { class: "badge good" }, "Down " + pct(1 - l.last_total / l.first_total)), h("span", {}, "was " + money(l.first_total) + ", listed " + ago(l.first_seen))], key)) : empty("No active listing has cut its price yet.");
  if (tab === "sold") return d.sold.length ? [h("p", { class: "muted small" }, "Listings that vanished between two complete scans. Most sold. Some were ended by the seller. These set the likely-sold median."),
    ...d.sold.map((l) => listingRow(l, [h("span", {}, "Gone " + ago(l.gone_at)), h("span", {}, "listed " + Math.max(0, Math.round((parseTs(l.gone_at) - parseTs(l.first_seen)) / 864e5)) + " days")], key))] : empty("No likely sales yet. They appear once listings vanish between two complete scans.");
  if (tab === "excluded") {
    if (!d.excluded.length) return empty("Nothing was filtered out in the last scan.");
    const counts = {};
    d.excluded.forEach((l) => { const k = (l.exclude_reason || "").split(" (options:")[0].replace(/^(multi-option listing, option lookup failed).*/, "$1").replace(/^(stock check failed).*/, "$1"); counts[k] = (counts[k] || 0) + 1; });
    return [h("p", { class: "muted small" }, "What your filters removed in the last scan. If a real match shows up here, loosen the filter that caught it."),
      h("div", { class: "chips mb8" }, Object.entries(counts).sort((a, b) => b[1] - a[1]).map(([r, n]) => h("span", { class: "chip" }, r + " \u00d7" + n))),
      ...d.excluded.map((l) => listingRow(l, [h("span", { class: "badge warn" }, l.exclude_reason)]))];
  }
  if (tab === "history") {
    const rows = d.runs.slice().reverse();
    return [h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["When", "Matched", "Fetched", "Clean", "Filtered", "Asking median", "Middle half", "Low", "Sold median", "Sales", "Gone", "Below mkt", "Alerts", "API"].map((c, i) => h("th", { class: i ? "r" : "" }, c)))),
      h("tbody", {}, rows.map((r) => r.error ? h("tr", {}, h("td", { class: "nowrap" }, when(r.ts)), h("td", { colspan: 13 }, h("span", { class: "badge bad" }, "failed"), " " + r.error)) :
        h("tr", {}, h("td", { class: "nowrap" }, when(r.ts), r.complete ? null : h("span", { class: "badge warn", title: "Only part of the matching listings were fetched" }, " partial")),
          ...[r.total_available, r.fetched, r.kept ?? r.sample_size, r.excluded].map((v) => h("td", { class: "r num" }, v ?? "")),
          h("td", { class: "r num" }, money(r.median)), h("td", { class: "r num nowrap" }, r.p25 != null ? money(r.p25, { whole: true }) + "\u2013" + money(r.p75, { whole: true }) : ""),
          h("td", { class: "r num" }, money(r.min)), h("td", { class: "r num" }, r.sold_median != null ? money(r.sold_median) : ""),
          ...[r.sold_n, r.gone_now, r.outliers, r.new_alerts, r.api_calls].map((v) => h("td", { class: "r num" }, v ?? "")))))))];
  }
  if (tab === "changes") {
    const rows = d.events.map((e) => ({ ts: e.ts, text: e.message, kind: e.kind })).concat(d.alerts.map((a) => ({ ts: a.ts, kind: "alert",
      text: (a.kind === "deal" ? "Deal alert: " : "Check-carefully alert: ") + money(a.total) + ", " + pct(a.pct_below) + " below " + (a.baseline_label || "") + ". " + (a.title || ""), url: a.url })));
    rows.sort((a, b) => (a.ts < b.ts ? 1 : -1));
    if (!rows.length) return empty("No edits or alerts yet.");
    return [h("ul", { class: "timeline" }, rows.map((r) => h("li", {}, h("span", { class: "when" }, when(r.ts)),
      h("span", {}, h("span", { class: "badge" + (r.kind === "alert" ? " good" : "") }, r.kind.replace("_", " ")), " ", r.url ? h("a", { href: r.url, target: "_blank", rel: "noopener noreferrer" }, r.text) : r.text))))];
  }
  return [];
}

// ---------- add / edit form ----------

const CONDITIONS = [[1000, "New"], [1500, "Open box"], [2000, "Certified refurbished"], [2500, "Seller refurbished"], [2750, "Like new"],
  [3000, "Used"], [4000, "Very good"], [5000, "Good"], [6000, "Acceptable"]];

async function pageForm(app, key) {
  setNav("home");
  let d = null, form;
  if (key) {
    d = await api("GET", `/api/items/${key}`);
    form = d.form;
  } else {
    const st = await api("GET", "/api/settings");
    form = Object.assign({ name: "", query: "", require_words: [], exclude_words: [], condition_ids: [] }, st.defaults || {});
    form.exclude_words = [];
    form.default_exclude_words = (st.defaults && st.defaults.exclude_words) || [];
  }
  const f = {};
  const inp = (name, attrs) => (f[name] = h("input", Object.assign({ type: "text", name, id: "f-" + name }, attrs || {})));
  const words = (arr) => (arr || []).join(", ");
  const field = (label, control, hint) => h("div", { class: "field" }, h("label", { for: control.id }, label), control, hint ? h("div", { class: "hint" }, hint) : null);

  inp("name", { value: form.name || "", placeholder: "Steam Deck OLED 512GB (used)", required: true });
  inp("query", { value: form.query || "", placeholder: "steam deck oled 512gb", required: true });
  inp("require_words", { value: words(form.require_words), placeholder: "oled, 512" });
  inp("exclude_words", { value: words(form.exclude_words), placeholder: "case, skin, screen protector" });
  inp("min_price", { type: "number", min: 0, step: "any", value: form.min_price ?? "", placeholder: "none" });
  inp("max_price", { type: "number", min: 0, step: "any", value: form.max_price ?? "", placeholder: "none" });
  const defaultEvery = key ? d.default_every : (STATE ? STATE.interval : 60);
  inp("scan_every_minutes", { type: "number", min: 1, step: 1, value: form.scan_every_minutes ?? "", placeholder: "default (" + defaultEvery + ")" });
  inp("deal_pct", { type: "number", min: 1, max: 95, step: 1, value: Math.round((form.deal_pct ?? 0.2) * 100) });
  inp("max_pages", { type: "number", min: 1, max: 50, value: form.max_pages ?? 3 });
  inp("category_id", { value: form.category_id || "", placeholder: "optional" });
  inp("item_location_country", { value: form.item_location_country || "", placeholder: "any, or a code like US" });
  inp("min_sample", { type: "number", min: 1, value: form.min_sample });
  inp("deal_min_z", { type: "number", min: 0, step: 0.1, value: form.deal_min_z });
  inp("suspicious_pct", { type: "number", min: 1, max: 99, value: Math.round((form.suspicious_pct ?? 0.55) * 100) });
  inp("min_seller_score", { type: "number", min: 0, value: form.min_seller_score });
  inp("min_seller_pct", { type: "number", min: 0, max: 100, step: 0.1, value: form.min_seller_pct });
  inp("sold_window_days", { type: "number", min: 1, value: form.sold_window_days });
  inp("sold_min_sample", { type: "number", min: 1, value: form.sold_min_sample });
  const cond = new Set((form.condition_ids || []).map(Number));
  const condBoxes = CONDITIONS.map(([id, lab]) => h("label", {}, h("input", { type: "checkbox", value: id, checked: cond.has(id), "data-cond": "1" }), lab));
  const bo = new Set(form.buying_options || ["FIXED_PRICE"]);
  const boxFixed = h("input", { type: "checkbox", checked: bo.has("FIXED_PRICE") });
  const boxAuction = h("input", { type: "checkbox", checked: bo.has("AUCTION") });
  const chk = (name, val) => (f[name] = h("input", { type: "checkbox", checked: !!val }));
  chk("include_shipping", form.include_shipping !== false);
  chk("use_builtin_excludes", form.use_builtin_excludes !== false);
  chk("notify_suspicious", !!form.notify_suspicious);
  chk("check_stock", form.check_stock !== false);
  chk("check_variations", form.check_variations !== false);
  const radio = (val, title, text) => h("label", { class: "radio-card" },
    h("input", { type: "radio", name: "baseline", value: val, checked: (form.baseline || "auto") === val }), h("span", {}, h("b", {}, title), h("span", { class: "hint" }, text)));

  function values() {
    const num = (x) => (x.value === "" ? null : Number(x.value));
    const list = (x) => x.value.split(",").map((w) => w.trim()).filter(Boolean);
    const b = [];
    if (boxFixed.checked) b.push("FIXED_PRICE");
    if (boxAuction.checked) b.push("AUCTION");
    return {
      name: f.name.value, query: f.query.value,
      require_words: list(f.require_words), exclude_words: list(f.exclude_words),
      condition_ids: Array.from(app.querySelectorAll("[data-cond]")).filter((c) => c.checked).map((c) => Number(c.value)),
      buying_options: b,
      min_price: num(f.min_price), max_price: num(f.max_price),
      deal_pct: num(f.deal_pct) / 100, suspicious_pct: num(f.suspicious_pct) / 100,
      scan_every_minutes: num(f.scan_every_minutes),
      max_pages: num(f.max_pages), category_id: f.category_id.value.trim() || null,
      item_location_country: f.item_location_country.value.trim().toUpperCase() || null,
      min_sample: num(f.min_sample), deal_min_z: num(f.deal_min_z),
      min_seller_score: num(f.min_seller_score), min_seller_pct: num(f.min_seller_pct),
      sold_window_days: num(f.sold_window_days), sold_min_sample: num(f.sold_min_sample),
      baseline: (app.querySelector("input[name=baseline]:checked") || {}).value || "auto",
      include_shipping: f.include_shipping.checked, use_builtin_excludes: f.use_builtin_excludes.checked,
      notify_suspicious: f.notify_suspicious.checked,
      check_stock: f.check_stock.checked,
      check_variations: f.check_variations.checked,
    };
  }

  const preview = h("div", { class: "card preview" }, h("h2", {}, "Test search"),
    h("p", { class: "muted small" }, "Runs your search on eBay without saving, so you can check what it catches before you commit. Costs 1 to 4 API calls."));
  const testBtn = h("button", { type: "button", onclick: () => busy(testBtn, "Searching...", async () => {
    try { renderPreview(preview, await api("POST", "/api/test-search", { values: values() })); }
    catch (e) { toast(e.message, true); }
  }) }, "Test search");
  const saveBtn = h("button", { class: "primary", type: "submit" }, key ? "Save changes" : "Save and scan");
  const formEl = h("form", { class: "card", onsubmit: (e) => {
    e.preventDefault();
    busy(saveBtn, "Saving...", async () => {
      try {
        const res = key ? await api("PUT", `/api/items/${key}`, { values: values() }) : await api("POST", "/api/items", { values: values() });
        toast(key ? "Saved. Rescanning this item." : "Saved. First scan starting.");
        await refreshState();
        location.hash = "#/item/" + res.key;
      } catch (err) { toast(err.message, true); }
    });
  } },
    h("h2", {}, "What to watch"),
    field("Name", f.name, "Shown on the dashboard and in alerts. Renaming keeps the history."),
    field("Search words", f.query, "Typed into eBay search, like you would on the site."),
    field("Title must contain", f.require_words, "Comma separated. Every word must appear in the title. Use it to keep the exact model."),
    field("Exclude titles with", f.exclude_words, (form.default_exclude_words && form.default_exclude_words.length ? "Added to your defaults (" + words(form.default_exclude_words) + ") and " : "Added to ") + "the built-in junk list: for parts, broken, box only, as is, and more."),
    h("div", { class: "field" }, h("label", {}, "Condition"), h("div", { class: "checks" }, condBoxes), h("div", { class: "hint" }, "None ticked means any condition. Track new and used as separate items: their prices differ.")),
    h("div", { class: "field" }, h("label", {}, "Listing type"), h("div", { class: "checks" }, h("label", {}, boxFixed, "Buy It Now"), h("label", {}, boxAuction, "Auction")),
      h("div", { class: "hint" }, "Auction prices are current bids, not final prices. Leave auctions off unless you want them.")),
    h("div", { class: "row" }, field("Lowest price", f.min_price, "Skips accessories and junk priced far below the real thing."), field("Highest price", f.max_price, "Skips bundles and price typos.")),
    h("div", { class: "row" }, field("Scan every (minutes)", f.scan_every_minutes,
      "Blank follows the app's schedule (" + defaultEvery + " min). Shorter catches deals sooner but costs more API calls: Test search shows the daily cost.")),
    h("h2", { class: "mt8" }, "Alerts"),
    radio("auto", "Wait for real sales (recommended)", "Alerts start once " + (form.sold_min_sample || 8) + " listings have vanished between scans. Fewer false alarms, because asking prices run high."),
    radio("asking", "Alert right away", "Compare against asking prices from day one. Expect more alerts, some of them only cheap compared to overpriced listings."),
    h("div", { class: "row" }, field("Deal threshold (% below market)", f.deal_pct, "20 means alert at 20% or more below the median.")),
    h("div", { class: "field" }, h("label", { class: "inline" }, f.notify_suspicious, "Also push \u201ccheck carefully\u201d listings (new sellers, too good to be true, auctions)")),
    h("div", { class: "field" }, h("label", { class: "inline" }, f.check_stock, "Skip sold-out listings"),
      h("div", { class: "hint" }, "eBay search sometimes shows listings that are out of stock. pricewatch checks the stock of every possible deal before alerting, at 1 API call per 20 deals.")),
    h("div", { class: "field" }, h("label", { class: "inline" }, f.check_variations, "Price multi-option listings by the option you want"),
      h("div", { class: "hint" }, "A listing with several options (storage, color, size) shows its cheapest option's price. pricewatch looks up the options and uses the cheapest in-stock one that passes your required and excluded words. 1 API call per such listing, reused for 6 hours.")),
    h("details", { class: "adv" }, h("summary", {}, "Advanced"),
      h("div", { class: "row" }, field("Pages to fetch", f.max_pages, "200 listings per page, 1 API call each. Raise it when a scan says only part was fetched."), field("eBay category ID", f.category_id, "From an eBay category page URL.")),
      h("div", { class: "row" }, field("Item location country", f.item_location_country), field("Minimum listings for stats", f.min_sample)),
      h("div", { class: "row" }, field("Deal strength (robust z)", f.deal_min_z, "How unusual a price must be, not only how cheap. 2 is a good start."), field("Too good to be true (%)", f.suspicious_pct, "At or past this, a deal becomes \u201ccheck carefully\u201d.")),
      h("div", { class: "row" }, field("Minimum seller feedback", f.min_seller_score), field("Minimum seller rating (%)", f.min_seller_pct)),
      h("div", { class: "row" }, field("Sold window (days)", f.sold_window_days), field("Sales needed before alerts", f.sold_min_sample)),
      h("div", { class: "field" }, h("label", { class: "inline" }, f.include_shipping, "Compare price plus shipping")),
      h("div", { class: "field" }, h("label", { class: "inline" }, f.use_builtin_excludes, "Use the built-in junk list"))),
    h("div", { class: "actions" }, saveBtn, testBtn, h("a", { class: "btn", href: key ? "#/item/" + key : "#/" }, "Cancel")));

  render(app, h("div", { class: "head" }, h("div", {},
    h("div", { class: "small" }, h("a", { href: key ? "#/item/" + key : "#/" }, "\u2190 Back")),
    h("h1", {}, key ? "Edit " + d.name : "Add an item"),
    key ? h("div", { class: "muted small" }, "Changing the search or conditions drops listings that stop matching without counting them as sold, so your likely-sold price stays clean.") : null)),
    h("div", { class: "form-layout" }, formEl, preview));
  f.name.setAttribute("data-autofocus", "1");
}

function renderPreview(box, r) {
  CURRENCY = r.currency || CURRENCY;
  const kids = [h("h2", {}, "Test search results")];
  const sm = r.summary;
  kids.push(h("div", { class: "tiles" },
    tile("Matching on eBay", r.total.toLocaleString(), r.complete ? "all fetched" : "fetched " + r.fetched),
    tile("Clean listings", String(r.kept), r.excluded + " filtered out"),
    tile("Asking median", sm ? money(sm.median) : "n/a", sm ? "middle half " + money(sm.p25, { whole: true }) + " to " + money(sm.p75, { whole: true }) : "")));
  if (!r.complete) kids.push(h("div", { class: "box warn small" }, "This search matches " + r.total.toLocaleString() + " listings, but " + r.max_pages + " pages fetch " + (r.max_pages * 200) +
    ". Sold tracking needs every listing. Set Pages to fetch to " + r.pages_needed + " (Advanced), or narrow the search."));
  if (sm === null) kids.push(h("div", { class: "box warn small" }, "Fewer than " + r.min_sample + " clean listings. Stats need more. Loosen the filters or broaden the search."));
  kids.push(h("p", { class: "small muted" }, "This test used " + r.calls + (r.calls === 1 ? " API call." : " API calls.") + " Scanning this item costs about " + r.calls_per_day.toLocaleString() + " calls a day at this schedule."));
  if (r.option_groups) kids.push(h("p", { class: "small" }, r.option_groups + (r.option_groups === 1 ? " listing has" : " listings have") +
    " several options (storage, color, size). " + r.priced_by_option + " of them " + (r.priced_by_option === 1 ? "has" : "have") +
    " an option that matches your filters, priced at that option. Their titles show the option in [brackets]."));
  if (r.unbuyable) kids.push(h("p", { class: "small" }, r.unbuyable + (r.unbuyable === 1 ? " cheap listing is" : " cheap listings are") + " sold out or ended on eBay, so " + (r.unbuyable === 1 ? "it was" : "they were") + " filtered out."));
  (r.check_warnings || []).forEach((w) => kids.push(h("div", { class: "box warn small" }, w)));
  if (r.reasons.length) kids.push(h("h3", {}, "Filtered out"), h("ul", { class: "reason-list" }, r.reasons.map(([k, n]) => h("li", {}, k + " \u00d7" + n))));
  if (r.cheapest.length) kids.push(h("h3", { class: "mt14" }, "Cheapest clean listings"), ...r.cheapest.map((l) => listingRow(l)));
  if (r.excluded_examples.length) kids.push(h("details", { class: "mt12" }, h("summary", {}, "Examples of filtered-out listings"),
    ...r.excluded_examples.map((l) => listingRow(l, [h("span", { class: "badge warn" }, l.reason)]))));
  box.replaceChildren(...kids);
}

// ---------- alerts, archived, log, settings ----------

async function pageAlerts(app) {
  setNav("alerts");
  const d = await api("GET", "/api/alerts");
  CURRENCY = d.currency || CURRENCY;
  render(app, h("div", { class: "head" }, h("div", {}, h("h1", {}, "Alerts"), h("div", { class: "muted small" }, "Every alert pushed, newest first."))),
    h("div", { class: "card" }, d.alerts.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["When", "Item", "Type", "Price", "Below", "Listing"].map((c, i) => h("th", { class: i === 3 || i === 4 ? "r" : "" }, c)))),
      h("tbody", {}, d.alerts.map((a) => h("tr", {}, h("td", { class: "nowrap" }, when(a.ts)), h("td", {}, h("a", { href: "#/item/" + a.item_key }, a.item_name)),
        h("td", {}, h("span", { class: "badge " + (a.kind === "deal" ? "good" : "warn") }, a.kind === "deal" ? "Deal" : "Check carefully")),
        h("td", { class: "r num" }, money(a.total)), h("td", { class: "r num" }, pct(a.pct_below) + " vs " + money(a.baseline, { whole: true })),
        h("td", {}, h("a", { href: a.url, target: "_blank", rel: "noopener noreferrer" }, a.title))))))) :
      h("p", { class: "muted" }, "No alerts yet. Items in their learning period show possible deals on their own page without alerting.")));
}

async function pageArchived(app) {
  setNav("archived");
  const d = await api("GET", "/api/archived");
  const rows = d.archived.map((a) => {
    const sel = h("select", {}, h("option", { value: "" }, "Merge history into..."), d.items.map((i) => h("option", { value: i.key }, i.name)));
    sel.addEventListener("change", async () => {
      if (!sel.value) return;
      const target = sel.options[sel.selectedIndex].text;
      if (!(await confirmModal("Merge history?", "Every scan of \u201c" + a.name + "\u201d joins \u201c" + target + "\u201d. Use it when you renamed an item outside this page.", "Merge"))) { sel.value = ""; return; }
      await api("POST", `/api/archived/${a.key}/merge`, { into: sel.value });
      toast("Merged."); route();
    });
    return h("div", { class: "card" }, h("div", { class: "head m0" },
      h("div", {}, h("h3", {}, h("a", { href: "#/item/" + a.key }, a.name)),
        h("div", { class: "muted small" }, a.runs + " scans" + (a.first ? ", " + when(a.first) + " to " + when(a.last) : "") + (a.last_median ? ". Last asking median " + money(a.last_median) : ""))),
      h("div", { class: "actions" },
        a.restorable ? h("button", { class: "primary", onclick: async () => {
          try { const r = await api("POST", `/api/archived/${a.key}/restore`); toast("Restored. Scanning now."); await refreshState(); location.hash = "#/item/" + r.key; }
          catch (e) { toast(e.message, true); }
        } }, "Restore") : null,
        d.items.length ? sel : null,
        h("button", { class: "danger", onclick: async () => {
          if (!(await confirmModal("Delete history forever?", "Every scan, listing and alert of \u201c" + a.name + "\u201d is erased. This cannot be undone.", "Delete forever", true))) return;
          await api("DELETE", `/api/archived/${a.key}`, { confirm: a.key }); toast("Deleted."); await refreshState(); route();
        } }, "Delete forever"))));
  });
  render(app, h("div", { class: "head" }, h("div", {}, h("h1", {}, "Archived"), h("div", { class: "muted small" }, "Items you stopped watching. Their history stays until you delete it."))),
    rows.length ? rows : h("div", { class: "card" }, h("p", { class: "muted" }, "Nothing archived.")));
}

async function pageLog(app) {
  setNav("log");
  const pre = h("pre", { class: "log" });
  const follow = h("input", { type: "checkbox", checked: true });
  render(app, h("div", { class: "head" }, h("div", {}, h("h1", {}, "Log"), h("div", { class: "muted small" }, "The same output as docker logs and pricewatch.log. Updates every 5 seconds.")),
    h("label", { class: "inline" }, follow, "Follow new lines")), pre);
  const load = async () => {
    const d = await api("GET", "/api/log?lines=600");
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
    pre.textContent = d.lines.join("\n") || "(empty)";
    if (follow.checked && (atBottom || !pre.dataset.loaded)) pre.scrollTop = pre.scrollHeight;
    pre.dataset.loaded = "1";
  };
  await load();
  pageTimer = setInterval(load, 5000);
  app._timer = pageTimer;
}

async function pageSettings(app) {
  setNav("settings");
  const st = await api("GET", "/api/settings");
  if (st.config_error) {
    render(app, h("div", { class: "card" }, h("h2", {}, "config.yaml has a problem"), h("p", {}, st.config_error), h("p", { class: "muted" }, "Fix it in the ZimaOS Files app (AppData/pricewatch/config.yaml). This page reloads it on its own.")));
    return;
  }
  const field = (label, control, hint) => h("div", { class: "field" }, h("label", {}, label), control, hint ? h("div", { class: "hint" }, hint) : null);
  const cid = h("input", { type: "text", placeholder: st.client_id === "(empty)" ? "YourApp-PRD-..." : "leave blank to keep " + st.client_id, autocomplete: "off" });
  const sec = h("input", { type: "password", placeholder: st.client_secret === "(empty)" ? "PRD-..." : "leave blank to keep the current one", autocomplete: "new-password" });
  const market = h("select", {}, st.marketplaces.map((m) => h("option", { value: m, selected: m === st.marketplace }, m)));
  const zip = h("input", { type: "text", value: st.ship_to_zip, placeholder: "optional" });
  const country = h("input", { type: "text", value: st.ship_to_country, placeholder: "US" });
  const keyResult = h("div");
  const showCheck = (r) => keyResult.replaceChildren(h("div", { class: "box small mt10 " + (r.ok ? "good" : "bad") },
    h("b", {}, r.message), (r.problems || []).length ? h("ul", { class: "reason-list" }, r.problems.map((p) => h("li", {}, p))) : null,
    r.help ? h("ol", { class: "reason-list" }, r.help.map((p) => h("li", {}, p))) : null));
  const saveKeys = h("button", { class: "primary", onclick: () => busy(saveKeys, "Saving...", async () => {
    try {
      await api("POST", "/api/settings", { client_id: cid.value.trim(), client_secret: sec.value.trim(), marketplace: market.value, ship_to_zip: zip.value.trim(), ship_to_country: country.value.trim() });
      showCheck(await api("POST", "/api/check-keys"));
      toast("Saved."); cid.value = ""; sec.value = "";
      setTimeout(refreshState, 1500);
    } catch (e) { toast(e.message, true); }
  }) }, "Save and test keys");
  const checkBtn = h("button", { onclick: () => busy(checkBtn, "Checking...", async () => showCheck(await api("POST", "/api/check-keys"))) }, "Test keys");

  const every = h("input", { type: "number", min: 1, value: st.scan_every_minutes ?? "", placeholder: String(st.default_every) });
  const saveEvery = h("button", { class: "primary", onclick: () => busy(saveEvery, "Saving...", async () => {
    try { await api("POST", "/api/settings", { scan_every_minutes: every.value === "" ? null : Number(every.value) }); toast("Saved. The next scan follows the new interval."); setTimeout(refreshState, 1500); }
    catch (e) { toast(e.message, true); }
  }) }, "Save");

  const pw = h("input", { type: "password", autocomplete: "new-password", placeholder: st.password_set ? "new password" : "choose a password" });
  const savePw = h("button", { class: "primary", onclick: () => busy(savePw, "Saving...", async () => {
    if (!pw.value) { toast("Type a password first.", true); return; }
    try { await api("POST", "/api/settings", { web_password: pw.value }); toast("Password set. Log in with it next time."); pw.value = ""; route(); }
    catch (e) { toast(e.message, true); }
  }) }, st.password_set ? "Change password" : "Set password");
  const clearPw = st.password_set && !st.password_from_env ? h("button", { class: "danger", onclick: async () => {
    if (!(await confirmModal("Remove the password?", "Anyone on your home network can then open this page.", "Remove", true))) return;
    await api("POST", "/api/settings", { web_password: "" }); toast("Password removed."); route();
  } }, "Remove password") : null;

  render(app, 
    h("div", { class: "head" }, h("div", {}, h("h1", {}, "Settings"), h("div", { class: "muted small" }, "Saved to " + st.config_path + ". Items are saved in the database, not this file."))),
    h("div", { class: "card" }, h("h2", {}, "eBay keys"),
      h("p", { class: "muted small" }, "From developer.ebay.com > Application Keys, Production column. Current: App ID " + st.client_id + " (" + st.client_id_source + "), Cert ID " + st.client_secret + "."),
      st.keys_from_env ? h("div", { class: "box warn small mb12" }, "Keys come from environment variables in the app settings. Those win over anything saved here.") : null,
      h("div", { class: "row" }, field("App ID (Client ID)", cid), field("Cert ID (Client Secret)", sec)),
      h("div", { class: "row" }, field("Marketplace", market), field("Your zip code", zip, "So prices include real shipping to you."), field("Country", country)),
      h("div", { class: "actions" }, saveKeys, checkBtn), keyResult),
    alertsCard(st, field),
    discordCard(st, field),
    h("div", { class: "card" }, h("h2", {}, "Scanning"),
      h("div", { class: "row" }, field("Minutes between scans", every, "Blank uses the app default (" + st.default_every + "). Each item costs 1 API call per 200 listings, per scan. eBay allows about 5,000 a day.")),
      h("div", { class: "actions" }, saveEvery)),
    h("div", { class: "card" }, h("h2", {}, "Page password"),
      h("p", { class: "muted small" }, st.password_set ? "This page asks for a password." : "No password. Anyone on your home network can open this page. Set one if others share your network."),
      st.password_from_env ? h("p", { class: "small" }, "Set by the PRICEWATCH_WEB_PASSWORD environment variable.") : h("div", { class: "row" }, field("Password", pw)),
      st.password_from_env ? null : h("div", { class: "actions" }, savePw, clearPw)),
    updatesCard(),
    h("p", { class: "muted small pad" }, "pricewatch " + (STATE ? STATE.version : "") + ". Database: " + st.database));
}

// ---------- settings: phone alerts ----------

const NTFY_STORES = [
  ["Android (Google Play)", "https://play.google.com/store/apps/details?id=io.heckel.ntfy"],
  ["iPhone (App Store)", "https://apps.apple.com/us/app/ntfy/id1625396347"],
  ["Android (F-Droid)", "https://f-droid.org/en/packages/io.heckel.ntfy/"],
];

function randomTopic() {
  const abc = "abcdefghijkmnpqrstuvwxyz23456789";  // no look-alikes (l, 1, o, 0)
  const bytes = crypto.getRandomValues(new Uint8Array(10));
  return "pricewatch-" + Array.from(bytes, (b) => abc[b % abc.length]).join("");
}

/* Copy that also works on plain http (a NAS address), where the clipboard API is off. */
function copyButton(text, label) {
  return h("button", { type: "button", class: "small", onclick: async (e) => {
    let ok = false;
    try { if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); ok = true; } } catch (_) { ok = false; }
    if (!ok) {
      const t = h("textarea", { class: "offscreen", readonly: true }, text);
      document.body.append(t); t.select();
      try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
      t.remove();
    }
    toast(ok ? "Copied." : "Select the text and copy it by hand.", !ok);
    if (ok) { e.target.textContent = "Copied"; setTimeout(() => { e.target.textContent = label || "Copy"; }, 1500); }
  } }, label || "Copy");
}

function alertsCard(st, field) {
  const card = h("div", { class: "card", id: "phone-alerts" });
  const save = async (body, msg) => {
    await api("POST", "/api/settings", body);
    if (msg) toast(msg);
    const fresh = await api("GET", "/api/settings");
    card.replaceWith(alertsCard(fresh, field));
  };
  const on = !!st.ntfy_topic;
  const step = (n, title, ...body) => h("div", { class: "step" }, h("div", { class: "step-n" }, String(n)), h("div", { class: "step-body" }, h("h3", {}, title), ...body));

  // step 2: connect the phone
  let connect;
  if (!on) {
    const make = h("button", { class: "primary", onclick: () => busy(make, "Creating...", () => save({ ntfy_topic: randomTopic() }, "Topic created. Now subscribe on your phone.").catch((e) => toast(e.message, true))) }, "Create my private topic");
    connect = [h("p", { class: "small" }, "pricewatch sends alerts to a topic, a private channel name. Your phone subscribes to the same name. A random name keeps strangers out, because anyone who knows the name can read the alerts."), h("div", { class: "actions" }, make)];
  } else {
    connect = [
      h("div", { class: "connect" },
        h("div", { class: "connect-col" }, h("h4", {}, "Android"),
          h("img", { class: "qr", src: "/api/ntfy-qr.svg?t=" + encodeURIComponent(st.ntfy_topic), alt: "QR code that subscribes the ntfy app to your topic", width: 168, height: 168 }),
          h("p", { class: "small" }, "Point your phone camera at this code and tap the link. The ntfy app opens and subscribes."),
          h("p", { class: "small" }, "Reading this on your phone? ", h("a", { href: st.ntfy_app_link }, "Tap here to subscribe"), ".")),
        h("div", { class: "connect-col" }, h("h4", {}, "iPhone"),
          h("ol", { class: "small steps-list" },
            h("li", {}, "Open the ntfy app and tap ", h("b", {}, "+"), "."),
            h("li", {}, "Type this topic exactly:", h("div", { class: "topic-line" }, h("code", { class: "topic" }, st.ntfy_topic), copyButton(st.ntfy_topic))),
            h("li", {}, st.ntfy_server === "https://ntfy.sh" ? "Leave the server as it is and tap Subscribe." : "Turn on \u201cUse another server\u201d, enter " + st.ntfy_server + ", and tap Subscribe."),
            h("li", {}, "Allow notifications when your iPhone asks.")))),
    ];
  }

  // step 3: test
  const result = h("div");
  const test = h("button", { class: on ? "primary" : "", disabled: !on, onclick: () => busy(test, "Sending...", async () => {
    try {
      const r = await api("POST", "/api/test-notify");
      result.replaceChildren(h("div", { class: "box small mt10 " + (r.ok ? "good" : "bad") },
        h("b", {}, r.ok ? "Sent. It should reach your phone within a few seconds." : r.message),
        h("div", { class: "mt8" }, "Nothing arrived?"),
        h("ul", { class: "reason-list" },
          h("li", {}, "Check the topic in the app matches ", h("code", {}, st.ntfy_topic || ""), " exactly. Capital letters count."),
          h("li", {}, "iPhone: Settings > Notifications > ntfy > Allow Notifications."),
          h("li", {}, "Android: open ntfy, tap the topic, then the three dots > Send test notification. If that fails too, the phone blocks ntfy. Allow its notifications and turn off battery optimization for it.")),
      ));
    } catch (e) { toast(e.message, true); }
  }) }, "Send a test alert");

  // what to send
  const box = (checked, disabled, onchange) => h("input", { type: "checkbox", checked, disabled, onchange });
  const opts = h("div", { class: "stack" },
    h("label", { class: "inline" }, box(true, true), "Deals: listings well below the going price"),
    h("label", { class: "inline" }, box(st.notify_suspicious, false, (e) => save({ defaults: { notify_suspicious: e.target.checked } }, "Saved. Items with their own setting keep it.").catch((x) => toast(x.message, true))),
      "Check carefully: cheap listings with warning signs (new seller, vague title)"),
    h("label", { class: "inline" }, box(st.notify_problems, false, (e) => save({ notify_problems: e.target.checked }, "Saved.").catch((x) => toast(x.message, true))),
      "Problems: eBay rejects your keys or scans keep failing, and again when it works"));

  // own name / own server
  const own = h("input", { type: "text", value: st.ntfy_topic, placeholder: "pricewatch-yourname-k3j9", autocomplete: "off" });
  const server = h("input", { type: "text", value: st.ntfy_server, placeholder: "https://ntfy.sh" });
  const saveOwn = h("button", { onclick: () => busy(saveOwn, "Saving...", () => save({ ntfy_topic: own.value.trim(), ntfy_server: server.value.trim() }, "Saved. Subscribe to the new name on your phone.").catch((e) => toast(e.message, true))) }, "Save");
  const advanced = h("details", { class: "mt12" }, h("summary", { class: "small" }, "Use my own topic name or ntfy server"),
    h("div", { class: "row mt10" }, field("Topic", own, "Letters, numbers, - and _. Hard to guess."), field("Server", server, "Keep https://ntfy.sh unless you run your own.")),
    h("div", { class: "actions" }, saveOwn));

  const off = on && !st.ntfy_from_env ? h("button", { class: "danger", onclick: async () => {
    if (!(await confirmModal("Turn off phone alerts?", "pricewatch stops sending to your phone. You can set it up again any time.", "Turn off", true))) return;
    save({ ntfy_topic: "" }, "Phone alerts off.").catch((e) => toast(e.message, true));
  } }, "Turn off phone alerts") : null;

  render(card,
    h("div", { class: "card-head" }, h("h2", {}, "Phone alerts"), h("span", { class: "badge " + (on ? "good" : "") }, on ? "On" : "Off")),
    h("p", { class: "muted small" }, "Free, through the ntfy app. No account and no sign-up. A deal reaches your phone within seconds of the scan that finds it."),
    st.ntfy_from_env ? h("div", { class: "box warn small mb12" }, "The topic comes from the PRICEWATCH_NTFY_TOPIC setting in the app's environment, which wins over this page.") : null,
    step(1, "Get the ntfy app", h("div", { class: "actions" }, NTFY_STORES.map(([label, url]) => h("a", { class: "btn", href: url, target: "_blank", rel: "noopener" }, label)))),
    step(2, on ? "Subscribe on your phone" : "Create your private topic", ...connect),
    step(3, "Test it", h("div", { class: "actions" }, test), result),
    step(4, "Choose what to send", opts),
    advanced,
    off ? h("div", { class: "actions mt14" }, off) : null);
  return card;
}

function discordCard(st, field) {
  const discord = h("input", { type: "password", placeholder: st.discord ? "set. Leave blank to keep" : "https://discord.com/api/webhooks/...", autocomplete: "off" });
  const saveD = h("button", { class: "primary", onclick: () => busy(saveD, "Saving...", async () => {
    if (!discord.value.trim()) { toast("Paste a webhook link first.", true); return; }
    try { await api("POST", "/api/settings", { discord_webhook: discord.value.trim() }); discord.value = ""; toast("Saved."); route(); } catch (e) { toast(e.message, true); }
  }) }, "Save");
  const clear = st.discord ? h("button", { onclick: async () => { await api("POST", "/api/settings", { discord_webhook: "" }); toast("Discord alerts off."); route(); } }, "Remove") : null;
  return h("details", { class: "card" }, h("summary", {}, h("h2", { class: "inline-h" }, "Discord alerts"), h("span", { class: "muted small" }, st.discord ? " On" : " Optional")),
    h("p", { class: "muted small mt10" }, "Sends the same alerts to a Discord channel. In Discord: Server settings > Integrations > Webhooks > New Webhook > Copy Webhook URL."),
    h("div", { class: "row" }, field("Webhook link", discord)), h("div", { class: "actions" }, saveD, clear));
}

// ---------- settings: updates ----------

function updatesCard() {
  const card = h("div", { class: "card" });
  const paint = (up) => {
    if (!up) { render(card, h("h2", {}, "Updates"), h("p", { class: "muted small" }, "Updates are available when pricewatch runs as the NAS app.")); return; }
    const short = (r) => (r || "").slice(0, 7);
    let status;
    if (up.installing) status = h("div", { class: "box good small" }, "Updating now. The page comes back on its own in about a minute.");
    else if (up.available) status = h("div", { class: "box good small" }, h("b", {}, "A new version is ready"), up.latest_created ? " (built " + when(up.latest_created) + ")." : ".",
      up.changes.length ? h("div", { class: "mt8" }, "What changed:", h("ul", { class: "reason-list" }, up.changes.map((c) => h("li", {}, c)))) : null);
    else if (up.error) status = h("div", { class: "box warn small" }, up.error);
    else if (!up.current) status = h("p", { class: "small" }, "This copy runs from source code, not the published app, so it does not update itself.");
    else status = h("p", { class: "small" }, up.checked_at ? "You have the newest version. Checked " + ago(up.checked_at) + "." : "Checks for a new version every 6 hours.");
    const check = h("button", { onclick: () => busy(check, "Checking...", async () => {
      try { const r = await api("POST", "/api/update/check"); paint(r); if (!r.available && !r.error) toast("You have the newest version."); } catch (e) { toast(e.message, true); }
    }) }, "Check now");
    const install = up.available && up.can_install && !up.installing ? h("button", { class: "primary", onclick: (e) => installUpdate(e.target) }, "Update now") : null;
    const auto = h("label", { class: "inline" }, h("input", { type: "checkbox", checked: up.auto, disabled: !up.can_install, onchange: async (e) => {
      try { await api("POST", "/api/settings", { auto_update: e.target.checked }); toast(e.target.checked ? "pricewatch installs new versions on its own, between scans." : "Updates wait for you to click Update now."); refreshState(); }
      catch (x) { toast(x.message, true); }
    } }), "Install new versions on their own, between scans");
    const manual = !up.can_install && up.current ? h("div", { class: "box small mt12" },
      h("b", {}, "The Update button needs one change."), " ", up.why_not ? "Right now " + up.why_not + ". " : "",
      "Reinstall with the newest compose file from the README (ZimaOS section), which adds it. Or update by hand over SSH, in the folder that holds docker-compose.yml (on ZimaOS: /var/lib/casaos/apps/pricewatch):",
      h("div", { class: "topic-line" }, h("code", { class: "cmd" }, up.ssh_command), copyButton(up.ssh_command))) : null;
    const last = up.last_result ? h("p", { class: "small muted mt10" }, "Last update " + ago(up.last_result.ts) + ": " + up.last_result.message + ".") : null;
    render(card, h("h2", {}, "Updates"),
      h("p", { class: "muted small" }, "Version " + (STATE ? STATE.version : "") + (up.current ? ", build " + short(up.current) : "") + ". Your items, history and settings stay through every update."),
      status, h("div", { class: "actions mt12" }, install, check), h("div", { class: "mt12" }, auto), manual, last);
  };
  paint(STATE && STATE.update);
  return card;
}

function showLogin() {
  if ($("#login-form")) return;
  const pw = h("input", { type: "password", autocomplete: "current-password", autofocus: true });
  const btn = h("button", { class: "primary", type: "submit" }, "Log in");
  render($("#app"), h("form", { id: "login-form", class: "card login", onsubmit: async (e) => {
    e.preventDefault();
    try { await api("POST", "/api/login", { password: pw.value }); location.reload(); } catch (err) { toast(err.message, true); }
  } }, h("h2", {}, "pricewatch"), h("div", { class: "field" }, h("label", {}, "Password"), pw), btn));
  $("#status").replaceChildren();
  pw.focus();
}

// ---------- router ----------

let currentSlot = null;

/* Each page renders into its own detached container, shown only once it is ready and only if
   you have not moved on. A slow page can never paint over the one you clicked next. */
async function route() {
  if (pageTimer) { clearInterval(pageTimer); pageTimer = null; }
  onStateChange.length = 0;
  hideTip();
  const slot = h("div");
  currentSlot = slot;
  formDirty = false;
  const parts = location.hash.replace(/^#\/?/, "").split("/");
  try {
    if (!parts[0]) { await pageHome(slot); onStateChange.push(() => pageHome(slot)); }
    else if (parts[0] === "item") { await pageItem(slot, parts[1]); onStateChange.push(() => pageItem(slot, parts[1])); }
    else if (parts[0] === "add") await pageForm(slot, null);
    else if (parts[0] === "edit") await pageForm(slot, parts[1]);
    else if (parts[0] === "alerts") await pageAlerts(slot);
    else if (parts[0] === "archived") await pageArchived(slot);
    else if (parts[0] === "log") await pageLog(slot);
    else if (parts[0] === "settings") await pageSettings(slot);
    else render(slot, h("p", {}, "Page not found. ", h("a", { href: "#/" }, "Back to items")));
  } catch (e) {
    if (e.message === "login required") return;
    render(slot, h("div", { class: "card" }, h("h2", {}, "Something went wrong"), h("p", {}, e.message)));
  }
  if (currentSlot !== slot) { if (pageTimer && slot._timer === pageTimer) clearInterval(pageTimer); return; }
  render($("#app"), slot);
  const focus = slot.querySelector("[data-autofocus]");
  if (focus) focus.focus();
  if (STATE) renderBanner();
}

let resizeTimer = null;
addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => { if (location.hash.startsWith("#/item/")) route(); }, 250);
});
addEventListener("hashchange", route);
addEventListener("keydown", (e) => { if (e.key === "Escape") document.querySelectorAll(".modal-bg").forEach((m) => m.remove()); });

(async function start() {
  await refreshState();
  await route();
  setInterval(refreshState, 5000);
})();

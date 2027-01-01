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

/* One y-scale with round ticks, one time axis. Shared by both line charts. */
function chartScale(W, H, M, t0, t1, vals, dailyLabels) {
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
  const axes = () => {
    const g = s("g", { class: "axis" });
    ticks.forEach((v) => {
      g.append(s("line", { class: "gridline", x1: M.l, x2: W - M.r, y1: y(v), y2: y(v) }));
      g.append(s("text", { x: M.l - 8, y: y(v) + 4, "text-anchor": "end" }, money(v, { whole: v1 - v0 > 50 })));
    });
    const days = (t1 - t0) / 864e5;
    const fit = Math.min(7, Math.floor((W - M.l - M.r) / 90));
    // a daily line gets at most one label per day, so no date repeats
    const nx = t1 === t0 ? 0 : dailyLabels ? Math.max(1, Math.min(Math.round(days), fit)) : Math.max(2, fit);
    for (let i = 0; i <= nx; i++) {
      const t = nx ? t0 + ((t1 - t0) * i) / nx : t0;
      const d = new Date(t);
      const lab = days < 2 && !dailyLabels ? d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }) : dayLabel(d);
      g.append(s("text", { x: x(t), y: H - 8, "text-anchor": !nx ? "middle" : i === 0 ? "start" : i === nx ? "end" : "middle" }, lab));
    }
    g.append(s("line", { class: "baseline", x1: M.l, x2: W - M.r, y1: H - M.b, y2: H - M.b }));
    return g;
  };
  return { x, y, axes };
}

function drawChart(wrap, ask, sold, events) {
  const W = Math.max(320, wrap.clientWidth), H = 280;
  const M = { l: 62, r: W < 520 ? 96 : 116, t: 12, b: 28 };
  const all = ask.concat(sold);
  const t0 = Math.min(...all.map((p) => p.t)), t1 = Math.max(...all.map((p) => p.t));
  const vals = [];
  ask.forEach((p) => { vals.push(p.v); if (p.lo != null) vals.push(p.lo); if (p.hi != null) vals.push(p.hi); });
  sold.forEach((p) => vals.push(p.v));
  const { x, y, axes } = chartScale(W, H, M, t0, t1, vals);

  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img",
    "aria-label": "Price over time: asking median and likely-sold median. The scan history tab has the same numbers as a table." });
  svg.append(axes());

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
  if (l.model) meta.push(h("span", { class: "badge" }, l.model));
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

// ---------- tracked models ----------

/* Color follows the model: its place in the watch's saved list, never its rank or price.
   8 fixed slots; a 9th model reuses slot 1 with a dashed line, and so on. */
const MODEL_SLOTS = 8;
function modelStyle(i) {
  const n = (i % MODEL_SLOTS) + 1;
  return { cls: "m" + n + (i >= MODEL_SLOTS ? " dash" : ""), color: "var(--m" + n + ")", dashed: i >= MODEL_SLOTS };
}
// daily medians ("2026-05-01") at local noon, so the date on the axis is the day it was measured
function modelSeries(models) {
  return (models || []).map((m, i) => Object.assign({ name: m.name, key: m.key,
    pts: (m.series || []).map(([d, v]) => ({ t: new Date(d + "T12:00:00").getTime(), v, d })) }, modelStyle(i)));
}
function modelLegend(models) {
  return h("div", { class: "legend-inline" }, modelSeries(models).map((m) =>
    h("span", {}, h("span", { class: "swatch " + m.cls }), m.name)));
}

function modelChart(models) {
  const wrap = h("div", { class: "chart" });
  const series = modelSeries(models).filter((m) => m.pts.length);
  if (!series.length) {
    wrap.append(h("div", { class: "empty-chart" }, "No price data in this range yet. Each model's line starts after its first clean scan."));
    return wrap;
  }
  requestAnimationFrame(() => drawModelChart(wrap, series));
  return wrap;
}

/* One line per model, daily median. One y-axis. Crosshair tooltip lists every model on that day.
   Direct labels at the line ends for up to 4 models; the legend names them all. */
function drawModelChart(wrap, series) {
  const W = Math.max(320, wrap.clientWidth), H = 300;
  const labels = series.length <= 4;
  const M = { l: 62, r: labels ? (W < 520 ? 110 : 150) : 16, t: 12, b: 28 };
  const all = series.flatMap((m) => m.pts);
  const t0 = Math.min(...all.map((p) => p.t)), t1 = Math.max(...all.map((p) => p.t));
  const { x, y, axes } = chartScale(W, H, M, t0, t1, all.map((p) => p.v), true);
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img",
    "aria-label": "Daily median price per model: " + series.map((m) => m.name).join(", ") + ". The table below has the latest numbers." });
  svg.append(axes());
  series.forEach((m) => {
    if (m.pts.length > 1) svg.append(s("path", {
      d: m.pts.map((p, i) => (i ? "L" : "M") + x(p.t).toFixed(1) + " " + y(p.v).toFixed(1)).join(" "),
      fill: "none", stroke: m.color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round",
      "stroke-dasharray": m.dashed ? "6 4" : null }));
    else svg.append(s("circle", { cx: x(m.pts[0].t), cy: y(m.pts[0].v), r: 4, fill: m.color, stroke: "var(--surface-1)", "stroke-width": 2 }));
  });
  if (labels) {
    const ends = series.map((m) => ({ y: y(m.pts[m.pts.length - 1].v), text: m.name })).sort((a, b) => a.y - b.y);
    for (let i = 1; i < ends.length; i++) if (ends[i].y - ends[i - 1].y < 15) ends[i].y = ends[i - 1].y + 15;
    const over = ends.length ? ends[ends.length - 1].y - (H - M.b) : 0;
    if (over > 0) ends.forEach((e) => (e.y -= over));
    const room = M.r - 12;
    ends.forEach((e) => svg.append(s("text", { class: "end-label", x: W - M.r + 8, y: e.y + 4 },
      e.text.length * 7 > room ? e.text.slice(0, Math.max(4, Math.floor(room / 7) - 1)) + "\u2026" : e.text)));
  }
  const cross = s("line", { class: "cross", y1: M.t, y2: H - M.b, visibility: "hidden" });
  const dots = series.map((m) => s("circle", { r: 5, fill: m.color, stroke: "var(--surface-1)", "stroke-width": 2, visibility: "hidden" }));
  svg.append(cross, ...dots);
  const days = Array.from(new Set(all.map((p) => p.t))).sort((a, b) => a - b);
  const hit = s("rect", { x: M.l, y: M.t, width: W - M.l - M.r, height: H - M.t - M.b, fill: "transparent" });
  hit.addEventListener("mousemove", (evt) => {
    const rect = svg.getBoundingClientRect();
    const t = t0 + ((((evt.clientX - rect.left) / rect.width) * W - M.l) / (W - M.l - M.r)) * (t1 - t0);
    const day = days.reduce((b, d) => (Math.abs(d - t) < Math.abs(b - t) ? d : b), days[0]);
    cross.setAttribute("x1", x(day)); cross.setAttribute("x2", x(day)); cross.setAttribute("visibility", "visible");
    const rows = [];
    series.forEach((m, i) => {
      const p = m.pts.find((q) => q.t === day);
      dots[i].setAttribute("visibility", p ? "visible" : "hidden");
      if (!p) return;
      dots[i].setAttribute("cx", x(p.t)); dots[i].setAttribute("cy", y(p.v));
      rows.push([m.name, money(p.v), m.cls]);
    });
    showTip(evt, dayLabel(new Date(day)) + ", daily median", rows);
  });
  hit.addEventListener("mouseleave", () => { cross.setAttribute("visibility", "hidden"); dots.forEach((e) => e.setAttribute("visibility", "hidden")); hideTip(); });
  svg.append(hit);
  wrap.replaceChildren(svg);
}

function modelTable(d) {
  const st = modelSeries(d.models);
  return h("div", { class: "table-wrap" }, h("table", { class: "model-table" },
    h("thead", {}, h("tr", {}, ["Model", "Median", "Lowest", "Listings", "Deals now"].map((c, i) => h("th", { class: i ? "r" : "" }, c)))),
    h("tbody", {}, d.models.map((m, i) => h("tr", {},
      h("td", { class: "name" }, h("span", { class: "swatch " + st[i].cls }), m.name,
        m.words ? h("div", { class: "small muted plain" }, "title has: " + m.words.join(", "))
          : m.values.length > 1 || m.values[0] !== m.name ? h("div", { class: "small muted plain" }, m.values.join(" + ")) : null,
        m.error ? h("div", {}, h("span", { class: "badge bad", title: m.error }, "Last scan failed")) : null,
        !m.error && m.learning ? h("div", {}, h("span", { class: "badge warn" }, "Learning")) : null,
        (m.warnings || []).map((w) => h("div", { class: "small warn-text plain" }, w))),
      h("td", { class: "r num" }, m.median != null ? money(m.median) : "n/a"),
      h("td", { class: "r num" }, m.lowest != null ? money(m.lowest) : "n/a"),
      h("td", { class: "r num" }, String(m.listings ?? 0)),
      h("td", { class: "r num" }, m.deals ? h("span", { class: "badge good" }, String(m.deals)) : "0"))))));
}

function modelNotices(d) {
  const out = [];
  (d.new_models || []).forEach((v) => out.push(h("div", { class: "box good small" },
    h("b", {}, "New model found: "), v.value + " (" + v.count + " listings). Not tracked until you tick it. ",
    h("a", { href: "#/edit/" + d.key }, "Edit the watch"))));
  if (d.discovery_error) out.push(h("div", { class: "box warn small" },
    "The daily model check failed: " + d.discovery_error + ". Scans keep using your ticked models."));
  return out;
}

function statusText(item) {
  const last = item.last;
  if (!item.enabled) return h("span", { class: "badge" }, "Paused");
  if (!last) return h("span", { class: "badge" }, "Waiting for first scan");
  if (item.baseline === "asking") return h("span", { class: "badge good" }, "Alerting vs asking prices");
  const n = last.sold_n || 0;
  if (n >= item.sold_min_sample) return h("span", { class: "badge good" }, "Alerting vs likely-sold");
  if (!last.complete) return h("span", { class: "badge warn" }, "Sold tracking paused: search too big");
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
    budgetNotice(st.budget),
    h("div", { class: "grid" }, items.map(itemCard), h("a", { class: "card add-card", href: "#/add" }, "+ Add an item to watch")));
}

// Shown only when all watches together would pass eBay's daily limit and the biggest searches get fewer pages
function budgetNotice(b) {
  if (!b || !b.cap) return null;
  return h("div", { class: "box warn small mb16" },
    "With every page of every search, your watches need about " + b.needed.toLocaleString() + " eBay calls a day, past the " +
    b.limit.toLocaleString() + " limit. So the biggest searches fetch up to " + b.cap + (b.cap === 1 ? " page" : " pages") + " a scan: " +
    b.limited.map((e) => e.name + " (needs " + e.pages + ")").join(", ") +
    ". Their medians come from a sample and sold tracking stays off. Narrow them with Test search on their Edit page, or scan them less often.");
}

function modelCard(it) {
  const st = modelSeries(it.models);
  const lastTs = it.models.map((m) => m.last_ts).filter(Boolean).sort().pop();
  const deals = it.models.reduce((a, m) => a + (m.deals || 0), 0);
  const failed = it.models.filter((m) => m.error).length;
  return h("div", { class: "card item-card" + (it.enabled ? "" : " paused") },
    h("div", {}, h("a", { class: "title", href: "#/item/" + it.key }, it.name), h("div", { class: "q" }, "\u201c" + it.query + "\u201d")),
    h("table", { class: "model-table small" }, h("tbody", {}, it.models.map((m, i) => h("tr", {},
      h("td", { class: "name" }, h("span", { class: "swatch " + st[i].cls }), m.name),
      h("td", { class: "r num" }, m.median != null ? money(m.median) : "n/a"),
      h("td", { class: "r num muted" }, (m.listings || 0) + " listed"))))),
    h("div", { class: "kv" },
      !it.enabled ? h("span", { class: "badge" }, "Paused") : h("span", { class: "badge" }, "Tracking " + it.models.length + " models"),
      deals ? h("span", { class: "badge good" }, deals + " below market") : null,
      failed ? h("span", { class: "badge bad" }, failed + " failed last scan") : null),
    h("div", { class: "small muted" }, lastTs ? "Scanned " + ago(lastTs) : (it.enabled ? "First scan soon" : ""),
      it.enabled && it.next_scan_at ? ", next " + until(it.next_scan_at) : "",
      it.every ? " (every " + it.every + " min)" : ""),
    cardActions(it));
}

function cardActions(it) {
  const act = (label, aria, call, done) => {
    const b = h("button", { "aria-label": aria, onclick: async () => {
      try { await busy(b, "...", call); toast(done); await refreshState(); route(); } catch (e) { toast(e.message, true); }
    } }, label);
    return b;
  };
  return h("div", { class: "actions card-actions" },
    it.enabled ? act("Scan", "Scan " + it.name + " now", () => api("POST", `/api/items/${it.key}/scan`), "Scanning " + it.name + ".") : null,
    act(it.enabled ? "Pause" : "Resume", (it.enabled ? "Pause " : "Resume ") + it.name, () => api("POST", `/api/items/${it.key}/enabled`, { enabled: !it.enabled }), it.enabled ? "Paused. History is kept." : "Resumed. Scanning now."),
    h("a", { class: "btn", href: "#/edit/" + it.key, "aria-label": "Edit " + it.name }, "Edit"));
}

function itemCard(it) {
  if (it.models) return modelCard(it);
  const last = it.last;
  const soldOk = last && (last.sold_n || 0) >= it.sold_min_sample;
  const headline = soldOk ? last.sold_median : last && last.median;
  const delta = it.change_7d;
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
    cardActions(it));
  return card;
}

let itemRange = 30;
let itemView = (() => { try { return JSON.parse(localStorage.getItem("pw-views") || "{}"); } catch (e) { return {}; } })();  // per watch: the view picked on its page
let itemCheap = {};  // per watch: the Cheapest now filter
let itemTab = null;  // the tab you picked. Until then: below market, or cheapest when nothing is

async function pageItem(app, key) {
  setNav("home");
  const d = await api("GET", `/api/items/${key}?days=${itemRange || ""}`);
  CURRENCY = d.currency || CURRENCY;
  const tracked = !!d.models;
  const ok = d.runs.filter((r) => !r.error);
  // a watch with tracked models mixes every model's scans in d.runs: only the per-model table speaks for one
  const last = tracked ? (ok.length ? { ts: ok[ok.length - 1].ts, learning: d.models.some((m) => m.learning) } : undefined) : ok[ok.length - 1];
  const lastAny = tracked ? null : d.runs[d.runs.length - 1];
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

  const tiles = tracked ? null : h("div", { class: "tiles" },
    tile("Asking median", last ? money(last.median) : "n/a", last ? last.sample_size + " clean listings" : ""),
    tile("Likely-sold median", last && last.sold_median != null ? money(last.sold_median) : "n/a",
      last ? (last.sold_n || 0) + " sales in " + d.sold_window_days + " days" + (soldOk ? "" : " (" + d.sold_min_sample + " needed)") : ""),
    tile("Middle half", last && last.p25 != null ? money(last.p25, { whole: true }) + " to " + money(last.p75, { whole: true }) : "n/a", "half of listings sit here"),
    tile("Lowest clean", last ? money(last.min) : "n/a", last ? "of " + (last.total_available ?? "?") + " matching" : ""),
    tile("Gap", last && soldOk && last.median ? pct(last.median / last.sold_median - 1, true) : "n/a", "asking vs likely-sold"),
    tile("Scans", String(d.run_count), d.first_scan ? "since " + when(d.first_scan) : ""));

  const warnings = [];
  if (lastAny && lastAny.error) warnings.push(h("div", { class: "box bad small" }, "Last scan failed " + ago(lastAny.ts) + ": " + lastAny.error));
  if (tracked) warnings.push(...modelNotices(d));
  if (last && last.warnings) last.warnings.filter((w) => !w.startsWith("learning")).forEach((w) => warnings.push(h("div", { class: "box warn small" }, w)));
  if (!d.watched) warnings.push(h("div", { class: "box warn small" }, "You no longer watch this item. Its history stays here. Restore it from Archived."));

  const mkSeg = () => h("div", { class: "seg" }, [[7, "7d"], [30, "30d"], [90, "90d"], [0, "All"]].map(([v, lab]) =>
    h("button", { class: itemRange === v ? "on" : "", onclick: () => { itemRange = v; route(); } }, lab)));
  const seg = mkSeg();
  const chartCard = tracked ? h("div", { class: "card" },
    h("div", { class: "chart-head" }, modelLegend(d.models), seg),
    modelChart(d.models)) : h("div", { class: "card" },
    h("div", { class: "chart-head" },
      h("div", { class: "legend-inline" },
        h("span", {}, h("span", { class: "swatch s1" }), "Asking median"),
        h("span", {}, h("span", { class: "swatch band" }), "Middle half of asking prices"),
        h("span", {}, h("span", { class: "swatch s2" }), "Likely-sold median"),
        h("span", { class: "muted" }, "Dashed line: settings changed")),
      seg),
    priceChart(d.runs, d.events, d.sold_min_sample));

  const modelCard = tracked ? h("div", { class: "card" },
    h("h2", {}, "Models by " + (d.model_by === "title" ? "title words" : d.model_aspect || "item detail")),
    h("p", { class: "muted small" }, "Each model is judged only against its own listings: own median, own deals, own sold tracking."),
    modelTable(d),
    d.models_left_out != null ? h("p", { class: "small muted mt8" }, d.models_left_out.toLocaleString() +
      " listings in this search have no " + (d.model_aspect || "value") + " on eBay (or say \u201cDoes not apply\u201d), so they are not tracked.") : null) : null;
  const vs = d.views || [];
  const viewArea = h("div");
  function drawView() {
    const v = vs.find((x) => x.name === itemView[key]);
    if (!v) { render(viewArea, chartCard, modelCard); return; }
    render(viewArea, h("div", { class: "card" }, h("div", { class: "chart-head" }, modelLegend(v.rows), mkSeg()), modelChart(v.rows)),
      h("div", { class: "card" }, h("h2", {}, "By " + v.name), viewTable(v)));
  }
  const viewSel = h("select", { id: "view-by", onchange: () => {
    itemView[key] = viewSel.value || null;
    try { localStorage.setItem("pw-views", JSON.stringify(itemView)); } catch (e) { /* private mode */ }
    drawView();
  } },
    h("option", { value: "" }, tracked ? "Models" : "Price overview"),
    vs.map((v) => h("option", { value: v.name, selected: itemView[key] === v.name }, v.name)));
  const viewSwitch = vs.length ? h("div", { class: "view-switch mb8" }, h("label", { for: "view-by" }, "View by"), viewSel,
    h("span", { class: "small muted" }, "Regroups saved listings. No API calls.")) : null;
  drawView();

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
    tiles, viewSwitch, viewArea,
    tabBar, body);
}

function cheapestTab(d, key, empty) {
  const rowsOf = (list) => list.length ? list.map((l) => listingRow(l, [h("span", {}, "Listed " + ago(l.first_seen)),
    l.group ? h("span", { class: "badge" }, l.group) : null], key)) : empty("No listings in this group right now.");
  const opts = [h("option", { value: "" }, "All")];
  if (d.models) opts.push(h("optgroup", { label: "Models" }, d.models.map((m) => h("option", { value: "m\u0001" + m.key }, m.name))));
  (d.views || []).forEach((v) => opts.push(h("optgroup", { label: v.name },
    v.rows.concat([{ name: "Other" }]).map((g) => h("option", { value: "v\u0001" + v.name + "\u0001" + g.name }, v.name + ": " + g.name)))));
  const list = h("div");
  if (opts.length === 1) return d.cheapest.length ? rowsOf(d.cheapest) : empty("No listings yet.");
  const sel = h("select", { id: "cheap-filter", "aria-label": "Show" }, opts);
  async function load() {
    itemCheap[key] = sel.value;
    if (!sel.value) { render(list, d.cheapest.length ? rowsOf(d.cheapest) : empty("No listings yet.")); return; }
    const [kind, a, b] = sel.value.split("\u0001");
    const q = kind === "m" ? "model=" + encodeURIComponent(a) : "view=" + encodeURIComponent(a) + "&group=" + encodeURIComponent(b);
    render(list, h("p", { class: "muted small" }, "Loading..."));
    try { render(list, rowsOf((await api("GET", `/api/items/${key}/cheapest?${q}`)).listings)); }
    catch (e) { render(list, h("div", { class: "box bad small" }, e.message)); }
  }
  sel.addEventListener("change", load);
  if (itemCheap[key] && Array.from(sel.options).some((o) => o.value === itemCheap[key])) sel.value = itemCheap[key];
  load();
  return [h("div", { class: "view-switch mb8" }, h("label", { for: "cheap-filter" }, "Show the 25 cheapest"), sel), list];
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
  if (tab === "cheapest") return cheapestTab(d, key, empty);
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
      h("tbody", {}, rows.map((r) => r.error ? h("tr", {}, h("td", { class: "nowrap" }, when(r.ts), r.model ? h("div", { class: "small muted" }, r.model) : null), h("td", { colspan: 13 }, h("span", { class: "badge bad" }, "failed"), " " + r.error)) :
        h("tr", {}, h("td", { class: "nowrap" }, when(r.ts), r.complete ? null : h("span", { class: "badge warn", title: "Only part of the matching listings were fetched" }, " partial"),
          r.model ? h("div", { class: "small muted" }, r.model) : null),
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
    return Object.assign({
      name: f.name.value, query: f.query.value,
      require_words: list(f.require_words), exclude_words: list(f.exclude_words),
      condition_ids: Array.from(app.querySelectorAll("[data-cond]")).filter((c) => c.checked).map((c) => Number(c.value)),
      buying_options: b,
      min_price: num(f.min_price), max_price: num(f.max_price),
      deal_pct: num(f.deal_pct) / 100, suspicious_pct: num(f.suspicious_pct) / 100,
      scan_every_minutes: num(f.scan_every_minutes),
      category_id: f.category_id.value.trim() || null,
      item_location_country: f.item_location_country.value.trim().toUpperCase() || null,
      min_sample: num(f.min_sample), deal_min_z: num(f.deal_min_z),
      min_seller_score: num(f.min_seller_score), min_seller_pct: num(f.min_seller_pct),
      sold_window_days: num(f.sold_window_days), sold_min_sample: num(f.sold_min_sample),
      baseline: (app.querySelector("input[name=baseline]:checked") || {}).value || "auto",
      include_shipping: f.include_shipping.checked, use_builtin_excludes: f.use_builtin_excludes.checked,
      notify_suspicious: f.notify_suspicious.checked,
      check_stock: f.check_stock.checked,
      check_variations: f.check_variations.checked,
    }, mp ? mp.values() : {}, ve ? ve.values() : {});
  }
  // the panels read the form while they are built, so values() must work before they exist
  let mp = null, ve = null;
  mp = modelPanel(form, () => values());
  ve = viewEditor(form);
  f.category_id.addEventListener("change", () => mp.redraw());

  const preview = h("div", { class: "card preview" }, h("h2", {}, "Test search"),
    h("p", { class: "muted small" }, "Runs your search on eBay without saving, so you can check what it catches before you commit. Costs 1 to 4 API calls."));
  const testBtn = h("button", { type: "button", onclick: () => busy(testBtn, "Searching...", async () => {
    try {
      const r = await api("POST", "/api/test-search", { values: values() });
      renderPreview(preview, r);
      if (r.checklist) mp.apply(r.checklist);
      if (r.models && r.models.length && !r.checklist) mp.counted(r.models);
    }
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
    mp.el,
    ve.el,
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
      h("div", { class: "row" }, field("eBay category ID", f.category_id, "Keeps only listings in one eBay category. Test search suggests one when a search spills into others.")),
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

/* The "Track models" panel on the add/edit form. Off by default. When on: one breakdown search
   lists eBay's values for an item detail, you tick models, and values that share a model name
   merge into one model. The cost estimate updates as you tick, with no eBay call. */
function modelPanel(form, formValues) {
  const st = {
    aspect: form.model_aspect || null, category: form.model_category_id || null,
    byAspect: {}, aspects: [], total: null, found: false,
    rows: {}, // value -> { count, ticked, name }
    order: (form.models || []).map((m) => m.name), // saved order keeps each model's color
  };
  const byTitle = { on: form.model_by === "title" };
  if (!byTitle.on) (form.models || []).forEach((m) => (m.values || []).forEach((v) => (st.rows[v] = { count: null, ticked: true, name: m.name })));
  // title-word models: [{ name, words (text), count }]
  const tm = byTitle.on ? (form.models || []).map((m) => ({ name: m.name, words: (m.words || []).join(", "), count: null })) : [];
  function titleModels() {
    return tm.filter((m) => m.name.trim()).map((m) => ({ name: m.name.trim(),
      words: m.words.split(",").map((w) => w.trim().toLowerCase()).filter(Boolean) }));
  }
  const on = h("input", { type: "checkbox", id: "f-track_models", checked: !!form.track_models });
  const body = h("div", { class: "track-body" });
  const estimate = h("div", { class: "small mt8" });
  const findBtn = h("button", { type: "button" }, st.order.length ? "Refresh models from eBay" : "Find models on eBay");

  function models() {
    const groups = new Map();
    const vals = (st.byAspect[st.aspect] || []).map((v) => v.value);
    Object.keys(st.rows).forEach((v) => { if (vals.indexOf(v) < 0) vals.push(v); });
    vals.forEach((v) => {
      const r = st.rows[v];
      if (!r || !r.ticked) return;
      const name = (r.name || v).trim() || v;
      if (!groups.has(name)) groups.set(name, []);
      groups.get(name).push(v);
    });
    const names = Array.from(groups.keys());
    names.sort((a, b) => { const ia = st.order.indexOf(a), ib = st.order.indexOf(b); return (ia < 0 ? 1e9 : ia) - (ib < 0 ? 1e9 : ib); });
    return names.map((n) => ({ name: n, values: groups.get(n) }));
  }
  function values() {
    if (!on.checked) return { track_models: false };
    if (byTitle.on) return { track_models: true, model_by: "title", models: titleModels() };
    return { track_models: true, model_by: "detail", model_aspect: st.aspect, model_category_id: st.category, models: models() };
  }
  function counts() {
    const c = {};
    if (byTitle.on) { tm.forEach((m) => { if (m.count != null && m.name.trim()) c[m.name.trim()] = m.count; }); return c; }
    Object.entries(st.rows).forEach(([v, r]) => { if (r.count != null) c[v] = r.count; });
    return c;
  }
  let timer = null;
  function refreshEstimate() {
    clearTimeout(timer);
    const ms = byTitle.on ? titleModels() : models();
    const ready = byTitle.on ? ms.length && tm.every((m) => !m.name.trim() || m.count != null) : st.found;
    if (!on.checked || !ms.length || !ready) {
      estimate.replaceChildren(ms.length && !ready ? h("span", { class: "muted" }, byTitle.on ? "Count listings to see the daily cost." : "Find models on eBay to see the daily cost.") : "");
      return;
    }
    timer = setTimeout(async () => {
      try {
        const r = await api("POST", "/api/models/estimate", { values: Object.assign(formValues(), values()), counts: counts() });
        estimate.replaceChildren(...budgetLines(r));
      } catch (e) { estimate.replaceChildren(h("span", { class: "muted" }, e.message)); }
    }, 250);
  }

  function apply(cl) {
    if (!cl || !cl.aspect) {
      st.found = false;
      render(body, h("div", { class: "box warn small" }, "eBay returned no item detail that splits these listings into models. Try a broader search, or leave this off."));
      return;
    }
    st.found = true;
    st.byAspect = cl.by_aspect || { [cl.aspect]: cl.values };
    st.aspects = cl.aspects || [];
    st.total = cl.total;
    st.category = cl.category_id || st.category;
    if (!st.aspect || !st.byAspect[st.aspect]) st.aspect = cl.aspect;
    Object.entries(st.byAspect).forEach(([, vs]) => vs.forEach((v) => {
      if (st.rows[v.value]) st.rows[v.value].count = v.count;
    }));
    draw();
  }

  const modeSel = h("select", { id: "f-model_by", onchange: () => { byTitle.on = modeSel.value === "title"; draw(); refreshEstimate(); } },
    h("option", { value: "detail", selected: !byTitle.on }, "eBay item detail (like Chipset/GPU Model)"),
    h("option", { value: "title", selected: byTitle.on }, "Words in the title (like 4080 super)"));
  const modeField = h("div", { class: "field" }, h("label", { for: "f-model_by" }, "Models by"), modeSel,
    h("div", { class: "hint" }, "Item details are exact but depend on sellers filling them in. Title words work on any listing. Use them when most listings have no value for the item detail."));
  const countBtn = h("button", { type: "button" }, "Count listings");

  function drawTitle() {
    if (!tm.length) tm.push({ name: "", words: "", count: null });
    const rows = tm.map((m, i) => {
      const name = h("input", { type: "text", value: m.name, placeholder: "RTX 4080 Super", "aria-label": "Model name " + (i + 1) });
      const words = h("input", { type: "text", value: m.words, placeholder: "blank: same as name", "aria-label": "Title words for model " + (i + 1) });
      const del = h("button", { type: "button", class: "small", "aria-label": "Remove model " + (i + 1), onclick: () => { tm.splice(i, 1); draw(); refreshEstimate(); } }, "Remove");
      name.addEventListener("input", () => { m.name = name.value; m.count = null; cnt.textContent = "\u2013"; summary(); refreshEstimate(); });
      words.addEventListener("input", () => { m.words = words.value; m.count = null; cnt.textContent = "\u2013"; refreshEstimate(); });
      const cnt = h("td", { class: "r num" }, m.count != null ? m.count.toLocaleString() : "\u2013");
      return h("tr", {}, h("td", {}, name), h("td", {}, words), cnt, h("td", {}, del));
    });
    const add = h("button", { type: "button", onclick: () => { tm.push({ name: "", words: "", count: null }); draw(); } }, "Add model");
    return [
      h("div", { class: "table-wrap mt8" }, h("table", { class: "model-list" },
        h("thead", {}, h("tr", {}, h("th", {}, "Model name"), h("th", {}, "Title must have (comma separated)"), h("th", { class: "r" }, "Listings"), h("th", {}, ""))),
        h("tbody", {}, rows))),
      h("div", { class: "actions mt8" }, add, countBtn,
        h("span", { class: "small muted" }, "1 API call per model. Each model runs its own search for its words, with this watch's prices, conditions, category and excluded words.")),
      h("div", { class: "hint" }, "Listings counts what eBay finds for the words. A listing found by two models goes to the one with more words, " +
        "so \u201c4080\u201d counts the Supers too, and scans hand them to \u201c4080, super\u201d."),
      formValues().category_id ? null : h("div", { class: "box warn small mt8" }, "No category ID set. Each model searches only its words, so \u201c4080\u201d also finds laptops, " +
        "coolers and water blocks. Set the category ID under Advanced (Test search suggests one). For graphics cards on ebay.com it is 27386."),
    ];
  }

  function draw() {
    if (!on.checked) { render(body); return; }
    const kids = [modeField];
    if (byTitle.on) {
      kids.push(...drawTitle(), summaryEl, estimate);
      render(body, kids);
      summary();
      return;
    }
    kids.push(h("div", { class: "actions mt8" }, findBtn,
      h("span", { class: "small muted" }, "1 or 2 API calls. eBay counts listings per value of an item detail, like GPU chipset or printer model.")));
    if (st.found) {
      const list = st.byAspect[st.aspect] || [];
      const sel = h("select", { id: "f-model_aspect", onchange: () => {
        st.aspect = sel.value;
        Object.values(st.rows).forEach((r) => (r.ticked = false));
        draw(); refreshEstimate();
      } }, st.aspects.map((a) => h("option", { value: a.name, selected: a.name === st.aspect }, a.name + " (" + a.covered.toLocaleString() + " listings, " + a.values + " values)")));
      const covered = list.reduce((a, v) => a + v.count, 0);
      kids.push(h("div", { class: "field mt8" }, h("label", { for: "f-model_aspect" }, "Split by"), sel,
        h("div", { class: "hint" }, "Picked: the item detail that covers the most listings. " +
          (st.total != null ? Math.max(0, st.total - covered).toLocaleString() + " of " + st.total.toLocaleString() + " listings have no value for it (or say \u201cDoes not apply\u201d) and are not tracked." : ""))));
      if (st.total && st.total - covered > st.total / 2) kids.push(h("div", { class: "box warn small" },
        "Most listings (" + Math.max(0, st.total - covered).toLocaleString() + " of " + st.total.toLocaleString() + ") have no " + st.aspect +
        ". Sellers often leave it empty for newer products, so models missing from this list are missing on eBay too. ",
        h("button", { type: "button", class: "small", onclick: () => { byTitle.on = true; modeSel.value = "title"; draw(); refreshEstimate(); } }, "Use title words instead")));
      list.forEach((v) => { if (!st.rows[v.value]) st.rows[v.value] = { count: v.count, ticked: false, name: v.value }; });
    }
    const vals = (st.byAspect[st.aspect] || []).map((v) => v.value);
    Object.keys(st.rows).forEach((v) => { if (vals.indexOf(v) < 0 && st.rows[v].ticked) vals.push(v); });
    if (vals.length) {
      const trs = vals.map((v) => {
        const r = st.rows[v];
        const tick = h("input", { type: "checkbox", checked: r.ticked, "aria-label": "Track " + v });
        const name = h("input", { type: "text", value: r.name || v, "aria-label": "Model name for " + v });
        const tr = h("tr", { class: r.ticked ? "" : "off" },
          h("td", {}, tick), h("td", {}, v), h("td", { class: "r num" }, r.count != null ? r.count.toLocaleString() : st.found ? "not seen now" : "\u2013"), h("td", {}, name));
        tick.addEventListener("change", () => { r.ticked = tick.checked; tr.className = r.ticked ? "" : "off"; summary(); refreshEstimate(); });
        name.addEventListener("input", () => { r.name = name.value; summary(); refreshEstimate(); });
        return tr;
      });
      const mergeBtn = h("button", { type: "button", onclick: () => {
        const ticked = vals.filter((v) => st.rows[v].ticked);
        if (ticked.length < 2) { toast("Tick two or more values to merge them.", true); return; }
        const first = (st.rows[ticked[0]].name || ticked[0]).trim();
        ticked.forEach((v) => (st.rows[v].name = first));
        draw(); refreshEstimate();
      } }, "Merge ticked into one model");
      kids.push(h("div", { class: "table-wrap" }, h("table", { class: "model-list" },
        h("thead", {}, h("tr", {}, h("th", {}, "Track"), h("th", {}, "eBay value"), h("th", { class: "r" }, "Listings"), h("th", {}, "Model name"))),
        h("tbody", {}, trs))),
        h("div", { class: "actions mt8" }, mergeBtn,
          h("span", { class: "small muted" }, "Ticked values with the same model name become one model. Type to rename.")));
    }
    kids.push(summaryEl, estimate);
    render(body, kids);
    summary();
  }
  const summaryEl = h("div", { class: "small mt8" });
  function summary() {
    const ms = byTitle.on ? titleModels() : models();
    summaryEl.replaceChildren(ms.length ? ms.length + (ms.length === 1 ? " model: " : " models: ") +
      ms.map((m) => m.name + (m.values && m.values.length > 1 ? " (" + m.values.length + " values)" : "")).join(", ") +
      ". Each gets its own median, deals and line on the chart." : on.checked ? "No model ticked yet. Until you tick one, this watch scans as one item." : "");
  }

  findBtn.addEventListener("click", () => busy(findBtn, "Asking eBay...", async () => {
    try {
      const v = Object.assign(formValues(), values());
      v.name = v.name || v.query || "watch";
      if (!st.found) { delete v.model_aspect; delete v.model_category_id; delete v.models; v.track_models = false; }
      apply(await api("POST", "/api/models/discover", { values: v, aspect: st.aspect }));
      refreshEstimate();
    } catch (e) { toast(e.message, true); }
  }));
  function counted(rows) {
    rows.forEach((r) => tm.forEach((m) => { if (m.name.trim() === r.name) m.count = r.listings; }));
    draw(); refreshEstimate();
  }
  countBtn.addEventListener("click", () => busy(countBtn, "Counting...", async () => {
    try {
      const v = Object.assign(formValues(), values());
      if (!v.models.length) { toast("Add a model name first.", true); return; }
      counted((await api("POST", "/api/models/count", { values: v })).models);
    } catch (e) { toast(e.message, true); }
  }));
  on.addEventListener("change", () => { draw(); refreshEstimate(); });
  draw();

  const el = h("div", { class: "track-box" },
    h("div", { class: "track-head" }, h("label", { class: "inline", for: "f-track_models" }, on, "Track models"), h("span", { class: "tag" }, "Optional")),
    h("div", { class: "hint" }, "Split this search into models, by an eBay item detail or by words in the title. Each model gets its own median, deal alerts and line on one chart. Works in any category."),
    body);
  return { el, values, apply: (cl) => { if (on.checked && !byTitle.on) { apply(cl); refreshEstimate(); } },
    counted: (rows) => { if (on.checked && byTitle.on) counted(rows); },
    redraw: () => { if (on.checked && byTitle.on) draw(); } };
}

/* Views on the add/edit form: ways to regroup this watch's saved listings by title words.
   One group per line, "name: word, word". Any word puts a listing in the group. */
function viewEditor(form) {
  const list = (form.views || []).map((v) => ({ name: v.name, text: v.groups.map((g) =>
    g.words.length === 1 && g.words[0] === g.name.toLowerCase() ? g.name : g.name + ": " + g.words.join(", ")).join("\n") }));
  const body = h("div");
  function parse(text) {
    return text.split("\n").map((l) => l.trim()).filter(Boolean).map((l) => {
      const i = l.indexOf(":");
      const name = (i < 0 ? l : l.slice(0, i)).trim();
      return { name, words: i < 0 ? [] : l.slice(i + 1).split(",").map((w) => w.trim().toLowerCase()).filter(Boolean) };
    }).filter((g) => g.name);
  }
  function draw() {
    render(body, list.map((v, i) => {
      const name = h("input", { type: "text", value: v.name, placeholder: "Speed", "aria-label": "View name " + (i + 1) });
      const text = h("textarea", { rows: 4, placeholder: "4800: 4800, 38400\n5600: 5600, 44800\n6000: 6000, 48000", "aria-label": "Groups for view " + (i + 1) });
      text.value = v.text;
      name.addEventListener("input", () => (v.name = name.value));
      text.addEventListener("input", () => (v.text = text.value));
      return h("div", { class: "view-edit mt8" },
        h("div", { class: "actions" }, name, h("button", { type: "button", class: "small", onclick: () => { list.splice(i, 1); draw(); } }, "Remove view")),
        text);
    }), h("div", { class: "actions mt8" }, h("button", { type: "button", onclick: () => { list.push({ name: "", text: "" }); draw(); } }, "Add view")));
  }
  draw();
  const el = h("div", { class: "track-box" },
    h("div", { class: "track-head" }, h("label", {}, "Views"), h("span", { class: "tag" }, "Optional")),
    h("div", { class: "hint" }, "Other ways to group this watch\u2019s listings on its page, like speed or brand. One group per line: a name, a colon, then title words. " +
      "Any of the words puts a listing in the group, and the first matching line wins. A line with no colon uses its name as the word. " +
      "Views use saved listings: no API calls, and past days fill in right away. Alerts stay with the watch and its models."),
    body);
  return { el, values: () => ({ views: list.filter((v) => v.name.trim()).map((v) => ({ name: v.name.trim(), groups: parse(v.text) })) }) };
}

function viewTable(v) {
  const st = modelSeries(v.rows);
  return [h("div", { class: "table-wrap" }, h("table", { class: "model-table" },
    h("thead", {}, h("tr", {}, ["Group", "Median", "Lowest", "Listings"].map((c, i) => h("th", { class: i ? "r" : "" }, c)))),
    h("tbody", {}, v.rows.map((g, i) => h("tr", {},
      h("td", { class: "name" }, h("span", { class: "swatch " + st[i].cls }), g.name,
        h("div", { class: "small muted plain" }, "title has any of: " + g.words.join(", "))),
      h("td", { class: "r num" }, g.median != null ? money(g.median) : "n/a"),
      h("td", { class: "r num" }, g.lowest != null ? money(g.lowest) : "n/a"),
      h("td", { class: "r num" }, String(g.listings))))))),
  h("p", { class: "small muted mt8" }, v.other.toLocaleString() + " of " + v.total.toLocaleString() +
    " listings match no group (Other). " + (v.total && v.other > v.total / 3 ? "That is a lot: add words for how sellers write it. " : "") +
    "Built from saved listings, so switching costs no API calls.")];
}

function budgetLines(r) {
  if (!r || r.calls_per_day == null) return [];
  const out = [h("span", {}, "About " + r.calls_per_day.toLocaleString() + " API calls a day for this watch with these models" +
    (r.calls_all_watches != null ? ". All watches: " + r.calls_all_watches.toLocaleString() + " of " + (r.call_limit || 5000).toLocaleString() + "." : "."))];
  if (r.budget_warning) out.push(h("div", { class: "box warn small mt8" }, "This brings all watches to " + r.calls_all_watches.toLocaleString() +
    " calls a day, past the " + (r.budget_limit || 4000).toLocaleString() + " safety line (eBay allows " + (r.call_limit || 5000).toLocaleString() +
    "). Tick fewer models, scan less often, or narrow the search before saving."));
  return out;
}

/* Test search: how big this search is, what every scan of it costs, and where its listings
   come from (eBay's counts of every matching listing), so you know what to filter out. */
function sizeReport(r) {
  const out = [];
  const hints = r.hints || [];
  if (r.too_many) {
    const pct = Math.round((r.calls_per_day / (r.call_limit || 5000)) * 100);
    const lines = [h("b", {}, "Big search. "),
      r.total.toLocaleString() + " listings match. Every scan fetches " + (r.too_big ? "as many as eBay allows: " : "all of them: ") + r.pages_needed + " pages, about " +
      r.calls_per_day.toLocaleString() + " API calls a day at this schedule (" + pct + "% of your " + (r.call_limit || 5000).toLocaleString() + ")."];
    if (r.too_big) lines.push(" eBay returns at most 10,000 listings per search, so scans see only part of this one. Narrow it to track it fully.");
    if (r.budget_cap) lines.push(" With your other watches that passes " + (r.call_limit || 5000).toLocaleString() + " a day, so scans would fetch " +
      r.budget_cap + " of " + r.pages_needed + " pages. The median would come from a sample and sold tracking would stay off.");
    out.push(h("div", { class: "box warn small" }, lines));
    if (hints.length) out.push(h("h3", { class: "mt12" }, "Where to narrow it"), h("ul", { class: "reason-list" }, hints.map((t) => h("li", {}, t))));
  } else if (hints.length) {
    out.push(h("details", { class: "mt8" }, h("summary", {}, "Where these listings come from"), h("ul", { class: "reason-list" }, hints.map((t) => h("li", {}, t)))));
  }
  if ((r.categories || []).length > 1) out.push(h("details", { class: "mt8" }, h("summary", {}, "Listings by eBay category"),
    h("ul", { class: "reason-list" }, r.categories.map((c) => h("li", {}, c.name + " (ID " + c.id + ") \u00d7" + c.count.toLocaleString())))));
  return out;
}

function renderPreview(box, r) {
  CURRENCY = r.currency || CURRENCY;
  const kids = [h("h2", {}, "Test search results")];
  const sm = r.summary;
  kids.push(h("div", { class: "tiles" },
    tile("Matching on eBay", r.total.toLocaleString(), r.complete ? "all fetched" : "fetched " + r.fetched),
    tile("Clean listings", String(r.kept), r.excluded + " filtered out"),
    tile("Asking median", sm ? money(sm.median) : "n/a", sm ? "middle half " + money(sm.p25, { whole: true }) + " to " + money(sm.p75, { whole: true }) : "")));
  kids.push(...sizeReport(r));
  if (sm === null) kids.push(h("div", { class: "box warn small" }, "Fewer than " + r.min_sample + " clean listings. Stats need more. Loosen the filters or broaden the search."));
  kids.push(h("p", { class: "small muted" }, "This test used " + r.calls + (r.calls === 1 ? " API call." : " API calls.") + " Scanning this item costs about " + r.calls_per_day.toLocaleString() + " calls a day at this schedule" +
    (r.calls_all_watches != null ? ". All watches: about " + r.calls_all_watches.toLocaleString() + " of " + (r.call_limit || 5000).toLocaleString() + "." : ".")));
  if (r.option_groups) kids.push(h("p", { class: "small" }, r.option_groups + (r.option_groups === 1 ? " listing has" : " listings have") +
    " several options (storage, color, size). " + r.priced_by_option + " of them " + (r.priced_by_option === 1 ? "has" : "have") +
    " an option that matches your filters, priced at that option. Their titles show the option in [brackets]."));
  if (r.unbuyable) kids.push(h("p", { class: "small" }, r.unbuyable + (r.unbuyable === 1 ? " cheap listing is" : " cheap listings are") + " sold out or ended on eBay, so " + (r.unbuyable === 1 ? "it was" : "they were") + " filtered out."));
  (r.check_warnings || []).forEach((w) => kids.push(h("div", { class: "box warn small" }, w)));
  if (r.checklist_error) kids.push(h("div", { class: "box warn small" }, r.checklist_error));
  if (r.checklist && r.checklist.aspect) kids.push(h("p", { class: "small" }, "eBay splits these listings by " + r.checklist.aspect + ": " +
    r.checklist.values.slice(0, 6).map((v) => v.value + " (" + v.count + ")").join(", ") + (r.checklist.values.length > 6 ? ", and " + (r.checklist.values.length - 6) + " more" : "") +
    ". " + r.checklist.left_out.toLocaleString() + " listings have no value and are not tracked. The Track models list on the left has the full checklist."));
  if (r.models && r.models.length) kids.push(h("h3", { class: "mt14" }, "Tracked models"),
    h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Model"), h("th", { class: "r" }, "Listings"), h("th", { class: "r" }, "Calls a day"))),
      h("tbody", {}, r.models.map((m) => h("tr", {}, h("td", {}, m.name), h("td", { class: "r num" }, m.listings.toLocaleString()), h("td", { class: "r num" }, m.calls_per_day.toLocaleString())))))),
    h("div", { class: "small" }, ...budgetLines(r)));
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

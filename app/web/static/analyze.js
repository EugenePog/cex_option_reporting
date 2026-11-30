/* Analyze tab (Ⓐ, admin, build 26) — what-if on graph ① "Price with strategy boxes".

   Graph ① is the Dashboard's own code (static/pricebox.js) reading /api/admin/analyze/price-boxes:
   graph ① + the virtual additions of the account × underlying (core.virtual_box / virtual_leg).
   This file adds:
     * box selection = graph ①'s LEGEND (rev 2, as on the Dashboard: click = on / off, double-click
       = only that box). The PnL panel, Q and the size cells add up the boxes switched on; editing
       (Q, sizes, ✎ / Delete / Clear virtual) needs exactly one box on — otherwise greyed, the hover
       says why. Empty boxes (a new virtual box, real boxes with nothing in the period — these start
       switched off) have a legend entry only. A new virtual box is shown alone;
     * the box bar — what is selected, New / ✎ / Delete virtual box, Q (Position hedged, real +
       virtual), Clear virtual;
     * "+" — the listed expiries (vertical lines, labels on top) and strikes (lines from the previous
       expiry to their own) of the OKX chain, those in the chart's current time / price range;
     * a click on an expiry label — that expiry's strikes from now to it, and a panel right of it:
       per strike the put and the call, bid [size] ask in coin and USD now; the size cell = the box's
       real + virtual size in coin (+ bought / − sold), typed totals are saved (PUT /legs) and the
       graph + PnL panel are redrawn; a click outside the panel closes it, "+" hides the lines.
   Virtual legs slide with time (drawn from now, valued at the bid / ask now) — the server does it.
   Lines are Plotly traces added after each render (they move with the chart); labels and the panel
   are HTML over the chart, placed from the axes on every relayout. */

PB_OPTS.api = "/admin/analyze/price-boxes";
const state = {underlying: "", subaccount: ""};

// --- reporting period of graph ① (same presets as the Dashboard) -----------------------------
function ymd(d){ return d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0"); }
function computePeriod(preset){
  const now = new Date(), today = ymd(now);
  if (preset==="all")  return {from:"", till:""};
  if (preset==="mtd")  return {from: ymd(new Date(now.getFullYear(), now.getMonth(), 1)), till: today};
  if (preset==="prevm"){ const f=new Date(now.getFullYear(),now.getMonth()-1,1),
                               l=new Date(now.getFullYear(),now.getMonth(),0); return {from:ymd(f),till:ymd(l)}; }
  if (preset==="1m"){ const f=new Date(now); f.setMonth(f.getMonth()-1); return {from:ymd(f),till:today}; }
  if (preset==="1w"){ const f=new Date(now); f.setDate(f.getDate()-7);   return {from:ymd(f),till:today}; }
  return null;
}
function setupPeriod(sfx, render){
  const rp=document.getElementById("rp-"+sfx), from=document.getElementById("from-"+sfx), till=document.getElementById("till-"+sfx);
  const p=computePeriod(rp.value); if(p){ from.value=p.from; till.value=p.till; }
  rp.onchange = () => { const q=computePeriod(rp.value); if(q){ from.value=q.from; till.value=q.till; } render(); };
  from.onchange = till.onchange = () => { rp.value="manual"; render(); };
}
const periodParams = (sfx) => ({ frm: document.getElementById("from-"+sfx).value,
                                 till: document.getElementById("till-"+sfx).value });

// --- state ------------------------------------------------------------------------------------
const AN = {
  filters: null, boxes: [], coin: "BTC", selSig: "",
  plus: false, chain: null, chainKey: "", chainAt: 0,
  exp: null,                 // selected expiry 'YYYY-MM-DD' (strike panel open) or null
  quotes: null, qTimer: 0,
  tr: null,                  // indices of the chain traces in the plot
  layer: null, labels: null, panel: null, rows: [],
  raf: 0, down: null, gen: 0,
};
const AN_ROW_H = 34, AN_LABEL_W = 96, AN_COL_W = 172, AN_GAP = 6;
const $ = id => document.getElementById(id);
const anGd = () => $("c-pricebox");

async function anSend(method, path, body){
  const r = await fetch("/api" + path, {method, headers: {"Content-Type": "application/json"},
                                        body: body ? JSON.stringify(body) : undefined});
  if (r.status === 401) { location.href = "/login"; return null; }
  let j = null; try { j = await r.json(); } catch (e) { /* no body */ }
  if (!r.ok) throw new Error((j && (typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail))) || `${path} → ${r.status}`);
  return j;
}
async function anGet(path, params){
  const qs = new URLSearchParams(Object.entries(params || {}).filter(([, v]) => v != null && v !== "")).toString();
  const r = await fetch("/api" + path + (qs ? "?" + qs : ""));
  if (r.status === 401) { location.href = "/login"; return null; }
  let j = null; try { j = await r.json(); } catch (e) { /* no body */ }
  if (!r.ok) throw new Error((j && j.detail) || `${path} → ${r.status}`);
  return j;
}
let anMsgT = 0;
function anMsg(text, err){                  // err: true = error (stays) | "warn" = view only (amber)
  const el = $("an-msg");
  el.textContent = text || ""; el.className = "an-msg" + (err === "warn" ? " warn" : err ? " err" : "");
  el.title = text || "";
  clearTimeout(anMsgT);
  if (text && err !== true) anMsgT = setTimeout(() => { el.textContent = el.title = ""; }, err ? 6000 : 3500);
}
const anNum = v => String(+Number(v).toFixed(4));
const anSigned = v => !v ? "" : (v > 0 ? "+" : "−") + String(+Math.abs(v).toFixed(8));
const anPx = v => v == null ? "–" : (v < 0.001 ? Number(v).toFixed(5) : Number(v).toFixed(4));
const anUsd = v => v == null ? "" : "$" + Math.round(v).toLocaleString();
const anDate = ms => { const d = new Date(ms), p = n => String(n).padStart(2, "0");
  return `${p(d.getUTCDate())}.${p(d.getUTCMonth() + 1)}.${String(d.getUTCFullYear()).slice(2)}`; };
const anDays = (ms, now) => { const h = (ms - now) / 36e5;
  return h < 24 ? `+${Math.max(1, Math.round(h))}h` : `+${Math.round(h / 24)}d`; };

// --- filters ------------------------------------------------------------------------------------
function applyAccount(keep){
  const f = AN.filters, ba = (f.by_account || {})[state.subaccount] || {};
  const uls = ba.underlyings && ba.underlyings.length ? ba.underlyings : f.underlyings;
  fillSelect($("f-underlying"), uls);
  state.underlying = uls.includes(keep) ? keep : (ba.default_underlying || uls[0] || "");
  $("f-underlying").value = state.underlying;
  AN.coin = (state.underlying || "BTC").split("-")[0];
  document.querySelectorAll(".an-coin").forEach(el => { el.textContent = AN.coin; });
}

async function boot(){
  const f = await api("/filters"); if (!f) return;
  AN.filters = f;
  const def = f.defaults || {};
  fillSelect($("f-subaccount"), f.accounts.map(a => ({id: a.id, name: a.label})), {value: "id", label: "name"});
  state.subaccount = def.subaccount != null ? String(def.subaccount) : "";
  $("f-subaccount").value = state.subaccount;
  applyAccount(def.underlying);
  $("f-underlying").onchange = e => { state.underlying = e.target.value; applyAccount(state.underlying); anScope(); };
  $("f-subaccount").onchange = e => { state.subaccount = e.target.value; applyAccount(state.underlying); anScope(); };
  $("pb-bar").onchange = () => { pbShowRange(); anRender(false); };
  for (const id of ["pb-prem", "pb-real"]) $(id).onchange = () => pnlRefresh(anGd());
  pbShowRange();
  setupPeriod("pb", () => anRender(false));
  anWireBar();
  await anLoadBoxes();
  await anRender(false);
  autoRefresh(f.refresh_seconds, () => anRender(true), $("auto-refresh"));
}
async function anScope(){                    // another account / underlying: start over
  anClosePanel(); anSetPlus(false); AN.chain = null;
  await anLoadBoxes();
  await anRender(false);
}

// --- graph ① render (keeps view / legend / pin when `keep`) ----------------------------------
async function anRender(keep){
  const gd = anGd(), nav = gd._chartNav, gen = ++AN.gen;
  const view = keep && nav && gd.data ? nav.snapshot() : null;
  const hidden = keep && gd.data
    ? new Set(gd.data.filter(t => t.showlegend && t.visible === "legendonly").map(t => t.name)) : new Set();
  const pin = keep ? PNL.pin : null;
  const g0 = PB.gen;
  try { await renderPriceBoxes(); } catch (e) { anMsg(String(e.message || e), true); return; }
  if (PB.gen !== g0 + 1 || gen !== AN.gen) return;         // a newer render took over
  AN.tr = null;
  if (!gd.data) { anOverlay(); anShowSel(); return; }
  // the legend as it was (by name) — or, on a fresh draw, the boxes that start off (real boxes
  // with nothing in the period), so the sums start as on the Dashboard
  const groups = keep
    ? new Set(gd.data.filter(t => t.showlegend && hidden.has(t.name)).map(t => t.legendgroup))
    : new Set(PB.d.boxes.filter(b => b.start_off).map(b => "box" + b.key));
  if (groups.size) {
    const idx = gd.data.map((t, i) => groups.has(t.legendgroup) ? i : -1).filter(i => i >= 0);
    if (idx.length) await Plotly.restyle(gd, {visible: "legendonly"}, idx);
  }
  if (view && gd._chartNav) gd._chartNav.restore(view);
  if (pin != null && PNL.prof) { PNL.pin = pin; pnlShow("pin", gd, pin); }
  gd.on("plotly_relayout", anSched);
  gd.on("plotly_afterplot", anSched);
  gd.on("plotly_restyle", anSelChanged);      // legend clicks = another box selection
  anWireHost();
  AN.selSig = anSel().map(b => b.ref || b.key).join(",");
  anShowSel();
  if (AN.plus && AN.chain) await anChainTraces();
  anOverlay();
}
function anSched(){ if (!AN.raf) AN.raf = requestAnimationFrame(() => { AN.raf = 0; anOverlay(); }); }

// --- box selection = graph ①'s legend (build 26 rev 2) ----------------------------------------
// The legend switches boxes on / off (double-click = only that box) as on the Dashboard. Sums
// (PnL panel, Q, size cells) cover the boxes switched on; editing (Q, sizes, ✎ / Delete / Clear
// virtual) needs exactly ONE box on — it is the box that changes. Every box carries `ref`
// ('s:<strategy id>' | 'v:<virtual box id>'); empty boxes have a legend entry only.
const AN_ONE = "Available when 1 box is selected in the legend — double-click a box there to show it alone";
function anSel(){                            // graph ①'s boxes switched on in the legend
  const gd = anGd(), d = PB.d;
  if (!gd.data || !d || !d.boxes) return [];
  const hidden = new Set(gd.data.filter(t => t.visible === "legendonly").map(t => t.legendgroup));
  return d.boxes.filter(b => !hidden.has("box" + b.key));
}
// the box being edited (exactly one on, not `unassigned`) or null — and why not, for the hover
function anTarget(){
  const sel = anSel();
  if (sel.length !== 1) return {box: null, why: sel.length ? `${AN_ONE} (now ${sel.length} are on)` : "Switch one box on in the legend"};
  if (sel[0].is_unassigned || !sel[0].ref) return {box: null, why: "The unassigned box can't take virtual positions"};
  return {box: sel[0], why: ""};
}
const anInfo = ref => AN.boxes.find(x => x.ref === ref) || null;     // Q real / addition / total
function anOff(el, off, why){                // greyed, with the reason on hover (no `disabled`:
  el.classList.toggle("an-off", !!off);      //   a disabled control shows no tooltip everywhere)
  el.title = off ? why : (el.dataset.tip || "");
  if (el.tagName === "INPUT") el.readOnly = !!off;
}
async function anLoadBoxes(){
  if (!state.subaccount || !state.underlying) { AN.boxes = []; anShowSel(); return; }
  try {
    const r = await anGet("/admin/analyze/boxes", {subaccount: state.subaccount, underlying: state.underlying});
    AN.boxes = r ? r.boxes : [];
  } catch (e) { anMsg(String(e.message || e), true); AN.boxes = []; }
  anShowSel();
}
function anShowSel(){
  const sel = anSel(), {box: t, why} = anTarget(), el = $("an-sel");
  el.className = "an-sel" + (sel.length > 1 ? " many" : sel.length ? "" : " none");
  el.textContent = !sel.length ? "none — switch boxes on in the legend"
    : sel.length === 1 ? sel[0].legend : `${sel.length} boxes on — sums, view only`;
  el.title = (sel.length ? sel.map(b => "• " + b.legend).join("\n") + "\n\n" : "") +
    "Switch boxes on / off in the legend of graph ①; double-click one there to show it alone.\n" +
    "Q and legs can be changed only when exactly 1 box is on — it is the box that changes.";
  const virt = t && t.ref.startsWith("v:");
  anOff($("an-edit"), !virt, t ? "Rename / colour: virtual boxes only (real ones in the Box builder)" : why);
  anOff($("an-del"), !virt, t ? "Delete: virtual boxes only" : why);
  anOff($("an-clear"), !t, why);
  // Q: the box's (real + virtual), or the sum over the boxes on (greyed)
  const infos = sel.map(b => anInfo(b.ref)).filter(Boolean), qs = infos.filter(x => x.q != null);
  const q = $("an-q");
  if (document.activeElement !== q) q.value = qs.length ? anNum(qs.reduce((t2, x) => t2 + x.q, 0)) : "";
  anOff(q, !t, why);
  const one = t ? anInfo(t.ref) : null;
  $("an-qnote").textContent = one && one.kind === "real"
    ? (one.q_real != null ? `real ${anNum(one.q_real)}` : "real not set") + (one.q_add ? ` ${one.q_add > 0 ? "+" : "−"} virtual ${anNum(Math.abs(one.q_add))}` : "")
    : sel.length > 1 ? `sum of ${sel.length} boxes` : "";
}
// the legend changed (click, double-click, our own restyles): new sums; the panel re-reads its sizes
let anSelT = 0;
function anSelChanged(){
  clearTimeout(anSelT);
  anSelT = setTimeout(() => {
    const sig = anSel().map(b => b.ref || b.key).join(",");
    if (sig === AN.selSig) return;
    AN.selSig = sig;
    anShowSel();
    if (AN.exp) anLoadQuotes();
  }, 120);
}
// show only this box in the legend (a new virtual box: ready to be edited)
async function anIsolate(ref){
  const gd = anGd(), b = (PB.d && PB.d.boxes || []).find(x => x.ref === ref);
  if (!gd.data || !b) return;
  const on = [], off = [];
  gd.data.forEach((tr, i) => { if (tr.legendgroup && tr.legendgroup.startsWith("box")) (tr.legendgroup === "box" + b.key ? on : off).push(i); });
  if (off.length) await Plotly.restyle(gd, {visible: "legendonly"}, off);
  if (on.length) await Plotly.restyle(gd, {visible: true}, on);
}
function anConfirm(btn, run){                // two clicks: no browser dialog
  if (btn.dataset.armed) { delete btn.dataset.armed; btn.textContent = btn.dataset.label; run(); return; }
  btn.dataset.label = btn.textContent; btn.dataset.armed = "1"; btn.textContent = "Click again";
  setTimeout(() => { if (btn.dataset.armed) { delete btn.dataset.armed; btn.textContent = btn.dataset.label; } }, 3000);
}
function anWireBar(){
  for (const id of ["an-edit", "an-del", "an-clear"]) $(id).dataset.tip = $(id).title;
  const off = el => el.classList.contains("an-off") && (anMsg(el.title, "warn"), true);
  $("an-new").onclick = () => anForm(null);
  $("an-edit").onclick = () => { if (off($("an-edit"))) return; const b = anInfo(anTarget().box.ref); if (b) anForm(b); };
  $("an-fcancel").onclick = () => { $("an-form").hidden = true; };
  $("an-fsave").onclick = anFormSave;
  $("an-fname").onkeydown = e => { if (e.key === "Enter") anFormSave(); if (e.key === "Escape") $("an-form").hidden = true; };
  $("an-del").onclick = () => { if (!off($("an-del"))) anConfirm($("an-del"), async () => {
    const t = anTarget().box, b = t && anInfo(t.ref); if (!b || b.kind !== "virtual") return;
    try { await anSend("DELETE", `/admin/analyze/boxes/${b.id}`); anMsg(`Deleted ${b.name}`);
          await anLoadBoxes(); await anRender(true); if (AN.exp) anLoadQuotes(); }
    catch (e) { anMsg(String(e.message || e), true); }
  }); };
  $("an-clear").onclick = () => { if (!off($("an-clear"))) anConfirm($("an-clear"), async () => {
    const t = anTarget().box; if (!t) return;
    try {
      const r = await anSend("DELETE", "/admin/analyze/virtual?" + new URLSearchParams(
        {subaccount_id: state.subaccount, underlying: state.underlying, box: t.ref}));
      anMsg(`Removed ${r.removed_legs} virtual leg${r.removed_legs === 1 ? "" : "s"}`);
      await anLoadBoxes(); await anRender(true); if (AN.exp) anLoadQuotes();
    } catch (e) { anMsg(String(e.message || e), true); }
  }); };
  const q = $("an-q");
  q.onmousedown = e => { if (q.readOnly) { e.preventDefault(); anMsg(q.title, "warn"); } };
  q.onkeydown = e => { if (e.key === "Enter") q.blur(); if (e.key === "Escape") { q.blur(); anShowSel(); } };
  q.onchange = async () => {
    const t = anTarget().box; if (!t || q.readOnly) { anShowSel(); return; }
    try {
      await anSend("PUT", "/admin/analyze/q", {subaccount_id: +state.subaccount, underlying: state.underlying,
                                               box: t.ref, total: q.value});
      await anLoadBoxes(); await anRender(true);
    } catch (e) { anMsg(String(e.message || e), true); anShowSel(); }
  };
  $("an-plus").onclick = () => anSetPlus(!AN.plus);
  document.addEventListener("keydown", e => { if (e.key === "Escape" && AN.exp && !e.target.closest("input")) anClosePanel(); });
}
function anForm(b){
  $("an-form").hidden = false;
  $("an-form").dataset.id = b ? b.id : "";
  $("an-fname").value = b ? b.name : "";
  $("an-fcolor").value = b && b.color ? b.color : "#e2632a";
  $("an-fqwrap").hidden = !!b;
  $("an-fq").value = "";
  $("an-fsave").textContent = b ? "Save" : "Create";
  $("an-fname").focus();
}
async function anFormSave(){
  const id = $("an-form").dataset.id, name = $("an-fname").value, color = $("an-fcolor").value;
  try {
    let created = null;
    if (id) await anSend("PUT", `/admin/analyze/boxes/${id}`, {name, color});
    else created = (await anSend("POST", "/admin/analyze/boxes", {subaccount_id: +state.subaccount,
      underlying: state.underlying, name, color, hedged_qty: $("an-fq").value})).ref;
    $("an-form").hidden = true;
    await anLoadBoxes(); await anRender(true);
    if (created) {                            // shown alone: it is the box being edited now
      await anIsolate(created);
      anMsg(`${name}: shown alone — switch more boxes on in the legend to add them up`);
    }
    if (AN.exp) anLoadQuotes();
  } catch (e) { anMsg(String(e.message || e), true); }
}

// --- "+": the option chain's expiries and strikes ------------------------------------------------
async function anSetPlus(on){
  AN.plus = on;
  $("an-plus").classList.toggle("on", on);
  if (!on) { anClosePanel(true); await anChainTraces(); anOverlay(); return; }
  try { await anLoadChain(); }
  catch (e) { anMsg(String(e.message || e), true); AN.plus = false; $("an-plus").classList.remove("on"); return; }
  await anChainTraces(); anOverlay();
  if (!anVisibleExpiries().length) anMsg("No expiry in the chart's time range — zoom out or move right");
}
async function anLoadChain(){
  const key = state.underlying;
  if (AN.chain && AN.chainKey === key && Date.now() - AN.chainAt < 300e3) return;
  const r = await anGet("/admin/analyze/chain", {underlying: key});
  AN.chain = {now: Date.parse(r.now), lot: r.lot,
              expiries: r.expiries.map(e => ({ms: Date.parse(e.expires_at), date: e.date, strikes: e.strikes}))};
  AN.chainKey = key; AN.chainAt = Date.now();
}
// the chain's lines as two / three Plotly traces after graph ①'s own ones (drawn under the HTML)
function anChainSpec(){
  const st = [], sv = [], ss = [];
  if (!AN.plus || !AN.chain) return null;
  const nowMs = PB.now || Date.now(), ex = AN.chain.expiries.filter(e => e.ms > nowMs);
  const T = ms => msPlot(ms);
  if (AN.exp) {
    const e = ex.find(x => x.date === AN.exp);
    for (const x of ex) if (x !== e) st.push(T(x.ms), T(x.ms), null);
    if (e) { sv.push(T(e.ms), T(e.ms), null);
             for (const k of e.strikes) ss.push([T(nowMs), T(e.ms), null], [k, k, null]); }
  } else {
    let prev = nowMs;
    for (const e of ex) {
      sv.push(T(e.ms), T(e.ms), null);
      for (const k of e.strikes) ss.push([T(prev), T(e.ms), null], [k, k, null]);
      prev = e.ms;
    }
  }
  const sx = [], sy = [];
  for (let i = 0; i < ss.length; i += 2) { sx.push(...ss[i]); sy.push(...ss[i + 1]); }
  const ys = a => a.map((v, i) => v === null ? null : (i % 3 === 0 ? 0 : 1));   // y3: 0 … 1 = price area
  return [
    {x: st, y: ys(st)},                       // other expiries (faint, when one is selected)
    {x: sv, y: ys(sv)},                       // expiry lines / the selected one
    {x: sx, y: sy},                           // strikes
  ];
}
async function anChainTraces(){
  const gd = anGd(); if (!gd.data) return;
  const spec = anChainSpec();
  if (!spec) {                                // "+" off: remove ours
    if (AN.tr) { const idx = AN.tr; AN.tr = null; await Plotly.deleteTraces(gd, idx); }
    return;
  }
  const look = [
    {yaxis: "y3", line: {color: "rgba(200,206,214,0.25)", width: 1}},
    {yaxis: "y3", line: {color: "rgba(214,219,226,0.85)", width: 1.4}},
    {yaxis: "y", line: {color: AN.exp ? "rgba(225,229,235,0.85)" : "rgba(200,206,214,0.55)", width: AN.exp ? 1.6 : 1}},
  ];
  if (AN.tr && AN.tr.every(i => gd.data[i] && gd.data[i].name === "an-chain")) {
    await Plotly.restyle(gd, {x: spec.map(s => s.x), y: spec.map(s => s.y),
                              "line.color": look.map(l => l.line.color), "line.width": look.map(l => l.line.width)}, AN.tr);
    return;
  }
  const n = gd.data.length;
  await Plotly.addTraces(gd, spec.map((s, i) => ({type: "scatter", mode: "lines", x: s.x, y: s.y, xaxis: "x",
    yaxis: look[i].yaxis, line: look[i].line, hoverinfo: "skip", showlegend: false, connectgaps: false,
    name: "an-chain"})));
  AN.tr = spec.map((_, i) => n + i);
}

// --- HTML over the chart: expiry labels and the strike panel --------------------------------------
function anGeo(){
  const gd = anGd(), L = gd._fullLayout;
  if (!L || !L.xaxis || !L.yaxis || !L.xaxis._length || !gd.data) return null;
  const xa = L.xaxis, ya = L.yaxis, t0 = xa.r2l(xa.range[0]), t1 = xa.r2l(xa.range[1]);
  const p0 = +ya.range[0], p1 = +ya.range[1];
  return {x0: xa._offset, xw: xa._length, y0: ya._offset, yh: ya._length, t0, t1, p0, p1,
          X: ms => xa._offset + (ms - t0) / (t1 - t0) * xa._length,
          Y: px => ya._offset + (p1 - px) / (p1 - p0) * ya._length};
}
function anLayer(){
  const gd = anGd(), host = gd.parentNode;
  if (!AN.layer || AN.layer.parentNode !== host) {
    AN.layer = document.createElement("div"); AN.layer.className = "an-layer";
    AN.labels = document.createElement("div"); AN.labels.className = "an-labels";
    AN.layer.appendChild(AN.labels);
    host.appendChild(AN.layer);
    if (AN.panel) AN.layer.appendChild(AN.panel);
  }
  const gr = gd.getBoundingClientRect(), hr = host.getBoundingClientRect();
  Object.assign(AN.layer.style, {left: gr.left - hr.left + "px", top: gr.top - hr.top + "px",
                                 width: gr.width + "px", height: gr.height + "px"});
  return AN.layer;
}
function anVisibleExpiries(g){
  g = g || anGeo();
  if (!AN.chain || !g) return [];
  const nowMs = PB.now || Date.now();
  return AN.chain.expiries.filter(e => e.ms > nowMs && e.ms >= g.t0 && e.ms <= g.t1);
}
function anOverlay(){
  const g = anGeo();
  if (!g) { if (AN.layer) AN.layer.style.display = "none"; return; }
  const layer = anLayer();
  layer.style.display = AN.plus ? "block" : "none";
  if (!AN.plus) { AN.labels.innerHTML = ""; return; }
  // labels at the top of the prices; the selected one above them (its strikes' labels run up to the top)
  const nowMs = PB.now || Date.now(), W = 64, H = 30, top = AN.exp ? Math.max(2, g.y0 - 32) : g.y0 + 3;
  let html = "", lines = "", right = -1e9;
  for (const e of anVisibleExpiries(g)) {
    if (AN.exp && e.date !== AN.exp) continue;
    const x = g.X(e.ms);
    let left = x + 3, shifted = false;
    if (left < right + 4) { left = right + 4; shifted = true; }
    if (left + W > g.x0 + g.xw) { left = Math.max(x - 3 - W, right + 4); shifted = left > x || shifted; }
    right = left + W;
    if (shifted) lines += `<line x1="${x}" y1="${top + H + 10}" x2="${left + 6}" y2="${top + H}"/>`;
    html += `<button type="button" class="an-exp${AN.exp === e.date ? " sel" : ""}" data-date="${e.date}"
      style="left:${left}px;top:${top}px" title="Expiry ${e.date} 08:00 UTC · ${e.strikes.length} strikes${
        AN.exp === e.date ? "\nClick: back to all expiries" : ""}">
      <span>${anDate(e.ms)}</span><b>${anDays(e.ms, nowMs)}</b></button>`;
  }
  AN.labels.innerHTML = `<svg class="an-lead" width="100%" height="100%">${lines}</svg>` + html;
  AN.labels.querySelectorAll(".an-exp").forEach(b => { b.onclick = ev => {
    ev.stopPropagation();
    if (AN.exp === b.dataset.date) anClosePanel();   // the selected expiry's label = "back" to all of them
    else anSelect(b.dataset.date);
  }; });
  anPlacePanel(g);
}

// --- the strike panel of one expiry -------------------------------------------------------------
async function anSelect(date){
  if (AN.exp === date) return;
  AN.exp = date; AN.quotes = null;
  if (AN.panel) { AN.panel.remove(); AN.panel = null; AN.rows = []; }
  await anChainTraces(); anOverlay();
  await anLoadQuotes();
  clearInterval(AN.qTimer);
  AN.qTimer = setInterval(() => {               // fresh bid / ask while the panel is open
    if (!AN.exp || document.hidden || (AN.panel && AN.panel.contains(document.activeElement))) return;
    anLoadQuotes();
  }, 15000);
}
function anClosePanel(keepPlusLines){
  clearInterval(AN.qTimer);
  if (!AN.exp && !AN.panel) return;
  AN.exp = null; AN.quotes = null;
  if (AN.panel) { AN.panel.remove(); AN.panel = null; AN.rows = []; }
  if (!keepPlusLines) { anChainTraces().then(anOverlay); }
}
async function anLoadQuotes(){
  const date = AN.exp; if (!date) return;
  let r;
  try {
    r = await anGet("/admin/analyze/quotes", {underlying: state.underlying, expiry: date, subaccount: state.subaccount,
                                              boxes: anSel().map(b => b.ref).filter(Boolean).join(",")});
  } catch (e) { anMsg(String(e.message || e), true); return; }
  if (!r || AN.exp !== date) return;
  AN.quotes = r;
  anBuildPanel();
  anOverlay();
}
// a size cell: the boxes on, real + virtual. With exactly one box on: an input (its total, editable);
// otherwise plain text (the sum over the boxes on, view only) — nothing there to type into
function anCellHtml(c, tg){
  if (!c) return `<div class="an-cell empty"></div>`;
  const tot = c.total || 0, cls = tot > 0 ? "pos" : tot < 0 ? "neg" : "";
  const name = ref => ((PB.d && PB.d.boxes || []).find(b => b.ref === ref) || {}).legend || ref;
  const parts = (c.by_box || []).map(x => `\n  ${name(x.ref)}: real ${anSigned(x.real) || 0} · virtual ${anSigned(x.virtual) || 0}`).join("");
  const tip = `${c.inst_id}\n${tg.box ? "box" : "boxes on"}: real ${anSigned(c.real) || 0} · virtual ${anSigned(c.virtual) || 0} ${AN.coin}` +
              (!tg.box && parts ? parts : "") +
              (c.mark != null ? `\nmark ${anPx(c.mark)} (${anUsd(c.mark_usd)})` : "") +
              (tg.box ? "" : `\n\n${tg.why}`);
  return `<div class="an-cell${c.real ? " real" : ""}" title="${escH(tip)}">
    <span class="an-px b"><i>${anPx(c.bid)}</i><small>${anUsd(c.bid_usd)}</small></span>
    ${tg.box ? `<input class="an-qty ${cls}" data-inst="${escH(c.inst_id)}" value="${anSigned(tot)}"
      inputmode="decimal" autocomplete="off">`
    : `<span class="an-qty an-ro ${cls}" data-inst="${escH(c.inst_id)}">${anSigned(tot) || "·"}</span>`}
    <span class="an-px a"><i>${anPx(c.ask)}</i><small>${anUsd(c.ask_usd)}</small></span></div>`;
}
function anBuildPanel(){
  const q = AN.quotes; if (!q) return;
  const tg = anTarget(), ref = tg.box ? tg.box.ref : "";
  if (AN.panel && AN.panel.contains(document.activeElement) && AN.panelRef === ref) return;   // typing: keep the cells
  if (AN.panel) AN.panel.remove();
  AN.panelRef = ref;
  const p = document.createElement("div"); p.className = "an-panel" + (tg.box ? "" : " ro");
  const ro = tg.box ? "" : ` <span class="an-ro-tag" title="${escH(tg.why)}">view only</span>`;
  p.innerHTML = `<div class="an-col put"><div class="an-head">Put${ro}</div></div>
    <div class="an-col call"><div class="an-head">Call${ro}</div></div>
    <div class="an-info"></div>`;
  AN.rows = q.rows.map(r => {
    const has = c => c && (c.total || c.real || c.virtual);
    const pos = has(r.put) || has(r.call);
    const lab = document.createElement("div");
    lab.className = "an-strike" + (pos ? " has" : "");
    lab.innerHTML = `<b>${Number(r.strike).toLocaleString().replace(/,/g, " ")}</b>` +
      (r.pct != null ? `<span>${r.pct >= 0 ? "+" : "−"}${Math.abs(r.pct).toFixed(1)}%</span>` : "");
    const put = document.createElement("div"), call = document.createElement("div");
    put.innerHTML = anCellHtml(r.put, tg); call.innerHTML = anCellHtml(r.call, tg);
    const els = [lab, put.firstElementChild, call.firstElementChild];
    els.forEach(el => p.appendChild(el));
    return {strike: r.strike, pos: !!pos, els};
  });
  p.querySelectorAll("input.an-qty").forEach(inp => {
    inp.dataset.was = inp.value;
    inp.onkeydown = e => { if (e.key === "Enter") inp.blur();
                           if (e.key === "Escape") { inp.value = inp.dataset.was; inp.blur(); } };
    inp.onchange = () => anSaveCell(inp);
  });
  if (!tg.box) p.addEventListener("click", e => {
    if (!e.target.closest(".an-cell:not(.empty), .an-ro-tag")) return;
    anMsg(tg.why, "warn");
    p.classList.remove("flash"); void p.offsetWidth; p.classList.add("flash");
  });
  p.addEventListener("pointerdown", e => e.stopPropagation());
  AN.panel = p;
  anLayer().appendChild(p);
}
function anPlacePanel(g){
  const p = AN.panel, q = AN.quotes;
  if (!p || !q || !AN.exp) return;
  const ms = Date.parse(q.expires_at), xE = g.X(ms);
  if (ms < g.t0 || ms > g.t1) { p.style.display = "none"; return; }
  p.style.display = "block";
  // right of the expiry line when it fits before the PnL panel, else left of it — the strike
  // labels always next to the line
  const total = AN_LABEL_W + 2 * AN_COL_W + 2 * AN_GAP, end = g.x0 + g.xw;
  const right = xE + AN_GAP + total <= end;
  const left = right ? xE + AN_GAP : Math.max(g.x0, xE - AN_GAP - total);
  const labX = right ? left : left + 2 * AN_COL_W + 2 * AN_GAP;
  p.classList.toggle("left", !right);
  const cols = p.querySelectorAll(".an-col");
  const colX = right ? [left + AN_LABEL_W + AN_GAP, left + AN_LABEL_W + AN_COL_W + 2 * AN_GAP]
                     : [left, left + AN_COL_W + AN_GAP];
  // the columns run from the top margin (their Put / Call heads) to the gap under the prices (info)
  cols.forEach((c, i) => Object.assign(c.style, {left: colX[i] + "px", top: g.y0 - 30 + "px", width: AN_COL_W + "px",
                                                  height: g.yh + 58 + "px"}));
  // rows in the price range; when they would overlap: positions first, then the nearest to the price
  const idx = q.index_px || (g.p0 + g.p1) / 2;
  const yMin = g.y0 + 12, yMax = g.y0 + g.yh - 12;
  const cand = AN.rows.filter(r => r.strike > g.p0 && r.strike < g.p1 && g.Y(r.strike) >= yMin && g.Y(r.strike) <= yMax)
    .sort((a, b) => (b.pos - a.pos) || Math.abs(a.strike - idx) - Math.abs(b.strike - idx));
  const taken = [];
  for (const r of cand) { const y = g.Y(r.strike); if (taken.every(t => Math.abs(t - y) >= AN_ROW_H)) { taken.push(y); r.y = y; r.on = true; } else r.on = false; }
  for (const r of AN.rows) {
    const on = r.strike > g.p0 && r.strike < g.p1 && r.on;
    const [lab, put, call] = r.els;
    for (const el of r.els) el.style.display = on ? "" : "none";
    if (!on) continue;
    Object.assign(lab.style, {left: labX + "px", top: r.y - 10 + "px", width: AN_LABEL_W + "px"});
    Object.assign(put.style, {left: colX[0] + 4 + "px", top: r.y - 15 + "px", width: AN_COL_W - 8 + "px"});
    Object.assign(call.style, {left: colX[1] + 4 + "px", top: r.y - 15 + "px", width: AN_COL_W - 8 + "px"});
  }
  const nIn = AN.rows.filter(r => r.strike > g.p0 && r.strike < g.p1).length, nOn = taken.length;
  const info = p.querySelector(".an-info");
  const at = q.quotes_at ? new Date(q.quotes_at).toISOString().slice(11, 19) + " UTC" : "";
  info.innerHTML = (nOn < nIn ? `<b>${nOn} of ${nIn} strikes</b> in view — stretch the price scale for more<br>` : "") +
    `bid / ask per 1 ${escH(AN.coin)} at ${at}` +
    (q.index_px ? ` · USD at ${Math.round(q.index_px).toLocaleString()} (${q.index_source === "okx" ? "OKX index" : "last candle"})` : " · no index price");
  Object.assign(info.style, {left: colX[0] + "px", top: g.y0 + g.yh + 2 + "px", width: 2 * AN_COL_W + AN_GAP + "px"});
}
async function anSaveCell(inp){
  const {box: b, why} = anTarget();
  if (!b || inp.readOnly) { anMsg(why, true); inp.value = inp.dataset.was; return; }
  if (inp.value === inp.dataset.was) return;
  inp.disabled = true;
  try {
    const r = await anSend("PUT", "/admin/analyze/legs", {subaccount_id: +state.subaccount, underlying: state.underlying,
      box: b.ref, inst_id: inp.dataset.inst, total: inp.value});
    inp.value = inp.dataset.was = anSigned(r.total);
    inp.classList.toggle("pos", r.total > 0); inp.classList.toggle("neg", r.total < 0);
    inp.disabled = false;
    anMsg(`${inp.dataset.inst}: ${anSigned(r.total) || "0"} ${AN.coin}` + (r.real ? ` (real ${anSigned(r.real)})` : ""));
    await anLoadBoxes();
    await anRender(true);
    if (!AN.panel || !AN.panel.contains(document.activeElement)) await anLoadQuotes();
  } catch (e) {
    inp.disabled = false; inp.value = inp.dataset.was; anMsg(String(e.message || e), true);
  }
}
// "back" from an expiry's strike panel to all expiries: a click outside the panel — on the chart (not
// the legend / chart tools, not a drag) or anywhere else on the page except "+" (it hides everything) —
// or on the selected expiry's label (see anOverlay)
function anWireHost(){
  const host = anGd().parentNode;
  if (host._anWired) return;
  host._anWired = true;
  host.addEventListener("pointerdown", e => { AN.down = [e.clientX, e.clientY]; }, true);
  host.addEventListener("click", e => {
    if (!AN.exp || e.target.closest(".an-panel, .an-exp, .legend, .cn-tools")) return;
    if (!AN.down || Math.hypot(e.clientX - AN.down[0], e.clientY - AN.down[1]) > 4) return;
    anClosePanel();
  });
  let down = null;
  document.addEventListener("pointerdown", e => { down = [e.clientX, e.clientY]; }, true);
  document.addEventListener("click", e => {
    if (!AN.exp || host.contains(e.target) || e.target.closest("#an-plus")) return;
    if (down && Math.hypot(e.clientX - down[0], e.clientY - down[1]) > 4) return;   // selecting text
    anClosePanel();
  });
}

boot();

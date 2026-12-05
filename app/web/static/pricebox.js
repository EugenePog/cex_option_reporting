/* Graph ① "Price with strategy boxes" — shared by the Dashboard and the admin Analyze tab (build 26).

   Moved here verbatim from dashboard.html (no change in behaviour). The page that loads this file
   provides, before calling renderPriceBoxes(): a global `state` = {underlying, subaccount} and
   periodParams("pb") (the graph's reporting-period inputs #rp-pb / #from-pb / #till-pb), and the
   elements #c-pricebox, #pb-meta, #pb-bar, #pb-bar-range, #pb-prem, #pb-real.

   build 26 hooks (all inert on the Dashboard):
     PB_OPTS.api   the JSON source of the graph — "/price-boxes" (Dashboard) or the Analyze tab's
                   "/admin/analyze/price-boxes" (graph ① + virtual boxes / legs)
     legs with `virtual: true` are drawn dotted, from now to their expiry; their hover and the box
                   hover say so.
     boxes with `empty: true` get only a legend entry (switch on / off), and are not counted in the
                   "N boxes" line.
   Needs app.js (api, layout, CFG, usd) and chartnav.js (ChartNav). */
// --- ① Price with strategy boxes (GET /api/price-boxes) ---------------------------------------
// build 26: the graph's JSON source — the Analyze tab sets "/admin/analyze/price-boxes"
const PB_OPTS = {api: "/price-boxes"};
const PB_PALETTE = ["#3987e5", "#9b7be0", "#36c5d8", "#e2632a", "#22c55e", "#eab308"];
function rgba(hex, a){
  let h = (hex || "#888888").replace("#", "");
  if (h.length === 3) h = h.split("").map(c => c + c).join("");
  const n = parseInt(h, 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
}
const escH = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const fmtPx = v => v == null ? "–" : Number(v).toLocaleString(undefined, {maximumFractionDigits: 1});
const fmtCoin = (v, c) => v == null ? "–" : String(+Number(v).toFixed(8)) + (c ? " " + c : "");
const fmtUtc = iso => iso ? iso.slice(0, 16).replace("T", " ") + " UTC" : "–";
// Plotly date axes ignore time zones: pass the UTC wall time without the offset.
const plotT = iso => iso ? String(iso).replace(/(Z|[+-]00:00)$/, "") : iso;
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
// Leg areas: bought (long) = green, sold (short) = red; drawn as PB_AREA_STEPS nested bands so the
// opacity is 40% at the line (60% transparent) and fades out away from it.
const PB_BUY = "34,197,94", PB_SELL = "239,68,68", PB_AREA_STEPS = 6, PB_AREA_ALPHA = 0.40;
const PB_AREA_LAYER = 1 - Math.pow(1 - PB_AREA_ALPHA, 1 / PB_AREA_STEPS);   // per nested band
const midT = (a, b) => new Date((Date.parse(a) + Date.parse(b)) / 2).toISOString();

const pbLabel = col => ({bgcolor: "#1b1f26", bordercolor: col, font: {color: "#e6edf7", size: 12}});
// Size split (build 13): calls / puts × long (+, green) / short (−, red), in coin
const pbNum = v => String(+Number(v).toFixed(4));
const PB_SPLIT = [["C", "call_long", "call_short"], ["P", "put_long", "put_short"]];
function pbSplitText(sp){                       // "C +5 −20 · P −17", "" when unknown; drawn in the
  if (!sp || Object.values(sp).some(v => v == null)) return "";   // box colour — the sign shows the side
  return PB_SPLIT.map(([t, lo, sh]) => {
    const xs = [];
    if (sp[lo]) xs.push(`+${pbNum(sp[lo])}`);
    if (sp[sh]) xs.push(`−${pbNum(sp[sh])}`);
    return xs.length ? `${t} ${xs.join(" ")}` : "";
  }).filter(Boolean).join(" · ");
}
// the middle of the part of [t0, t1] that is on screen (or of the whole span when it is off screen)
function pbMid(t0, t1, v0, v1){ const a = Math.max(t0, v0), b = Math.min(t1, v1); return a < b ? (a + b) / 2 : (t0 + t1) / 2; }
function pbNiceStep(m){
  const raw = m / 2, p = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / p;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * p;
}
// build 23: premium − fees (coin + USD at the prices of the trades), duration, per day — of a leg,
// or of a box (its legs' sum; earliest opening → latest end: expiry if open, the close if closed)
const pbSgnCoin = v => (v > 0 ? "+" : v < 0 ? "−" : "") + String(+Math.abs(v).toFixed(6));
const pbSgnUsd = v => (v > 0 ? "+" : "") + usd(v, 2).replace("-", "−");
const pbVal = (cv, uv, c) => `${pbSgnCoin(cv)}${c} · ${uv == null ? "USD n/a" : pbSgnUsd(uv)}`;
// build 24: P&L = premium − fees (opening trades + their fees, at the opening prices) + closing
// (buy-backs / sales, the expiry settlement, their fees, at the closing prices; an open leg: the
// value of what is still open at the current price). No cash data → the old P&L (day rate).
const PB_CLOSE = {"settlement": ["settlement", "settlement price"], "closing": ["closing", "closing prices"],
                  "value now": ["value now", "price now"], "closing + value now": ["closing + value now", "closing prices / price now"],
                  "settlement + closing": ["settlement + closing", "settlement / closing prices"]};
// build 28: a box (fees = true) shows its fees on their own line — premium and closing without
// them — to see how much they weigh on the result; build 30: a leg too. Until the pipeline has
// filled the fee split (migration 0033) both fall back to premium − fees.
// build 29: a box also shows closing (trades / settlement) and value now (open legs) apart — each
// line only when the box has that part; premium + closing + value now + fees = the P&L.
function pbPnlRows(n, coin, oldUsd, fees){
  if (!n) return oldUsd != null ? `<br>P&L ${usd(oldUsd, 2)} <span>(day rate)</span>` : "";
  const c = coin ? " " + escH(coin) : "", k = PB_CLOSE[n.close_kind] || PB_CLOSE.closing;
  const head = `<br><b>P&L ${pbVal(n.coin, n.usd, c)}</b>`;
  if (fees && n.has_closing !== undefined) {
    const split = n.fees_coin != null, ck = PB_CLOSE[n.closing_kind] || PB_CLOSE.closing;
    const wait = split ? "" : "; fees not split yet — the pipeline has not rebuilt gold with them";
    return head +
      (split ? `<br>&nbsp;· premium ${pbVal(n.premium_gross_coin, n.premium_gross_usd, c)} <i>(opening prices)</i>`
             : `<br>&nbsp;· premium − fees ${pbVal(n.premium_coin, n.premium_usd, c)} <i>(opening prices${wait})</i>`) +
      (n.has_closing ? `<br>&nbsp;· ${ck[0]} ${split ? pbVal(n.closed_gross_coin, n.closed_gross_usd, c)
                                                    : pbVal(n.closed_coin, n.closed_usd, c)} <i>(${ck[1]})</i>` : "") +
      (n.has_value ? `<br>&nbsp;· value now ${pbVal(n.value_coin, n.value_usd, c)} <i>(price now)</i>` : "") +
      (split ? `<br>&nbsp;· fees ${pbVal(n.fees_coin, n.fees_usd, c)} <i>(trade prices)</i>` : "");
  }
  if (n.fees_coin != null)          // build 30: a leg shows premium and fees apart too (closing without fees)
    return head +
      `<br>&nbsp;· premium ${pbVal(n.premium_gross_coin, n.premium_gross_usd, c)} <i>(opening prices)</i>` +
      `<br>&nbsp;· ${k[0]} ${pbVal(n.close_gross_coin, n.close_gross_usd, c)} <i>(${k[1]})</i>` +
      `<br>&nbsp;· fees ${pbVal(n.fees_coin, n.fees_usd, c)} <i>(trade prices)</i>`;
  return head +
    `<br>&nbsp;· premium − fees ${pbVal(n.premium_coin, n.premium_usd, c)} <i>(opening prices)</i>` +
    `<br>&nbsp;· ${k[0]} ${pbVal(n.close_coin, n.close_usd, c)} <i>(${k[1]})</i>`;
}
// build 27: a BOX's premium per day = premium − fees over the days LEFT (now → its end, the latest
// expiry of its open legs): what option sales have to bring in a day to cover a deficit (−), or what a
// surplus (+) lets spend. Legs keep theirs over their duration. Analyze: virtual legs count, as if
// opened now (p.virtual_coin / _usd).
// build 32: the per-day lines (box and leg) read "(premium − fees) per day" — what is divided.
function pbPerDayLeft(p, c){
  if (p.days_left == null) return "";
  if (!(p.days_left > 0)) return `<br>(premium − fees) per day — <i>(box ended, no days left)</i>`;
  if (p.coin_per_day_left == null) return "";
  const what = p.coin_per_day_left < 0 ? "deficit to cover" : "surplus to spend";
  // build 31: ÷ whole days left, rounded up (at least 1) — named as such
  const n = p.days_left_whole ?? Math.max(1, Math.ceil(p.days_left - 1e-6));
  return `<br>(premium − fees) per day ${pbVal(p.coin_per_day_left, p.usd_per_day_left, c)}` +
    ` <i>(${plural(n, "day", "days")} left · ${what})</i>`;
}
function pbPremRows(p, coin, isBox, inPnl){
  if (!p) return "";
  const c = coin ? " " + escH(coin) : "";
  const dur = p.days != null ? `${p.days.toFixed(1)} days` : "—";
  const span = isBox && p.start && p.end ? ` (${fmtUtc(p.start)} → ${fmtUtc(p.end)})` : "";
  const miss = p.n_missing ? `<br>${plural(p.n_missing, "leg", "legs")} without cash data yet` : "";
  if (p.coin == null) return `<br>premium − fees: no cash data yet<br>duration ${dur}${span}`;
  const virt = p.virtual_coin != null;           // Analyze: the box's sum includes its virtual legs
  return (inPnl && !virt ? "" : `<br>premium − fees ${pbVal(p.coin, p.usd, c)}` +
      (virt ? ` <i>(incl. virtual ${pbVal(p.virtual_coin, p.virtual_usd, c)} now)</i>` : "")) +
    `<br>duration ${dur}${span}` +
    (isBox && p.days_left !== undefined ? pbPerDayLeft(p, c)
      : p.coin_per_day != null ? `<br>(premium − fees) per day ${pbVal(p.coin_per_day, p.usd_per_day, c)}` +
        (p.per_days ? ` <i>(÷ ${plural(p.per_days, "day", "days")})</i>` : "") : "") + miss;
}
// build 28: "4 open (8 closed)", the sums of the OPEN legs only; no total, no date / strike rows
// (the dates are in the duration row below, the strikes are on the chart)
function pbBoxCounts(b){
  const closed = b.n_closed_legs ?? (b.n_legs - b.n_open_legs - (b.n_stale_legs || 0));
  const more = [`${closed} closed`, b.n_stale_legs ? `${b.n_stale_legs} gone from snapshots` : ""];
  return `${b.n_open_legs} open (${more.filter(Boolean).join(", ")})`;
}
function pbOpenSplitRows(sp, coin){
  if (!sp || Object.values(sp).some(v => v == null) || !Object.values(sp).some(v => v > 0)) return "";
  const c = coin ? " " + escH(coin) : "";
  return `<br>open calls: long ${pbNum(sp.call_long)} · short ${pbNum(sp.call_short)}${c}` +
         `<br>open puts: long ${pbNum(sp.put_long)} · short ${pbNum(sp.put_short)}${c}`;
}
function pbBoxHover(b){
  return `<b>${escH(b.legend)}</b><br>${pbBoxCounts(b)}` +
    pbOpenSplitRows(b.split_open, b.coin) +
    pbPnlRows(b.pnl, b.coin, b.net_pnl_usd, true) + pbPremRows(b.premium, b.coin, true, !!b.pnl) +
    (b.n_virtual ? `<br><i>${plural(b.n_virtual, "virtual leg", "virtual legs")} (Analyze)</i>` : "");
}
function pbLegHover(l, b){
  const end = l.status === "closed"
    ? (l.close_type === "expiry" ? "expired" : "closed " + fmtUtc(l.closed_at))
    : (l.status === "open" ? "open" : "gone from snapshots");
  return `<b>${escH(l.inst_id)}</b><br>${escH(l.side || "")} ${fmtPx(l.size)} · ${fmtCoin(l.size_coin, l.coin)}` +
    `<br>opened ${fmtUtc(l.opened_at)}<br>expiry ${fmtUtc(l.expires_at)} · ${end}` +
    pbPnlRows(l.pnl, l.coin, l.pnl_usd) + pbPremRows(l.premium, l.coin, false, !!l.pnl) +
    (l.virtual ? pbVirtRows(l) : "") + (b ? `<br>box: ${escH(b.name)}` : "");
}
// build 26: a virtual leg (Analyze tab) — opened "now" at the current bid (sold) / ask (bought)
function pbVirtRows(l){
  const c = l.coin ? " " + escH(l.coin) : "", px = v => v == null ? "–" : String(+Number(v).toFixed(4));
  return `<br><i>virtual — as if opened now</i>` +
    `<br>bid ${px(l.bid)} · ask ${px(l.ask)}${l.mark != null ? ` · mark ${px(l.mark)}` : ""}${c}` +
    (l.cash_coin != null ? `<br>premium now ${pbVal(l.cash_coin, l.cash_usd, c)} <i>(${escH(l.cash_src || "")})</i>`
                         : "<br>premium now: no price");
}

async function renderPriceBoxes(){
  const gen = ++PB.gen;                        // build 9: the newest render wins (and owns PB)
  clearTimeout(PB.loadT);
  const d = await api(PB_OPTS.api, { underlying: state.underlying, subaccount: state.subaccount,
                                        bar: document.getElementById("pb-bar").value,
                                        ...periodParams("pb") });
  if (!d || gen !== PB.gen) return;
  const last = d.last, lastC = d.candles.length ? d.candles[d.candles.length - 1] : null;
  document.getElementById("pb-meta").innerHTML = d.underlying
    ? `<b style="color:#e6edf7">${escH(d.underlying)}</b> index (${escH(d.cex_code || "–")}) · ` +
      `<span id="pb-bar-now">${pbBarText(d.bar, d.bar_auto)}</span>` +
      (last ? ` · last <b style="color:#e6edf7">${fmtPx(last.close)}</b> at ${fmtUtc(last.t)}` : "") +
      ` · ${plural(d.boxes.filter(b => !b.is_unassigned && !b.empty).length, "box", "boxes")}, ` +
      `${plural(d.legs.length, "leg", "legs")} in the period`
    : "No index price data for this selection (see INDEX_CANDLE_INST_IDS).";
  if (!d.candles.length && !d.boxes.length) { Plotly.purge("c-pricebox"); return; }

  const traces = [], shapes = [], ann = [];
  // build 9: the navigation state of this render (candles, price levels, box labels)
  Object.assign(PB, {d, ul: d.underlying, cex: d.cex_code, bar: d.bar, barSel: d.bar_auto ? "auto" : d.bar,
    autoBars: d.auto_bars || [{bar: "1h", max_days: 14}, {bar: "4h", max_days: 90}],
    home: [Date.parse(d.range[0]), Date.parse(d.range[1])], now: Date.parse(d.now),
    cover: [Date.parse(d.range[0]), Date.parse(d.range[1])], lo: -Infinity, hi: Date.parse(d.now),
    busy: false, spans: [], labels: [], legLabels: [], view: null});
  pbSetCandles(d.candles.map(c => ({t: Date.parse(c.t), o: c.o, h: c.h, l: c.l, c: c.c})));
  // the candlestick is always trace 0 when there is a price source: candles loaded while you
  // drag / zoom go into it
  if (d.candles.length || d.cex_code) traces.push({
    type: "candlestick", name: d.underlying, showlegend: false, xaxis: "x", yaxis: "y",
    x: PB.cd.x, open: PB.cd.o, high: PB.cd.h, low: PB.cd.l, close: PB.cd.c,
    increasing: {line: {color: "#26a69a", width: 1}, fillcolor: "#26a69a"},
    decreasing: {line: {color: "#ef5350", width: 1}, fillcolor: "#ef5350"},
  });

  // Height of the leg areas: 4% of the price span on screen (candles + box strikes).
  // build 26 (Analyze): d.area_span = that span from the real data (the Dashboard's size); empty boxes have no strikes
  const ySpan = d.area_span || (() => {
    let lo = Infinity, hi = -Infinity;
    for (const c of d.candles) { lo = Math.min(lo, c.l); hi = Math.max(hi, c.h); }
    for (const b of d.boxes) { if (b.empty) continue; lo = Math.min(lo, b.strike_lo); hi = Math.max(hi, b.strike_hi); }
    return hi > lo ? hi - lo : Math.abs(hi) * 0.1 || 1;
  })();
  const areaH = ySpan * 0.04;

  // Boxes: thin rectangle exactly around the legs (no padding) + one bold line per leg at its
  // strike, open → expiry, with a tick (serif) at both ends. A leg closed early is solid up to the
  // close, has a dot there, and continues dashed to its expiry. All traces of a box share one
  // legend group, so a legend click hides the whole box.
  d.boxes.forEach((b, i) => {
    const col = b.is_unassigned ? "#8b93a1" : (b.color || PB_PALETTE[i % PB_PALETTE.length]);
    const grp = "box" + b.key;
    if (b.empty) {          // build 26 (Analyze): nothing to draw — only its legend entry (on / off)
      traces.push({type: "scatter", mode: "lines", x: [null], y: [null], name: b.legend, legendgroup: grp,
        showlegend: true, hoverinfo: "skip", fill: "toself", fillcolor: rgba(col, 0.07),
        line: {color: col, width: 1}});
      return;
    }
    if (!b.is_unassigned) {
      const x0 = plotT(b.started_at), x1 = plotT(b.ends_at);
      traces.push({type: "scatter", mode: "lines", name: b.legend, legendgroup: grp, showlegend: true,
        x: [x0, x1, x1, x0, x0], y: [b.strike_lo, b.strike_lo, b.strike_hi, b.strike_hi, b.strike_lo],
        fill: "toself", fillcolor: rgba(col, 0.07), line: {color: col, width: 1},
        hoveron: "fills", hoverinfo: "text", text: pbBoxHover(b), hoverlabel: pbLabel(col)});
      // label at the box's left edge, or at the left edge of the view when the box starts before it
      const lx = Date.parse(b.started_at) < Date.parse(d.range[0]) ? plotT(d.range[0]) : x0;
      PB.labels.push({i: ann.length, t0: Date.parse(b.started_at), t1: Date.parse(b.ends_at), grp,
                      x: Date.parse(b.started_at) < PB.home[0] ? PB.home[0] : Date.parse(b.started_at)});
      PB.spans.push({t0: Date.parse(b.started_at), t1: Date.parse(b.ends_at), lo: b.strike_lo,
                     hi: b.strike_hi, grp});
      ann.push({x: lx, y: b.strike_hi, xanchor: "left", yanchor: "bottom", showarrow: false, xshift: 2,
        yshift: 14,                              // build 13 rev 2: one leg-label row above the top line
        text: (() => { const sp = pbSplitText(b.split);           // build 13: split, not the sum
          return sp ? `<b>${escH(b.name)}</b>  ${sp} ${escH(b.coin || "")}`
                    : `<b>${escH(b.label)}</b>  ${escH(b.name)}`; })(),
        font: {color: col, size: 11}});           // build 13 rev 4: no background, as the leg sizes
    }
    const solid = {x: [], y: [], t: []}, dash = {x: [], y: []}, dots = {x: [], y: [], t: []},
          ticks = {x: [], y: []}, areas = {}, virt = {x: [], y: [], t: []};   // build 26: virtual legs
    for (const l of d.legs.filter(l => l.box === b.key)) {
      const a = l.opened_at, e = l.expires_at || l.closed_at || a, k = l.strike, h = pbLegHover(l, b);
      const se = l.closed_early ? l.closed_at : e;          // the solid part ends at an early close
      // payoff side while the leg is held (open → expiry, or → the early close): above a call,
      // below a put; green bought, red sold — nested bands, all starting at the line
      const ot = (l.opt_type || "").toUpperCase(), sd = (l.side || "").toLowerCase();
      const ad = (ot === "C" ? 1 : ot === "P" ? -1 : 0) * areaH;      // shaded side, for the price fit
      PB.spans.push({t0: Date.parse(a), t1: Date.parse(e), lo: Math.min(k, k + ad), hi: Math.max(k, k + ad), grp});
      if ((ot === "C" || ot === "P") && (sd === "long" || sd === "short")) {
        const dir = ot === "C" ? 1 : -1, rgb = sd === "long" ? PB_BUY : PB_SELL;
        for (let i = 0; i < PB_AREA_STEPS; i++) {
          const ar = areas[rgb + "|" + i] || (areas[rgb + "|" + i] = {rgb, x: [], y: []});
          const y1 = k + dir * areaH * (PB_AREA_STEPS - i) / PB_AREA_STEPS;
          ar.x.push(plotT(a), plotT(se), plotT(se), plotT(a), plotT(a), null);
          ar.y.push(k, k, y1, y1, k, null);
        }
      }
      // build 13: the leg's size in the middle of its solid part (kept centred on what is on
      // screen while you move); above a call, below a put; + green bought, − red sold
      {
        const sz = l.size_coin != null ? pbNum(Math.abs(l.size_coin))
                 : l.size != null ? pbNum(Math.abs(l.size)) + " ct" : null;
        if (sz != null) {
          const lt0 = Date.parse(a), lt1 = Date.parse(se), up = ot !== "P";
          const lx = pbMid(lt0, lt1, PB.home[0], PB.home[1]);
          PB.legLabels.push({i: ann.length, t0: lt0, t1: lt1, x: lx, grp});
          ann.push({x: msPlot(lx), y: k, xref: "x", yref: "y", showarrow: false,
            yanchor: up ? "bottom" : "top", yshift: up ? 2 : -2,
            text: (sd === "long" ? "+" : sd === "short" ? "−" : "") + sz,
            font: {size: 8, color: sd === "long" ? `rgb(${PB_BUY})` : sd === "short" ? `rgb(${PB_SELL})` : col}});
        }
      }
      const line = l.virtual ? virt : solid;                // build 26: virtual = dotted
      line.x.push(plotT(a), plotT(midT(a, se)), plotT(se), null);
      line.y.push(k, k, k, null); line.t.push(h, h, h, null);
      if (l.closed_early) {
        dash.x.push(plotT(se), plotT(e), null); dash.y.push(k, k, null);
        dots.x.push(plotT(se)); dots.y.push(k); dots.t.push(h);
      }
      ticks.x.push(plotT(a), plotT(e)); ticks.y.push(k, k);
    }
    const legName = b.is_unassigned ? b.legend + " — legs without a box" : b.legend;
    for (const ar of Object.values(areas))                   // under the lines
      traces.push({type: "scatter", mode: "lines", x: ar.x, y: ar.y, fill: "toself",
        fillcolor: `rgba(${ar.rgb},${PB_AREA_LAYER.toFixed(4)})`, line: {width: 0},
        connectgaps: false, hoverinfo: "skip", legendgroup: grp, name: legName, showlegend: false});
    if (solid.x.length) traces.push({type: "scatter", mode: "lines", x: solid.x, y: solid.y,
      text: solid.t, hoverinfo: "text", hoverlabel: pbLabel(col), connectgaps: false,
      line: {color: col, width: 3}, legendgroup: grp, name: legName, showlegend: !!b.is_unassigned});
    if (virt.x.length) traces.push({type: "scatter", mode: "lines", x: virt.x, y: virt.y,
      text: virt.t, hoverinfo: "text", hoverlabel: pbLabel(col), connectgaps: false,
      line: {color: col, width: 3, dash: "dot"}, legendgroup: grp, name: legName, showlegend: false});
    if (dash.x.length) traces.push({type: "scatter", mode: "lines", x: dash.x, y: dash.y,
      hoverinfo: "skip", connectgaps: false, line: {color: col, width: 2, dash: "dash"},
      legendgroup: grp, name: legName, showlegend: false});
    if (ticks.x.length) traces.push({type: "scatter", mode: "markers", x: ticks.x, y: ticks.y,
      hoverinfo: "skip", legendgroup: grp, name: legName, showlegend: false,
      marker: {symbol: "line-ns-open", size: 13, color: col, line: {color: col, width: 2}}});
    if (dots.x.length) traces.push({type: "scatter", mode: "markers", x: dots.x, y: dots.y,
      text: dots.t, hoverinfo: "text", hoverlabel: pbLabel(col), legendgroup: grp, name: legName,
      showlegend: false, marker: {symbol: "circle", size: 10, color: col,
                                  line: {color: "#14171c", width: 1.5}}});
  });

  // Open size under the candles (build 13): split into calls (above 0) and puts (below 0), long =
  // green / short = red as on the legs. Overlapping step lines (not stacked), so each value reads
  // straight off the scale, which shows sizes without a minus sign. Values written on wide levels.
  const ex = d.exposure, span = Date.parse(d.range[1]) - Date.parse(d.range[0]);
  const coin = d.coin || "";
  let y2 = {range: [-1, 1], tickvals: [0], ticktext: ["0"]};
  if (ex.length) {
    const SER = [{k: "call_short", dir: 1, rgb: PB_SELL, name: "Calls sold"},
                 {k: "call_long", dir: 1, rgb: PB_BUY, name: "Calls bought"},
                 {k: "put_short", dir: -1, rgb: PB_SELL, name: "Puts sold"},
                 {k: "put_long", dir: -1, rgb: PB_BUY, name: "Puts bought"}];
    const xs = ex.map(sg => plotT(sg.t0)).concat([plotT(ex[ex.length - 1].t1)]);
    const cd = ex.map(sg => [sg.call_long, sg.call_short, sg.put_long, sg.put_short].map(v => pbNum(v || 0)));
    const hov = `<b>Open size</b>${coin ? " (" + escH(coin) + ")" : ""}` +
      "<br>calls: long %{customdata[0]} · short %{customdata[1]}" +
      "<br>puts: long %{customdata[2]} · short %{customdata[3]}<extra></extra>";
    let m = 0;
    for (const sr of SER) {
      const vals = ex.map(sg => sg[sr.k] || 0);
      if (!vals.some(v => v)) continue;                  // none of this kind in the period
      m = Math.max(m, ...vals);
      const ys = vals.map(v => sr.dir * v); ys.push(ys[ys.length - 1]);
      traces.push({type: "scatter", mode: "lines", x: xs, y: ys, xaxis: "x", yaxis: "y2",
        line: {shape: "hv", color: `rgb(${sr.rgb})`, width: 1.5}, fill: "tozeroy",
        fillcolor: `rgba(${sr.rgb},0.14)`, name: sr.name, showlegend: false, hoverinfo: "skip"});
    }
    if (m > 0) {                                         // symmetric scale: 0 in the middle;
      const st = pbNiceStep(m), n = Math.floor(m / st), r = m * 1.6;    // ticks inside the data,
      const tv = [];                                     // headroom for the Calls / Puts tags
      for (let i = -n; i <= n; i++) tv.push(i * st);
      y2 = {range: [-r, r], tickvals: tv, ticktext: tv.map(v => pbNum(Math.abs(v)))};
      // build 13 rev 2: hover anywhere inside a half that holds positions (upper = calls, lower =
      // puts) — a transparent heatmap, one cell per segment × half; empty cells don't hover
      const has = k => ex.map(sg => (sg[k + "_long"] || 0) + (sg[k + "_short"] || 0) > 0 ? 1 : null);
      traces.push({type: "heatmap", xaxis: "x", yaxis: "y2", x: xs, y: [-r, 0, r],
        z: [has("put"), has("call")], customdata: [cd, cd], hovertemplate: hov, hoverongaps: false,
        zmin: 0, zmax: 1, showscale: false, colorscale: [[0, "rgba(0,0,0,0)"], [1, "rgba(0,0,0,0)"]],
        name: "Open size", showlegend: false, hoverlabel: pbLabel("#8b93a1")});
    }
  }
  for (const [txt, y, ya] of [["Calls ▲", 1, "top"], ["Puts ▼", 0, "bottom"]])   // build 13 rev 2: centred
    ann.push({xref: "paper", x: 0.5, yref: "y2 domain", y, xanchor: "center", yanchor: ya, showarrow: false,
              text: txt, font: {color: "#aab2bf", size: 12}, bgcolor: "rgba(20,23,28,0.6)", borderpad: 1});
  // build 18: the future-PnL panel right of the time axis (x2 on the same price axis)
  pnlBuild(d.hedge, Date.parse(d.now), traces, ann);

  // "now" = the dotted line (server time); build 9 rev 2: a hover label along it (date and time, UTC
  // and the browser's local time) and it moves on every minute
  // (build 10: the line, its hover points and the per-minute move are ChartNav's, shared with ②)
  const nowMs = Date.parse(d.now);
  const now = {shape: shapes.length, traces: [traces.length], skew: nowMs - Date.now()};  // server − browser
  shapes.push(ChartNav.nowShape(nowMs));
  traces.push(ChartNav.nowTrace(nowMs, "y3"));
  if (y2.tickvals.length > 1) {                // build 13: along the whole mirrored strip
    const r2 = y2.range[1];
    now.traces.push(traces.length);
    traces.push(ChartNav.nowTrace(nowMs, "y2", Array.from({length: 17}, (_, i) => -r2 + 2 * r2 * i / 16)));
  }
  PNL.shape0 = shapes.length; shapes.push(...pnlShapes());   // after "now": their count varies
  if (last) ann.push({xref: "paper", x: 1, y: last.close, yref: "y", xanchor: "left", showarrow: false,
    text: fmtPx(last.close), font: {color: "#fff", size: 11}, borderpad: 3,
    bgcolor: (lastC && lastC.c < lastC.o) ? "#ef5350" : "#26a69a"});

  // build 9: prices start fitted to the period (the same rule the navigation keeps using);
  // the lower strip has a fixed scale; the wheel / drags are ChartNav's (static/chartnav.js)
  const y0 = pbFit(PB.home[0], PB.home[1], true);
  const gd = document.getElementById("c-pricebox");
  // build 9 rev 2: date ticks twice as dense as Plotly's own choice (re-picked on every view change)
  // build 18: the time axis ends where the future-PnL panel starts (PNL.split of the plot width);
  // build 33: then the КСП panel (KSP.split), when it is open
  const dm = pbDomains(gd);
  const tk = ChartNav.dateTicks(PB.home[0], PB.home[1], dm.plotW * PNL.split, 2);
  await Plotly.newPlot(gd, traces, layout({
    xaxis: {type: "date", range: [plotT(d.range[0]), plotT(d.range[1])], rangeslider: {visible: false},
            anchor: "y2", domain: dm.x, ...tk},
    // build 18: PnL at expiry (|USD|, colour = sign) on the same price axis; follows the prices
    xaxis2: {domain: dm.x2, anchor: "y", fixedrange: true, showgrid: false,
             zeroline: true, zerolinecolor: "#5a6270", showticklabels: false, ticks: "",
             range: pnlRange(...(y0 || [0, 1]))},
    // build 33: КСП (%, clipped to ±100) on the same price axis; collapsible
    xaxis3: kspAxis(dm.x3),
    yaxis: {domain: [0.25, 1], side: "right", anchor: "free", position: 1, tickformat: ",.0f",
            ...(y0 ? {range: y0} : {})},
    // build 13: mirrored open-size strip (calls above 0, puts below), a little taller than before
    yaxis2: {domain: [0, 0.2], side: "right", fixedrange: true, ...y2,
             title: {text: d.coin || ""}, gridcolor: "#232833", zeroline: true,
             zerolinecolor: "#5a6270", zerolinewidth: 1},
    // hidden 0…1 scale over the price area: only for the hover points along the "now" line
    yaxis3: ChartNav.NOW_AXIS,
    shapes, annotations: ann, legend: {orientation: "h", y: 1.07, x: 0},
    margin: {l: 16, r: 78, t: 26, b: 30}, hovermode: "closest", hoverlabel: {align: "left"},
    dragmode: "pan",
  }), {...CFG, scrollZoom: false, doubleClick: false});
  if (gen !== PB.gen) return;                  // a newer render took over
  ChartNav.attach(gd).reset({
    home: () => PB.home, fitY: pbFit, extra: pbExtra, onView: pbOnView, limits: pbLimits,
    extraY: pnlExtraY, ticks: 2, now});        // dense date ticks; "now" moves every minute
  gd.on("plotly_restyle", pbSyncLabels);       // build 13: a box hidden in the legend hides its labels
  pnlAttach(gd);                               // build 18: hover / click read-outs of the panel
  gd.on("plotly_restyle", () => pnlRefresh(gd));   // 20 Nov: a grey box drops out of the panel
  gd.on("plotly_clickannotation", ev => { if (ev && ev.index === KSP.tag) kspToggle(gd); });   // build 33
}

// --- ① navigation (build 9): fit, labels and more candles while you move ------------------------
// ChartNav (static/chartnav.js) does the mouse / trackpad part; this is what graph ① adds to it.
const PB = {gen: 0, cd: {t: [], x: [], o: [], h: [], l: [], c: []}};
const BAR_MS = {"1h": 36e5, "4h": 144e5, "1d": 864e5, "1do": 864e5};
const PB_VIEW_BARS = 2000;      // zooming out stops at this many candles on screen
const PB_KEEP = 6000;           // candles kept in the chart at most (far ones are dropped)
const msPlot = ms => new Date(ms).toISOString().slice(0, 23).replace("T", " ");   // UTC-naive
// Candles combobox: the UTC window each candle covers (fixed UTC boundaries, see gold.index_candle)
const PB_BAR_RANGES = {
  "1h": ["HH:00–HH:59"],
  "4h": ["00:00–03:59", "04:00–07:59", "08:00–11:59", "12:00–15:59", "16:00–19:59", "20:00–23:59"],
  "1d": ["00:00–23:59"],
  "1do": ["08:00–07:59"],                       // build 14: the option day (OKX expiries at 08:00 UTC)
};
const PB_BAR_LABEL = {"1h": "1H", "4h": "4H", "1d": "1D (calendar)", "1do": "1D (option)"};
const PB_BAR_NOTE = {"1do": " · next day"};
function pbShowRange(){
  const bar = document.getElementById("pb-bar").value, el = document.getElementById("pb-bar-range");
  const r = PB_BAR_RANGES[bar] || [];
  el.innerHTML = r.length > 1                  // 4H: six windows as a compact 3 × 2 grid, UTC once
    ? `<span class="br-grid">${r.map(x => `<span>${x}</span>`).join("")}</span><span>UTC</span>`
    : `<span>${r[0] || ""} UTC${PB_BAR_NOTE[bar] || ""}</span>`;
  el.title = `Each ${PB_BAR_LABEL[bar] || bar.toUpperCase()} candle covers ${r.map(x => x + " UTC").join(", ")}` +
    (bar === "1do" ? " the next day — the option day (OKX options expire at 08:00 UTC)" : "");
}
const pbBarText = (bar, auto) => `${PB_BAR_LABEL[bar] || String(bar).toUpperCase()} candles${auto ? " (auto)" : ""}`;
function pbAutoBar(span){                      // same rule as the server (AUTO_BAR_MAX_DAYS)
  for (const r of PB.autoBars) if (span / 864e5 <= r.max_days) return r.bar;
  return "1d";
}
function pbSetCandles(list){
  list.sort((a, b) => a.t - b.t);
  PB.candles = list;
  PB.cd = {t: list.map(c => c.t), x: list.map(c => msPlot(c.t)), o: list.map(c => c.o),
           h: list.map(c => c.h), l: list.map(c => c.l), c: list.map(c => c.c)};
}
function pbLower(a, x){ let lo = 0, hi = a.length; while (lo < hi) { const m = (lo + hi) >> 1; if (a[m] < x) lo = m + 1; else hi = m; } return lo; }
// Price range for a time window: candles on screen + leg / box levels drawn there (boxes hidden
// in the legend don't count), 5% padding.
function pbFit(t0, t1, ignoreHidden){
  let lo = Infinity, hi = -Infinity;
  const C = PB.cd, st = BAR_MS[PB.bar] || 0;
  for (let i = pbLower(C.t, t0 - st); i < C.t.length && C.t[i] < t1; i++) {
    if (C.t[i] + st <= t0) continue;
    if (C.l[i] < lo) lo = C.l[i];
    if (C.h[i] > hi) hi = C.h[i];
  }
  const gd = document.getElementById("c-pricebox");
  const hidden = ignoreHidden ? new Set()
    : new Set((gd.data || []).filter(t => t.visible === "legendonly").map(t => t.legendgroup));
  for (const sp of PB.spans) {
    if (sp.t1 < t0 || sp.t0 > t1 || hidden.has(sp.grp) || sp.lo == null) continue;
    if (sp.lo < lo) lo = sp.lo;
    if (sp.hi > hi) hi = sp.hi;
  }
  if (!(hi >= lo)) return null;
  const pad = (hi - lo) * 0.05 || Math.abs(hi) * 0.01 || 1;
  return [lo - pad, hi + pad];
}
// Box labels stay at the left edge of the view while the box is cut by it; leg sizes (build 13)
// stay in the middle of the part of their line that is on screen.
function pbExtra(t0, t1){
  const upd = {};
  for (const lb of PB.labels) {
    const x = lb.t0 < t0 && lb.t1 > t0 ? t0 : lb.t0;
    if (x !== lb.x) { lb.x = x; upd[`annotations[${lb.i}].x`] = msPlot(x); }
  }
  for (const lb of PB.legLabels || []) {
    const x = pbMid(lb.t0, lb.t1, t0, t1);
    if (Math.abs(x - lb.x) > 1) { lb.x = x; upd[`annotations[${lb.i}].x`] = msPlot(x); }
  }
  return upd;
}
// Labels follow their box's legend visibility (a legend click hides the box's lines and areas)
function pbSyncLabels(){
  const gd = document.getElementById("c-pricebox"), A = (gd.layout || {}).annotations;
  if (!gd.data || !A) return;
  const hidden = new Set(gd.data.filter(t => t.visible === "legendonly").map(t => t.legendgroup));
  const upd = {};
  for (const lb of [...(PB.labels || []), ...(PB.legLabels || [])]) {
    const vis = !hidden.has(lb.grp);
    if (A[lb.i] && (A[lb.i].visible !== false) !== vis) upd[`annotations[${lb.i}].visible`] = vis;
  }
  if (Object.keys(upd).length) Plotly.relayout(gd, upd);
}
function pbLimits(){
  const auto = PB.barSel === "auto", st = BAR_MS[auto ? "1h" : PB.barSel];
  const homeSpan = PB.home[1] - PB.home[0];
  return {minSpan: 6 * st, maxSpan: Math.max(PB_VIEW_BARS * (auto ? BAR_MS["1d"] : st), homeSpan * 1.5)};
}
// What to load for a view: another candle size (Auto, debounced) or the side that runs out.
function pbPlan(v0, v1){
  if (!PB.cex) return null;
  const span = v1 - v0, bar = PB.barSel === "auto" ? pbAutoBar(span) : PB.barSel;
  const w0 = v0 - span / 2, w1 = v1 + span / 2;
  if (bar !== PB.bar) return {bar, from: w0, to: w1, mode: "replace", urgent: false};
  const [c0, c1] = PB.cover, m = span / 4;
  const needL = v0 - m < c0 && c0 > PB.lo, needR = v1 + m > c1 && c1 < PB.hi;
  if (!needL && !needR) return null;
  const urgent = (needL && v0 < c0) || (needR && v1 > c1);          // blank part on screen
  if ((needL && needR) || v1 < c0 || v0 > c1) return {bar, from: w0, to: w1, mode: "replace", urgent};
  return needL ? {bar, from: w0, to: c0, mode: "left", urgent} : {bar, from: c1, to: w1, mode: "right", urgent};
}
function pbOnView(v0, v1){
  PB.view = [v0, v1];
  clearTimeout(PB.loadT);
  if (PB.busy) return;                         // checked again when the load is done
  const p = pbPlan(v0, v1);
  if (!p) return;
  if (p.urgent) pbLoad(p);                     // while dragging: load now
  else PB.loadT = setTimeout(() => {           // new candle size / read-ahead: when the zoom rests
    const q = !PB.busy && PB.view ? pbPlan(PB.view[0], PB.view[1]) : null;
    if (q) pbLoad(q);
  }, 220);
}
async function pbLoad(p){
  const gen = PB.gen;
  PB.busy = true;
  let r = null;
  try {
    r = await api("/price-candles", {underlying: PB.ul, subaccount: state.subaccount, bar: p.bar,
      start: new Date(p.from).toISOString(), end: new Date(p.to).toISOString()});
  } catch (e) { console.warn("price-candles", e); }
  if (gen !== PB.gen) return;                  // filters changed meanwhile: a new render owns PB
  PB.busy = false;
  if (!r) return;
  const step = BAR_MS[r.bar], s0 = Date.parse(r.start), s1 = Date.parse(r.end);
  const fresh = r.candles.map(c => ({t: Date.parse(c.t), o: c.o, h: c.h, l: c.l, c: c.c}));
  let list;
  if (p.mode === "replace" || r.bar !== PB.bar) { list = fresh; PB.cover = [s0, s1]; }
  else {
    const byT = new Map(PB.candles.map(c => [c.t, c]));
    for (const c of fresh) byT.set(c.t, c);
    list = [...byT.values()];
    PB.cover = [Math.min(PB.cover[0], s0), Math.max(PB.cover[1], s1)];
  }
  PB.bar = r.bar;
  PB.lo = r.available[0] ? Date.parse(r.available[0]) : Infinity;
  PB.hi = r.available[1] ? Math.min(Date.parse(r.available[1]) + step, PB.now) : -Infinity;
  if (list.length > PB_KEEP && PB.view) {      // keep the ones around the view
    const sp = PB.view[1] - PB.view[0], a = PB.view[0] - 1.5 * sp, b = PB.view[1] + 1.5 * sp;
    list = list.filter(c => c.t >= a - step && c.t < b);
    PB.cover = [Math.max(PB.cover[0], a), Math.min(PB.cover[1], b)];
  }
  pbSetCandles(list);
  const span = document.getElementById("pb-bar-now");
  if (span) span.textContent = pbBarText(PB.bar, PB.barSel === "auto");
  await Plotly.restyle("c-pricebox", {x: [PB.cd.x], open: [PB.cd.o], high: [PB.cd.h], low: [PB.cd.l],
                                      close: [PB.cd.c]}, [0]);
  if (gen === PB.gen && PB.view) pbOnView(PB.view[0], PB.view[1]);   // the view may have moved on
}

// --- ① future-PnL panel (build 18) -------------------------------------------------------------
// Right of the time axis, on the same price scale: the PnL at expiry if the price ends at that level
// — Q (build 22: Σ Position hedged of those boxes, core.strategy.hedged_qty in the underlying's
// coin, set in the Box builder's box dialog) of the coin hedged by the open option legs of the boxes the
// graph shows: in the legend (the reporting period decides that) AND switched on there — a grey
// box drops out, and the panel is rebuilt on every legend click (20 Nov). Counted from the current
// price S0, intrinsic values only (no premiums). Width = |PnL| in USD, colour = sign: green profit / red loss "with options";
// the band out to "BTC only" (Q without options): dark green where the options save, brown where
// they cost. The profile is exact: the server sends per box the options-only values at its strikes
// and S0 plus the end slopes (app/domain/hedge.py hedge_profile); pnlCombine adds Q and the visible
// boxes (combine_profiles), pnlAt interpolates (profile_at). White lines: the open strikes of the
// visible boxes (and S0 dashed) from now to the panel. Hover = read-out in
// USD and coin; click = pin it (click it again / Esc = unpin).
const PNL = {h: null, prof: null, split: 0.84, range: null, pin: null, gd: null, keys: [], now: 0,
             trace0: -1, ann: -1, shape0: -1, sig: ""};
// build 21: muted, close to the spreadsheet prototype (was neon 40,199,48 / 240,32,32 at 0.92)
const PNL_POS = "rgba(58,160,86,0.78)", PNL_NEG = "rgba(196,72,72,0.78)",
      PNL_HELP = "rgba(64,104,60,0.70)", PNL_COST = "rgba(112,62,58,0.70)";

// --- ① КСП panel (build 33): right of the PnL panel, on the same price rows ------------------------
// КСП = 1 − P / P0 at every price S, where P = "with options" and P0 = "<coin> only" (Q·(S − S0)) of
// the PnL panel — the same profile (the boxes switched on in the legend, their Q, the two switches;
// Analyze: + the virtual legs and Q), so the panel always shows what the PnL panel shows.
//   above S0 (P0 > 0): the share of the coin's profit the options give up (> 100 % = turned into a
//                      loss); < 0 = the options add to the profit;
//   below S0 (P0 < 0): the share of the coin's loss the options cover (> 100 % = turned into a
//                      profit); < 0 = the options add to the loss.
// Drawn clipped to [−100 %, +100 %] (the read-out gives the real value); green where the options help
// (P > P0), brown where they cost (P < P0). Where the coin move is smaller than |P(S0)| (the premiums /
// realized constant of the switches) the ratio reflects the premium more than the hedge and runs to ±∞
// at S0 itself: drawn filled as the rest (was faded), the read-out says "premium zone". Undefined without Q. Collapsible: the "hide КСП ▸" /
// "◂ КСП" tag above the panels (the choice is kept in this browser).
const KSP = {open: true, trace0: -1, ann: -1, tag: -1, split: 1};
try { KSP.open = localStorage.getItem("pb-ksp") !== "0"; } catch (e) { /* no storage: open */ }
const KSP_CLIP = 100;
const KSP_STYLE = [
  {fill: "toself", fillcolor: "rgba(72,160,96,0.82)", line: {width: 0}},     // helps
  {fill: "toself", fillcolor: "rgba(196,104,66,0.82)", line: {width: 0}},    // costs
  {fill: "toself", fillcolor: "rgba(72,160,96,0.82)", line: {width: 0}},     // helps, premium zone (filled as the rest, 3 Dec)
  {fill: "toself", fillcolor: "rgba(196,104,66,0.82)", line: {width: 0}},    // costs, premium zone
  {line: {color: "rgba(230,237,247,0.55)", width: 1}}];                       // outline
const kspOn = () => !!(PNL.prof && PNL.parts && PNL.parts.qSet && PNL.parts.q > 0);
// КСП in % at price S (not clipped); null where P0 = 0 (S0, or no Q)
function kspAt(S){
  if (!kspOn()) return null;
  const v = pnlAt(S);
  return Math.abs(v.btc_only) < 1e-9 ? null : (1 - v.hedged / v.btc_only) * 100;
}
const kspClip = k => Math.max(-KSP_CLIP, Math.min(KSP_CLIP, k));
const kspZone = () => (PNL.prof ? Math.abs(pnlAt(PNL.h.ref_px).hedged) : 0);   // |P(S0)|
// the price grid: the PnL grid (kinks, sign changes of P and P − P0) + 1600 even steps up to 4 × S0
// (КСП curves between the kinks) + both sides of S0 (the pole, never joined)
function kspGrid(){
  const s0 = PNL.h.ref_px, d = Math.max(s0 * 1e-7, 1e-9), base = pnlGrid();
  const hi = Math.min(base[base.length - 1], s0 * 4), pts = new Set(base.filter(S => S >= 0));
  for (let i = 0; i <= 1600; i++) pts.add(hi * i / 1600);
  pts.delete(s0); pts.add(Math.max(0, s0 - d)); pts.add(s0 + d);
  return [...pts].sort((a, b) => a - b);
}
// x / y of the five КСП traces: helps, costs, helps faded, costs faded, outline.
// 5 Dec: one polygon per run of segments of the same kind (0 → the curve → back to 0), not one thin
// quad per grid step — Plotly simplifies a line to the pixels, and ~1600 quads thinner than a pixel
// collapsed to nothing until the price axis was zoomed in (only the outline showed).
function kspData(){
  const F = KSP_STYLE.map(() => ({x: [], y: []}));
  if (!kspOn()) return F;
  const s0 = PNL.h.ref_px, zone = kspZone(), grid = kspGrid(), K = grid.map(kspAt), out = F[4];
  let run = null;                                // {f, y0, xs: [], ys: []} — the open polygon
  const close = () => {
    if (run) {
      const {f, xs, ys} = run;
      f.x.push(0, ...xs, 0, 0, null); f.y.push(ys[0], ...ys, ys[ys.length - 1], ys[0], null);
    }
    run = null;
  };
  for (let i = 0; i < grid.length; i++) {
    const a = grid[i - 1], b = grid[i], pole = i && a < s0 && b > s0;
    if (pole) { out.x.push(null); out.y.push(null); }                       // no line across S0
    out.x.push(K[i] == null ? null : kspClip(K[i])); out.y.push(b);
    if (!i || pole || K[i - 1] == null || K[i] == null) { close(); continue; }
    const m = pnlAt((a + b) / 2), o = m.hedged - m.btc_only;
    if (o === 0) { close(); continue; }
    const f = F[(o > 0 ? 0 : 1) + (Math.abs(m.btc_only) < zone ? 2 : 0)];
    if (!run || run.f !== f) { close(); run = {f, xs: [kspClip(K[i - 1])], ys: [a]}; }
    run.xs.push(kspClip(K[i])); run.ys.push(b);
  }
  close();
  return F;
}
function kspHead(){
  if (!PNL.prof) return "КСП";
  if (!kspOn()) return "КСП<br>needs Q (Position hedged)";
  return "КСП = 1 − P / P0";
}
const kspTagText = () => (KSP.open ? "hide КСП ▸" : "◂ КСП");
function kspAxis(domain){
  return {domain, anchor: "y", fixedrange: true, visible: KSP.open, range: [-108, 108],
          tickvals: [-100, -50, 0, 50, 100], ticktext: ["−100%", "", "0", "", "100%"], ticks: "",
          tickfont: {size: 9, color: "#8b93a1"}, showgrid: true, gridcolor: "#262c36",
          zeroline: true, zerolinecolor: "#5a6270"};
}
// widths: time axis | PnL panel (16 % of the plot, 150–240 px) | КСП panel (10 %, 110–170 px, when open)
function pbDomains(gd){
  const plotW = Math.max((gd.clientWidth || 1200) - 16 - 78, 400);
  const pw = Math.min(Math.max(plotW * 0.16, 150), 240);
  const kw = KSP.open ? Math.min(Math.max(plotW * 0.10, 110), 170) : 0;
  PNL.split = 1 - (pw + kw) / plotW; KSP.split = 1 - kw / plotW;
  return {plotW, x: [0, PNL.split - 0.004], x2: [PNL.split + 0.004, KSP.open ? KSP.split - 0.004 : 1],
          x3: KSP.open ? [KSP.split + 0.004, 1] : [0.999, 1]};
}
// the tag above the panels: open / collapse — the time axis and the PnL panel take the space back
function kspToggle(gd){
  KSP.open = !KSP.open;
  try { localStorage.setItem("pb-ksp", KSP.open ? "1" : "0"); } catch (e) { /* no storage */ }
  if (!gd || !gd._fullLayout || KSP.trace0 < 0) return;
  const dm = pbDomains(gd), idx = KSP_STYLE.map((_, i) => KSP.trace0 + i);
  Plotly.restyle(gd, {visible: KSP.open}, idx);
  Plotly.relayout(gd, {"xaxis.domain": dm.x, "xaxis2.domain": dm.x2, "xaxis3.domain": dm.x3,
    "xaxis3.visible": KSP.open, [`annotations[${KSP.ann}].visible`]: KSP.open,
    [`annotations[${KSP.tag}].text`]: kspTagText()});
  pnlShow("pin", gd, PNL.pin);
}
function pnlAt(S, prof){
  const pr = prof || PNL.prof, pts = pr.points, K = ["hedged", "btc_only"], o = {};
  const ext = (p, k) => { for (const key of K) o[key] = p[key] + k[key] * (S - p.px); return o; };
  if (S <= pts[0].px) return ext(pts[0], pr.slope_below);
  if (S >= pts[pts.length - 1].px) return ext(pts[pts.length - 1], pr.slope_above);
  let i = 1; while (pts[i].px < S) i++;
  const a = pts[i - 1], b = pts[i], f = (S - a.px) / (b.px - a.px);
  for (const key of K) o[key] = a[key] + f * (b[key] - a[key]);
  return o;
}
// price grid: 0, the profile points, far above; + every place where P or P − P0 changes sign
function pnlGrid(){
  const pts = PNL.prof.points, s0 = PNL.h.ref_px, top = pts[pts.length - 1].px + 5 * s0;
  const base = [...new Set([0, ...pts.map(p => p.px), top])].sort((a, b) => a - b), out = [];
  const val = S => { const v = pnlAt(S); return [v.hedged, v.hedged - v.btc_only]; };
  for (let i = 0; i < base.length; i++) {
    if (i) {
      const a = base[i - 1], b = base[i], va = val(a), vb = val(b), cut = [];
      for (const j of [0, 1]) if (va[j] * vb[j] < 0) cut.push(a + (b - a) * va[j] / (va[j] - vb[j]));
      out.push(...cut.sort((x, y) => x - y));
    }
    out.push(base[i]);
  }
  return out;
}
// box keys switched on in the legend (a box's traces share legendgroup "box<key>")
function pnlVisibleKeys(gd){
  const hidden = new Set(((gd && gd.data) || []).filter(t => t.visible === "legendonly").map(t => t.legendgroup));
  return Object.keys(PNL.h.boxes || {}).filter(k => !hidden.has("box" + k));
}
// build 21: the two switches above the panel
const pnlSw = () => ({prem: !!(document.getElementById("pb-prem") || {}).checked,
                      real: !!(document.getElementById("pb-real") || {}).checked});
// the switches' constants for the visible boxes: premiums & fees of the open options (counted from
// entry instead of from now: + Σ n·payoff(S0) + their cash) and realized PnL (closed in the period)
function pnlParts(keys){
  const sw = pnlSw(), bx = keys.map(k => PNL.h.boxes[k]), sum = f => bx.reduce((t, b) => t + (f(b) || 0), 0);
  const p = {sw, openCash: sum(b => b.open_cash), entry: sum(b => b.entry_shift), realized: sum(b => b.realized),
             closed: sum(b => b.n_closed), noCash: sum(b => b.n_no_cash)};
  p.shift = (sw.prem ? p.entry : 0) + (sw.real ? p.realized : 0);
  // build 22: Q = the Position hedged of the visible boxes (a box switched off takes its Q along)
  p.qSet = bx.some(b => b.qty != null); p.q = sum(b => b.qty);
  return p;
}
// one profile = Q·(S − S0) + the visible boxes' options-only profiles + the switches' constant
// (combine_profiles in Python)
function pnlCombine(keys){
  const h = PNL.h, s0 = h.ref_px, prs = keys.map(k => h.boxes[k]);
  PNL.parts = pnlParts(keys);
  const q = PNL.parts.q;
  const shift = PNL.parts.shift;
  const pxs = [...new Set([s0, ...prs.flatMap(pr => pr.points.map(p => p.px))])].sort((a, b) => a - b);
  const sum = (f) => prs.reduce((t, pr) => t + f(pr), 0);
  return {points: pxs.map(px => ({px, btc_only: q * (px - s0), hedged: q * (px - s0) + sum(pr => pnlAt(px, pr).hedged) + shift})),
          slope_below: {hedged: q + sum(pr => pr.slope_below.hedged), btc_only: q},
          slope_above: {hedged: q + sum(pr => pr.slope_above.hedged), btc_only: q}};
}
// x / y of the six panel traces: profit, loss, options save, options cost, outline, coin-only line
function pnlData(){
  const grid = pnlGrid(), P = grid.map(S => pnlAt(S)), qSet = PNL.parts.qSet;
  const F = [0, 1, 2, 3].map(() => ({x: [], y: []}));
  for (let i = 1; i < grid.length; i++) {
    const a = grid[i - 1], b = grid[i], m = pnlAt((a + b) / 2), pa = P[i - 1], pb = P[i];
    const f = F[m.hedged >= 0 ? 0 : 1];
    f.x.push(0, Math.abs(pa.hedged), Math.abs(pb.hedged), 0, 0, null); f.y.push(a, a, b, b, a, null);
    const dlt = m.hedged - m.btc_only, g = !qSet ? null : dlt > 0 ? F[2] : dlt < 0 ? F[3] : null;
    if (g) { g.x.push(Math.abs(pa.hedged), Math.abs(pa.btc_only), Math.abs(pb.btc_only), Math.abs(pb.hedged), Math.abs(pa.hedged), null);
             g.y.push(a, a, b, b, a, null); }
  }
  F.push({x: P.map(v => Math.abs(v.hedged)), y: grid});
  F.push(qSet ? {x: P.map(v => Math.abs(v.btc_only)), y: grid} : {x: [], y: []});
  return F;
}
const PNL_STYLE = [{fill: "toself", fillcolor: PNL_POS, line: {width: 0}}, {fill: "toself", fillcolor: PNL_NEG, line: {width: 0}},
  {fill: "toself", fillcolor: PNL_HELP, line: {width: 0}}, {fill: "toself", fillcolor: PNL_COST, line: {width: 0}},
  {line: {color: "rgba(230,237,247,0.55)", width: 1}}, {line: {color: "rgba(230,237,247,0.35)", width: 1, dash: "dot"}}];
function pnlHead(){
  const h = PNL.h, c = escH(h.coin || ""), legs = h.legs.filter(l => PNL.keys.includes(String(l.box))).length;
  if (!PNL.prof) return "PnL at expiry<br>no current price";
  const sw = (PNL.parts || {}).sw || {}, closed = (PNL.parts || {}).closed || 0;
  return `PnL at expiry<br>${PNL.parts.qSet ? `Q ${pbNum(PNL.parts.q)} ${c}` : "Q not set"} · ${plural(legs, "leg", "legs")}` +
    (sw.prem || sw.real ? `<br>${[sw.prem ? "+ premiums" : "", sw.real ? `+ realized (${closed})` : ""].filter(Boolean).join(" · ")}` : "");
}
// white lines: the open strikes of the visible boxes (one per strike) + S0 dashed, now → the panel
function pnlShapes(){
  if (!PNL.prof) return [];
  const out = [], far = msPlot(PNL.now + 3650 * 864e5), now = msPlot(PNL.now);
  // build 19: S0 (dashed) starts where its price is from — the end of the newest 1-minute candle
  const at = PNL.h.ref_at ? msPlot(Date.parse(PNL.h.ref_at)) : now;
  const line = (K, dash) => {
    const st = {color: "rgba(255,255,255,0.85)", width: 1.4, dash: dash ? "dash" : "solid"};
    out.push({type: "line", xref: "x", yref: "y", x0: dash ? at : now, x1: far, y0: K, y1: K, line: st});
    if (!dash) out.push({type: "line", xref: "x2", yref: "y", x0: 0, x1: Math.abs(pnlAt(K).hedged), y0: K, y1: K, line: st});
  };
  for (const K of new Set(PNL.h.legs.filter(l => PNL.keys.includes(String(l.box))).map(l => l.strike))) line(K, false);
  line(PNL.h.ref_px, true);
  return out;
}
// first draw (all boxes of the legend are on): six traces (always six, so a legend click can
// restyle them in place) + the header annotation
function pnlBuild(h, nowMs, traces, ann){
  PNL.h = h; PNL.now = nowMs; PNL.pin = null; PNL.range = null;
  PNL.keys = h ? Object.keys(h.boxes || {}) : [];
  PNL.sig = PNL.keys.join(",") + `|${pnlSw().prem}|${pnlSw().real}`;
  PNL.prof = h && h.ref_px != null ? pnlCombine(PNL.keys) : null;
  PNL.trace0 = traces.length;
  const F = PNL.prof ? pnlData() : PNL_STYLE.map(() => ({x: [], y: []}));
  F.forEach((f, i) => traces.push({type: "scatter", mode: "lines", xaxis: "x2", yaxis: "y", x: f.x, y: f.y,
    connectgaps: false, hoverinfo: "skip", showlegend: false, name: "PnL at expiry", ...PNL_STYLE[i]}));
  // build 33: the КСП panel's five traces right after the PnL panel's six (restyled together)
  KSP.trace0 = traces.length;
  kspData().forEach((f, i) => traces.push({type: "scatter", mode: "lines", xaxis: "x3", yaxis: "y",
    x: f.x, y: f.y, connectgaps: false, hoverinfo: "skip", showlegend: false, name: "КСП",
    visible: KSP.open, ...KSP_STYLE[i]}));
  PNL.ann = ann.length;
  ann.push({xref: "x2 domain", x: 0.03, yref: "y domain", y: 1, xanchor: "left", yanchor: "top",
    showarrow: false, align: "left", text: h ? pnlHead() : "PnL at expiry", font: {color: "#aab2bf", size: 10.5}});
  KSP.ann = ann.length;
  ann.push({xref: "x3 domain", x: 0.04, yref: "y domain", y: 1, xanchor: "left", yanchor: "top",
    showarrow: false, align: "left", text: kspHead(), visible: KSP.open, font: {color: "#aab2bf", size: 10.5}});
  KSP.tag = ann.length;                        // click = collapse / open the КСП panel
  ann.push({xref: "paper", x: 1, yref: "y domain", y: 1, xanchor: "right", yanchor: "bottom", yshift: 3,
    showarrow: false, text: kspTagText(), captureevents: true, font: {color: "#cfd6e0", size: 10.5},
    bgcolor: "rgba(20,23,28,0.85)", bordercolor: "#3a4250", borderwidth: 1, borderpad: 3,
    hovertext: "КСП panel: show / hide", hoverlabel: {bgcolor: "#1b1f27"}});
}
// a legend click: rebuild the profile from the boxes now switched on (20 Nov)
function pnlRefresh(gd){
  if (!PNL.prof || PNL.trace0 < 0) return;
  const keys = pnlVisibleKeys(gd), sw = pnlSw(), sig = keys.join(",") + `|${sw.prem}|${sw.real}`;
  if (sig === PNL.sig) return;                  // our own restyle, or another trace toggled
  PNL.sig = sig; PNL.keys = keys; PNL.prof = pnlCombine(keys); PNL.range = null;
  const F = pnlData(), idx = F.map((_, i) => PNL.trace0 + i);
  const G = kspData(), kidx = G.map((_, i) => KSP.trace0 + i);      // build 33: КСП follows
  Plotly.restyle(gd, {x: F.map(f => f.x).concat(G.map(f => f.x)), y: F.map(f => f.y).concat(G.map(f => f.y))},
                 idx.concat(kidx));
  const shapes = (gd.layout.shapes || []).slice(0, PNL.shape0).concat(pnlShapes());
  const yr = gd._fullLayout.yaxis.range;
  Plotly.relayout(gd, {shapes, [`annotations[${PNL.ann}].text`]: pnlHead(), "xaxis2.range": pnlRange(+yr[0], +yr[1]),
                       [`annotations[${KSP.ann}].text`]: kspHead()});
  pnlShow("pin", gd, PNL.pin);
}
// the panel's |USD| range for the visible prices: largest value on screen (ends + points), 8% pad
function pnlRange(y0, y1){
  if (!PNL.prof) return [0, 1];
  let m = 0;
  const take = S => { const v = pnlAt(S); m = Math.max(m, Math.abs(v.hedged), PNL.parts.qSet ? Math.abs(v.btc_only) : 0); };
  take(Math.max(y0, 0)); take(Math.max(y1, 0));
  for (const p of PNL.prof.points) if (p.px > y0 && p.px < y1) take(p.px);
  return [0, (m || 1) * 1.08];
}
function pnlExtraY(y0, y1){
  const r = pnlRange(y0, y1), o = PNL.range;
  if (o && Math.abs(r[1] - o[1]) <= o[1] * 0.005) return {};
  PNL.range = r;
  return {"xaxis2.range": r};
}
// read-out at price S: with options / BTC only / options, in USD and coin (USD ÷ S)
const pnlUsd = v => (v < -0.5 ? "−" : v > 0.5 ? "+" : "") + "$" + Math.abs(v).toLocaleString(undefined, {maximumFractionDigits: 0});
const pnlCoin = (v, S) => { const x = S > 0 ? v / S : 0; return (x < -5e-5 ? "−" : x > 5e-5 ? "+" : "") + Math.abs(x).toFixed(4); };
function pnlText(S){
  const h = PNL.h, v = pnlAt(S), o = v.hedged - v.btc_only, s0 = h.ref_px, c = escH(h.coin || "");
  const pp = PNL.parts || {sw: {}};
  const mv = (S / s0 - 1) * 100, row = (name, x, cls) =>
    `<tr${cls ? ` class="${cls}"` : ""}><td>${name}</td><td>${pnlUsd(x)}</td><td>${pnlCoin(x, S)} ${c}</td></tr>`;
  let note = "";
  if (!pp.qSet) note = "Q not set (Box builder → box → Position hedged): options only";
  else if (Math.abs(v.btc_only) > 0.5 && Math.abs(o) > 0.5) {
    const share = Math.round(Math.abs(o) / Math.abs(v.btc_only) * 100), fall = v.btc_only < 0;
    note = fall ? (o > 0 ? `options cover ${share}% of the fall` : `options add ${share}% to the fall`)
                : (o < 0 ? `options give up ${share}% of the rise` : `options add ${share}% to the rise`);
  }
  return `<div class="pnl-h"><b>${c} at ${Math.round(S).toLocaleString()}</b> <span>${mv >= 0 ? "+" : "−"}${Math.abs(mv).toFixed(1)}% from ${fmtPx(s0)}</span></div>` +
    `<table>${row("With options", v.hedged, v.hedged >= 0 ? "pos" : "neg")}` +
    (pp.qSet ? row(`${c} only (Q ${pbNum(pp.q)})`, v.btc_only) : "") +
    row("Options", o, o > 0 ? "help" : o < 0 ? "cost" : "") +
    // build 21: what the options are made of when a switch is on
    (pp.sw.prem || pp.sw.real ? row("&nbsp;· at expiry", o - (pp.sw.prem ? pp.openCash : 0) - (pp.sw.real ? pp.realized : 0), "sub") : "") +
    (pp.sw.prem ? row("&nbsp;· premiums &amp; fees (open)", pp.openCash, "sub") : "") +
    (pp.sw.real ? row(`&nbsp;· realized in period (${pp.closed} closed)`, pp.realized, "sub") : "") +
    kspRow(S, v) + `</table>` +
    (note ? `<div class="pnl-n">${note}</div>` : "") +
    `<div class="pnl-n">at expiry, intrinsic only · ${pp.sw.prem ? "open options from entry" : "open options from now"}` +
    `${pp.sw.prem || pp.sw.real ? " · premiums, fees, realized in USD at the prices of the trades" : " · no premiums"}` +
    `${pp.noCash ? ` · ${plural(pp.noCash, "leg", "legs")} without cash data` : ""} · from ${fmtUtc(h.ref_at)}</div>`;
}
// build 33: the КСП row of the read-out — the real value (the panel clips it to ±100 %) in words
function kspRow(S, v){
  if (!kspOn()) return "";
  const k = kspAt(S);
  if (k == null) return `<tr class="ksp"><td>КСП</td><td colspan="2">— (at S0)</td></tr>`;
  const r = Math.round(k), a = Math.abs(r), up = v.btc_only > 0;
  const say = up ? (k > 100 ? "options turn the rise into a loss" : k >= 0 ? `options give up ${a}% of the rise` : `options add ${a}% to the rise`)
                 : (k > 100 ? "options turn the fall into a profit" : k >= 0 ? `options cover ${a}% of the fall` : `options add ${a}% to the fall`);
  const tags = [Math.abs(k) > KSP_CLIP ? "drawn at " + (k > 0 ? "+" : "−") + KSP_CLIP + "%" : "",
                Math.abs(v.btc_only) < kspZone() ? "premium zone" : ""].filter(Boolean).join(" · ");
  return `<tr class="ksp"><td>КСП</td><td colspan="2">${r > 0 ? "+" : r < 0 ? "−" : ""}${a}%` +
         ` <span>${say}${tags ? " · " + tags : ""}</span></td></tr>`;
}
// geometry of the panel in the chart's pixels (null when not drawn); build 33: the КСП panel, when
// open, is part of it (the same read-out and line across both)
function pnlGeo(gd){
  const L = gd._fullLayout;
  if (!PNL.prof || !L || !L.xaxis2 || !L.yaxis || !L.xaxis2._length) return null;
  const xa = L.xaxis2, ya = L.yaxis, r = ya.range.map(Number), x3 = L.xaxis3;
  const xEnd = KSP.open && x3 && x3._length ? x3._offset + x3._length : xa._offset + xa._length;
  return {x0: xa._offset, xw: xEnd - xa._offset, y0: ya._offset, yh: ya._length,
          toS: py => r[1] - (py - ya._offset) / ya._length * (r[1] - r[0]),
          toY: S => ya._offset + (r[1] - S) / (r[1] - r[0]) * ya._length};
}
function pnlShow(kind, gd, S){                 // kind = "hov" | "pin"; S null = hide
  const host = gd.parentNode, key = "_pnl_" + kind;
  let el = host[key];
  if (!el) {
    el = host[key] = {x: document.createElement("div"), tip: document.createElement("div")};
    el.x.className = "pnl-x" + (kind === "pin" ? " pin" : ""); el.tip.className = "pnl-tip" + (kind === "pin" ? " pin" : "");
    host.appendChild(el.x); host.appendChild(el.tip);
  }
  const g = S == null ? null : pnlGeo(gd);
  const y = g ? g.toY(S) : null;
  if (!g || y < g.y0 || y > g.y0 + g.yh) { el.x.style.display = el.tip.style.display = "none"; return; }
  const gr = gd.getBoundingClientRect(), hr = host.getBoundingClientRect(), ox = gr.left - hr.left, oy = gr.top - hr.top;
  Object.assign(el.x.style, {display: "block", left: ox + g.x0 + "px", width: g.xw + "px", top: oy + y + "px"});
  el.tip.innerHTML = pnlText(S);
  Object.assign(el.tip.style, {display: "block", left: ox + g.x0 - 8 + "px", top: oy + y + "px"});
}
function pnlAttach(gd){
  PNL.gd = gd;
  gd.on("plotly_relayout", () => pnlShow("pin", gd, PNL.pin));    // the pin follows the prices
  gd.on("plotly_afterplot", () => pnlShow("pin", gd, PNL.pin));
  pnlShow("pin", gd, null); pnlShow("hov", gd, null);
  if (gd._pnlWired) return;                                         // DOM listeners: once
  gd._pnlWired = true;
  const at = e => {                                                 // price under the pointer, or null
    const g = pnlGeo(gd); if (!g) return null;
    const r = gd.getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top;
    return px >= g.x0 && px <= g.x0 + g.xw && py >= g.y0 && py <= g.y0 + g.yh ? {S: g.toS(py), py, g} : null;
  };
  let down = null;
  gd.addEventListener("pointermove", e => {
    const p = gd.parentNode.classList.contains("cn-drag") ? null : at(e);
    const nearPin = p && PNL.pin != null && Math.abs(p.g.toY(PNL.pin) - p.py) < 5;
    pnlShow("hov", gd, p && !nearPin ? p.S : null);
  }, {passive: true});
  gd.addEventListener("pointerleave", () => pnlShow("hov", gd, null));
  gd.addEventListener("pointerdown", e => { down = [e.clientX, e.clientY]; }, true);
  gd.addEventListener("click", e => {
    const p = at(e);
    if (!p || !down || Math.hypot(e.clientX - down[0], e.clientY - down[1]) > 4) return;   // a drag
    const again = PNL.pin != null && Math.abs(p.g.toY(PNL.pin) - p.py) < 5;
    PNL.pin = again ? null : p.S;
    pnlShow("pin", gd, PNL.pin); pnlShow("hov", gd, null);
  });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && PNL.pin != null) { PNL.pin = null; pnlShow("pin", gd, null); } });
}

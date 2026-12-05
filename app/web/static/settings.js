/* Settings tab (admin) — a list of settings on the left, the selected editor on the right.
 *
 * Telegram notifications: edits core.notification_setting through /api/admin/settings/notifications.
 * Each row is edited in place and saved on its own (Save / Delete); "+ Add notification" adds a draft
 * row (Add / Cancel). The server checks every rule (allowed code and asset, one row per asset +
 * notification, threshold 0–100; 1–1440 minutes for g / h); the editor also greys out the notifications
 * an asset already has.
 * Build 35: the equity codes i / j (scope "account") are per sub-account, not per asset — their asset
 * is fixed to T.eqAsset ("USD", one row per code for every sub-account): picking one of them sets
 * the row's asset to USD, picking another code on a USD row moves it to an asset with positions.
 *
 * Accounts (build 34): one table over users → exchange accounts → sub-accounts (/accounts). Two
 * cells are inputs — the user's display name and the account's display name; each saves on its own
 * (Enter or ✓; Esc or ✕ undoes). The sub-account name is text (the key of the collected data). The
 * user columns span the user's rows, the exchange columns the account's.
 */
const API = "/api/admin/settings";
const T = { rows: [], assets: [], codes: [], th: {min: 0, max: 100}, eqAsset: "USD", edits: {}, drafts: [], armed: null, nextDraft: 1 };

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const codeInfo = (code) => T.codes.find(c => c.code === code) || {letter: "?", label: code, unit: null, critical: false};
// "a · top_strike — price ≥ top strike − X %" (build 7: the code is shown)
const codeLabel = (code) => { const c = codeInfo(code); return `${c.letter} · ${code}`; };
const optionLabel = (c) => c.code;              // the Notification column shows the code itself
const defaultTh = (code) => codeInfo(code).default ?? 0;
// build 35: i / j — a sub-account's equity, one USD row per code (no asset)
const isAcct = (code) => codeInfo(code).scope === "account";
const codesFor = (asset) => T.codes.filter(c => (asset === T.eqAsset) === (c.scope === "account"));

async function send(method, path, body) {
  const opt = {method, headers: {"Content-Type": "application/json"}};
  if (body !== undefined) opt.body = JSON.stringify(body);
  const r = await fetch(API + path, opt);
  if (r.status === 401) { location.href = "/login"; return null; }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.detail ? (typeof j.detail === "string" ? j.detail : j.detail.map(d => d.msg).join("; ")) : "HTTP " + r.status);
  return j;
}
function toast(msg, kind = "") {
  const t = $("st-toast"); t.textContent = msg; t.className = "st-toast " + kind; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => { t.hidden = true; }, 4500);
}

// ------------------------------------------------------------------ left list
function showPanel(name) {
  document.querySelectorAll(".st-item").forEach(b => b.classList.toggle("on", b.dataset.panel === name));
  document.querySelectorAll(".st-main").forEach(p => { p.hidden = p.id !== "panel-" + name; });
  if (location.hash !== "#" + name) history.replaceState(null, "", "#" + name);
}

// ------------------------------------------------------------------ telegram notifications
async function loadTelegram() {
  const d = await send("GET", "/notifications");
  T.rows = d.rows; T.assets = d.assets; T.codes = d.codes; T.th = d.threshold; T.eqAsset = d.equity_asset || "USD";
  T.edits = {}; T.armed = null;
  $("tg-codes").innerHTML = T.codes.map(c => `<tr><td class="l">${c.letter}</td><td><code>${c.code}</code></td><td>${esc(c.label)}</td></tr>`).join("");
  renderTelegram();
}

// current values of a row (saved row + unsaved edits, or a draft)
function cur(key) {
  if (String(key).startsWith("d")) return T.drafts.find(x => x.key === key);
  const r = T.rows.find(x => x.id === +key);
  return {...r, ...(T.edits[key] || {})};
}
function isDirty(key) {
  const e = T.edits[key]; if (!e) return false;
  const r = T.rows.find(x => x.id === +key);
  return Object.keys(e).some(k => String(e[k] ?? "") !== String(r[k] ?? ""));
}
// codes an asset already uses, except in row `key`
function usedCodes(asset, key) {
  const used = new Set();
  for (const r of T.rows) if (String(r.id) !== String(key) && cur(r.id).asset === asset) used.add(cur(r.id).code);
  for (const d of T.drafts) if (d.key !== key && d.asset === asset) used.add(d.code);
  return used;
}

// the asset a row would get with `code` (build 35: USD for i / j; a box code on a USD row moves to the
// first asset that still misses it)
function assetFor(code, v, key) {
  if (isAcct(code)) return T.eqAsset;
  if (v.asset !== T.eqAsset) return v.asset;
  return T.assets.find(a => !usedCodes(a, key).has(code)) || T.assets[0] || v.asset;
}

function rowHtml(key, v, draft) {
  const assets = [...T.assets];
  const orig = draft ? null : T.rows.find(x => x.id === +key);
  if (orig && orig.asset !== T.eqAsset && !assets.includes(orig.asset)) assets.push(orig.asset);    // keep a legacy asset editable
  const used = usedCodes(v.asset, key);
  const info = codeInfo(v.code);
  const assetOpts = assets.map(a => `<option value="${esc(a)}" ${a === v.asset ? "selected" : ""}>${esc(a)}${T.assets.includes(a) ? "" : " (no positions)"}</option>`).join("");
  const assetCell = isAcct(v.code)
    ? `<span class="scope" title="Equity notifications are per sub-account: one setting, in USD, for every active sub-account">${esc(T.eqAsset)}<small>every sub-account</small></span>`
    : `<select data-f="asset">${assetOpts}</select>`;
  const taken = (c) => c.code !== v.code && usedCodes(assetFor(c.code, v, key), key).has(c.code);
  const codeOpts = T.codes.map(c => `<option value="${c.code}" ${c.code === v.code ? "selected" : ""} ${taken(c) ? "disabled" : ""}>${esc(optionLabel(c))}${taken(c) ? " (exists)" : ""}</option>`).join("");
  // build 7: every code has a threshold — X / Y % for a–d, N days for e / f; 0 = at the strike / expiry
  // build 17: g / h — minutes without a fresh price (1 … 1440), their own min / max from the API
  const thTitle = info.unit === "%" ? "Percent away from the strike, towards the inside of the box (0 = at the strike)"
                : info.unit === "min" ? "Minutes without a fresh index price before this is sent (1 … 1440)"
                : info.unit === "USD" ? "Sent when a sub-account's equity in USD (graph ② equity curve) is below this"
                : "Days before the last expiry (0 = at the expiry; 0.25 = 6 h)";
  const thMin = info.min ?? T.th.min, thMax = info.max ?? T.th.max;
  const th = `<input type="number" class="th${info.unit === "USD" ? " usd" : ""}" data-f="threshold" min="${thMin}" max="${thMax}" step="any" value="${v.threshold}" title="${thTitle}"><span class="unit">${esc(info.unit || "")}</span>`;
  const dirty = draft || isDirty(key);
  const armed = String(T.armed) === String(key);
  const conflict = used.has(v.code);                      // a second row for the same asset + code
  const actions = draft
    ? `<button type="button" class="st-btn primary" data-act="add" ${conflict ? "disabled" : ""}>Add</button><button type="button" class="st-btn ghost" data-act="cancel">Cancel</button>`
    : `<button type="button" class="st-btn primary" data-act="save" ${dirty && !conflict ? "" : "disabled"}>Save</button>`
      + `<button type="button" class="st-btn danger ${armed ? "armed" : ""}" data-act="del" title="Delete this notification">${armed ? "Confirm delete" : "Delete"}</button>`;
  const msg = conflict ? `Only one per asset and notification: ${v.asset} already has “${codeLabel(v.code)}”. Pick another notification or asset.` : "";
  return `<tr class="${draft ? "draft" : dirty ? "dirty" : ""} ${v.is_enabled ? "" : "off"} ${conflict ? "conflict" : ""}" data-key="${key}">
    <td>${assetCell}</td>
    <td><select data-f="code" class="code">${codeOpts}</select></td>
    <td class="thc">${th}</td>
    <td class="ck"><input type="checkbox" data-f="is_enabled" ${v.is_enabled ? "checked" : ""} aria-label="On"></td>
    <td class="ck"><input type="checkbox" data-f="is_critical" ${v.is_critical ? "checked" : ""} aria-label="Critical"><span class="crit" ${v.is_critical ? "" : "hidden"}>🔴</span></td>
    <td><input type="text" data-f="note" maxlength="500" value="${esc(v.note || "")}" placeholder="optional"></td>
    <td class="act">${actions}</td>
  </tr>
  <tr class="errrow" data-err="${key}" ${msg ? "" : "hidden"}><td colspan="7"><div class="err">${esc(msg)}</div></td></tr>`;
}

function renderTelegram() {
  let h = "";
  for (const r of T.rows) h += rowHtml(r.id, cur(r.id), false);
  for (const d of T.drafts) h += rowHtml(d.key, d, true);
  if (!T.rows.length && !T.drafts.length) h = `<tr><td colspan="7" class="muted">No notifications yet — nothing is sent. Use <b>+ Add notification</b>.</td></tr>`;
  $("tg-body").innerHTML = h;
  const canAdd = [...T.assets, T.eqAsset].some(a => freeCode(a, null));
  $("tg-add").disabled = !canAdd;
  $("tg-add").title = canAdd ? "" : "Every notification is set already — edit a row instead";
  wireRows();
}

function freeCode(asset, key) {
  const used = usedCodes(asset, key);
  const c = codesFor(asset).find(x => !used.has(x.code));
  return c ? c.code : null;
}
function setField(key, f, value) {
  if (String(key).startsWith("d")) {
    const d = cur(key); d[f] = value;
    if (f === "asset" && usedCodes(value, key).has(d.code)) {   // keep a new row free of clashes
      const fc = freeCode(value, key);
      if (fc) { f = "code"; value = fc; d.code = fc; }
    }
    if (f === "code") {                                   // a new row follows the code's defaults
      d.asset = assetFor(value, d, key);                  // build 35: i / j → USD and back
      d.threshold = defaultTh(value);
      if (!d.touchedCritical) d.is_critical = codeInfo(value).critical;
    }
    if (f === "is_critical") d.touchedCritical = true;
  } else {
    const e = T.edits[key] || (T.edits[key] = {});
    if (f === "code") {
      const a = assetFor(value, cur(key), key);           // build 35: i / j → USD and back
      if (a !== cur(key).asset) e.asset = a;
    }
    e[f] = value;
    if (f === "code") {
      const r = T.rows.find(x => x.id === +key);
      // same unit (% ↔ %, days ↔ days): keep the number; otherwise the new code's default
      e.threshold = r.code === value ? r.threshold
        : codeInfo(value).unit === codeInfo(r.code).unit ? (e.threshold ?? r.threshold) : defaultTh(value);
    }
  }
}

function wireRows() {
  $("tg-body").querySelectorAll("tr[data-key]").forEach(tr => {
    const key = tr.dataset.key;
    tr.querySelectorAll("[data-f]").forEach(el => {
      const f = el.dataset.f;
      const read = () => el.type === "checkbox" ? el.checked : el.type === "number" ? (el.value === "" ? "" : +el.value) : el.value;
      // selects re-render (code list / threshold unit change); text and numbers update in place
      if (el.tagName === "SELECT" || el.type === "checkbox") {
        el.onchange = () => { setField(key, f, read()); T.armed = null; renderTelegram(); };
      } else {
        el.oninput = () => {
          setField(key, f, read());
          if (!String(key).startsWith("d")) {
            tr.classList.toggle("dirty", isDirty(key));
            tr.querySelector('[data-act="save"]').disabled = !isDirty(key);
          }
        };
      }
    });
    tr.querySelectorAll("[data-act]").forEach(b => b.onclick = () => act(key, b.dataset.act, b));
  });
}

function showErr(key, msg) {
  const r = $("tg-body").querySelector(`[data-err="${key}"]`);
  if (!r) return toast(msg, "bad");
  r.querySelector(".err").textContent = msg; r.hidden = !msg;
}
function payload(v) {
  return {asset: v.asset, code: v.code, threshold: v.threshold === "" ? 0 : +v.threshold,
          is_enabled: !!v.is_enabled, is_critical: !!v.is_critical, note: v.note || ""};
}

async function act(key, what, btn) {
  if (what === "cancel") { T.drafts = T.drafts.filter(d => d.key !== key); renderTelegram(); return; }
  if (what === "del" && String(T.armed) !== String(key)) { T.armed = key; renderTelegram(); return; }   // 1st click arms
  btn.disabled = true;
  try {
    if (what === "add") {
      const r = await send("POST", "/notifications", payload(cur(key)));
      T.drafts = T.drafts.filter(d => d.key !== key);
      toast(`Added: ${r.asset} · ${codeLabel(r.code)}`, "ok");
    } else if (what === "save") {
      const r = await send("PUT", "/notifications/" + key, payload(cur(key)));
      toast(`Saved: ${r.asset} · ${codeLabel(r.code)}`, "ok");
    } else if (what === "del") {
      const r = await send("DELETE", "/notifications/" + key);
      toast(`Deleted: ${r.asset} · ${codeLabel(r.code)}`, "ok");
    }
    const drafts = T.drafts, edits = T.edits;
    await loadTelegram();
    T.drafts = drafts;                                    // keep other unsaved work
    for (const [k, e] of Object.entries(edits)) if (k !== key && T.rows.some(r => String(r.id) === k)) T.edits[k] = e;
    renderTelegram();
  } catch (err) {
    btn.disabled = false; showErr(key, err.message);
  }
}

function addDraft() {
  // first asset that still misses a notification, and its first missing one (then USD for i / j)
  const asset = [...T.assets, T.eqAsset].find(a => freeCode(a, null));
  if (!asset) { toast("Every asset already has all its notifications — edit a row instead.", "bad"); return; }
  const code = freeCode(asset, null);
  const key = "d" + T.nextDraft++;
  T.drafts.push({key, asset, code, threshold: defaultTh(code),
                 is_enabled: true, is_critical: codeInfo(code).critical, note: ""});
  renderTelegram();
  const sel = $("tg-body").querySelector(`tr[data-key="${key}"] select`);
  if (sel) sel.focus();
}

// ------------------------------------------------------------------ accounts (build 34)
const A = {rows: [], loaded: false};
async function loadAccounts() {
  const d = await send("GET", "/accounts");
  A.rows = d.rows; A.loaded = true;
  renderAccounts();
}
// spans: the user cells cover the user's rows, the exchange cells the exchange account's rows
function spans(rows, key) {
  const n = new Array(rows.length).fill(0);
  for (let i = 0; i < rows.length;) {
    let j = i; while (j < rows.length && key(rows[j]) === key(rows[i])) j++;
    n[i] = j - i; i = j;
  }
  return n;
}
const yn = (v) => v == null ? "" : `<span class="yn ${v ? "" : "no"}">${v ? "yes" : "no"}</span>`;
function edCell(kind, id, field, value, rowspan, placeholder) {
  return `<td${rowspan > 1 ? ` rowspan="${rowspan}"` : ""}><div class="ac-ed" data-kind="${kind}" data-id="${id}" data-f="${field}">
    <input type="text" maxlength="128" value="${esc(value ?? "")}" data-orig="${esc(value ?? "")}" placeholder="${esc(placeholder)}">
    <button type="button" class="st-btn primary" data-act="ok" title="Save (Enter)" hidden>✓</button>
    <button type="button" class="st-btn ghost" data-act="undo" title="Undo (Esc)" hidden>✕</button>
  </div><div class="ac-msg" hidden></div></td>`;
}
function renderAccounts() {
  const R = A.rows;
  if (!R.length) { $("ac-body").innerHTML = `<tr><td colspan="9" class="muted">No users.</td></tr>`; return; }
  const us = spans(R, r => r.user_id), cs = spans(R, r => `${r.user_id}|${r.cex_account_id}`);
  let h = "";
  R.forEach((r, i) => {
    h += `<tr class="${us[i] ? "grp" : ""}">`;
    if (us[i]) h += `<td rowspan="${us[i]}" class="k">${esc(r.email)}</td><td rowspan="${us[i]}" class="ro">${esc(r.role)}</td>`
      + edCell("user", r.user_id, "display_name", r.user_display_name, us[i], "none")
      + `<td rowspan="${us[i]}">${yn(r.user_active)}</td>`;
    if (cs[i]) h += `<td rowspan="${cs[i]}" class="ro">${esc(r.cex_code || "")}</td><td rowspan="${cs[i]}" class="k">${esc(r.label || (r.cex_account_id ? "" : "— no exchange account"))}</td>`;
    if (r.subaccount_id) h += `<td class="ro">${r.subacct_name ? esc(r.subacct_name) : "<i>main account</i>"}</td>`
      + edCell("sub", r.subaccount_id, "display_name", r.sub_display_name, 1, r.subacct_name || "main")
      + `<td>${yn(r.sub_active)}</td>`;
    else h += `<td colspan="3" class="muted">${r.cex_account_id ? "no sub-account" : ""}</td>`;
    h += "</tr>";
  });
  $("ac-body").innerHTML = h;
  $("ac-body").querySelectorAll(".ac-ed").forEach(wireEd);
}
function edMsg(ed, text, kind, extra) {
  const m = ed.parentNode.querySelector(".ac-msg");
  m.className = "ac-msg " + (kind || ""); m.hidden = !text;
  m.innerHTML = text ? esc(text) + (extra || "") : "";
  return m;
}
function wireEd(ed) {
  const inp = ed.querySelector("input"), ok = ed.querySelector('[data-act="ok"]'), undo = ed.querySelector('[data-act="undo"]');
  const dirty = () => inp.value.trim() !== inp.dataset.orig;
  const sync = () => { const d = dirty(); ed.classList.toggle("dirty", d); ok.hidden = undo.hidden = !d; };
  const revert = () => { inp.value = inp.dataset.orig; sync(); edMsg(ed, ""); };
  const save = async () => {
    if (!dirty()) return;
    const {kind, id, f} = ed.dataset, body = {[f]: inp.value.trim()};
    ok.disabled = true;
    try {
      const r = await fetch(API + (kind === "user" ? "/users/" : "/subaccounts/") + id,
        {method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
      if (r.status === 401) { location.href = "/login"; return; }
      const j = await r.json().catch(() => ({}));
      const detail = typeof j.detail === "string" ? j.detail : j.detail ? j.detail.map(x => x.msg).join("; ") : "HTTP " + r.status;
      if (!r.ok) { edMsg(ed, detail, "err"); return; }
      toast(kind === "user" ? `Saved: user display name` : `Saved: ${j.shown_as}`, "ok");
      await loadAccounts();
    } catch (err) { edMsg(ed, err.message, "err"); }
    finally { ok.disabled = false; }
  };
  inp.oninput = () => { sync(); edMsg(ed, ""); };
  inp.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); save(); } else if (e.key === "Escape") revert(); };
  ok.onclick = () => save();
  undo.onclick = revert;
}

async function boot() {
  document.querySelectorAll(".st-item").forEach(b => b.onclick = () => showPanel(b.dataset.panel));
  // the first setting in the list unless the address names another (build 22: Position hedged
  // moved to the Box builder's box dialog — Telegram notifications is the only setting again)
  const panels = [...document.querySelectorAll(".st-item")].map(b => b.dataset.panel);
  const want = location.hash.slice(1);
  showPanel(panels.includes(want) ? want : panels[0]);
  $("tg-add").onclick = addDraft;
  try { await loadAccounts(); }                  // build 34
  catch (err) { $("ac-body").innerHTML = `<tr><td colspan="9"><div class="err">Could not load: ${esc(err.message)}</div></td></tr>`; }
  try { await loadTelegram(); }
  catch (err) { $("tg-body").innerHTML = `<tr><td colspan="7"><div class="err">Could not load: ${esc(err.message)}</div></td></tr>`; }
}
boot();

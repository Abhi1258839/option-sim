"use strict";

const $ = (id) => document.getElementById(id);
let currentExpiry = null;
let status = null;

// Build DOM nodes with textContent so user-typed text (strategy tags) is never parsed as HTML.
function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k === "onclick") node.addEventListener("click", v);
    else if (k === "disabled") node.disabled = v;
    else node.setAttribute(k, v);
  }
  for (const c of children) node.append(c);
  return node;
}

const money = (x) => (x == null ? "" : x.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
const signed = (x) => (x == null ? "" : (x > 0 ? "+" : "") + money(x));
const px = (x) => (x == null ? "-" : Number(x).toFixed(2));

function setMsg(text, kind) {
  const m = $("msg");
  m.textContent = text || "";
  m.className = "msg " + (kind || "");
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function stat(label, value, cls) {
  return el("div", { class: "stat" }, [
    el("div", { class: "k", text: label }),
    el("div", { class: "v " + (cls || ""), text: value }),
  ]);
}

function renderLive(rows) {
  $("live").replaceChildren(
    el("thead", {}, [el("tr", {}, ["Batch", "P&L", "Target at", "Stop at", "Hours to expiry", "Exit window (h)", "Hedged"].map((h, i) =>
      el("th", { class: i === 0 ? "l" : "", text: h })))]),
    el("tbody", {}, rows.length === 0
      ? [el("tr", {}, [el("td", { class: "l muted", colspan: 7, text: "No managed positions open" })])]
      : rows.map((r) => el("tr", {}, [
          el("td", { class: "l", text: r.batch }),
          el("td", { class: r.net >= 0 ? "pos" : "neg", text: signed(r.net) }),
          el("td", { text: r.target_at == null ? "-" : money(r.target_at) }),
          el("td", { text: r.stop_at == null ? "-" : money(r.stop_at) }),
          el("td", { text: r.hours_to_expiry == null ? "-" : String(r.hours_to_expiry) }),
          el("td", { text: String(r.exit_hours) }),
          el("td", { text: r.hedged ? "yes" : "no" }),
        ]))),
  );
}

function renderDecisions(rows) {
  $("decisions").replaceChildren(
    el("thead", {}, [el("tr", {}, ["Time", "Batch", "Action", "Why"].map((h, i) =>
      el("th", { class: i === 0 || i === 1 || i === 3 ? "l" : "", text: h })))]),
    el("tbody", {}, rows.length === 0
      ? [el("tr", {}, [el("td", { class: "l muted", colspan: 4, text: "No decisions yet. Step the clock to see them." })])]
      : rows.slice().reverse().map((d) => el("tr", {}, [
          el("td", { class: "l", text: d.timestamp.replace("T", " ") }),
          el("td", { class: "l", text: d.batch }),
          el("td", { text: d.action }),
          el("td", { class: "l", text: d.reason }),
        ]))),
  );
}

function renderStatus(s) {
  status = s;
  renderLive(s.live || []);
  renderDecisions(s.decisions || []);
  // Entry times must be on or after the clock and on an hourly snapshot in the data.
  const at = $("strat-at");
  at.min = s.timestamp.slice(0, 16);
  at.max = s.end.slice(0, 16);
  if (at.value && at.value < at.min) at.value = "";

  const banner = $("banner");
  if (s.is_synthetic) {
    banner.hidden = false;
    banner.textContent = "SYNTHETIC DATA. NOT REAL MARKET DATA. FOR TESTING ONLY.";
  } else {
    banner.hidden = true;
  }
  $("dataset").textContent = s.label + " | underlying " + (s.underlying_symbol || "");
  $("clock").textContent = `${s.timestamp.replace("T", " ")}  (snapshot ${s.index + 1} of ${s.snapshots})` + (s.at_end ? "  END OF DATA" : "");

  const net = s.net_pnl;
  $("stats").replaceChildren(
    stat("Underlying (est.)", s.underlying == null ? "n/a" : money(s.underlying)),
    stat("Cash", money(s.cash)),
    stat("Market value", money(s.market_value)),
    stat("Equity", money(s.equity)),
    stat("Net P&L", signed(net), net >= 0 ? "pos" : "neg"),
    stat("Realized", signed(s.realized_pnl)),
    stat("Unrealized", signed(s.unrealized_pnl)),
    stat("Fees", money(s.fees)),
  );

  const pos = s.positions;
  $("positions").replaceChildren(
    el("thead", {}, [el("tr", {}, ["Contract", "Qty", "Avg", "Mark", "Unrealized", "Strategy"].map((h, i) =>
      el("th", { class: i === 0 || i === 5 ? "l" : "", text: h })))]),
    el("tbody", {}, pos.length === 0
      ? [el("tr", {}, [el("td", { class: "l muted", colspan: 6, text: "No open positions" })])]
      : pos.map((p) => el("tr", {}, [
          el("td", { class: "l", text: p.option_type === "STOCK" ? "Shares" : `${p.expiry} ${p.strike} ${p.option_type}` }),
          el("td", { text: String(p.qty) }),
          el("td", { text: px(p.avg_price) }),
          el("td", { text: px(p.mark) }),
          el("td", { class: p.unrealized >= 0 ? "pos" : "neg", text: signed(p.unrealized) }),
          el("td", { class: "l", text: p.strategy || "" }),
        ]))),
  );

  $("strategies").replaceChildren(
    el("thead", {}, [el("tr", {}, ["Strategy", "Trades", "Trading gains", "Commissions", "Net P&L", "Open"].map((h, i) =>
      el("th", { class: i === 0 ? "l" : "", text: h })))]),
    el("tbody", {}, s.strategies.length === 0
      ? [el("tr", {}, [el("td", { class: "l muted", colspan: 6, text: "No trades yet" })])]
      : s.strategies.map((r) => el("tr", {}, [
          el("td", { class: "l", text: r.strategy }),
          el("td", { text: String(r.trades) }),
          el("td", { class: r.trading_gains >= 0 ? "pos" : "neg", text: signed(r.trading_gains) }),
          el("td", { text: money(r.commissions) }),
          el("td", { class: r.net >= 0 ? "pos" : "neg", text: signed(r.net) }),
          el("td", { text: String(r.open_positions) }),
        ]))),
  );
}

function renderChain(c) {
  const sel = $("expiry");
  if (sel.options.length !== c.expiries.length || [...sel.options].some((o, i) => o.value !== c.expiries[i])) {
    sel.replaceChildren(...c.expiries.map((e) => el("option", { value: e, text: e })));
  }
  if (c.expiry) sel.value = c.expiry;
  currentExpiry = c.expiry;

  const tradeBtn = (label, cls, expiry, strike, type, side, quote) =>
    el("button", {
      class: cls,
      disabled: !quote,
      text: label,
      onclick: () => placeOrder({ expiry, strike, option_type: type, side }),
    });

  const head = el("thead", {}, [el("tr", {}, ["Call bid", "Call ask", "Held", "", "", "Strike", "Put bid", "Put ask", "Held", "", ""].map((h) =>
    el("th", { text: h })))]);
  const rows = c.rows.map((r) => {
    const cq = r.call, pq = r.put;
    const exp = c.expiry;
    return el("tr", {}, [
      el("td", { text: cq ? px(cq.bid) : "-" }),
      el("td", { text: cq ? px(cq.ask) : "-" }),
      el("td", { text: String(r.call_held) }),
      el("td", {}, [tradeBtn("Buy C", "buy", exp, r.strike, "CALL", "BUY", cq)]),
      el("td", {}, [tradeBtn("Sell C", "sell", exp, r.strike, "CALL", "SELL", cq)]),
      el("td", { text: px(r.strike), class: "strike" }),
      el("td", { text: pq ? px(pq.bid) : "-" }),
      el("td", { text: pq ? px(pq.ask) : "-" }),
      el("td", { text: String(r.put_held) }),
      el("td", {}, [tradeBtn("Buy P", "buy", exp, r.strike, "PUT", "BUY", pq)]),
      el("td", {}, [tradeBtn("Sell P", "sell", exp, r.strike, "PUT", "SELL", pq)]),
    ]);
  });
  $("chain").replaceChildren(head, el("tbody", {}, rows.length ? rows : [
    el("tr", {}, [el("td", { class: "l muted", colspan: 11, text: "No contracts listed for this expiry" })]),
  ]));
}

function renderEquity(history) {
  const svg = $("equity");
  const W = 800, H = 220, pad = 8;
  if (history.length < 2) {
    svg.replaceChildren();
    return;
  }
  const vals = history.map((h) => h.equity);
  const lo = Math.min(...vals), hi = Math.max(...vals);
  const span = hi - lo || 1;
  const x = (i) => pad + (i / (history.length - 1)) * (W - 2 * pad);
  const y = (v) => H - pad - ((v - lo) / span) * (H - 2 * pad);
  const points = history.map((h, i) => `${x(i).toFixed(1)},${y(h.equity).toFixed(1)}`).join(" ");
  const ns = "http://www.w3.org/2000/svg";
  const line = document.createElementNS(ns, "polyline");
  line.setAttribute("points", points);
  line.setAttribute("fill", "none");
  line.setAttribute("stroke", getComputedStyle(document.documentElement).getPropertyValue("--accent").trim() || "#2b6cb0");
  line.setAttribute("stroke-width", "2");
  line.setAttribute("vector-effect", "non-scaling-stroke");
  const label = document.createElementNS(ns, "text");
  label.setAttribute("x", "10");
  label.setAttribute("y", "16");
  label.setAttribute("font-size", "12");
  label.setAttribute("fill", "currentColor");
  label.textContent = `min ${money(lo)}  max ${money(hi)}  latest ${money(vals[vals.length - 1])}`;
  svg.replaceChildren(line, label);
}

function renderFills(fills) {
  const cols = ["Time", "Contract", "Side", "Qty", "Price", "Fees", "Cash flow", "Strategy"];
  const rows = fills.slice().reverse().slice(0, 200).map((f) => el("tr", {}, [
    el("td", { class: "l", text: f.timestamp.replace("T", " ") }),
    el("td", { class: "l", text: f.option_type === "STOCK" ? "Shares" : `${f.expiry} ${f.strike} ${f.option_type}` }),
    el("td", { text: f.side }),
    el("td", { text: String(f.qty) }),
    el("td", { text: px(f.price) }),
    el("td", { text: money(f.commission) }),
    el("td", { class: f.cash_flow >= 0 ? "pos" : "neg", text: signed(f.cash_flow) }),
    el("td", { class: "l", text: f.strategy || "" }),
  ]));
  $("fills").replaceChildren(
    el("thead", {}, [el("tr", {}, cols.map((h, i) => el("th", { class: i === 0 || i === 1 || i === 7 ? "l" : "", text: h })))]),
    el("tbody", {}, rows.length ? rows : [el("tr", {}, [el("td", { class: "l muted", colspan: 8, text: "No trades yet" })])]),
  );
}

async function refresh(expiry) {
  const q = expiry ? `?expiry=${encodeURIComponent(expiry)}` : "";
  const [s, c, h] = await Promise.all([api("/api/status"), api("/api/chain" + q), api("/api/history")]);
  renderStatus(s);
  renderChain(c);
  renderEquity(h.history);
  renderFills(h.fills);
  syncInstrument();
}

let strategyList = [];

async function loadStrategies() {
  const r = await api("/api/strategies");
  strategyList = r.strategies;
  $("strat-pick").replaceChildren(...strategyList.map((s) => el("option", { value: s.name, text: s.label })));
  renderLegs();
}

function renderLegs() {
  const s = strategyList.find((x) => x.name === $("strat-pick").value);
  $("strat-legs").replaceChildren(...(s ? s.legs : []).map((l) => el("li", { text: l })));
}

function rulesFromForm() {
  const num = (id) => (($(id).value === "") ? null : parseFloat($(id).value));
  return {
    take_profit: num("r-tp"),
    stop_loss: num("r-sl"),
    exit_hours: num("r-exit") ?? 24,
    breach_buffer: num("r-breach") ?? 5,
    hedge: $("r-hedge").checked,
  };
}

async function openStrategy(run) {
  const body = {
    name: $("strat-pick").value,
    contracts: parseInt($("strat-qty").value, 10),
    expiry: currentExpiry,
    run,
    at: $("strat-at").value || null,
    rules: rulesFromForm(),
  };
  try {
    const r = await api("/api/strategy", body);
    const b = r.batch;
    const res = b.result;
    const text = res
      ? `${b.batch} finished. Trading gains ${signed(res.trading_gains)}, commissions ${money(res.commissions)}, net ${signed(res.net)}.`
      : `${b.batch} opened with ${b.legs.length} legs at ${px(b.atm)} ATM.`;
    setMsg(text, "ok");
    await refresh(currentExpiry);
  } catch (e) {
    setMsg(e.message, "err");
  }
}

function syncInstrument() {
  const stock = $("instrument").value === "STOCK";
  $("expiry-label").hidden = stock;
  $("strike").disabled = stock;
  $("otype").disabled = stock;
}

async function step(body) {
  try {
    await api("/api/step", body);
    await refresh(currentExpiry);
    // Show what the rules did on the hour the clock just reached.
    const now = status.decisions.filter((d) => d.timestamp === status.timestamp);
    setMsg(now.map((d) => `${d.action}: ${d.reason}`).join(" | "), now.length ? "ok" : "");
  } catch (e) {
    setMsg(e.message, "err");
  }
}

async function placeOrder(order) {
  const qty = parseInt($("qty").value, 10);
  const strategy = $("strategy").value.trim();
  // The quantity field is in contracts. Shares move 100 per contract.
  const units = order.option_type === "STOCK" ? qty * 100 : qty;
  const body = { side: order.side, qty: units, strategy, option_type: order.option_type };
  if (order.option_type !== "STOCK") {
    body.expiry = order.expiry;
    body.strike = order.strike;
  }
  try {
    const r = await api("/api/order", body);
    const f = r.fill;
    setMsg(`${f.side} ${f.qty} ${f.option_type === "STOCK" ? "shares" : f.option_type} at ${px(f.price)}`, "ok");
    await refresh(currentExpiry);
  } catch (e) {
    setMsg(e.message, "err");
  }
}

function tradeFromForm(side) {
  const stock = $("instrument").value === "STOCK";
  const strike = parseFloat($("strike").value);
  if (!stock && !(strike > 0)) {
    setMsg("Enter a strike, or click a row in the chain.", "err");
    return;
  }
  placeOrder({
    side,
    option_type: stock ? "STOCK" : $("otype").value,
    expiry: currentExpiry,
    strike,
  });
}

document.querySelectorAll("button[data-step]").forEach((b) => {
  b.addEventListener("click", () => {
    const v = b.dataset.step;
    step(v === "day" ? { days: true } : { n: parseInt(v, 10) });
  });
});
$("buy-form").addEventListener("click", () => tradeFromForm("BUY"));
$("sell-form").addEventListener("click", () => tradeFromForm("SELL"));
$("reset").addEventListener("click", async () => {
  try {
    await api("/api/reset", {});
    setMsg("Reset.", "ok");
    await refresh(null);
  } catch (e) { setMsg(e.message, "err"); }
});
$("expiry").addEventListener("change", (e) => refresh(e.target.value));
$("instrument").addEventListener("change", syncInstrument);
$("strat-pick").addEventListener("change", renderLegs);
$("strat-open").addEventListener("click", () => openStrategy(false));
$("strat-run").addEventListener("click", () => openStrategy(true));

refresh(null).catch((e) => setMsg(e.message, "err"));
loadStrategies().catch((e) => setMsg(e.message, "err"));

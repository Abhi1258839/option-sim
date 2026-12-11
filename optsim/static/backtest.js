"use strict";
// Single-trade backtest view. Uses el, $, api, money, signed, px and setMsg from app.js.

let bt = null;
let btCursor = 0;
let btTimer = null;

const btNum = (id) => ($(id).value === "" ? null : parseFloat($(id).value));

function btTable(id, cols, rows, empty) {
  $(id).replaceChildren(
    el("thead", {}, [el("tr", {}, cols.map((c, i) => el("th", { class: i === 0 ? "l" : "", text: c })))]),
    el("tbody", {}, rows.length ? rows : [el("tr", {}, [el("td", { class: "l muted", colspan: cols.length, text: empty })])]),
  );
}

function drawSeries(id, values, total, markers, zeroLine) {
  const svg = $(id);
  const ns = "http://www.w3.org/2000/svg";
  const W = 800, H = 200, pad = 12;
  if (!values.length) { svg.replaceChildren(); return; }
  let lo = Math.min(...values), hi = Math.max(...values);
  if (zeroLine) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
  const span = hi - lo || 1;
  const n = Math.max(total - 1, 1);
  const x = (i) => pad + (i / n) * (W - 2 * pad);
  const y = (v) => H - pad - ((v - lo) / span) * (H - 2 * pad);
  const accent = getComputedStyle(document.documentElement).getPropertyValue("--accent").trim() || "#2b6cb0";
  const nodes = [];
  if (zeroLine) {
    const z = document.createElementNS(ns, "line");
    z.setAttribute("x1", pad); z.setAttribute("x2", W - pad);
    z.setAttribute("y1", y(0)); z.setAttribute("y2", y(0));
    z.setAttribute("stroke", "currentColor"); z.setAttribute("stroke-opacity", "0.3");
    z.setAttribute("vector-effect", "non-scaling-stroke");
    nodes.push(z);
  }
  const line = document.createElementNS(ns, "polyline");
  line.setAttribute("points", values.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" "));
  line.setAttribute("fill", "none");
  line.setAttribute("stroke", accent);
  line.setAttribute("stroke-width", "2");
  line.setAttribute("vector-effect", "non-scaling-stroke");
  nodes.push(line);
  for (const m of markers) {
    if (m.i == null || m.i >= values.length) continue;
    const c = document.createElementNS(ns, "circle");
    c.setAttribute("cx", x(m.i)); c.setAttribute("cy", y(values[m.i]));
    c.setAttribute("r", "5"); c.setAttribute("fill", m.color);
    const t = document.createElementNS(ns, "title");
    t.textContent = m.label;
    c.append(t);
    nodes.push(c);
  }
  const label = document.createElementNS(ns, "text");
  label.setAttribute("x", "14"); label.setAttribute("y", "16");
  label.setAttribute("font-size", "12"); label.setAttribute("fill", "currentColor");
  label.textContent = `min ${money(Math.min(...values))}  max ${money(Math.max(...values))}  now ${money(values[values.length - 1])}`;
  nodes.push(label);
  svg.replaceChildren(...nodes);
}

function btRender() {
  if (!bt) return;
  const total = bt.ticks.length;
  const ticks = bt.ticks.slice(0, btCursor + 1);
  const now = ticks[ticks.length - 1];
  const done = btCursor >= total - 1;
  const s = bt.summary;
  $("bt-clock").textContent = `${now.timestamp.replace("T", " ")}   hour ${btCursor + 1} of ${total}`
    + (done ? `   CLOSED: ${s.exit_reason}` : "");

  const cards = [
    stat("Strategy", `${bt.label} x ${s.contracts}`),
    stat("Entry", `${s.entry_time.replace("T", " ")} at ${px(s.entry_underlying)}`),
    stat("Strikes", `${s.strikes.join(" / ")} (target ${px(s.target_strike)})`),
    stat("Entry premium / share", px(s.entry_premium)),
    stat("Capital at risk", money(s.capital_at_risk)),
    stat("Stop / target", `${bt.levels.stop_at == null ? "off" : money(bt.levels.stop_at)} / ${bt.levels.target_at == null ? "off" : money(bt.levels.target_at)}`),
    stat("Subtrade at", bt.levels.hedge_at == null ? "off" : money(bt.levels.hedge_at)),
    stat("Underlying now", px(now.underlying)),
    stat(done ? "Final net P&L" : "Net P&L now", signed(now.net), now.net >= 0 ? "pos" : "neg"),
  ];
  if (done) {
    cards.push(
      stat("Exit", `${s.exit_time.replace("T", " ")}, ${s.exit_reason}`),
      stat("Return on risk", `${s.return_on_risk_pct.toFixed(2)}%`),
      stat("Return on capital", `${s.return_on_capital_pct.toFixed(2)}%`),
      stat("Gross / costs", `${signed(s.gross_pnl)} / ${money(s.commissions + s.slippage)}`),
      stat("Main trade P&L", signed(s.main_pnl), s.main_pnl >= 0 ? "pos" : "neg"),
      stat("Subtrades", String(s.subtrades)),
    );
  }
  $("bt-summary").replaceChildren(...cards);

  const markers = [{ i: 0, color: "#2f855a", label: "entry" }];
  if (done) markers.push({ i: ticks.length - 1, color: "#c53030", label: `exit: ${s.exit_reason}` });
  drawSeries("bt-chart-price", ticks.map((t) => t.underlying), total, markers, false);
  drawSeries("bt-chart-prem", ticks.map((t) => t.premium), total, markers, false);
  drawSeries("bt-chart-pnl", ticks.map((t) => t.net), total, markers, true);

  const upTo = (row) => row.timestamp <= now.timestamp;
  btTable("bt-log", ["Time", "Trade", "Action", "Why", "Underlying", "Premium", "Net P&L"],
    bt.log.filter(upTo).map((d) => el("tr", {}, [
      el("td", { class: "l", text: d.timestamp.replace("T", " ") }),
      el("td", { text: d.trade === "Main" ? "Main" : `  └ ${d.trade}` }),
      el("td", { text: d.action }),
      el("td", { class: "l", text: d.reason }),
      el("td", { text: px(d.underlying) }),
      el("td", { text: px(d.premium) }),
      el("td", { class: d.net >= 0 ? "pos" : "neg", text: signed(d.net) }),
    ])), "No actions yet");

  btTable("bt-ticks", ["Time", "Underlying", "Leg prices", "Premium", "Net P&L", "Hours left", "Price source"],
    ticks.slice(-48).reverse().map((t) => el("tr", {}, [
      el("td", { class: "l", text: t.timestamp.replace("T", " ") }),
      el("td", { text: px(t.underlying) }),
      el("td", { text: t.leg_prices.map(px).join(" / ") }),
      el("td", { text: px(t.premium) }),
      el("td", { class: t.net >= 0 ? "pos" : "neg", text: signed(t.net) }),
      el("td", { text: String(t.hours_to_expiry) }),
      el("td", { text: t.note || "" }),
    ])), "Run a trade to see it hour by hour");

  btTable("bt-subs", ["Subtrade", "Leg", "Opened", "Qty", "Fill", "Cost", "Closed", "Why closed", "P&L"],
    bt.subtrades.filter((r) => r.opened <= now.timestamp).map((r) => {
      const closed = r.closed && r.closed <= now.timestamp;
      return el("tr", {}, [
        el("td", { class: "l", text: r.trade }),
        el("td", { text: r.leg }),
        el("td", { text: r.opened.replace("T", " ") }),
        el("td", { text: String(r.qty) }),
        el("td", { text: px(r.fill) }),
        el("td", { text: money(r.cost) }),
        el("td", { text: closed ? r.closed.replace("T", " ") : "open" }),
        el("td", { text: closed ? r.close_reason : "" }),
        el("td", { class: closed && r.pnl >= 0 ? "pos" : closed ? "neg" : "", text: closed ? signed(r.pnl) : "" }),
      ]);
    }), "No subtrades yet");

  btTable("bt-fills", ["Time", "Trade", "Action", "Leg", "Side", "Qty", "Price", "Source", "Fill", "Commission", "Slippage", "Cash"],
    bt.fills.filter(upTo).map((f) => el("tr", {}, [
      el("td", { class: "l", text: f.timestamp.replace("T", " ") }),
      el("td", { text: f.trade }),
      el("td", { text: f.action }),
      el("td", { text: f.leg }),
      el("td", { text: f.side }),
      el("td", { text: String(f.qty) }),
      el("td", { text: f.data_price.toFixed(4) }),
      el("td", { text: f.source || "" }),
      el("td", { text: f.price.toFixed(4) }),
      el("td", { text: money(f.commission) }),
      el("td", { text: money(f.slippage) }),
      el("td", { class: f.cash >= 0 ? "pos" : "neg", text: signed(f.cash) }),
    ])), "No transactions yet");
}

function btStop() {
  if (btTimer) clearInterval(btTimer);
  btTimer = null;
  $("bt-play").textContent = "Play";
}

function btStep() {
  if (!bt) return;
  if (btCursor >= bt.ticks.length - 1) { btStop(); return; }
  btCursor += 1;
  btRender();
}

async function btMeta(entry) {
  try {
    const m = await api("/api/backtest/meta" + (entry ? `?entry=${encodeURIComponent(entry)}` : ""));
    $("bt-entry").min = m.start.slice(0, 16);
    $("bt-entry").max = m.end.slice(0, 16);
    if (!$("bt-entry").value) $("bt-entry").value = m.entry.slice(0, 16);
    $("bt-expiry").replaceChildren(...m.expiries.map((e) => el("option", { value: e, text: e })));
    if (m.default_expiry) $("bt-expiry").value = m.default_expiry;
    if (!$("bt-strategy").options.length) {
      $("bt-strategy").replaceChildren(...m.strategies.map((s) => el("option", { value: s.name, text: s.label })));
    }
    if (!bt) $("bt-clock").textContent = `${m.symbol} at entry: ${px(m.underlying)}`;
  } catch (e) {
    setMsg(e.message, "err");
  }
}

async function btRun() {
  btStop();
  const body = {
    entry: $("bt-entry").value,
    expiry: $("bt-expiry").value,
    strategy: $("bt-strategy").value,
    offset_pct: btNum("bt-offset") ?? 0,
    width_pct: btNum("bt-width") ?? 5,
    capital: btNum("bt-capital") ?? 100000,
    sizing_mode: $("bt-sizing").value,
    sizing_value: btNum("bt-size") ?? 1,
    stop_loss_pct: btNum("bt-stop"),
    take_profit_pct: btNum("bt-target"),
    trailing_stop_pct: btNum("bt-trail"),
    time_exit_hours: btNum("bt-time"),
    hedge_loss_pct: btNum("bt-hedge"),
    max_subtrades: btNum("bt-maxsubs") ?? 3,
    commission: btNum("bt-comm") ?? 0,
    slippage: btNum("bt-slip") ?? 0,
  };
  try {
    bt = await api("/api/backtest", body);
    btCursor = 0;
    btRender();
    setMsg(`Trade opened. ${bt.ticks.length} hours until it closes. Use Next hour or Play to step the clock.`, "ok");
  } catch (e) {
    setMsg(e.message, "err");
  }
}

$("bt-run").addEventListener("click", btRun);
$("bt-next").addEventListener("click", () => { btStop(); btStep(); });
$("bt-play").addEventListener("click", () => {
  if (btTimer) { btStop(); return; }
  if (!bt) return;
  $("bt-play").textContent = "Pause";
  btTimer = setInterval(btStep, 200);
});
$("bt-end").addEventListener("click", () => {
  btStop();
  if (!bt) return;
  btCursor = bt.ticks.length - 1;
  btRender();
});
$("bt-entry").addEventListener("change", (e) => btMeta(e.target.value));
btMeta(null);

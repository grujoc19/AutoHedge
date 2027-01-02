"use strict";
// All texts from news and models are untrusted. They only reach the page as
// text nodes, never as HTML.

const REFRESH_MS = 30000;
const SVG = "http://www.w3.org/2000/svg";
const $ = (id) => document.getElementById(id);
let filter = "all";
let chosenModel = null;
let state = null;
let shown = "";
const open = new Set();

const DECISIONS = {
  opened: "Gekauft",
  edge_below_minimum: "Kein Trade: Vorteil zu klein",
  max_open_positions: "Kein Trade: zu viele offen",
  daily_loss_limit: "Kein Trade: Tagesverlust erreicht",
  kill_switch: "Kein Trade: Bot angehalten",
  no_equity: "Kein Trade: Konto leer",
  review_veto: "Kein Trade: Prüfer dagegen",
  no_contract: "Kein Trade: kein handelbarer Short-Kontrakt",
  review_failed: "Kein Trade: Prüfung fehlgeschlagen",
};
const EVENTS = {
  listing: "Listing",
  exploit: "Hack",
  token_unlock: "Token-Freigabe",
  regulation: "Regulierung",
  partnership: "Partnerschaft",
  product: "Produkt",
  macro: "Gesamtmarkt",
  flow_only: "Nur Kursbewegung",
  other: "Sonstiges",
};
const CYCLES = {
  ok: "Prognosen erstellt",
  no_event: "kein Ereignis gefunden",
  budget_blocked: "vom Kostenlimit gestoppt",
  provider_error: "KI-Anbieter nicht erreichbar",
  invalid_response: "KI-Antwort unbrauchbar",
  market_error: "Kursdaten nicht erreichbar",
};
const VERDICTS = {
  insufficient_sample: "Noch keine Aussage möglich",
  better_than_base_rate: "Besser als die Statistik",
  worse_than_base_rate: "Schlechter als die Statistik",
  no_measurable_difference: "Kein messbarer Vorteil",
};
const RESEARCH = {
  insufficient_sample: "noch offen",
  helps: "hilft",
  hurts: "schadet",
  no_measurable_difference: "kein Unterschied",
};
const ATTITUDES = {
  insufficient_sample: "noch offen",
  too_pessimistic: "zu pessimistisch",
  too_optimistic: "zu optimistisch",
  balanced: "ausgewogen",
};
const REASONS = {
  none: "kein Einwand",
  old_news: "alte Nachricht",
  wrong_asset: "falscher Coin",
  priced_in: "schon eingepreist",
  weak_source: "unsichere Quelle",
  contradiction: "widersprüchliche Belege",
  unsupported: "Begründung nicht belegt",
  other: "anderer Grund",
};
const TRIGGERS = {
  news: "Nachricht nennt den Coin",
  linked: "von der KI in einer Nachricht entdeckt",
  social: "offizieller Beitrag auf Bluesky",
  market: "auffällige Kursbewegung",
};
const RELATIONS = {
  ecosystem: "gleiches Ökosystem",
  partner: "Partner",
  competitor: "Konkurrent",
  sector: "gleiche Branche",
  regulation: "Regulierung",
  technology: "gleiche Technik",
};
const PARTS = { forecasts: "Prognosen", costs: "Kosten", news: "Nachrichten" };

const number = (value, digits = 0, sign = "auto") =>
  value.toLocaleString("de-DE", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
    signDisplay: sign,
  });
const usd = (value, digits = 2, sign = "auto") => `${number(value, digits, sign)}\u00a0$`;
const percent = (value, digits = 0, sign = "auto") => `${number(value * 100, digits, sign)}\u00a0%`;
const time = (ms) =>
  new Date(ms).toLocaleString("de-DE", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });

function el(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(options)) {
    if (key === "class") node.className = value;
    else if (key === "onclick") node.addEventListener("click", value);
    else node.setAttribute(key, value);
  }
  node.append(...children.filter((child) => child !== null));
  return node;
}

function svg(tag, attributes, text) {
  const node = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

function link(url, text) {
  // The server already filters. Check again before creating a link.
  if (!/^https?:\/\//i.test(url || "")) return document.createTextNode(text);
  return el("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, text);
}

function showStatus() {
  const cycle = state.forecasts && state.forecasts.cycle;
  let level = "";
  let text = "Bot wurde noch nicht gestartet";
  if (cycle && cycle.last) {
    const last = cycle.last;
    const result = CYCLES[last.status] || last.status;
    const good = last.status === "ok" || last.status === "no_event";
    if (!cycle.active) {
      text = `Bot läuft nicht, zuletzt ${time(last.at_ms)}`;
    } else {
      level = !good ? "critical" : state.halted ? "warning" : "good";
      text = `${good ? "Bot aktiv" : "Problem"}, ${time(last.at_ms)}: ${result}`;
    }
    if (state.halted) text += ". Keine neuen Trades (STOP-Datei)";
  }
  $("status").replaceChildren(el("i", { class: `dot ${level}` }), text);
}

function showNotice(message) {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}

function showAccount(data) {
  const paper = data.report.paper;
  if (paper.start_equity === null) {
    $("equity").textContent = "–";
    $("return").textContent = "Das Konto startet mit der ersten Prognose.";
    $("chart").replaceChildren();
    return;
  }
  $("equity").textContent = usd(paper.realized_equity);
  $("return").textContent =
    `${percent(paper.return_pct / 100, 2, "exceptZero")} seit Start mit ` +
    `${usd(paper.start_equity, 0)}, nur abgeschlossene Trades`;
  drawEquity(data.equity, paper.start_equity);
}

function drawEquity(points, start) {
  const box = $("chart");
  if (points.length < 2) {
    box.replaceChildren(
      el("p", { class: "muted" }, "Die Kurve erscheint nach dem ersten abgeschlossenen Trade."),
    );
    return;
  }
  const width = Math.max(box.clientWidth, 260);
  const height = 200;
  const pad = { left: 62, right: 12, top: 18, bottom: 24 };
  const values = points.map((p) => p.usd);
  let low = Math.min(start, ...values);
  let high = Math.max(start, ...values);
  const rough = (high - low || start * 0.01) / 3;
  const base = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 5, 10].map((m) => m * base).find((s) => s >= rough);
  low = Math.floor(low / step) * step;
  high = Math.ceil(high / step) * step;
  if (low === high) high += step;
  const first = points[0].at_ms;
  const span = points[points.length - 1].at_ms - first || 1;
  const x = (p) => pad.left + ((p.at_ms - first) / span) * (width - pad.left - pad.right);
  const y = (v) => pad.top + ((high - v) / (high - low)) * (height - pad.top - pad.bottom);

  const plot = svg("svg", {
    viewBox: `0 0 ${width} ${height}`,
    role: "img",
    tabindex: "0",
    "aria-label": `Kontostand von ${usd(start)} auf ${usd(values[values.length - 1])}. Mit den Pfeiltasten durchgehen.`,
  });
  for (let tick = low; tick <= high + step / 2; tick += step) {
    plot.append(
      svg("line", { class: "grid", x1: pad.left, x2: width - pad.right, y1: y(tick), y2: y(tick) }),
      svg("text", { x: pad.left - 8, y: y(tick) + 4, "text-anchor": "end" }, number(tick, step < 1 ? 2 : 0)),
    );
  }
  plot.append(
    svg("line", { class: "start", x1: pad.left, x2: width - pad.right, y1: y(start), y2: y(start) }),
    svg("text", { x: pad.left + 4, y: y(start) - 5 }, `Start ${number(start)}`),
    svg("text", { x: pad.left, y: height - 6 }, time(first)),
    svg("text", { x: width - pad.right, y: height - 6, "text-anchor": "end" }, time(first + span)),
  );
  // The account changes only when a trade closes, hence steps.
  let path = `M${x(points[0])},${y(points[0].usd)}`;
  for (const p of points.slice(1)) path += `H${x(p)}V${y(p.usd)}`;
  plot.append(svg("path", { class: "curve", d: path }));
  const cross = svg("line", { class: "cross", y1: pad.top, y2: height - pad.bottom, visibility: "hidden" });
  const dot = svg("circle", { class: "point", r: 5 });
  plot.append(cross, dot);
  const tip = el("div", { class: "tip", "aria-live": "polite" });
  tip.hidden = true;

  const place = (index) => {
    const p = points[index];
    dot.setAttribute("cx", x(p));
    dot.setAttribute("cy", y(p.usd));
    cross.setAttribute("x1", x(p));
    cross.setAttribute("x2", x(p));
  };
  let current = points.length - 1;
  const show = (index) => {
    current = Math.min(points.length - 1, Math.max(0, index));
    const p = points[current];
    place(current);
    cross.setAttribute("visibility", "visible");
    tip.replaceChildren(
      el("strong", {}, usd(p.usd)),
      p.symbol ? `${p.symbol.replace(/USDT$/, "")} ${usd(p.net_usd, 2, "exceptZero")}, ${time(p.at_ms)}` : `Start, ${time(p.at_ms)}`,
    );
    tip.hidden = false;
    const left = Math.min(x(p) + 10, box.clientWidth - tip.offsetWidth);
    tip.style.left = `${Math.max(0, left)}px`;
  };
  const hide = () => {
    tip.hidden = true;
    cross.setAttribute("visibility", "hidden");
    current = points.length - 1;
    place(current);
  };
  plot.addEventListener("pointermove", (event) => {
    const at = event.clientX - plot.getBoundingClientRect().left;
    let nearest = 0;
    points.forEach((p, i) => {
      if (Math.abs(x(p) - at) <= Math.abs(x(points[nearest]) - at)) nearest = i;
    });
    show(nearest);
  });
  plot.addEventListener("pointerleave", hide);
  plot.addEventListener("focus", () => show(current));
  plot.addEventListener("blur", hide);
  plot.addEventListener("keydown", (event) => {
    const move = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (move) {
      event.preventDefault();
      show(current + move);
    }
  });
  hide();
  box.replaceChildren(plot, tip);
}

function showVerdict(data) {
  const box = $("verdict");
  const models = data.report.models;
  if (!models.length) {
    box.replaceChildren(el("p", { class: "muted" }, "Noch keine Prognosen gespeichert."));
    return;
  }
  const key = (m) => `${m.model}, ${number(m.horizon_hours)} h, ${number(m.round_trip_cost_bps / 100, 2)} % Kosten`;
  const newest = data.items[0].model;
  const model =
    models.find((m) => key(m) === chosenModel) || models.find((m) => m.model === newest) || models[0];
  const parts = [];
  if (models.length > 1) {
    const select = el("select", { "aria-label": "Modell" });
    for (const m of models) {
      const option = el("option", {}, key(m));
      option.selected = m === model;
      select.append(option);
    }
    select.addEventListener("change", () => {
      chosenModel = select.value;
      showVerdict(data);
    });
    parts.push(select);
  } else {
    parts.push(el("p", { class: "muted" }, model.model));
  }
  const needed = data.report.min_sample;
  parts.push(el("p", { class: "verdict" }, VERDICTS[model.verdict]));
  if (model.settled < needed) {
    const meter = el("div", {
      class: "meter",
      role: "progressbar",
      "aria-valuemin": "0",
      "aria-valuemax": String(needed),
      "aria-valuenow": String(model.settled),
      "aria-label": "Abgerechnete Prognosen",
    });
    const fill = el("i");
    fill.style.width = `${(model.settled / needed) * 100}%`;
    meter.append(fill);
    parts.push(meter, el("p", { class: "muted" }, `${model.settled} von ${needed} abgerechneten Prognosen`));
  }
  const list = el("dl");
  const add = (name, value) => list.append(el("dt", {}, name), el("dd", {}, value));
  const score = (value) => (value === null ? "–" : number(value, 3));
  add("Fehler der KI (kleiner ist besser)", score(model.brier.model));
  add("Fehler der Statistik", score(model.brier.base_rate));
  add("Vertrauen in die KI", percent(model.current_trust));
  const view = model.attitude;
  if (view) {
    add("Anstieg erwartet / eingetreten", `${percent(view.expected_up)} / ${percent(view.observed_up)}`);
    add("Rückgang erwartet / eingetreten", `${percent(view.expected_down)} / ${percent(view.observed_down)}`);
    add("Haltung der KI", ATTITUDES[view.verdict]);
  }
  const trades = model.same_events.model_trades;
  add("Gewinn je KI-Trade", trades.mean_net_bps === null ? "–" : percent(trades.mean_net_bps / 10000, 2, "exceptZero"));
  for (const [key, name] of [
    ["model_longs", "davon Käufe"],
    ["model_shorts", "davon Shorts"],
    ["buy_every_event", "Gewinn, wenn man alles kauft"],
    ["short_every_event", "Gewinn, wenn man alles shortet (ca.)"],
  ]) {
    const group = model.same_events[key];
    if (group) add(name, group.mean_net_bps === null ? "–" : percent(group.mean_net_bps / 10000, 2, "exceptZero"));
  }
  const web = model.web_research;
  if (web) {
    // Both numbers come from the same events.
    add(`Fehler mit / ohne Recherche (${web.pairs} Ereignisse)`, `${score(web.brier_with)} / ${score(web.brier_without)}`);
    add("Nutzen der Recherche", RESEARCH[web.verdict]);
  }
  const found = model.discovered;
  if (found) {
    add(`Fehler bei entdeckten Coins (${found.settled}), KI / Statistik`, `${score(found.brier_model)} / ${score(found.brier_base_rate)}`);
  }
  const review = model.review;
  if (review) {
    for (const [name, group] of [["Durchgelassene", review.allowed], ["Gestoppte", review.stopped]]) {
      const mean = group.mean_net_bps;
      add(`${name} Trades (${group.trades})`, mean === null ? "–" : percent(mean / 10000, 2, "exceptZero"));
    }
    add("Nutzen des Prüfers", RESEARCH[review.verdict]);
  }
  parts.push(list);
  box.replaceChildren(...parts);
}

function showTiles(data) {
  const paper = data.report.paper;
  const costs = state.costs;
  const unknown = costs && costs.unknown ? `, ${costs.unknown} Aufrufe ohne Preis` : "";
  const tiles = [
    ["Offene Trades", number(paper.open_positions), `von höchstens ${data.max_open}`],
    ["Größter Rückgang", percent(paper.max_drawdown_pct / 100, 2), "vom höchsten Kontostand"],
    ["KI-Kosten heute", costs ? usd(costs.today) : "–", costs ? `${usd(costs.month)} diesen Monat${unknown}, geschätzt` : "noch keine Aufrufe"],
    ["Internetsuchen heute", number(data.searches_today), "seit Mitternacht UTC"],
    ["Fehlgeschlagene Läufe", number(data.cycle.failed_24h), "in den letzten 24 Stunden"],
  ];
  $("tiles").replaceChildren(
    ...tiles.map(([name, value, note]) =>
      el("div", { class: "card tile" }, el("p", { class: "muted" }, name), el("p", { class: "value" }, value), el("p", { class: "muted" }, note)),
    ),
  );
}

function odds(item) {
  const flat = Math.max(0, 1 - item.p_up - item.p_down);
  const bar = svg("svg", { viewBox: "0 0 100 8", preserveAspectRatio: "none", "aria-hidden": "true" });
  let at = 0;
  for (const [name, share] of [["up", item.p_up], ["flat", flat], ["down", item.p_down]]) {
    const width = share * 100;
    if (width > 0) bar.append(svg("rect", { class: `fill-${name}`, x: at, width: Math.max(0.5, width - 1.2), height: 8 }));
    at += width;
  }
  return el(
    "td",
    { class: "odds" },
    `${percent(item.p_up)} steigt, ${percent(item.p_down)} fällt`,
    el("div", { class: "split" }, bar),
  );
}

function decision(item) {
  if (item.decision === "opened" && item.side === "short") return "Short eröffnet";
  return DECISIONS[item.decision] || item.decision;
}

function shortFacts(item) {
  const short = item.short;
  const price = (value) => `${value.toLocaleString("de-DE", { maximumSignificantDigits: 6 })}\u00a0$`;
  const facts = [`Kontrakt: ${short.instrument}, ohne Hebel.`];
  if (short.entry_price === undefined) {
    facts.push(`Stop-Loss bei +${number(short.stop_pct, 1)}\u00a0% Kursanstieg.`);
    return facts;
  }
  facts.push(
    `Einstieg ${price(short.entry_price)}, Ausstieg ${price(short.exit_price)}${short.stopped ? " durch Stop-Loss" : ""}.`,
    `Funding: ${percent(short.funding_bps / 10000, 3, "exceptZero")}. Gebühren und Slippage: ${percent(short.cost_bps / 10000, 2)}.`,
  );
  return facts;
}

function details(item) {
  const cell = el("td", { colspan: "7" });
  const add = (title, ...content) => cell.append(el("h3", {}, title), ...content);
  const causes = item.trigger.split("+").map((name) => TRIGGERS[name] || name);
  if (item.relation) causes.push(`Verbindung: ${RELATIONS[item.relation] || item.relation}`);
  add("Auslöser", el("p", {}, causes.join(", ")));
  add("Begründung der KI", el("p", { class: "text" }, item.thesis));
  add("Was dagegen spräche", el("p", { class: "text" }, item.invalidation));
  if (item.review) {
    const verdict =
      item.review.verdict === "allow" ? "Einverstanden" : `Gestoppt, ${REASONS[item.review.reason] || item.review.reason}`;
    add("KI-Prüfer", el("p", { class: "text" }, `${verdict}: ${item.review.explanation}`));
  }
  if (item.news.length) {
    add("Nachrichten", el("ul", {}, ...item.news.map((title) => el("li", {}, title))));
  }
  if (item.research) {
    add("Internet-Recherche", el("p", { class: "text" }, item.research.text));
    if (item.research.sources.length) {
      add("Quellen", el("ul", {}, ...item.research.sources.map((s) => el("li", {}, link(s.url, s.title)))));
    }
  }
  const facts = [
    `Übliche Chance: ${percent(item.base_up)} Anstieg, ${percent(item.base_down)} Rückgang.`,
    `Erwarteter Gewinn nach Kosten (${item.side === "short" ? "Short" : "Kauf"}): ${percent(item.net_bps / 10000, 2, "exceptZero")}. Für einen Trade nötig: mindestens ${percent(state.forecasts.min_net_bps / 10000, 2, "exceptZero")}.`,
  ];
  if (item.without_research) {
    facts.push(`Ohne Recherche: ${percent(item.without_research.p_up)} steigt, ${percent(item.without_research.p_down)} fällt.`);
  }
  if (item.notional > 0) facts.push(`Einsatz: ${usd(item.notional)}.`);
  facts.push(`Modell: ${item.model}.`);
  if (item.short) add("Short", el("p", {}, shortFacts(item).join(" ")));
  add("Rechnung", el("p", {}, facts.join(" ")));
  return el("tr", { class: "detail", id: `detail-${item.id}` }, cell);
}

function showForecasts(data) {
  const matches = {
    all: () => true,
    bought: (i) => i.notional > 0,
    pending: (i) => i.state === "pending",
    settled: (i) => i.state === "settled",
  }[filter];
  const items = data.items.filter(matches);
  const rows = [];
  for (const item of items) {
    const expanded = open.has(item.id);
    const toggle = () => {
      if (!open.delete(item.id)) open.add(item.id);
      showForecasts(data);
      const button = $(`coin-${item.id}`);
      if (button) button.focus();
    };
    let move = "–";
    if (item.state === "pending") move = `offen bis ${time(item.exit_ms)}`;
    else if (item.state === "unpriced") move = "kein Kurs";
    else move = percent(item.move_bps / 10000, 2, "exceptZero");
    const result = item.notional > 0 && item.net_usd !== null ? usd(item.net_usd, 2, "exceptZero") : "–";
    rows.push(
      el(
        "tr",
        { class: "row", onclick: toggle },
        el("td", {}, time(item.as_of_ms)),
        el(
          "td",
          {},
          el("button", { type: "button", class: "coin", id: `coin-${item.id}`, "aria-expanded": String(expanded) }, item.symbol.replace(/USDT$/, "")),
        ),
        el("td", {}, EVENTS[item.event_type] || item.event_type),
        odds(item),
        el("td", {}, decision(item)),
        el("td", { class: "num" }, move),
        el("td", { class: "num" }, result),
      ),
    );
    if (expanded) rows.push(details(item));
  }
  if (!rows.length) rows.push(el("tr", {}, el("td", { colspan: "7", class: "muted" }, "Keine passenden Prognosen.")));
  $("forecasts").replaceChildren(...rows);
  $("more").hidden = data.total <= data.items.length;
  $("more").textContent = `Angezeigt werden die neuesten ${data.items.length} von ${data.total} Prognosen.`;
}

function showNews() {
  const news = state.news;
  const withheld = (state.forecasts && state.forecasts.withheld_news) || [];
  $("withheld").hidden = !withheld.length;
  $("withheld").textContent = `Verdächtige Texte, die keine KI zu lesen bekam (24 Stunden): ${withheld.join(" | ")}`;
  $("news-card").hidden = !news || !news.length;
  if (!news) return;
  $("news").replaceChildren(
    ...news.map((item) =>
      el("li", {}, el("time", {}, time(item.at_ms)), el("div", {}, link(item.link, item.title)), el("span", {}, item.feed)),
    ),
  );
}

function render() {
  showStatus();
  const failed = state.errors.map((e) => `${PARTS[e.part]} (${e.reason})`).join(", ");
  showNotice(failed ? `Diese Daten ließen sich nicht lesen: ${failed}` : "");
  const data = state.forecasts;
  $("content").hidden = !data;
  $("empty").hidden = Boolean(data) || state.errors.some((e) => e.part === "forecasts");
  if (data) {
    showAccount(data);
    showVerdict(data);
    showTiles(data);
    showForecasts(data);
  }
  showNews();
}

async function refresh() {
  try {
    const response = await fetch("/api/state");
    if (!response.ok) throw new Error(String(response.status));
    state = await response.json();
  } catch {
    shown = "";
    showNotice("Keine Verbindung. Läuft „autohedge web“ noch? Die Anzeige ist nicht mehr aktuell.");
    return;
  }
  // Redrawing would close an open menu or tooltip. Only do it for new data.
  const content = JSON.stringify({ ...state, now_ms: 0 });
  if (content === shown) return;
  shown = content;
  render();
}

$("filter").addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button || !state || !state.forecasts) return;
  filter = button.dataset.filter;
  for (const other of $("filter").children) other.setAttribute("aria-pressed", String(other === button));
  showForecasts(state.forecasts);
});
let resizing;
window.addEventListener("resize", () => {
  clearTimeout(resizing);
  resizing = setTimeout(() => state && state.forecasts && showAccount(state.forecasts), 100);
});
refresh();
setInterval(refresh, REFRESH_MS);

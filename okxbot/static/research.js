"use strict";

const researchStorage = "okx-research-conversation";
const ideaExample = "设计一个双均线趋势策略。EMA20 上穿 EMA60 买入，下穿卖出。每次使用 30% 的可用资金。";
const multiPeriodIdea = "用 4 小时趋势确认进场。4 小时 MACD 柱大于 0，并且 15 分钟收盘价上穿布林带中轨、成交量高于 20 期均量的 1.5 倍时买入（均量包含刚收盘的 K 线）。15 分钟收盘价下穿布林带中轨时卖出，每次使用 20% 的可用资金。";
const researchMarkets = {
  spot: { label: "现货", sources: { SPOT: "普通现货" } },
  margin: { label: "杠杆", sources: { MARGIN: "现货杠杆" } },
  futures: { label: "合约", sources: { SWAP: "永续合约", FUTURES: "交割合约", XPERP: "X-Perps" } },
  tradfi: { label: "TradFi", sources: { SWAP: "永续合约", FUTURES: "交割合约", XPERP: "X-Perps" } },
  options: { label: "期权", sources: {
    "OPTION/BTC-USD": "BTC · 币本位", "OPTION/BTC-USD_UM": "BTC · USDⓈ 本位",
    "OPTION/ETH-USD": "ETH · 币本位", "OPTION/ETH-USD_UM": "ETH · USDⓈ 本位",
    "OPTION/SOL-USD_UM": "SOL · USDⓈ 本位", "OPTION/XAU-USD_UM": "黄金 · USDⓈ 本位",
    "OPTION/HYPE-USD_UM": "HYPE · USDⓈ 本位",
  } },
};
const tradfiCategories = { "3": "股票类", "4": "商品类", "5": "外汇类", "6": "债券类" };

function researchMarket() {
  const { market } = researchView.filters;
  return Object.hasOwn(researchMarkets, market) ? market : "spot";
}

function loadConversation() {
  try {
    const stored = JSON.parse(localStorage.getItem(researchStorage));
    if (stored && Array.isArray(stored.messages) && stored.filters && typeof stored.filters === "object") {
      if (stored.workflow === "manual-backtest") return stored;
      const previous = stored.messages.slice().reverse().find((message) => message.version)?.version;
      return { messages: stored.messages, provider: stored.provider || "chatgpt", filters: {},
        strategyDraft: previous ? { strategy: previous.strategy } : null };
    }
  } catch {
    // The conversation can still run when browser storage is unavailable.
  }
  return { messages: [], filters: {} };
}

const researchView = { provider: "chatgpt", strategyDraft: null, ...loadConversation(), draft: "", pending: "",
  error: "", running: false, runError: "", connection: null };

function rememberConversation() {
  try {
    localStorage.setItem(researchStorage, JSON.stringify({
      messages: researchView.messages.slice(-32), filters: researchView.filters, provider: researchView.provider,
      strategyDraft: researchView.strategyDraft, workflow: "manual-backtest",
    }));
  } catch {
    // Saved strategies and full reports are held by the local service.
  }
}

function normalizedResearchSettings(raw) {
  const market = raw.market || "spot";
  const number = (key, fallback) => numericInput(raw[key], fallback);
  const common = {
    market, pair: String(raw.pair ?? "").trim().toUpperCase().replaceAll("/", "-"), bar: raw.bar || "",
    start: raw.start || "", end: raw.end || "", initial: number("initial"),
    fee_pct: number("fee_pct"), slip_pct: number("slip_pct"),
  };
  if (market === "spot") return common;
  Object.assign(common, { catalog: raw.catalog || "", direction: raw.direction || "", margin_mode: raw.margin_mode || "" });
  if (market === "options") common.exercise_fee_pct = number("exercise_fee_pct", 0.02);
  else common.leverage = number("leverage");
  if (market === "futures" || market === "tradfi") common.position_mode = raw.position_mode ?? "net";
  if (market === "margin") common.borrow_pct = number("borrow_pct");
  return common;
}

function researchRules(strategy) {
  const { pair, bar, market, ...rules } = strategy;
  if (rules.short_open == null) delete rules.short_open;
  if (rules.short_close == null) delete rules.short_close;
  return rules;
}

function researchRulePeriods(strategy, steps) {
  const names = new Set();
  for (const side of ["buy", "sell", "short_open", "short_close"]) {
    for (const rule of strategy?.[side]?.rules || []) {
      for (const operand of [rule.left, rule.right]) {
        if (Object.hasOwn(steps, operand?.bar)) names.add(operand.bar);
      }
    }
  }
  return [...names].sort((a, b) => steps[a] - steps[b]);
}

function researchPeriodNotice(strategy, bar, steps, labels) {
  const reference = researchRulePeriods(strategy, steps);
  if (!reference.length) return { text: "", invalid: false };
  const titles = (bars) => bars.map((name) => labels[name] || name).join("、");
  if (!bar) {
    return { text: `规则指定 ${titles(reference)} 指标。请选择可与这些周期配合的基础周期。`, invalid: false };
  }
  const incompatible = reference.filter((name) => steps[name] < steps[bar] || steps[name] % steps[bar] !== 0);
  if (incompatible.length) {
    const compatible = Object.keys(steps).filter((candidate) =>
      reference.every((name) => steps[name] >= steps[candidate] && steps[name] % steps[candidate] === 0));
    const hint = compatible.length ? `可选 ${titles(compatible)}。` : "";
    return { text: `基础周期 ${titles([bar])} 与规则中的 ${titles(incompatible)} 不兼容。${hint}`, invalid: true };
  }
  const higher = reference.filter((name) => name !== bar);
  return { text: higher.length ? `以 ${titles([bar])} 判断信号，确认指标仅使用已收盘的 ${titles(higher)} K 线。`
    : `规则指定的周期与基础周期相同，全部按 ${titles([bar])} 收盘判断。`, invalid: false };
}

function researchReportStatus(latest, currentStrategy, filters) {
  const saved = latest.version?.strategy;
  if (!saved || !currentStrategy) return "这是上一次回测的结果。请先生成策略，再发起新的回测。";
  const strategyChanged = stableJSON(researchRules(saved)) !== stableJSON(researchRules(currentStrategy));
  const filterChanged = stableJSON(normalizedResearchSettings(filters)) !== stableJSON(normalizedResearchSettings({
    ...latest.report.settings, pair: saved.pair, bar: saved.bar, market: saved.market || latest.report.settings.market,
  }));
  if (!strategyChanged && !filterChanged) return "";
  const changed = strategyChanged && filterChanged ? "策略和回测设置" : strategyChanged ? "策略" : "回测设置";
  return `当前${changed}已修改。这是上一次回测的结果，重新回测后才会更新。`;
}

function updateResearchReportStatus() {
  const notice = document.querySelector("#research-report-status");
  if (!notice) return;
  const { messages, strategyDraft, filters } = researchView;
  const latest = messages.slice().reverse().find((message) => message.report);
  const message = latest ? researchReportStatus(latest, strategyDraft?.strategy, filters) : "";
  if (notice.textContent !== message) notice.textContent = message;
  notice.hidden = !message;
}

function researchReport(report, version, showChart) {
  const { settings, metrics, provenance } = report;
  const quote = reportCurrency({ settings, version });
  const range = `${settings.start} 至 ${settings.end}${settings.partial_end ? "，截至最新已收盘 K 线" : ""}`;
  const confirmations = researchRulePeriods(version.strategy, view.data.bar_steps).filter((bar) => bar !== version.strategy.bar);
  const href = `${urlFor("backtest", version.id)}&report=${encodeURIComponent(report.id)}`;
  return `<section class="research-result" aria-label="历史回测结果">
    <div class="panel-title"><h3>历史回测结果</h3><span class="form-foot">OKX 公开行情</span></div>
    <p id="research-report-status" class="notice" role="status" hidden></p>
    <p class="form-foot">${esc(version.strategy.name)} · v${version.revision}</p>
    <p class="form-foot">${esc(version.strategy.pair)} · ${esc(view.data.bars[version.strategy.bar])} · ${esc(range)}</p>
    ${confirmations.length ? `<p class="form-foot">确认周期 ${esc(confirmations.map((bar) => view.data.bars[bar]).join("、"))} · 只使用已收盘 K 线</p>` : ""}
    <div class="stats research-stats">
      <div class="stat"><small>总收益</small><strong class="${metrics.return_pct >= 0 ? "pos" : "neg"}">${signed(metrics.return_pct)}%</strong></div>
      <div class="stat"><small>最大回撤</small><strong>${num(metrics.drawdown_pct)}%</strong></div>
      <div class="stat"><small>成交笔数</small><strong>${num(metrics.trades, 0)}</strong></div>
      <div class="stat"><small>期末权益 · ${esc(quote)}</small><strong>${num(metrics.final)}</strong></div>
    </div>
    ${showChart ? '<div class="chart research-curve"><canvas id="research-curve" role="img" aria-label="最近一份回测的资金曲线"></canvas></div>' : ""}
    <p class="form-foot">初始资金 ${num(settings.initial)} ${esc(quote)} · 手续费 ${num(settings.fee_pct)}% · 滑点 ${num(settings.slip_pct)}%</p>
    ${provenance?.input_sha256 ? `<p class="form-foot" title="${esc(provenance.input_sha256)}">已保存回测输入 · 指纹 ${esc(provenance.input_sha256.slice(0, 12))}</p>` : ""}
    ${settings.market ? marketReportSummary(settings, metrics) : ""}
    <div class="actions"><a class="button small primary" href="${esc(href)}">查看完整回测</a></div>
  </section>`;
}

function researchMessage(message) {
  const isUser = message.role === "user";
  const strategy = message.strategyDraft;
  return `<article class="research-message ${isUser ? "from-user" : "from-assistant"}">
    <div class="research-author">${isUser ? "你" : "策略助手"}</div>
    <div class="research-bubble">
      <p class="research-text">${esc(message.content)}</p>
      ${message.assumptions?.length ? `<div class="research-assumptions"><b>策略假设</b><ul>
        ${message.assumptions.map((assumption) => `<li>${esc(assumption)}</li>`).join("")}</ul></div>` : ""}
      ${strategy ? `<section class="summary"><strong>${esc(strategy.strategy.name)}</strong>
        <p>${esc(strategy.summary)}</p></section>` : ""}
    </div>
  </article>`;
}

function paintResearch(scroll = false) {
  if (view.page !== "research") return;
  const log = document.querySelector("#research-log");
  if (!log) return;
  const { messages, pending, draft, error, running, strategyDraft } = researchView;
  const latest = messages.slice().reverse().find((message) => message.report);
  destroyCharts();
  log.innerHTML = messages.filter((message) => !message.report).map(researchMessage).join("")
    + (pending ? researchMessage({ role: "user", content: pending }) : "");
  if (!messages.length && !pending) {
    log.innerHTML = `<div class="research-empty">
      <div class="research-empty-icon" aria-hidden="true"></div>
      <h2>你想测试什么交易想法？</h2>
      <p>写下你通常怎么进场和离场，或从一个想验证的假设出发。</p>
      <div class="actions">
        <button class="button secondary" type="button" id="research-example">填入双均线示例</button>
        <button class="button secondary" type="button" id="research-multi-example">填入多周期示例</button>
      </div>
    </div>`;
    const applyExample = (example) => {
      researchView.draft = example;
      const input = document.querySelector("#research-idea");
      input.value = example;
      document.querySelector("#research-new").disabled = false;
      input.focus();
    };
    document.querySelector("#research-example").onclick = () => applyExample(ideaExample);
    document.querySelector("#research-multi-example").onclick = () => applyExample(multiPeriodIdea);
  }
  const result = document.querySelector("#research-result-panel");
  result.hidden = !latest;
  result.innerHTML = latest ? researchReport(latest.report, latest.version, true) : "";
  const chart = document.querySelector("#research-curve");
  if (chart) view.charts.push(new WorkbenchCharts.Equity(chart, latest.report.curve));
  const input = document.querySelector("#research-idea");
  updateResearchControls();
  input.value = draft;
  input.disabled = Boolean(pending) || running;
  const send = document.querySelector("#research-send");
  send.disabled = Boolean(pending) || running;
  send.textContent = pending ? "正在生成策略…" : "发送";
  document.querySelector("#research-next").hidden = !strategyDraft;
  document.querySelector("#research-new").disabled = running || Boolean(pending) || (!messages.length && !draft);
  setNotice(document.querySelector("#research-notice"), error, "error");
  document.querySelector("#research-progress").hidden = !pending;
  if (scroll) log.scrollTop = log.scrollHeight;
}

function updateResearchControls() {
  const form = document.querySelector("#research-filters");
  const { running, pending, strategyDraft, filters, runError } = researchView;
  const market = researchMarket();
  const pair = form.elements.pair;
  const fields = document.querySelector("#research-backtest-fields");
  fields.disabled = running;
  for (const control of fields.elements) {
    if (control.name) control.value = filters[control.name] ?? "";
  }
  for (const section of fields.querySelectorAll("[data-market-fields]")) {
    section.hidden = !section.dataset.marketFields.split(" ").includes(market);
    for (const input of section.querySelectorAll("input,select")) input.disabled = section.hidden;
  }
  const both = form.elements.direction.querySelector('[value="both"]');
  both.textContent = (market === "tradfi" || market === "futures") && filters.position_mode === "hedge"
    ? "分别运行多头和空头规则" : "双向择一持仓";
  pair.value = filters.pair ?? "";
  pair.disabled = running || pair.dataset.available !== "true";
  for (const control of form.querySelectorAll("[data-research-market], #research-source, #research-pair-search")) {
    control.disabled = running;
  }
  const refresh = document.querySelector("#research-pair-refresh");
  refresh.disabled = running || refresh.dataset.loading === "true";
  const run = document.querySelector("#research-run");
  const periods = researchPeriodNotice(strategyDraft?.strategy, filters.bar, view.data.bar_steps, view.data.bars);
  run.disabled = running || Boolean(pending) || !strategyDraft || pair.disabled || periods.invalid;
  run.textContent = running ? "正在回测…" : "开始回测";
  document.querySelector("#research-clear-settings").disabled = running;
  document.querySelector("#research-current").textContent = strategyDraft
    ? `当前策略 · ${strategyDraft.strategy.name}` : "先在左边生成策略。";
  const periodNotice = document.querySelector("#research-period-notice");
  if (periodNotice.textContent !== periods.text) periodNotice.textContent = periods.text;
  periodNotice.hidden = !periods.text;
  periodNotice.className = periods.invalid ? "notice error" : "form-foot";
  setNotice(document.querySelector("#research-run-notice"), runError, "error");
  updateResearchReportStatus();
}

function clearInstrumentCosts() {
  for (const key of ["initial", "fee_pct", "slip_pct", "leverage", "borrow_pct", "exercise_fee_pct"]) {
    delete researchView.filters[key];
  }
}

function bindResearchMarkets(form, ticket) {
  const buttons = [...form.querySelectorAll("[data-research-market]")];
  const source = document.querySelector("#research-source");
  const pair = form.elements.pair;
  const search = document.querySelector("#research-pair-search");
  const status = document.querySelector("#research-pair-status");
  const refresh = document.querySelector("#research-pair-refresh");
  const info = document.querySelector("#research-market-info");
  const capital = document.querySelector("#research-capital-label");
  const expiryDate = new Intl.DateTimeFormat("sv-SE", { dateStyle: "short", timeZone: "Asia/Shanghai" });
  const cache = new Map();
  let items = null;
  let requestId = 0;

  function showInstrument() {
    const market = researchMarket();
    const instrument = items?.find(({ id }) => id === pair.value);
    const spot = market === "spot";
    const details = [];
    if (spot) {
      details.push("交易模式 · 普通现货");
    } else if (instrument) {
      if (instrument.settle) details.push(`结算币种 ${instrument.settle}`);
      if (instrument.contract && market !== "options") details.push(instrument.contract === "inverse" ? "反向合约" : "线性合约");
      if (instrument.expiry) details.push(`到期 ${instrument.expiry}`);
      if (instrument.side) details.push(`${instrument.side === "C" ? "看涨" : "看跌"} · 行权价 ${instrument.strike}`);
      if (instrument.rule === "pre_market") details.push("盘前交易");
      if (instrument.lever && market !== "options") details.push(`品种最高杠杆 ${instrument.lever}×，实际可用倍数以 OKX 账户为准`);
    }
    const currency = instrument?.settle || instrument?.quote;
    capital.textContent = `初始资金 · ${currency || (spot || market === "margin" ? "计价币" : "结算币种")}`;
    const leverage = form.elements.leverage;
    if (Number(instrument?.lever) > 0) leverage.max = instrument.lever;
    else leverage.removeAttribute("max");
    info.hidden = !details.length;
    info.innerHTML = `<p>${esc(details.join(" · "))}</p>`;
  }

  function populate() {
    if (!items) return;
    const chosen = researchView.filters.pair || "";
    const query = search.value.trim().toUpperCase().replaceAll("/", "-");
    const groups = new Map();
    let matches = 0;
    for (const item of items) {
      const match = item.id.includes(query) || item.label.includes(query);
      if (!match && item.id !== chosen) continue;
      if (match) matches++;
      if (!groups.has(item.group)) groups.set(item.group, []);
      groups.get(item.group).push(option(item.id, item.label, chosen));
    }
    const sortedGroups = [...groups].sort(([a], [b]) => {
      if (a === "USDT") return -1;
      if (b === "USDT") return 1;
      return a.localeCompare(b);
    });
    pair.innerHTML = option("", matches ? "请选择 OKX 品种" : "没有符合条件的品种", chosen)
      + sortedGroups.map(([name, options]) => `<optgroup label="${esc(name)}">${options.join("")}</optgroup>`).join("");
    pair.dataset.available = String(groups.size > 0);
    status.textContent = query ? `匹配 ${matches} 个品种`
      : items.length ? `OKX 公开目录 · ${items.length} 个品种` : "OKX 公开目录暂无此类品种";
    updateResearchControls();
    showInstrument();
  }

  async function load(force = false) {
    const id = ++requestId;
    const selected = source.value;
    const kind = selected === "XPERP" ? "FUTURES" : selected;
    const market = researchMarket();
    refresh.dataset.loading = "true";
    refresh.disabled = true;
    if (!force || !items) {
      items = null;
      pair.innerHTML = option("", "正在加载 OKX 品种…", "");
      pair.dataset.available = "false";
      updateResearchControls();
      showInstrument();
    }
    status.textContent = "正在读取 OKX 公开目录…";
    try {
      const rows = (!force && cache.get(kind)) || await api(`/api/research/catalog/${kind}`);
      if (ticket !== view.ticket || id !== requestId) return;
      cache.set(kind, rows);
      items = rows.filter((row) => {
        const tradfi = Object.hasOwn(tradfiCategories, row.category);
        if ((market === "tradfi" && !tradfi) || (market === "futures" && tradfi)) return false;
        if (kind !== "FUTURES") return true;
        const xperp = row.rule === "xperp" || (row.rule === "pre_market" && row.family.endsWith("_XPERP"));
        return selected === "XPERP" ? xperp : !xperp;
      }).map((row) => {
        const time = Number(row.expires);
        const expiry = time > 0 && time < 8.64e15 ? expiryDate.format(time) : "";
        const group = market === "options" ? expiry || "到期日待公布"
          : market === "tradfi" ? tradfiCategories[row.category]
          : row.quote || row.settle || "其他";
        const label = market === "options" && row.side
          ? `${row.strike} · ${row.side === "C" ? "看涨" : "看跌"} · ${row.id}` : row.id;
        return { ...row, expiry, group, label: row.state === "expired" ? `${label}（已到期）` : label };
      });
      if (market === "options") items.sort((a, b) => Number(a.strike) - Number(b.strike));
      if (researchView.filters.pair && !items.some(({ id }) => id === researchView.filters.pair)) {
        delete researchView.filters.pair;
        rememberConversation();
      }
      populate();
    } catch (error) {
      if (ticket !== view.ticket || id !== requestId) return;
      if (!items) pair.innerHTML = option("", "请刷新品种", "");
      status.textContent = error.message;
    } finally {
      if (ticket === view.ticket && id === requestId) {
        refresh.dataset.loading = "false";
        refresh.disabled = researchView.running;
      }
    }
  }

  function resetMarket() {
    const market = researchMarket();
    const sources = researchMarkets[market].sources;
    for (const button of buttons) button.setAttribute("aria-pressed", button.dataset.researchMarket === market);
    document.querySelector("#research-source-label").textContent = market === "options" ? "期权标的" : "合约类型";
    source.closest("label").hidden = Object.keys(sources).length === 1;
    source.innerHTML = selectOptions(sources, researchView.filters.catalog);
    if (market !== "spot") researchView.filters.catalog = source.value;
    search.value = "";
    search.placeholder = market === "options" ? "例如行权价、看涨或看跌" : "例如 BTC、ETH 或 USDT";
    load();
  }

  for (const button of buttons) {
    button.onclick = () => {
      if (button.dataset.researchMarket === researchMarket()) return;
      researchView.filters.market = button.dataset.researchMarket;
      delete researchView.filters.catalog;
      delete researchView.filters.pair;
      for (const key of ["direction", "margin_mode", "position_mode"]) delete researchView.filters[key];
      clearInstrumentCosts();
      researchView.runError = "";
      resetMarket();
      updateResearchReportStatus();
      rememberConversation();
    };
  }
  source.onchange = () => {
    researchView.filters.catalog = source.value;
    delete researchView.filters.pair;
    clearInstrumentCosts();
    search.value = "";
    load();
    updateResearchReportStatus();
    rememberConversation();
  };
  search.oninput = populate;
  refresh.onclick = () => load(true);
  resetMarket();
  return { resetMarket, showInstrument, focusMarket() {
    const selected = buttons.find((button) => button.getAttribute("aria-pressed") === "true");
    selected.focus();
  } };
}

function renderResearch() {
  const filters = researchView.filters;
  const ticket = view.ticket;
  const setting = (key, label, attributes) => field(label,
    `<input name="${key}" required ${attributes} value="${esc(filters[key])}">`);
  app.innerHTML = `${pageHead("对话回测", "在左边生成策略，在右边填写参数并启动回测。")}
    <ol class="research-steps" aria-label="使用步骤">
      <li><b>在左边生成策略</b><span>描述你想怎样买入、卖出和管理仓位。</span></li>
      <li><b>在右边执行回测</b><span>选择市场、品种和基础周期，填写日期、资金与费用，再开始回测。</span></li>
    </ol>
    <div class="research-layout">
      <section class="panel research-chat" aria-label="策略对话">
        <header class="research-chat-guide">
          <div class="research-chat-title">
            <h2>策略对话</h2>
            <button class="button small secondary" type="button" id="research-new">清空对话</button>
          </div>
          <p>这里用来生成策略规则，支持 MACD、布林带、ATR、成交量和多周期确认。基础周期和其他回测参数仍由你在右侧选择。</p>
        </header>
        <div id="research-log" class="research-log" role="log" aria-label="对话和回测结果"></div>
        <form class="research-composer" id="research-form">
          ${field("交易想法", '<textarea id="research-idea" name="idea" required maxlength="2400" rows="3" placeholder="描述进场、离场、仓位或想验证的策略。"></textarea>')}
          <div class="notice error research-next" id="research-next" hidden>
            <p role="status"><b>策略已生成。</b> 请到右侧填写回测参数，然后点击「开始回测」。</p>
            <button class="button small secondary" id="research-go-settings" type="button">去填写参数</button>
          </div>
          <p id="research-notice" hidden role="alert"></p>
          <div class="actions">
            <button type="submit" class="button primary" id="research-send">发送</button>
            <span id="research-progress" class="form-foot" role="status" hidden>正在整理交易规则。</span>
          </div>
        </form>
      </section>
      <aside class="research-sidebar" aria-label="回测和接口设置">
        <section class="panel research-settings-panel">
          <div class="panel-title"><h2>回测设置</h2></div>
          <form class="form-stack" id="research-filters" autocomplete="off">
            <div class="research-market-picker">
              <span id="research-market-label">交易市场</span>
              <div class="research-market-buttons" role="group" aria-labelledby="research-market-label">
                ${Object.entries(researchMarkets).map(([value, market]) => `<button class="button small"
                  type="button" aria-pressed="false" data-research-market="${value}">${market.label}</button>`).join("")}
              </div>
            </div>
            ${field('<span id="research-source-label">合约类型</span>', '<select id="research-source"></select>', "research-source-field")}
            ${field("搜索品种", '<input id="research-pair-search" type="search" spellcheck="false">')}
            ${field("交易品种", '<select name="pair" required disabled><option value="">正在加载 OKX 品种…</option></select>')}
            <div class="actions"><span id="research-pair-status" class="form-foot" role="status"></span>
              <button class="button small subtle" type="button" id="research-pair-refresh">刷新品种</button></div>
            <div class="research-market-info" id="research-market-info" role="status"></div>
            <fieldset class="form-stack research-backtest-fields" id="research-backtest-fields" aria-label="回测参数">
              <div class="fields two" data-market-fields="margin futures tradfi options" hidden>
                ${field("交易方向", '<select name="direction" required><option value="">请选择</option><option value="long">只做多 / 买入开仓</option><option value="short">只做空 / 卖出开仓</option><option value="both">双向择一持仓</option></select>')}
                ${field("保证金模式", '<select name="margin_mode" required><option value="">请选择</option><option value="cross">全仓</option><option value="isolated">逐仓</option></select>')}
                <p class="form-foot wide">双向择一持仓时，买入规则开多或平空，卖出规则开空或平多。</p>
              </div>
              <div data-market-fields="margin futures tradfi" hidden>
                ${setting("leverage", "杠杆倍数", 'type="number" min="1" step="any" placeholder="例如 3"')}
              </div>
              <div data-market-fields="futures tradfi" hidden>
                ${field("持仓模式", '<select name="position_mode" required><option value="">请选择</option><option value="net">单向持仓</option><option value="hedge">双向持仓（可同时持有多空）</option></select>')}
              </div>
              <div data-market-fields="margin" hidden>
                ${setting("borrow_pct", "年化借贷利率 %", 'type="number" min="0" max="1000" step="any" placeholder="按预期借贷成本填写"')}
                <p class="form-foot">做多借计价币，做空借标的币。回测按整点计息。</p>
              </div>
              <div data-market-fields="options" hidden>
                ${field("行权费率 %", `<input name="exercise_fee_pct" value="${esc(filters.exercise_fee_pct)}"
                  type="number" min="0" max="0.02" step="any" placeholder="默认 0.02">`)}
                <p class="form-foot">回测单腿期权。日到期期权免行权费时填 0。</p>
              </div>
              ${field("基础 K 线周期", `<select name="bar" required aria-describedby="research-period-notice">${selectOptions({ "": "请选择", ...view.data.bars }, filters.bar || "")}</select>`)}
              <p class="form-foot" id="research-current"></p>
              <p class="form-foot" id="research-period-notice" role="status" hidden></p>
              <details class="execution-settings" id="research-dates" open>
                <summary>日期、资金和费用</summary>
                <div class="form-stack">
                  <div class="fields two">
                    ${setting("start", "开始日期", 'type="date"')}
                    ${setting("end", "结束日期", 'type="date"')}
                  </div>
                  ${setting("initial", '<span id="research-capital-label">初始资金 · 计价币</span>', 'type="number" min="0.01" max="10000000000" step="any" placeholder="10000"')}
                  <div class="fields two">
                    ${setting("fee_pct", "手续费 %", 'type="number" min="0" max="10" step="any" placeholder="0.10"')}
                    ${setting("slip_pct", "滑点 %", 'type="number" min="0" max="10" step="any" placeholder="0.05"')}
                  </div>
                </div>
              </details>
              <p class="form-foot">更换品种、市场或交易方向后，请重新填写资金和成本。手续费和滑点可填 0。</p>
            </fieldset>
            <p id="research-run-notice" hidden role="alert"></p>
            <div class="actions"><button class="button primary" type="submit" id="research-run">开始回测</button>
              <button class="button subtle" type="button" id="research-clear-settings">清空设置</button></div>
          </form>
        </section>
        <details class="panel research-api" id="research-api"${researchView.connection?.configured ? "" : " open"}>
          <summary>AI 接口设置 <small id="research-connection">正在读取设置</small></summary>
          <div class="form-stack research-provider">
            ${field("连接方式", `<select id="research-provider">${selectOptions({chatgpt: "ChatGPT 订阅", api: "OpenAI API Key"}, researchView.provider)}</select>`)}
            <div class="form-stack" id="research-chatgpt">
              <p id="research-chatgpt-status" class="form-foot" role="status">正在读取登录状态</p>
              <div class="actions"><button class="button secondary" id="research-chatgpt-login" type="button">使用 ChatGPT 登录</button>
              <a class="link" href="https://chatgpt.com/settings/usage" target="_blank" rel="noreferrer">查看用量</a></div>
            </div>
          </div>
          <form id="research-connect" class="form-stack" autocomplete="off" hidden>
            ${field("OpenAI API Key", '<input type="password" name="key" maxlength="512" autocomplete="new-password" placeholder="填写 OpenAI API Key">')}
            ${field("模型", `<input name="model" maxlength="120" spellcheck="false" value="${esc(researchView.connection?.model)}" placeholder="使用默认模型">`)}
            <p class="form-foot">密钥保存在本机钥匙串。<a class="link" href="https://platform.openai.com/api-keys" target="_blank" rel="noreferrer">创建 OpenAI API Key ↗</a></p>
            <p id="research-connect-notice" hidden role="status"></p>
            <div class="actions"><button type="submit" class="button secondary">保存接口设置</button></div>
          </form>
        </details>
      </aside>
    </div><div id="research-result-panel" class="research-report-panel" hidden></div>`;
  const filtersForm = document.querySelector("#research-filters");
  const { resetMarket, focusMarket, showInstrument } = bindResearchMarkets(filtersForm, ticket);
  document.querySelector("#research-clear-settings").onclick = () => {
    if (researchView.running) return;
    researchView.filters = {};
    researchView.runError = "";
    resetMarket();
    rememberConversation();
    focusMarket();
  };
  document.querySelector("#research-go-settings").onclick = focusMarket;
  filtersForm.onsubmit = (event) => {
    event.preventDefault();
    startResearchBacktest();
  };
  filtersForm.addEventListener("invalid", (event) => {
    const section = event.target.closest("details");
    if (section) section.open = true;
  }, true);
  filtersForm.oninput = (event) => {
    const { name, value } = event.target;
    if (!name || researchView.running) return;
    if (["pair", "direction"].includes(name) && (researchView.filters[name] ?? "") !== value) {
      clearInstrumentCosts();
    }
    researchView.filters[name] = value;
    if (name === "pair") showInstrument();
    if (name === "bar") researchView.runError = "";
    if (["position_mode", "bar", "pair", "direction"].includes(name)) updateResearchControls();
    updateResearchReportStatus();
    rememberConversation();
  };
  const idea = document.querySelector("#research-idea");
  idea.oninput = () => {
    researchView.draft = idea.value;
    document.querySelector("#research-new").disabled = !researchView.messages.length && !idea.value;
  };
  document.querySelector("#research-new").onclick = () => {
    researchView.messages = [];
    researchView.draft = "";
    researchView.strategyDraft = null;
    researchView.error = "";
    researchView.runError = "";
    rememberConversation();
    paintResearch();
    idea.focus();
  };
  document.querySelector("#research-form").onsubmit = (event) => {
    event.preventDefault();
    sendResearch();
  };
  const connectForm = document.querySelector("#research-connect");
  const connectNotice = document.querySelector("#research-connect-notice");
  const statusText = document.querySelector("#research-connection");
  const provider = document.querySelector("#research-provider");
  const chatgpt = document.querySelector("#research-chatgpt");
  const chatgptStatus = document.querySelector("#research-chatgpt-status");
  const login = document.querySelector("#research-chatgpt-login");
  let session = null;
  const applyProvider = () => {
    const useChatGPT = provider.value === "chatgpt";
    chatgpt.hidden = !useChatGPT;
    connectForm.hidden = useChatGPT;
    statusText.textContent = useChatGPT ? (session?.connected ? "使用 ChatGPT 订阅额度" : "待登录")
      : (researchView.connection?.configured ? "凭证已配置" : "待配置");
  };
  provider.onchange = () => {
    researchView.provider = provider.value;
    rememberConversation();
    applyProvider();
  };
  applyProvider();
  api("/api/research/chatgpt").then((value) => {
    if (ticket !== view.ticket) return;
    session = value;
    chatgptStatus.textContent = value.message || (value.connected
      ? `已连接 ${value.email || "ChatGPT"}` : "授权后使用 ChatGPT 订阅额度生成策略。");
    if (value.connected) login.textContent = "重新授权";
    applyProvider();
  }).catch((error) => { chatgptStatus.textContent = error.message; });
  login.onclick = () => {
    busy(login, "正在打开登录…", async () => {
      try {
        const result = await api("/api/research/chatgpt/login", {});
        location.assign(result.url);
      } catch (error) {
        chatgptStatus.textContent = error.message;
      }
    });
  };
  const applySettings = (settings) => {
    researchView.connection = settings;
    if (ticket !== view.ticket) return;
    connectForm.elements.model.value = settings.model;
    applyProvider();
    if (settings.configured) connectForm.elements.key.placeholder = "留空沿用已保存密钥";
    if (settings.message) setNotice(connectNotice, settings.message, "error");
  };
  connectForm.onsubmit = (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(connectForm));
    setNotice(connectNotice);
    busy(connectForm.querySelector("button"), "正在保存…", async () => {
      try {
        applySettings(await api("/api/research/settings", values));
        connectForm.elements.key.value = "";
        setNotice(connectNotice, "设置已保存，可以开始对话。", "ok");
        if (ticket === view.ticket) {
          researchView.error = "";
          paintResearch();
        }
      } catch (error) {
        setNotice(connectNotice, error.message, "error");
      }
    });
  };
  api("/api/research/settings").then(applySettings).catch((error) => {
    if (ticket === view.ticket) setNotice(connectNotice, error.message, "error");
  });
  paintResearch(true);
}

async function sendResearch() {
  const state = researchView;
  const idea = state.draft.trim();
  if (!idea || state.pending || state.running) return;
  state.pending = idea;
  state.error = "";
  paintResearch(true);
  try {
    const response = await api("/api/research/chat", {
      idea, provider: state.provider, strategy: state.strategyDraft?.strategy,
      history: state.messages.filter((message) => !message.report).slice(-8)
        .map(({ role, content }) => ({ role, content: content.slice(0, 1500) })),
    });
    if (response.draft) state.strategyDraft = response.draft;
    state.messages.push({ role: "user", content: idea }, {
      role: "assistant", content: response.reply, assumptions: response.assumptions,
      strategyDraft: response.draft,
    });
    state.messages = state.messages.slice(-32);
    state.draft = "";
    rememberConversation();
  } catch (error) {
    state.error = error.message;
  } finally {
    state.pending = "";
    paintResearch(true);
    if (view.page === "research" && state.error && !state.connection?.configured) {
      document.querySelector("#research-api").open = true;
    }
  }
}

async function startResearchBacktest() {
  const state = researchView;
  if (!state.strategyDraft || state.pending || state.running) return;
  const previous = state.messages.slice().reverse().find((message) => message.version)?.version;
  state.running = true;
  state.runError = "";
  paintResearch();
  try {
    const response = await api("/api/research/backtest", {
      strategy: state.strategyDraft.strategy, settings: state.filters, version: previous?.id,
    });
    if (!response.version.strategy.market && !versionById(response.version.id)) view.data.versions.unshift(response.version);
    state.messages.push({ role: "assistant", content: "回测完成", ...response });
    state.messages = state.messages.slice(-32);
    rememberConversation();
  } catch (error) {
    state.runError = error.message;
  } finally {
    state.running = false;
    paintResearch();
    if (view.page === "research" && !state.runError) {
      document.querySelector("#research-result-panel").scrollIntoView({ block: "start", behavior: "smooth" });
    }
  }
}

"use strict";

const app = document.querySelector("#app");
const modal = document.querySelector("#modal");
const connection = document.querySelector("#connection");
const toastNode = document.querySelector("#toast");
const pages = ["home", "research", "studio", "backtest", "portfolio", "demo", "live"];
const operators = { cross_up: "上穿", cross_down: "下穿", gt: "高于", lt: "低于" };
const kinds = { EMA: "EMA", SMA: "SMA", RSI: "RSI", close: "收盘价", constant: "固定数值" };
const limitLabels = { max_order: "单笔下单金额上限", max_position: "最大仓位", daily_loss: "日内亏损上限" };
const demoLimits = { max_order: "100", max_position: "300", daily_loss: "50" };
const dayMs = 86_400_000;
const shanghaiOffset = 8 * 3_600_000;
const dateTime = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit",
});
const formatters = new Map();
const view = {
  data: null, page: null, editor: null, result: null, backtest: null, charts: [],
  trade: {}, poll: null, ticket: 0, toast: null, selection: null, lastStudioHash: null,
  comparisonChart: null,
};

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[character]);
}

function num(value, digits = 2) {
  if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) return "—";
  if (!formatters.has(digits)) formatters.set(digits, new Intl.NumberFormat("en-US", { maximumFractionDigits: digits }));
  return formatters.get(digits).format(Number(value));
}

function stamp(value) {
  return value ? dateTime.format(new Date(value)) : "—";
}

function signed(value, digits = 2) {
  return `${value > 0 ? "+" : ""}${num(value, digits)}`;
}

function stableJSON(value) {
  return JSON.stringify(value, (_key, item) => item && typeof item === "object" && !Array.isArray(item)
    ? Object.fromEntries(Object.keys(item).sort().map((key) => [key, item[key]]))
    : item);
}

function numericInput(value, fallback = null) {
  if (value === undefined || value === null || String(value).trim() === "") return fallback;
  return Number.isFinite(Number(value)) ? Number(value) : null;
}

function sideLabel(side) {
  return side === "buy" ? "买入" : "卖出";
}

function reportCurrency(report) {
  return report.settings.currency || report.version.strategy.pair.split("-")[1];
}

function marketReportSummary(settings, metrics) {
  const market = { margin: "现货杠杆", futures: "合约", tradfi: "TradFi", options: "期权" }[settings.market];
  const kind = { SWAP: "永续", FUTURES: "交割", XPERP: "X-Perps" }[settings.catalog];
  const direction = { long: "只做多", short: "只做空", both: "双向择一" }[settings.direction];
  const labels = [market, kind, settings.margin_mode === "cross" ? "全仓" : "逐仓",
    settings.position_mode === "hedge" && settings.direction === "both" ? "双向持仓" : direction];
  if (settings.market !== "options") labels.push(`${num(settings.leverage)}×`);
  const costs = [`模拟强平 ${num(metrics.liquidations, 0)} 次`];
  if (settings.funding_source) costs.push(`净资金费 ${signed(metrics.funding, 8)} ${settings.currency}`);
  if (settings.market === "margin") {
    costs.push(`借贷利息 ${num(metrics.borrow_interest, 8)} ${settings.currency} · 年化 ${num(settings.borrow_pct)}%`);
  }
  return `<p class="form-foot">${esc(labels.filter(Boolean).join(" · "))}</p>
    <p class="form-foot">${esc(costs.join(" · "))}</p>`;
}

function option(value, label, selected) {
  return `<option value="${esc(value)}"${String(value) === String(selected) ? " selected" : ""}>${esc(label)}</option>`;
}

function selectOptions(labels, selected) {
  return Object.entries(labels).map(([value, label]) => option(value, label, selected)).join("");
}

function versionById(id) {
  return view.data.versions.find((version) => version.id === id);
}

function versionOptions(id) {
  return view.data.versions.map((version) => option(
    version.id, `${version.strategy.name} · v${version.revision} · ${version.strategy.pair}`, id,
  )).join("");
}

function urlFor(page, version) {
  return `#${page}${version ? `?version=${encodeURIComponent(version)}` : ""}`;
}

function pageHead(title, subtitle, actions = "") {
  return `<header class="page-head"><div><h1>${title}</h1><p>${subtitle}</p></div>${actions}</header>`;
}

function go(page, version) {
  const hash = urlFor(page, version);
  if (location.hash === hash) render();
  else location.hash = hash;
}

function setNotice(node, message = "", type = "") {
  node.hidden = !message;
  node.textContent = message;
  node.className = `notice ${type}`;
}

function toast(message) {
  clearTimeout(view.toast);
  toastNode.hidden = false;
  toastNode.textContent = message;
  view.toast = setTimeout(() => { toastNode.hidden = true; }, 3600);
}

function setConnection(online) {
  connection.className = `connection ${online ? "online" : "offline"}`;
  connection.querySelector("span:last-child").textContent = online ? "本机服务在线" : "本机服务未连接";
}

async function api(path, body) {
  let response;
  try {
    response = await fetch(path, body === undefined ? {} : {
      method: "POST", headers: { "Content-Type": "application/json", "X-Workbench-Request": "1" },
      body: JSON.stringify(body),
    });
    setConnection(true);
  } catch {
    setConnection(false);
    throw new Error("本机服务未连接。请检查启动终端，并重新打开页面。");
  }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "操作失败，请刷新后重试。");
  return data;
}

async function busy(button, pending, operation) {
  if (!button || button.disabled) return;
  const text = button.textContent;
  button.disabled = true;
  button.textContent = pending;
  try {
    await operation();
  } finally {
    button.disabled = false;
    button.textContent = text;
  }
}

function destroyCharts() {
  view.charts.forEach((chart) => chart.destroy());
  view.charts = [];
}

function renderHome() {
  const entries = [
    ["studio", "策略工作台", "组合指标、买卖条件与仓位，保存可复用的版本。", "搭建策略"],
    ["backtest", "历史回测", "用历史 K 线核对每笔成交及触发条件。", "开始回测"],
    ["demo", "OKX 模拟盘", "连接 OKX 模拟账户，观察信号与成交。", "连接模拟盘"],
    ["live", "实盘交易", "确认策略版本与风控限额，管理机器人委托。", "查看实盘"],
  ];
  const sample = view.data.sample;
  const candles = sample.chart;
  const last = candles[candles.length - 1][4];
  app.innerHTML = `
    <section class="hero" aria-labelledby="home-title">
      <div><h1 id="home-title">搭建策略，<br><span>用回测验证</span></h1>
        <p>说出交易想法，生成买卖规则，用 OKX 历史行情回测。策略可保存并在工作台继续编辑。</p>
        <div class="actions">
          <a class="button primary" href="#research">对话回测</a>
          <a class="button secondary" href="${urlFor("backtest", sample.version)}">体验历史回测</a>
        </div>
      </div>
      <div class="hero-market">
        <div class="market-head"><div><strong>BTC-USDT</strong><small>1 小时 · 内置样例</small></div>
          <div class="market-last"><strong>${num(last)}</strong><small>样例收盘 · USDT</small></div></div>
        <div class="chart hero-chart"><canvas id="home-chart" role="img" aria-label="BTC-USDT 内置样例 K 线"></canvas></div>
      </div>
    </section>
    <div class="section-title"><h2>交易台入口</h2></div>
    <section class="entry-grid" aria-label="交易台入口">
      ${entries.map(([id, label, detail, action]) => `
        <a class="entry" href="#${id}">
          <span class="entry-icon ${id}" aria-hidden="true"></span>
          <h3>${label}</h3><p>${detail}</p><span class="entry-action">${action}<em aria-hidden="true">→</em></span>
        </a>`).join("")}
    </section>`;
  view.charts.push(new WorkbenchCharts.Candles(document.querySelector("#home-chart"), candles, [], { minimal: true }));
}

function newEditor(version, copy = false, blank = false) {
  const strategy = JSON.parse(JSON.stringify(version.strategy));
  if (copy) strategy.name = `${strategy.name.slice(0, 44)} 副本`;
  if (blank) strategy.name = "";
  view.editor = { strategy, parent: copy || blank ? null : version.id, dirty: copy || blank };
}

function operandText(operand) {
  if (operand.kind === "close") return "收盘价";
  if (operand.kind === "constant") return operand.value || operand.value === 0 ? String(operand.value) : "…";
  return operand.kind + (operand.period || "…");
}

function summarize(strategy) {
  const groupText = (group) => group.rules.map((rule) => (
    `${operandText(rule.left)} ${operators[rule.op]} ${operandText(rule.right)}`
  )).join(group.match === "any" ? " 或 " : " 且 ");
  const stops = [[strategy.stop_gain, "止盈"], [strategy.stop_loss, "止损"]]
    .filter(([value]) => Number(value) > 0).map(([value, label]) => `${label} ${value}%`);
  const pair = String(strategy.pair || "交易对").toUpperCase();
  return `${pair} ${view.data.bars[strategy.bar]}K 线收盘时，${groupText(strategy.buy)}则买入，`
    + `${groupText(strategy.sell)}则卖出，开仓使用可用资金的 ${strategy.size_pct || "…"}%`
    + (stops.length ? `，${stops.join("、")}` : "") + "。";
}

function field(label, control, cls = "") {
  return `<label class="field ${cls}"><span>${label}</span>${control}</label>`;
}

function operandFields(direction, index, side, operand) {
  const variables = side === "right" ? kinds : { EMA: "EMA", SMA: "SMA", RSI: "RSI", close: "收盘价" };
  const prefix = `data-direction="${direction}" data-index="${index}" data-side="${side}"`;
  const indicator = field(side === "left" ? "比较项" : "参照项",
    `<select ${prefix} data-rule="kind">${selectOptions(variables, operand.kind)}</select>`);
  if (operand.kind === "close") return `<div class="operand single">${indicator}</div>`;
  const value = operand.kind === "constant";
  const other = value
    ? field("数值", `<input type="number" ${prefix} data-rule="value" min="0" step="any" required value="${esc(operand.value)}">`)
    : field("周期", `<input type="number" ${prefix} data-rule="period" min="2" max="200" required value="${esc(operand.period)}">`);
  return `<div class="operand">${indicator}${other}</div>`;
}

function conditionBox(direction, group) {
  const title = direction === "buy" ? "买入条件" : "卖出条件";
  return `<section class="group">
    <header class="group-head"><h3 class="${direction === "buy" ? "pos" : "neg"}">${title}</h3>
      <select class="match-select" data-match="${direction}" aria-label="${title}组合">
        ${selectOptions({ all: "全部满足", any: "任一满足" }, group.match)}
      </select>
    </header>
    ${group.rules.map((rule, index) => `<div class="rule">
      ${operandFields(direction, index, "left", rule.left)}
      ${field("关系", `<select data-direction="${direction}" data-index="${index}" data-rule="op">${selectOptions(operators, rule.op)}</select>`)}
      ${operandFields(direction, index, "right", rule.right)}
      <button type="button" class="button small subtle icon-only" data-remove="${direction}" data-index="${index}" aria-label="删除${title}第 ${index + 1} 条"${group.rules.length === 1 ? " disabled" : ""}>×</button>
    </div>`).join("")}
    <div class="actions"><button type="button" class="button small secondary" data-add="${direction}"${group.rules.length === 8 ? " disabled" : ""}>＋ 添加条件</button></div>
  </section>`;
}

function renderStudio() {
  const template = versionById(view.data.sample.version);
  const editor = view.editor;
  const strategy = editor.strategy;
  const version = versionById(editor.parent);
  const isTemplate = version?.template;
  const stopped = !version || editor.dirty;
  const formNumber = (key, label, max, min) => field(label,
    `<input data-setting="${key}" type="number" min="${min}" max="${max}" step="any" required value="${esc(strategy[key])}">`);
  app.innerHTML = `${pageHead("策略工作台", "配置收盘信号和仓位。每次保存都会生成一个可单独选择的版本。",
    '<div class="actions"><button type="button" class="button secondary" id="new-strategy">新建策略</button><button type="button" class="button primary" id="copy-example">复制示例策略</button></div>')}
    <div class="columns studio-layout">
      <aside class="panel" aria-label="策略版本"><div class="panel-title"><h2>已保存版本</h2></div>
        <div class="version-list">
          ${view.data.versions.map((item) => `
            <button class="version-item${item.id === editor.parent ? " selected" : ""}" type="button" data-version="${esc(item.id)}" aria-pressed="${item.id === editor.parent}">
              <b>${esc(item.strategy.name)}</b>
              <small>${esc(item.strategy.pair)} · v${item.revision}${item.template ? " · 内置示例" : ""}</small>
            </button>`).join("")}
        </div>
      </aside>
      <section class="panel">
        <div class="panel-title"><h2>${isTemplate ? "内置双均线示例" : "策略配置"}</h2>
          ${isTemplate ? '<span class="badge">只读示例</span>' : `<span class="badge" id="draft-badge">${editor.dirty ? "未保存的草稿" : `已保存 v${version.revision}`}</span>`}
        </div>
        <form id="studio-form" class="studio-form">
          <fieldset class="studio-fields"${isTemplate ? " disabled" : ""}>
            <div class="fields three">
              ${field("策略名称", `<input data-setting="name" maxlength="48" required placeholder="例如 BTC 趋势策略" value="${esc(strategy.name)}">`)}
              ${field("现货交易对", `<input data-setting="pair" list="pairs" maxlength="33" required value="${esc(strategy.pair)}" spellcheck="false"> <datalist id="pairs"><option value="BTC-USDT"><option value="ETH-USDT"><option value="SOL-USDT"><option value="OKB-USDT"></datalist>`)}
              ${field("K 线周期", `<select data-setting="bar">${selectOptions(view.data.bars, strategy.bar)}</select>`)}
            </div>
            <div>${conditionBox("buy", strategy.buy)}${conditionBox("sell", strategy.sell)}</div>
            <div class="fields three">
              ${formNumber("size_pct", "仓位 · 可用资金 %", 100, 0.01)}
              ${formNumber("stop_gain", "止盈 %", 1000, 0)}
              ${formNumber("stop_loss", "止损 %", 100, 0)}
            </div>
            <p class="form-foot">止盈、止损填 0 即关闭。策略在收盘判断，空仓时寻找买点，持仓时按止损、止盈和卖出条件依次判断。</p>
          </fieldset>
          <div class="summary"><strong>规则复述</strong><span id="strategy-summary">${esc(summarize(strategy))}</span></div>
          <p id="studio-notice" hidden role="alert"></p>
          <div class="actions">
            ${isTemplate ? "" : '<button class="button primary" type="submit" id="save-strategy">保存新版本</button>'}
            ${version && !isTemplate ? '<button type="button" class="button secondary" id="copy-version">复制该版本</button>' : ""}
            <button type="button" class="button secondary version-go" id="studio-backtest"${stopped ? " disabled" : ""}>用此版本回测</button>
            <button type="button" class="button subtle version-go" id="studio-demo"${stopped ? " disabled" : ""}>带入模拟盘</button>
          </div>
        </form>
      </section>
    </div>`;
  const copy = (source, blank = false) => { newEditor(source, !blank, blank); renderStudio(); };
  document.querySelector("#copy-example").onclick = () => copy(template);
  document.querySelector("#new-strategy").onclick = () => copy(template, true);
  document.querySelector("#copy-version")?.addEventListener("click", () => copy(version));
  document.querySelector("#studio-backtest").onclick = () => go("backtest", version.id);
  document.querySelector("#studio-demo").onclick = () => go("demo", version.id);
  app.querySelectorAll("[data-version]").forEach((button) => {
    button.onclick = () => { newEditor(versionById(button.dataset.version)); renderStudio(); };
  });
  const form = document.querySelector("#studio-form");
  const dirty = () => {
    editor.dirty = true;
    document.querySelector("#draft-badge").textContent = "未保存的草稿";
    document.querySelector("#strategy-summary").textContent = summarize(strategy);
    form.querySelectorAll(".version-go").forEach((button) => { button.disabled = true; });
  };
  form.oninput = (event) => {
    const { dataset, value } = event.target;
    if (dataset.setting) strategy[dataset.setting] = value;
    if (dataset.match) strategy[dataset.match].match = value;
    if (dataset.rule) {
      const rule = strategy[dataset.direction].rules[Number(dataset.index)];
      if (dataset.side) {
        const operand = rule[dataset.side];
        if (dataset.rule === "kind") {
          rule[dataset.side] = { kind: value, period: operand.period || 14, value: operand.value ?? 50 };
          dirty();
          renderStudio();
          formFocus(dataset);
          return;
        }
        operand[dataset.rule] = value;
      } else rule.op = value;
    }
    dirty();
  };
  form.onclick = (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.add) {
      strategy[button.dataset.add].rules.push({
        left: { kind: "RSI", period: 14 }, op: "gt", right: { kind: "constant", value: 50 },
      });
    } else if (button.dataset.remove) {
      strategy[button.dataset.remove].rules.splice(Number(button.dataset.index), 1);
    } else return;
    dirty();
    renderStudio();
  };
  form.onsubmit = (event) => {
    event.preventDefault();
    if (isTemplate) return;
    const notice = document.querySelector("#studio-notice");
    setNotice(notice);
    busy(document.querySelector("#save-strategy"), "正在保存…", async () => {
      try {
        const saved = await api("/api/versions", { strategy, parent: editor.parent });
        view.data.versions.unshift(saved);
        if (view.page === "studio" && view.editor === editor) {
          newEditor(saved);
          renderStudio();
        }
        toast(`已保存 ${saved.strategy.name} v${saved.revision}`);
      } catch (error) {
        setNotice(notice, error.message, "error");
      }
    });
  };
}

function formFocus({ direction, index, side }) {
  const rule = Array.from(document.querySelectorAll("[data-rule=kind]")).find((input) => (
    input.dataset.direction === direction && input.dataset.index === index && input.dataset.side === side
  ));
  rule?.focus();
}

function dateRange(versionId, source) {
  if (source === "sample") return [view.data.sample.start, view.data.sample.end];
  const bar = versionById(versionId).strategy.bar;
  const days = Math.min(14, Math.floor(view.data.max_bars * view.data.bar_steps[bar] / dayMs));
  const now = Date.now();
  return [stamp(now - days * dayMs).slice(0, 10), stamp(now - dayMs).slice(0, 10)];
}

function sourceFor(id) {
  const strategy = versionById(id).strategy;
  return strategy.pair === "BTC-USDT" && strategy.bar === "1H" ? "sample" : "okx";
}

function backtestState(id) {
  const source = sourceFor(id);
  const [start, end] = dateRange(id, source);
  return {
    version: id, source, start, end, initial: "10000", fee_pct: "0.10", slip_pct: "0.05",
    model: "ioc", fill_pct: "100", max_order: "", max_position: "", daily_loss: "",
  };
}

function candleCount(config, step) {
  const first = Date.parse(config.start + "T00:00:00+08:00");
  const end = Date.parse(config.end + "T00:00:00+08:00") + dayMs;
  const now = Math.floor((Date.now() + shanghaiOffset) / step) * step - shanghaiOffset;
  const last = config.source === "okx" ? Math.min(end, now) : end;
  return Math.floor((last - first) / step);
}

function reportMatchesSettings(report, config) {
  const { settings, version } = report;
  if (config.version !== version.id) return false;
  if (["start", "end", "source", "model"].some((key) => config[key] !== settings[key])) return false;
  if (["initial", "fee_pct", "slip_pct"].some((key) => numericInput(config[key]) !== numericInput(settings[key]))) return false;
  if (config.model !== "ioc") return true;
  const execution = settings.execution;
  return numericInput(config.fill_pct) === numericInput(execution?.fill_pct, 100)
    && Object.keys(limitLabels).every((key) => numericInput(config[key]) === numericInput(execution?.limits?.[key]));
}

function updateBacktestReportStatus() {
  const notice = document.querySelector("#backtest-report-status");
  if (!notice || !document.querySelector("#backtest-form")) return;
  const message = reportMatchesSettings(view.result, view.backtest) ? "" :
    "当前策略版本或回测设置已修改。下方仍为已保存的报告，重新回测后才会更新。";
  if (notice.textContent !== message) notice.textContent = message;
  notice.hidden = !message;
}

function renderBacktest() {
  const config = view.backtest;
  const dateField = (key, label) => field(label, `<input name="${key}" type="date" required value="${esc(config[key])}">`);
  const numericField = (key, label, min, max) => field(label,
    `<input name="${key}" type="number" min="${min}" max="${max}" step="any" required value="${esc(config[key])}">`);
  app.innerHTML = `${pageHead("历史回测", "选择已保存的策略版本，核对每笔成交是怎样触发的。")}
    <section class="panel" aria-label="回测设置">
      <form class="form-stack" id="backtest-form">
        <div class="fields four">
          ${field("策略版本", `<select name="version">${versionOptions(config.version)}</select>`, "wide")}
          ${field("行情来源", `<select name="source">${selectOptions({ sample: "内置样例 · 离线", okx: "OKX 公开历史行情" }, config.source)}</select>`)}
          ${numericField("initial", '<span id="initial-label">初始资金</span>', 0.01, 1e10)}
          ${dateField("start", "开始日期")}
          ${dateField("end", "结束日期")}
          ${numericField("fee_pct", "手续费 %", 0, 10)}
          ${numericField("slip_pct", "滑点 %", 0, 10)}
        </div>
        <div class="actions spread"><p class="form-foot" id="backtest-source"></p>
          <button type="button" class="button small subtle" id="backtest-dates">用建议日期</button></div>
        <p class="form-foot" id="bar-count" aria-live="polite"></p>
        <details class="execution-settings">
          <summary>成交模拟 <small id="model-label"></small></summary>
          <div class="form-stack">
            ${field("成交方式", `<select name="model">${selectOptions({ ioc: "按限价模拟", open: "按开盘价模拟" }, config.model)}</select>`)}
            <div class="form-stack" id="execution-fields">
              <div class="fields four">
                ${numericField("fill_pct", "可成交比例 %", 0, 100)}
                ${Object.entries(limitLabels).map(([key, label]) => field(label,
                  `<input name="${key}" type="number" min="0.00000001" max="10000000000" step="any" value="${esc(config[key])}" placeholder="留空不限">`)).join("")}
              </div>
              <p class="form-foot">按现货品种的下单规则和保护限价模拟。可成交比例用于测试部分成交，金额按计价币填写。</p>
            </div>
          </div>
        </details>
        <p id="backtest-notice" hidden role="alert"></p>
        <div class="actions"><button class="button primary" id="run-backtest" type="submit">开始回测</button></div>
      </form>
    </section>
    ${backtestHistoryMarkup()}
    <div id="backtest-result">${view.result ? "" : `<p class="empty-panel">运行回测后，这里会显示买卖点、资金曲线和逐笔成交。</p>`}</div>`;
  const form = document.querySelector("#backtest-form");
  const resetDates = () => {
    [config.start, config.end] = dateRange(config.version, config.source);
    form.elements.start.value = config.start;
    form.elements.end.value = config.end;
  };
  const applySource = () => {
    const version = versionById(config.version);
    const sample = config.source === "sample";
    form.elements.source.querySelector('[value="sample"]').disabled = sourceFor(config.version) === "okx";
    document.querySelector("#initial-label").textContent = `初始资金 · ${version.strategy.pair.split("-")[1]}`;
    document.querySelector("#backtest-source").textContent = sample
      ? `内置合成样例覆盖 BTC-USDT 1 小时，${view.data.sample.start} 至 ${view.data.sample.end}。`
      : "OKX 公开行情无需凭证。日期按北京时间选取，最近一根未收盘 K 线会自动排除。";
    form.elements.end.max = sample ? view.data.sample.end : stamp(Date.now()).slice(0, 10);
    form.elements.start.min = form.elements.end.min = sample ? view.data.sample.start : "";
    form.elements.start.max = form.elements.end.max;
    const count = candleCount(config, view.data.bar_steps[version.strategy.bar]);
    const limit = view.data.max_bars;
    const countText = document.querySelector("#bar-count");
    countText.textContent = Number.isFinite(count) && count >= 0
      ? `预计 ${num(count, 0)} 根 K 线 · 单次上限 ${num(limit, 0)} 根${count > limit ? " · 请缩短日期或使用建议日期" : ""}`
      : "请选择有效的开始和结束日期。";
    countText.classList.toggle("neg", count > limit);
    document.querySelector("#model-label").textContent = config.model === "ioc" ? "按限价模拟" : "按开盘价模拟";
    document.querySelector("#execution-fields").hidden = config.model !== "ioc";
    document.querySelectorAll("#execution-fields input").forEach((input) => { input.disabled = config.model !== "ioc"; });
    updateBacktestReportStatus();
    return count;
  };
  applySource();
  document.querySelector("#backtest-dates").onclick = () => {
    resetDates();
    setNotice(document.querySelector("#backtest-notice"));
    applySource();
  };
  form.oninput = (event) => {
    const input = event.target;
    const previousBar = versionById(config.version).strategy.bar;
    config[input.name] = input.value;
    if (input.name === "version" && config.source === "sample" && sourceFor(config.version) === "okx") {
      config.source = "okx";
      form.elements.source.value = "okx";
      resetDates();
    } else if (input.name === "source" || (input.name === "version" && versionById(config.version).strategy.bar !== previousBar)) {
      resetDates();
    }
    setNotice(document.querySelector("#backtest-notice"));
    applySource();
  };
  const loadHistory = backtestHistory();
  form.onsubmit = (event) => {
    event.preventDefault();
    const ticket = view.ticket;
    const notice = document.querySelector("#backtest-notice");
    if (applySource() > view.data.max_bars) {
      setNotice(notice, "所选日期超过单次 K 线上限。请缩短日期，或点击「用建议日期」。", "error");
      return;
    }
    setNotice(notice);
    busy(document.querySelector("#run-backtest"), "正在回测…", async () => {
      try {
        const result = await api("/api/backtest", { ...config });
        if (view.ticket !== ticket) return;
        showBacktest(result);
        loadHistory(result.id);
      } catch (error) {
        setNotice(notice, error.message, "error");
      }
    });
  };
  if (view.result) renderResult(view.result);
}

function showBacktest(result, fillIndex = null) {
  view.result = result;
  view.selection = fillIndex;
  renderResult(result);
  document.querySelector(fillIndex === null ? "#backtest-result" : "#candlestick-panel")
    .scrollIntoView({ behavior: "smooth", block: "start" });
}

async function openSavedBacktest(id) {
  const ticket = view.ticket;
  app.innerHTML = '<p class="empty" role="status">正在打开回测报告…</p>';
  try {
    const report = await api(`/api/backtests/${encodeURIComponent(id)}`);
    if (ticket !== view.ticket) return;
    if (report.version.strategy.market) {
      app.innerHTML = `${pageHead("历史回测", "查看对话回测中保存的报告。")}
        ${backtestHistoryMarkup()}<div id="backtest-result"></div>`;
      backtestHistory();
      showBacktest(report);
      return;
    }
    if (!versionById(report.version.id)) view.data.versions.unshift(report.version);
    const { settings } = report;
    view.backtest = {
      ...backtestState(report.version.id),
      source: settings.source, start: settings.start, end: settings.end, initial: settings.initial,
      fee_pct: settings.fee_pct, slip_pct: settings.slip_pct, model: settings.model,
      fill_pct: settings.execution?.fill_pct ?? 100, ...settings.execution?.limits,
    };
    view.result = report;
    view.selection = null;
    renderBacktest();
    document.querySelector("#backtest-result").scrollIntoView({ block: "start" });
  } catch (error) {
    if (ticket !== view.ticket) return;
    app.innerHTML = '<p class="notice error" role="alert"></p>';
    app.firstChild.textContent = error.message;
  }
}

function backtestHistoryMarkup() {
  return `<details class="panel backtest-history" id="backtest-history">
    <summary><span>回测记录与对比</span> <small id="report-count"></small></summary>
    <p id="report-empty" class="form-foot">正在读取已保存的报告…</p>
    <form id="report-picker" class="form-stack" hidden>
      <div class="fields two">
        ${field("报告 A", '<select name="first" required></select>')}
        ${field("报告 B", '<select name="second" required></select>')}
      </div>
      <div class="actions">
        <button type="submit" class="button primary">比较两份报告</button>
        <button type="button" class="button subtle" data-open-report="first">打开报告 A</button>
        <button type="button" class="button subtle" data-open-report="second">打开报告 B</button>
      </div>
    </form>
    <p id="report-notice" role="status" hidden></p>
    <div id="report-comparison"></div>
  </details>`;
}

function sameMarketWindow(a, b) {
  return a.pair === b.pair && a.bar === b.bar && a.settings.source === b.settings.source
    && a.settings.market === b.settings.market && a.settings.catalog === b.settings.catalog
    && a.settings.first === b.settings.first && a.settings.through === b.settings.through;
}

function backtestHistory() {
  const form = document.querySelector("#report-picker");
  const first = form.elements.first;
  const second = form.elements.second;
  const notice = document.querySelector("#report-notice");
  const empty = document.querySelector("#report-empty");
  const ticket = view.ticket;
  let request = 0;
  const read = (id) => api(`/api/backtests/${encodeURIComponent(id)}`);
  const compareButton = form.querySelector('button[type="submit"]');
  const updateButtons = () => {
    compareButton.disabled = !first.value || !second.value || first.value === second.value;
    form.querySelector('[data-open-report="first"]').disabled = !first.value;
    form.querySelector('[data-open-report="second"]').disabled = !second.value;
  };
  async function load(preferred) {
    const loadId = ++request;
    try {
      const reports = await api("/api/backtests");
      if (view.ticket !== ticket || loadId !== request) return;
      document.querySelector("#report-count").textContent = reports.length ? `${reports.length} 份` : "";
      empty.hidden = reports.length > 0;
      empty.textContent = "回测完成后会自动保存报告。";
      form.hidden = !reports.length;
      if (!reports.length) return;
      const a = reports.find((report) => report.id === (preferred || first.value)) || reports[0];
      const other = reports.filter((report) => report.id !== a.id);
      const b = (!preferred && other.find((report) => report.id === second.value))
        || other.find((report) => sameMarketWindow(a, report)) || other[0];
      for (const [select, id] of [[first, a.id], [second, b?.id]]) {
        select.innerHTML = option("", "请选择回测报告", id || "") + reports.map((report) => option(report.id,
          `${report.name} · ${report.pair} · ${report.settings.start} 至 ${report.settings.end} · ${stamp(report.created)}`, id)).join("");
      }
      updateButtons();
    } catch (error) {
      if (view.ticket === ticket && loadId === request) {
        empty.hidden = true;
        setNotice(notice, error.message, "error");
      }
    }
  }
  form.onchange = updateButtons;
  form.onsubmit = (event) => {
    event.preventDefault();
    const ids = [first.value, second.value];
    setNotice(notice);
    busy(compareButton, "正在比较…", async () => {
      try {
        const [a, b] = await Promise.all(ids.map(read));
        if (view.ticket === ticket) renderComparison(a, b);
      } catch (error) {
        if (view.ticket === ticket) setNotice(notice, error.message, "error");
      }
    }).finally(updateButtons);
  };
  form.onclick = (event) => {
    const button = event.target.closest("[data-open-report]");
    if (!button) return;
    setNotice(notice);
    busy(button, "正在读取…", async () => {
      try {
        const report = await read(form.elements[button.dataset.openReport].value);
        if (view.ticket === ticket) showBacktest(report);
      } catch (error) {
        if (view.ticket === ticket) setNotice(notice, error.message, "error");
      }
    }).finally(updateButtons);
  };
  load();
  return load;
}

function fillDifferences(a, b) {
  const bySignal = new Map();
  for (const [key, report] of [["a", a], ["b", b]]) {
    report.fills.forEach((fill, index) => {
      const id = `${fill.ts}-${fill.side}`;
      if (!bySignal.has(id)) bySignal.set(id, { ts: fill.ts, side: fill.side });
      bySignal.get(id)[key] = { ...fill, index };
    });
  }
  const amount = (fill) => fill ? fill.quantity * fill.price : 0;
  return Array.from(bySignal.values()).filter(({ a, b }) =>
    !a || !b || a.quantity !== b.quantity || a.price !== b.price || a.fee !== b.fee)
    .sort((left, right) => Math.abs(amount(right.a) - amount(right.b)) - Math.abs(amount(left.a) - amount(left.b))
      || left.ts - right.ts);
}

function renderComparison(a, b) {
  view.comparisonChart?.destroy();
  view.comparisonChart = null;
  const node = document.querySelector("#report-comparison");
  const strategyA = a.version.strategy;
  const strategyB = b.version.strategy;
  const windowMatches = sameMarketWindow({ ...strategyA, settings: a.settings }, { ...strategyB, settings: b.settings });
  const fillsComparable = strategyA.pair === strategyB.pair && strategyA.bar === strategyB.bar
    && a.settings.market === b.settings.market && a.settings.catalog === b.settings.catalog;
  const modelMatches = a.provenance?.engine_version === b.provenance?.engine_version && [
    "initial", "fee_pct", "slip_pct", "model", "execution", "leverage", "margin_mode", "position_mode",
    "borrow_pct", "exercise_fee_pct", "direction", "signal_model", "execution_model"]
    .every((key) => stableJSON(a.settings[key]) === stableJSON(b.settings[key]));
  const inputA = a.provenance?.input_sha256;
  const inputB = b.provenance?.input_sha256;
  const dataA = a.provenance?.data_sha256;
  const dataB = b.provenance?.data_sha256;
  const comparisonBasis = dataA && dataB
    ? dataA === dataB ? "两份报告保存的市场数据及规则一致。"
      : "两份报告保存的市场输入不同，可能涉及行情、取数范围或品种规则。"
    : inputA && inputB
      ? (inputA === inputB ? "两份报告的输入指纹一致。"
        : "两份报告的输入指纹不同。指纹包含策略、设置和保存的数据，仅凭指纹无法判断行情是否不同。")
    : "至少一份报告没有输入指纹，无法确认两次回测使用的输入是否完全一致。";
  const metrics = [
    ["总收益", (report) => `${signed(report.metrics.return_pct)}%`],
    ["最大回撤", (report) => `${num(report.metrics.drawdown_pct)}%`],
    ["成交笔数", (report) => num(report.metrics.trades, 0)],
    ["累计手续费", (report) => `${num(report.metrics.fees, 6)} ${reportCurrency(report)}`],
    ["期末权益", (report) => `${num(report.metrics.final)} ${reportCurrency(report)}`],
  ];
  const label = (report, letter) => {
    const { strategy, revision } = report.version;
    return `<b>${letter} · ${esc(strategy.name)} v${revision}</b>
      <small>${esc(strategy.pair)} · ${esc(view.data.bars[strategy.bar])} · ${esc(report.settings.start)} 至 ${esc(report.settings.end)}</small>
      <small>${report.settings.source === "sample" ? "内置样例" : "OKX 行情"} · ${report.settings.model === "ioc" ? "限价模拟" : "开盘价模拟"}</small>
      ${report.provenance?.data_sha256 ? `<small class="mono" title="${esc(report.provenance.data_sha256)}">数据指纹 ${esc(report.provenance.data_sha256.slice(0, 12))}</small>` : ""}
      ${report.provenance?.input_sha256 ? `<small class="mono" title="${esc(report.provenance.input_sha256)}">输入指纹 ${esc(report.provenance.input_sha256.slice(0, 12))}</small>` : ""}`;
  };
  const diff = fillsComparable ? fillDifferences(a, b) : [];
  const fillCell = (fill, key) => fill
    ? `<button type="button" class="table-action" data-report="${key}" data-index="${fill.index}"
        aria-label="定位报告 ${key.toUpperCase()} 的 ${stamp(fill.ts)} ${sideLabel(fill.side)}成交">${num(fill.quantity, 10)} @ ${num(fill.price, 10)}</button>
      <div class="form-foot">${esc(fill.rules.join("、"))}</div>` : "—";
  node.innerHTML = `<p class="form-foot compare-note">${windowMatches
    ? (modelMatches ? "两份报告使用同一行情区间，资金、成交和指标计算设置相同。" : "两份报告使用同一行情区间，资金、成交或指标计算设置有差异。")
    : "行情来源、交易对、周期或实际 K 线区间有差异。"} ${comparisonBasis}</p>
    <div class="table-wrap"><table class="comparison-table">
      <thead><tr><th scope="col">指标</th><th scope="col">${label(a, "A")}</th><th scope="col">${label(b, "B")}</th></tr></thead>
      <tbody>${metrics.map(([name, format]) =>
        `<tr><th scope="row">${name}</th><td>${esc(format(a))}</td><td>${esc(format(b))}</td></tr>`).join("")}</tbody>
    </table></div>
    ${windowMatches ? '<div class="chart compare-curve"><canvas id="compare-chart" role="img" aria-label="两份报告的累计收益率曲线"></canvas></div><div class="chart-legend"><span class="report-a">报告 A</span><span class="report-b">报告 B</span><span class="quiet">累计收益率 %</span></div>' : ""}
    ${fillsComparable ? `<div class="compare-fills">
      <h3>成交差异</h3>
      ${diff.length ? `<p class="form-foot">共 ${diff.length} 笔差异，按成交金额差显示前 ${Math.min(diff.length, 30)} 笔。点击成交可在 K 线图上定位。</p>
      <div class="table-wrap"><table><thead><tr><th>时间</th><th>方向</th><th>报告 A</th><th>报告 B</th></tr></thead>
      <tbody>${diff.slice(0, 30).map((entry) => `<tr><td class="nowrap">${stamp(entry.ts)}</td><td>${sideLabel(entry.side)}</td>
        <td>${fillCell(entry.a, "a")}</td><td>${fillCell(entry.b, "b")}</td></tr>`).join("")}</tbody></table></div>`
        : '<p class="form-foot">两份报告的成交时间、方向、价格、数量和手续费一致。</p>'}
    </div>` : ""}`;
  node.onclick = (event) => {
    const button = event.target.closest("[data-report]");
    if (button) showBacktest(button.dataset.report === "a" ? a : b, Number(button.dataset.index));
  };
  if (windowMatches) {
    const returns = (report) => report.curve.map(([time, equity]) => [time, (equity / report.settings.initial - 1) * 100]);
    view.comparisonChart = new WorkbenchCharts.Equity(document.querySelector("#compare-chart"), returns(a), returns(b));
  }
}

function replayDetails(result, source) {
  const { version, settings, provenance } = result;
  const strategy = `${version.strategy.name} · v${version.revision}`;
  const range = [settings.first, settings.through].every((value) => Number.isFinite(value))
    ? `${stamp(settings.first)} 至 ${stamp(settings.through)}`
    : `${settings.start} 至 ${settings.end}`;
  return `<section class="panel report-provenance" aria-labelledby="report-provenance-title">
    <div class="panel-title">
      <h2 id="report-provenance-title">回测依据与复算</h2>
      <span class="badge ${provenance ? "demo" : ""}">${provenance ? "已保存输入" : "历史报告"}</span>
    </div>
    <dl class="report-provenance-facts">
      <div><dt>策略版本</dt><dd>${esc(strategy)} · <span class="mono" title="${esc(version.id)}">${esc(version.id.slice(0, 12))}</span></dd></div>
      <div><dt>数据来源</dt><dd>${esc(source)}</dd></div>
      <div><dt>实际覆盖时间</dt><dd>${esc(range)}</dd></div>
      ${provenance ? `<div><dt>回测取数时点</dt><dd>${stamp(provenance.as_of)}</dd></div>` : ""}
    </dl>
    ${provenance ? `<details class="report-provenance-details">
      <summary>查看数据量和校验指纹</summary>
      <dl class="report-provenance-facts">
        <div><dt>计算引擎</dt><dd>${esc(provenance.engine_version)}</dd></div>
        ${provenance.data_sha256 ? `<div><dt>数据指纹</dt><dd class="mono">${esc(provenance.data_sha256)}</dd></div>` : ""}
        <div><dt>输入指纹</dt><dd class="mono">${esc(provenance.input_sha256)}</dd></div>
        <div><dt>结果指纹</dt><dd class="mono">${esc(provenance.result_sha256)}</dd></div>
      </dl>
      ${provenance.series?.length ? `<ul class="report-series">${provenance.series.map(({ label, count }) =>
        `<li>${esc(label)} <b>${num(count, 0)} 条</b></li>`).join("")}</ul>` : ""}
    </details>
    <div class="actions"><button type="button" class="button small secondary" id="report-verify">离线复算</button>
      <button type="button" class="button small subtle" id="report-download-bundle">下载回测输入</button></div>
    <p class="form-foot">复算使用本报告保存的策略、设置及数据。</p>
    ${!provenance.strict_market_data && ["options", "tradfi", "futures"].includes(settings.market)
      ? '<p class="notice">这份历史报告使用当时的数据规则。要按当前成交和数据完整性规则检查，请重新回测。</p>' : ""}
    <p id="report-replay-notice" role="status" hidden></p>` :
    '<p class="form-foot">这份报告在启用数据保存之前生成，可以查看原有结果。由于缺少当时的完整输入，无法离线复算。</p>'}
  </section>`;
}

function bindReplayDetails(report) {
  if (!report.provenance) return;
  const endpoint = `/api/backtests/${encodeURIComponent(report.id)}`;
  const verify = document.querySelector("#report-verify");
  const download = document.querySelector("#report-download-bundle");
  const notice = document.querySelector("#report-replay-notice");
  async function run(button, label, operation) {
    const other = button === verify ? download : verify;
    other.disabled = true;
    setNotice(notice);
    try {
      await busy(button, label, operation);
    } catch (error) {
      setNotice(notice, error.message, "error");
    } finally {
      other.disabled = false;
    }
  }
  verify.onclick = () => run(verify, "正在复算…", async () => {
    const response = await api(`${endpoint}/verify`, {});
    if (response.matched) {
      setNotice(notice, "复算完成。结果与保存的报告一致。", "ok");
    } else {
      const expected = response.expected_sha256?.slice(0, 12);
      const actual = response.actual_sha256?.slice(0, 12);
      setNotice(notice, `复算结果与保存的报告有差异。${expected && actual ? ` 原结果 ${expected}，复算结果 ${actual}。` : ""}`, "error");
    }
  });
  download.onclick = () => run(download, "正在读取…", async () => {
    const bundle = await api(`${endpoint}/bundle`);
    const snapshot = { report_id: report.id, version: report.version, provenance: report.provenance, bundle };
    const url = URL.createObjectURL(new Blob([JSON.stringify(snapshot, null, 2)], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `回测输入-${report.version.strategy.pair}-${report.id.slice(0, 8)}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    setNotice(notice, "已开始下载回测输入。", "ok");
  });
}

function renderResult(result) {
  destroyCharts();
  const { version, metrics, settings, candles, curve, fills, exceptions, ledger } = result;
  const quote = reportCurrency(result);
  const built = settings.source === "sample" ? "内置合成样例" : "OKX 公开历史行情";
  const execution = settings.execution;
  const costAssumptions = settings.market ? "" : execution
    ? `按下一根开盘价和 ${num(settings.slip_pct)}% 滑点估算成交价。${settings.model === "ioc" ? `保护限价距开盘价 ${num(execution.buffer_pct)}%。` : ""}数量步长 ${num(execution.lot, 12)}，最小下单量 ${num(execution.minimum, 12)}。`
    : `下一根 K 线按开盘价成交，买入价加、卖出价减 ${num(settings.slip_pct)}% 滑点。`;
  const appliedLimits = Object.entries(execution?.limits || {}).map(([key, value]) =>
    `${limitLabels[key]} ${num(value, 8)} ${quote}`).join(" · ");
  const resultNode = document.querySelector("#backtest-result");
  const stats = [
    ["总收益", `${signed(metrics.return_pct)}%`, metrics.return_pct < 0 ? "neg" : "pos"],
    ["收盘最大回撤", `${num(metrics.drawdown_pct)}%`, ""],
    ...(metrics.intrabar_drawdown_pct == null ? [] : [[
      `盘中回撤估算 · ${settings.risk_resolution_minutes ? `${settings.risk_resolution_minutes} 分钟标记价` : view.data.bars[version.strategy.bar] + "成交价"}`,
      `${num(metrics.intrabar_drawdown_pct)}%`, "",
    ]]),
    ["成交笔数", String(metrics.trades), ""],
    [`期末权益 · ${quote}`, num(metrics.final), ""],
  ];
  resultNode.innerHTML = `<section class="result" aria-labelledby="result-title">
    <div class="section-title"><div><h2 id="result-title">回测结果</h2>
      <div class="form-foot">${esc(version.strategy.name)} · v${version.revision} · ${esc(version.strategy.pair)} · ${esc(view.data.bars[version.strategy.bar])} · ${built}</div>
      <div class="form-foot">${settings.start} 至 ${settings.end} · 初始资金 ${num(settings.initial)} ${esc(quote)}${settings.partial_end ? " · 截至最新已收盘 K 线" : ""}</div></div>
      <div class="actions"><button type="button" class="button secondary" id="open-history">查看回测记录</button>
      ${version.strategy.market ? '<a class="button primary" href="#research">返回对话回测</a>'
        : `<a class="button primary" href="${urlFor("demo", version.id)}">带入模拟盘</a>`}</div></div>
    <p class="notice" id="backtest-report-status" role="status" hidden></p>
    <div class="stats">${stats.map(([label, value, tone]) => `<div class="stat"><small>${esc(label)}</small><strong class="${tone}">${value}</strong></div>`).join("")}</div>
    ${replayDetails(result, built)}
    ${performancePanel(result)}
    ${settings.signal_model === "advanced-closed-bars-v1" ? `<section class="panel">
      <div class="panel-title"><h2>策略条件</h2><p>以下条件在交易周期收盘时检查</p></div>
      <p class="assumptions">${esc(version.summary)}</p>
      ${settings.confirmation_bars?.length ? `<p class="form-foot">确认周期 ${esc(settings.confirmation_bars.map((bar) => view.data.bars[bar] || bar).join("、"))}。只使用当时已收盘的 K 线。</p>` : ""}
    </section>` : ""}
    ${settings.market ? `<section class="panel"><div class="panel-title"><h2>交易模式与成本</h2></div>
      ${marketReportSummary(settings, metrics)}
      <p class="form-foot">${num(metrics.unfilled, 0)} 次未成交 · ${num(metrics.partial, 0)} 次部分成交 · 期末多仓 ${num(metrics.position_long, 8)} ${esc(settings.quantity_unit)}
        · 期末空仓 ${num(metrics.position_short, 8)} ${esc(settings.quantity_unit)}</p>
      ${exceptions?.length ? `<details class="trade-exceptions"><summary>查看部分成交和未成交原因</summary><ul>
        ${exceptions.slice(0, 30).map((item) => `<li>${stamp(item.ts)} · ${sideLabel(item.side)} · ${esc(item.reason)}</li>`).join("")}
      </ul></details>` : ""}</section>` : ""}
    <section class="panel" id="candlestick-panel">
      <div class="panel-title"><h2>买卖点 K 线</h2><div class="chart-tools">
        <button type="button" class="button small subtle" id="chart-prev">前一段</button>
        <button type="button" class="button small subtle" id="chart-next">后一段</button>
        <button type="button" class="button small secondary" id="chart-all">显示全部</button>
      </div></div>
      <div class="chart-meta mono" id="candle-meta"></div>
      <div class="chart chart-wrap"><canvas id="result-chart" role="img" aria-label="带买卖点的 K 线，使用成交明细可键盘定位"></canvas></div>
      <div class="chart-legend"><span class="pos">买入</span><span class="neg">卖出</span><span class="quiet" id="chart-range"></span></div>
      <p id="selected-fill" class="fill-detail" hidden aria-live="polite"></p>
    </section>
    <section class="panel">
      <div class="panel-title"><h2>资金曲线</h2><p>${esc(quote)} · 收盘权益</p></div>
      <div class="chart curve-wrap"><canvas id="curve-chart" role="img" aria-label="按收盘价计值的回测资金曲线"></canvas></div>
    </section>
    ${execution ? `<section class="panel">
      <div class="panel-title"><h2>委托模拟</h2><p>${num(metrics.orders, 0)} 次尝试 · ${num(metrics.trades - metrics.partial, 0)} 次全部成交 · ${num(metrics.partial, 0)} 次部分成交 · ${num(metrics.unfilled, 0)} 次未成交或跳过</p></div>
      ${appliedLimits ? `<p class="form-foot">${esc(appliedLimits)}</p>` : ""}
      ${exceptions?.length ? `<details class="trade-exceptions">
        <summary>查看部分成交、未成交和跳过的明细</summary>
        <div class="table-wrap"><table>
          <thead><tr><th>时间</th><th>方向</th><th class="num">委托数量</th><th class="num">成交数量</th><th>原因</th></tr></thead>
          <tbody>${exceptions.slice(0, 30).map((item) => `<tr>
            <td class="nowrap">${stamp(item.ts)}</td><td>${sideLabel(item.side)}</td><td class="num">${num(item.requested, 12)}</td>
            <td class="num">${num(item.quantity, 12)}</td><td>${esc(item.reason)}</td>
          </tr>`).join("")}</tbody>
        </table></div>
        ${exceptions.length > 30 ? `<p class="form-foot">显示前 30 笔，共 ${num(exceptions.length, 0)} 笔。</p>` : ""}
      </details>` : ""}
    </section>` : ""}
    <section class="panel">
      <div class="panel-title"><h2>成交明细</h2><p>累计手续费 ${num(metrics.fees, 6)} ${esc(quote)}</p></div>
      ${fills.length ? `<div class="table-wrap"><table>
        <thead><tr><th>成交时间</th><th>方向</th><th class="num">成交价</th><th class="num">数量${settings.quantity_unit ? ` · ${esc(settings.quantity_unit)}` : ""}</th><th class="num">手续费</th><th>触发规则</th></tr></thead>
        <tbody>${fills.map((fill, index) => `<tr data-fill-row="${index}">
          <td class="nowrap"><button type="button" class="table-action" data-fill="${index}" aria-label="定位成交 ${stamp(fill.event_ts ?? fill.ts)} ${sideLabel(fill.side)}">${stamp(fill.event_ts ?? fill.ts)}</button></td>
          <td class="${fill.side === "buy" ? "pos" : "neg"}">${esc(fill.action ? `${sideLabel(fill.side)} · ${fill.action}` : sideLabel(fill.side))}</td>
          <td class="num">${num(fill.price, 8)}</td><td class="num">${num(fill.quantity, 8)}</td>
          <td class="num">${fill.fee_currency ? `${num(fill.fee_exact, 10)} ${esc(fill.fee_currency)}` : num(fill.fee, 8)}</td><td>${esc(fill.rules.join("；"))}</td></tr>`).join("")}</tbody>
      </table></div>` : '<p class="empty">这段行情没有成交。可以调整日期、规则或指标周期后重试。</p>'}
      <p class="assumptions">信号按 K 线收盘价判断。${esc(costAssumptions)} 手续费率 ${num(settings.fee_pct)}%。回测起点前使用 ${settings.warmup} 根 K 线预热指标，期末剩余仓位按最后一根${settings.market && settings.market !== "margin" ? "收盘标记价" : "收盘价"}计值。 ${esc((settings.assumptions || []).join(" "))}</p>
    </section>
    ${!settings.market && metrics.cash_final !== undefined ? `<p class="form-foot">期末现金 ${num(metrics.cash_final, 10)} ${esc(quote)}
       · 剩余仓位 ${num(metrics.position, 10)} ${esc(version.strategy.pair.split("-")[0])}</p>` : ""}
    ${ledger ? `<section class="panel"><div class="panel-title"><h2>资金流水</h2>
      <p>结算币种 ${esc(quote)} · 期末现金 ${num(metrics.cash_final, 10)} · 未实现盈亏 ${signed(Number(metrics.unrealized_final), 10)}
      ${Number(metrics.equity_floor_adjustment) ? ` · 权益封底调整 ${num(metrics.equity_floor_adjustment, 10)}` : ""}</p></div>
      ${ledger.length ? `<details class="trade-exceptions"><summary>查看最近 ${Math.min(ledger.length, 100)} 笔流水</summary>
        <div class="table-wrap"><table><thead><tr><th>时间</th><th>项目</th><th>明细</th><th>现金变动</th><th>现金余额</th></tr></thead>
        <tbody>${ledger.slice(-100).map((row) => `<tr><td>${stamp(row.ts)}</td><td>${esc(row.type)}</td>
        <td>${row.rate !== undefined ? `标记价 ${num(row.mark, 8)} · 名义价值 ${num(row.notional, 10)} · 费率 ${num(Number(row.rate) * 100, 8)}%` :
          row.pnl !== undefined ? `价格 ${num(row.price, 8)} · 盈亏 ${signed(Number(row.pnl), 10)} · 手续费 ${num(row.fee, 10)}` : ""}</td>
        <td>${signed(Number(row.amount), 10)}</td><td>${num(row.cash_after, 10)}</td></tr>`).join("")}</tbody>
        </table></div></details><button type="button" class="button small secondary" id="download-ledger">下载完整资金流水</button>` :
        '<p class="empty">该区间未产生资金流水。</p>'}</section>` : ""}
  </section>`;
  updateBacktestReportStatus();
  bindReplayDetails(result);
  bindPerformancePanel(result);
  const downloadLedger = document.querySelector("#download-ledger");
  if (downloadLedger) downloadLedger.onclick = () => {
    const file = new Blob([JSON.stringify({ currency: quote, initial: settings.initial, ledger, metrics }, null, 2)],
      { type: "application/json" });
    const url = URL.createObjectURL(file);
    const link = document.createElement("a");
    link.href = url;
    link.download = `回测资金流水-${version.strategy.pair}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const chart = new WorkbenchCharts.Candles(document.querySelector("#result-chart"), candles, fills, {
    onMeta: (row, from, through) => {
      document.querySelector("#candle-meta").textContent = `${stamp(row[0])}  开 ${num(row[1], 8)}  高 ${num(row[2], 8)}  低 ${num(row[3], 8)}  收 ${num(row[4], 8)}`;
      document.querySelector("#chart-range").textContent = `${stamp(from)} → ${stamp(through)}`;
    },
    onFill: (index, scroll) => selectFill(index, scroll),
  });
  const selectFill = (index, scroll) => {
    const fill = fills[index];
    view.selection = index;
    chart.select(fill.ts, index);
    resultNode.querySelectorAll("[data-fill-row]").forEach((row) => row.classList.toggle("selected", Number(row.dataset.fillRow) === index));
    const detail = document.querySelector("#selected-fill");
    detail.hidden = false;
    detail.innerHTML = `<b>${stamp(fill.event_ts ?? fill.ts)} · ${sideLabel(fill.side)} ${num(fill.quantity, 8)}</b>`
      + ` · 成交 ${num(fill.price, 8)}${settings.market ? "" : ` ${esc(quote)}`}（开盘 ${num(fill.open, 8)}）。`
      + ` 信号时间 ${stamp(fill.signal_ts)}，触发 ${esc(fill.rules.join("；"))}。`;
    if (scroll) document.querySelector("#candlestick-panel").scrollIntoView({ behavior: "smooth", block: "center" });
  };
  resultNode.querySelectorAll("[data-fill-row]").forEach((row) => {
    row.onclick = () => selectFill(Number(row.dataset.fillRow), true);
  });
  document.querySelector("#chart-prev").onclick = () => chart.shift(-1);
  document.querySelector("#chart-next").onclick = () => chart.shift(1);
  document.querySelector("#chart-all").onclick = () => chart.all();
  document.querySelector("#open-history").onclick = () => {
    const history = document.querySelector("#backtest-history");
    history.open = true;
    history.scrollIntoView({ behavior: "smooth", block: "start" });
    history.querySelector("summary").focus({ preventScroll: true });
  };
  view.charts.push(chart, new WorkbenchCharts.Equity(document.querySelector("#curve-chart"), curve));
  if (view.selection !== null && fills[view.selection]) selectFill(view.selection, false);
}

const orderLabels = {
  submitting: "登记待查", accepted: "已受理待查", unknown: "状态待确认", live: "挂单中",
  partially_filled: "部分成交", filled: "完全成交", canceled: "已撤销",
  mmp_canceled: "已撤销", rejected: "已拒绝", no_record: "核实后结束等待", not_sent: "未发送",
};

function tradeOrderTable(orders, blocked) {
  if (!orders.length) return '<p class="empty">当前交易对没有机器人委托。</p>';
  return `<div class="table-wrap"><table>
    <thead><tr><th>最近更新</th><th>方向</th><th>状态</th><th class="num">限价</th><th class="num">数量</th><th>机器人委托 ID</th></tr></thead>
    <tbody>${orders.map((order) => `<tr>
      <td class="nowrap">${stamp(order.updated)}</td><td class="${order.side === "buy" ? "pos" : "neg"}">${sideLabel(order.side)}</td>
      <td><b>${esc(orderLabels[order.state] || order.state)}</b>${order.message ? `<div class="form-foot">${esc(order.message)}</div>` : ""}
        ${order.signal_ts ? `<div class="form-foot">信号 ${stamp(order.signal_ts)} · 执行周期 ${esc(view.data.bars[order.bar] || order.bar)}</div>` : ""}</td>
      <td class="num">${num(order.price, 12)}</td><td class="num">${num(order.quantity, 12)}</td>
      <td><span class="mono">${esc(order.id)}</span>${blocked && !order.settled
        ? `<div><button type="button" class="table-action" data-recover-order="${esc(order.id)}">核实这笔委托</button></div>` : ""}</td></tr>`).join("")}</tbody>
  </table></div>`;
}

function tradeFillTable(fills) {
  if (!fills.length) return '<p class="empty">当前交易对没有机器人逐笔成交。</p>';
  return `<div class="table-wrap"><table>
    <thead><tr><th>成交时间</th><th>方向</th><th class="num">成交价</th><th class="num">数量</th><th class="num">手续费</th><th>触发规则</th></tr></thead>
    <tbody>${fills.map((fill) => `<tr>
      <td class="nowrap">${stamp(fill.ts)}</td><td class="${fill.side === "buy" ? "pos" : "neg"}">${sideLabel(fill.side)}</td>
      <td class="num">${num(fill.price, 12)}</td><td class="num">${num(fill.qty, 12)}</td>
      <td class="num">${num(fill.fee, 12)} ${esc(fill.fee_ccy)}</td><td>${esc(fill.rules.join("；"))}</td>
    </tr>`).join("")}</tbody></table></div>`;
}

function tradeStateMarkup(state) {
  const statuses = {
    idle: state.configured ? "待启动" : "待连接", ready: "运行中", checking: "正在对账",
    blocked: "已拦截新委托", waiting: state.stopped ? "等待委托确认" : "运行中 · 等待处理",
    stopped: "已停止自动交易", stopping: "正在应用暂停或停止", offline: "后台状态无法确认",
  };
  const signal = state.last_signal;
  const position = state.position;
  const loss = state.day_pnl;
  const risk = state.account_risk;
  const emergency = state.emergency?.report;
  return `<div class="panel-title"><h2>运行状态</h2><div class="actions"><span class="badge">
    <i class="dot ${esc(state.status)}"></i>${esc(statuses[state.status] || state.status)}</span>
    ${state.stopped && state.status !== "stopped" ? '<span class="badge amber">已停止自动交易</span>' : ""}
    ${state.paused && !state.stopped ? '<span class="badge amber">已暂停开仓</span>' : ""}</div></div>
    ${state.message ? `<p class="notice ${["blocked", "offline"].includes(state.status) ? "error" : ""}">${esc(state.message)}</p>` : ""}
    ${state.stop_effective_at == null ? "" : `<p class="form-foot">停止请求 ${stamp(state.stop_requested_at)} · 自动交易停止 ${stamp(state.stop_effective_at)}。在途状态请查看委托。</p>`}
    ${position?.below_minimum ? '<p class="notice">剩余模拟仓位低于最小委托量，请在核对后自行处理。</p>' : ""}
    ${emergency?.positions?.length ? `<p class="notice error">${emergency.complete ? "剩余机器人持仓" : "对账中的机器人持仓"} ${emergency.positions.map(row => `${esc(row.pair)} · ${esc(row.qty)} ${esc(row.base)}`).join("；")}。请在核对后自行处理持仓。</p>` : ""}
    ${risk?.latched ? `<p class="notice error">模拟盘 ${esc(risk.quote)} 当日开仓已锁定。最近核算盈亏 ${signed(Number(risk.pnl), 8)}，亏损上限 ${num(risk.limit, 8)}。</p>` : ""}
    <div class="trade-columns">
      <div><small>运行版本</small><b>${state.version ? `${esc(state.name)} · v${state.revision} · ${esc(state.pair)}` : "—"}</b></div>
      <div><small>机器人仓位</small><b>${position ? `${num(position.qty, 12)} ${esc(position.base)}` : "—"}</b></div>
      <div><small>入场均价</small><b>${position && Number(position.qty) > 0 ? `${num(position.entry, 10)} ${esc(position.quote)}` : "—"}</b></div>
      <div><small>上次对账</small><b>${stamp(state.checked)}</b></div>
      ${position && loss ? `<div><small>当前交易对日内盈亏 · ${stamp(loss.day).slice(0, 10)}</small><b class="${Number(loss.amount) < 0 ? "neg" : "pos"}">${signed(Number(loss.amount))} ${esc(position.quote)}</b></div>` : ""}
    </div>
    <div class="summary"><strong>最近一次信号</strong>${signal
      ? `<span class="${signal.side === "buy" ? "pos" : "neg"}">${sideLabel(signal.side)}</span> · ${stamp(signal.ts)} · ${esc(signal.rules.join("；"))}${signal.note ? `<br>${esc(signal.note)}` : ""}`
      : "等待收盘信号。"}</div>`;
}

function renderTrade(mode, selected) {
  const live = mode === "live";
  const name = live ? "实盘" : "模拟盘";
  const state = view.trade[mode];
  const chosen = selected || state?.version || view.data.versions[0].id;
  const defaults = state?.limits || (live ? {} : demoLimits);
  const limitFields = () => Object.entries(limitLabels).map(([key, label]) => field(label,
    `<input name="${key}" type="number" step="any" min="0.00000001" max="10000000000" required value="${esc(defaults[key])}" placeholder="${live ? "填写上限" : ""}">`,
  )).join("");
  const credentialField = (key, label) => field(label,
    `<input name="${key}" type="password" maxlength="256" autocomplete="new-password" spellcheck="false" placeholder="填写 ${label}">`);
  app.innerHTML = `
    <header class="trade-band ${mode}"><div><h1>${live ? "实盘交易" : "OKX 模拟盘"}</h1>
      <p>${live ? "委托会使用真实资金。核对运行版本和限额后，才能确认启动。" : "使用 OKX 模拟交易账户，观察实际 API 的信号、委托和成交。"} </p></div>
      <span class="badge ${mode}"><span class="dot ${live ? "blocked" : "ready"}"></span>${name}环境</span>
    </header>
    <div class="columns trade-layout">
      <section class="panel" aria-labelledby="connect-title">
        <div class="panel-title"><h2 id="connect-title">连接 OKX ${name}</h2><span id="credentials-state" class="badge"></span></div>
        <details class="trade-help"${state?.configured ? "" : " open"}>
          <summary>凭证怎么创建</summary>
          <p>${live ? "在 OKX 实盘账户的 API 管理中创建专用凭证。开通读取和交易权限，关闭提币权限。交易账户使用现货模式并关闭现货借币。" :
            "在 OKX 切换到模拟交易，再从个人中心创建模拟盘 API Key。开通读取和交易权限，关闭提币权限。模拟账户支持现货模式或合约模式下的普通现货交易。现货模式下请关闭现货借币。"} </p>
          <a class="link" href="https://www.okx.com/docs-v5/zh/" target="_blank" rel="noreferrer">OKX API v5 中文文档 ↗</a>
        </details>
        <form id="connect-form" class="form-stack" autocomplete="off">
          ${credentialField("key", "API Key")}
          ${credentialField("secret", "Secret Key")}
          ${credentialField("passphrase", "Passphrase")}
          <p class="form-foot">测试会读取账户配置和余额。通过后将凭证保存到 Mac 钥匙串。</p>
          <p id="connect-notice" hidden role="status"></p>
          <div class="actions"><button type="submit" id="test-connection" class="button secondary">测试连接并保存</button></div>
        </form>
      </section>
      <section class="panel" aria-labelledby="trade-config-title">
        <div class="panel-title"><h2 id="trade-config-title">选择运行版本</h2><span id="trade-unit" class="badge"></span></div>
        <form id="trade-form" class="form-stack">
          ${field("已保存的策略版本", `<select name="version">${versionOptions(chosen)}</select>`)}
          <div id="trade-summary" class="summary"></div>
          <div class="fields three">${limitFields()}</div>
          <p class="form-foot">金额按计价币种填写。${live ? "日内亏损按当前交易对从北京时间零点起算，在处理开仓信号时检查。" : "开仓前按北京时间零点核算同计价币种的机器人合计盈亏，触及日亏上限后当日禁止再次开仓。"} 每个环境同时运行一个现货策略，保存新版本后在这里主动应用。</p>
          <p id="trade-notice" hidden role="alert"></p>
          <div class="actions"><button type="submit" class="button ${live ? "danger" : "primary"}" id="start-trade">${live ? "核对实盘启动" : "启动模拟盘"}</button></div>
        </form>
      </section>
    </div>
    <section class="panel trade-section" aria-label="运行状态">
      <div id="runner-state"></div>
      <div class="actions">
        <button type="button" class="button secondary" id="pause-trade">暂停开仓</button>
        <button type="button" class="button secondary" id="stop-trade">停止自动交易</button>
        <button type="button" class="button subtle" id="cancel-trade">撤销机器人挂单</button>
        <button type="button" class="button subtle" id="sync-trade">立即对账</button>
        ${live ? "" : '<button type="button" class="button danger" id="demo-emergency">紧急停止并撤单</button><button type="button" class="button secondary" id="demo-clear-emergency" hidden>核对并解除紧急停止</button>'}
      </div>
      <p class="form-foot">暂停开仓时继续检查卖出、收盘止盈和止损。停止自动交易会关闭自动开仓和平仓，已提交的委托可能继续成交。若委托状态待确认，可在下方订单中核实交易所记录。</p>
      ${live ? "" : '<p class="form-foot">紧急停止并撤单会处理本机器人的挂单。已成交的持仓会保留，并显示在运行状态中。</p>'}
      <p id="runner-notice" hidden role="status"></p>
    </section>
    ${live ? "" : `<details class="panel trade-exceptions" id="demo-audit">
      <summary>模拟盘风控告警与逐笔对账</summary>
      <p class="form-foot">紧急停止会拦截新委托、撤销本机器人的挂单，并自动核对终态、成交和剩余持仓。剩余持仓由你决定如何处理。</p>
      <button type="button" class="button small secondary" id="demo-audit-refresh">刷新对账记录</button>
      <div id="demo-audit-body" aria-live="polite"></div>
    </details>`}
    <section class="panel"><div class="panel-title"><h2>机器人挂单与委托</h2><p>最近 25 笔</p></div><div id="trade-orders"></div></section>
    <section class="panel"><div class="panel-title"><h2>机器人成交</h2><p>最近 30 笔</p></div><div id="trade-fills"></div></section>`;
  const configForm = document.querySelector("#trade-form");
  const connectForm = document.querySelector("#connect-form");
  const configNotice = document.querySelector("#trade-notice");
  const runnerNotice = document.querySelector("#runner-notice");
  const ticket = view.ticket;
  const relevant = () => ticket === view.ticket;
  let touched = false;
  let polling = false;
  let activeActions = 0;
  let ordersMarkup = "";
  let emergencySending = false;
  let emergencyRevision = 0;

  function updateSummary() {
    const version = versionById(configForm.elements.version.value);
    const quote = version.strategy.pair.split("-")[1];
    document.querySelector("#trade-unit").textContent = `计价币种 ${quote}`;
    document.querySelector("#trade-summary").textContent = version.summary;
  }

  function updateButtons() {
    const current = view.trade[mode];
    const configured = Boolean(current?.configured);
    const started = Boolean(current?.version);
    const unsettled = current?.orders.some((order) => !order.settled);
    const button = document.querySelector("#start-trade");
    button.disabled = !configured || activeActions > 0 || Boolean(current?.emergency?.active);
    if (activeActions === 0) {
      if (current?.stopped) {
        button.textContent = live ? "核对并恢复实盘" : "恢复模拟交易";
      } else {
        button.textContent = live
          ? (started ? "核对实盘运行设置" : "核对实盘启动")
          : (started ? (current.paused ? "应用版本并恢复开仓" : "应用模拟盘版本") : "启动模拟盘");
      }
    }
    document.querySelector("#pause-trade").disabled = !started || current.paused || current.stopped || activeActions > 0;
    document.querySelector("#stop-trade").disabled = !started || current.stopped || activeActions > 0;
    document.querySelector("#cancel-trade").disabled = !started || !unsettled || activeActions > 0 || Boolean(current?.emergency?.active);
    document.querySelector("#sync-trade").disabled = !started || activeActions > 0;
    if (!live) {
      const locked = Boolean(current?.emergency?.active);
      document.querySelector("#demo-emergency").disabled = emergencySending || locked;
      const clear = document.querySelector("#demo-clear-emergency");
      clear.hidden = !locked;
      clear.disabled = activeActions > 0 || !current?.emergency?.report?.complete;
    }
  }

  function applyStatus(current, hydrate = false) {
    view.trade[mode] = current;
    if (!relevant()) return;
    document.querySelector("#credentials-state").textContent = current.configured ? "凭证已保存" : "待测试连接";
    document.querySelector("#runner-state").innerHTML = tradeStateMarkup(current);
    const orders = tradeOrderTable(current.orders, current.status === "blocked");
    if (ordersMarkup !== orders) {
      document.querySelector("#trade-orders").innerHTML = orders;
      ordersMarkup = orders;
    }
    document.querySelector("#trade-fills").innerHTML = tradeFillTable(current.fills);
    if (hydrate && !touched && current.limits) {
      if (!selected) configForm.elements.version.value = current.version;
      Object.keys(limitLabels).forEach((key) => { configForm.elements[key].value = current.limits[key]; });
      updateSummary();
    }
    updateButtons();
  }

  async function poll(hydrate = false) {
    if (polling || activeActions > 0) return;
    polling = true;
    const revision = emergencyRevision;
    try {
      const current = await api(`/api/trade/${mode}`);
      if (!activeActions && revision === emergencyRevision) applyStatus(current, hydrate);
    } catch (error) {
      if (relevant() && !activeActions && revision === emergencyRevision) {
        const previous = view.trade[mode];
        if (previous?.version) applyStatus({ ...previous, status: "offline", message: "暂时无法读取后台状态，以下为最后一次记录。" });
        setNotice(runnerNotice, error.message, "error");
      }
    } finally {
      polling = false;
    }
  }

  function control(button, text, operation) {
    if (button.disabled) return;
    activeActions += 1;
    updateButtons();
    // busy manages this button while updateButtons protects the other controls.
    button.disabled = false;
    return busy(button, text, operation).finally(() => {
      activeActions -= 1;
      if (relevant()) updateButtons();
    });
  }

  updateSummary();
  applyStatus(state || { status: "idle", configured: false, orders: [], fills: [] });
  if (!live) {
    const audit = document.querySelector("#demo-audit");
    const auditBody = document.querySelector("#demo-audit-body");
    const alerts = { emergency: "紧急停止", emergency_cancel: "急停撤单已受理", resumed: "已解除", network: "网络异常", blocked: "对账异常",
      waiting: "等待确认", recovered: "恢复", daily_loss: "日亏限制", limit: "额度限制", exit_dust: "退出零头" };
    const cell = value => `<td>${esc(value ?? "—")}</td>`;
    const table = (title, headers, rows) => `<h3>${title}</h3>${rows.length ? `<div class="table-wrap"><table>
      <thead><tr>${headers.map(h => `<th>${h}</th>`).join("")}</tr></thead>
      <tbody>${rows.map(row => `<tr>${row.map(cell).join("")}</tr>`).join("")}</tbody></table></div>` :
      '<p class="form-foot">暂无记录。</p>'}`;
    async function loadAudit() {
      if (!audit.open || !relevant()) return;
      try {
        const log = await api("/api/trade/demo/audit");
        if (!relevant()) return;
        const pos = log.position_check;
        const risk = log.account_risk;
        const local = pos && `机器人仓位 ${pos.robot_qty} ${pos.base}，该币种机器人合计 ${pos.robot_total}，OKX 模拟户余额 ${pos.account_qty}。`;
        auditBody.innerHTML = `
          ${pos ? `<p class="form-foot">${stamp(pos.checked)} · ${esc(log.pair)} · ${esc(local)}</p>` : ""}
          ${risk ? `<p class="form-foot">${stamp(risk.checked)} · 合计日内盈亏 ${esc(risk.pnl)} ${esc(risk.quote)} · 亏损上限 ${esc(risk.limit)}${risk.latched ? " · 当日已锁定开仓" : ""}</p>` : ""}
          ${log.message ? `<p class="form-foot">${esc(log.message)}</p>` : ""}
          ${table("异常与恢复", ["时间", "类型", "说明"], log.events.map(row => [stamp(row.ts), alerts[row.kind] || row.kind, row.message]))}
          ${table("信号检查", ["收盘时间", "周期", "方向", "规则", "处理"], log.signals.map(row =>
            [stamp(row.ts), view.data.bars[row.bar], sideLabel(row.side), row.rules.join(" · "), row.note]))}
          ${table("信号与委托核对", ["收盘时间", "机器人委托", "OKX 委托", "委托量", "本地成交合计", "OKX 累计成交", "状态"],
            log.orders.map(row => [stamp(row.signal_ts), row.id, row.remote_id || "—", row.requested, row.local_qty, row.exchange_qty,
              `${orderLabels[row.state] || row.state} · ${row.matched == null ? "未取到累计量" : row.matched ? "数量一致" : "数量待核对"}`]))}
          ${table("逐笔成交与持仓", ["成交时间", "OKX 流水号", "机器人委托", "方向", "数量", "价格", "手续费", "成交后机器人持仓"],
            log.fills.map(row => [stamp(row.ts), row.bill, row.order_id, sideLabel(row.side), row.qty, row.price,
              `${row.fee} ${row.fee_ccy}`, row.position_after]))}`;
      } catch (error) {
        if (relevant()) auditBody.textContent = error.message;
      }
    }
    audit.ontoggle = loadAudit;
    document.querySelector("#demo-audit-refresh").onclick = loadAudit;
    document.querySelector("#demo-emergency").onclick = async () => {
      emergencySending = true;
      emergencyRevision += 1;
      updateButtons();
      try {
        const emergency = await api("/api/trade/demo/emergency", {});
        emergencyRevision += 1;
        const previous = view.trade.demo;
        const status = ["idle", "ready", "checking"].includes(previous.status) ? "stopped" : previous.status;
        applyStatus({ ...previous, status, emergency, stopped: true, message: "已拦截新委托，后台正在撤销机器人挂单并核对成交。" });
        setNotice(runnerNotice);
        await loadAudit();
      } catch (error) {
        setNotice(runnerNotice, `停止回执未确认。${error.message}`, "error");
      } finally {
        emergencySending = false;
        if (relevant()) updateButtons();
      }
    };
    const clear = document.querySelector("#demo-clear-emergency");
    clear.onclick = () => control(clear, "正在核对…", async () => {
      try {
        applyStatus(await api("/api/trade/demo/clear-emergency", {}));
        setNotice(runnerNotice, "紧急停止已解除，自动交易仍处于停止状态。", "ok");
        await loadAudit();
      } catch (error) {
        setNotice(runnerNotice, error.message, "error");
      }
    });
  }
  configForm.oninput = () => { touched = true; updateSummary(); };
  connectForm.onsubmit = (event) => {
    event.preventDefault();
    const notice = document.querySelector("#connect-notice");
    setNotice(notice);
    const values = Object.fromEntries(new FormData(connectForm));
    Object.keys(values).forEach((key) => { values[key] = values[key].trim(); });
    control(document.querySelector("#test-connection"), "正在测试…", async () => {
      try {
        await api(`/api/trade/${mode}/connect`, values);
        connectForm.reset();
        const current = await api(`/api/trade/${mode}`);
        applyStatus(current, true);
        setNotice(notice, `OKX ${name}连接通过，可以选择策略版本。`, "ok");
      } catch (error) {
        setNotice(notice, error.message, "error");
      }
    });
  };

  configForm.onsubmit = (event) => {
    event.preventDefault();
    setNotice(configNotice);
    const values = Object.fromEntries(new FormData(configForm));
    control(document.querySelector("#start-trade"), live ? "正在核对…" : "正在启动…", async () => {
      try {
        if (live) {
          const checked = await api("/api/trade/live/confirm", values);
          if (!relevant()) return;
          openLiveReview(checked, async () => {
            const current = await api("/api/trade/live/start", { version: checked.version, ...checked.limits, token: checked.token });
            applyStatus(current);
            toast("已确认实盘设置，正在对账。");
          });
        } else {
          const current = await api("/api/trade/demo/start", values);
          applyStatus(current);
          setNotice(configNotice, "已应用该策略版本，后台将先完成 OKX 对账。", "ok");
        }
      } catch (error) {
        setNotice(configNotice, error.message, "error");
      }
    });
  };

  const pause = document.querySelector("#pause-trade");
  pause.onclick = () => control(pause, "正在暂停…", async () => {
    try {
      applyStatus(await api(`/api/trade/${mode}/pause`, {}));
      setNotice(runnerNotice, "已暂停开仓，卖出信号、止盈和止损仍在运行。", "ok");
    } catch (error) {
      setNotice(runnerNotice, error.message, "error");
    }
  });
  document.querySelector("#stop-trade").onclick = () => {
    openDialog(`<h2 id="modal-title">停止${name}自动交易</h2>
      <p>停止后关闭自动开仓和平仓，继续核对现有委托和持仓。已提交的委托可能继续成交，可使用撤单操作。</p>
      <p id="modal-notice" hidden role="alert"></p>
      <div class="actions"><button type="button" class="button subtle" data-close>返回</button>
      <button type="button" class="button primary" data-apply>确认停止</button></div>`, async () => {
      applyStatus(await api(`/api/trade/${mode}/stop`, {}));
      setNotice(runnerNotice, "已停止自动交易。你可以继续对账、撤单或重新启动策略。", "ok");
    });
  };
  const sync = document.querySelector("#sync-trade");
  sync.onclick = () => control(sync, "正在对账…", async () => {
    try {
      const current = await api(`/api/trade/${mode}/reconcile`, {});
      applyStatus(current);
      setNotice(runnerNotice, current.status === "blocked" ? current.message : "对账已完成。", current.status === "blocked" ? "error" : "ok");
    } catch (error) {
      setNotice(runnerNotice, error.message, "error");
    }
  });
  document.querySelector("#cancel-trade").onclick = () => {
    openDialog(`<h2 id="modal-title">撤销${name}机器人挂单</h2>
      <p>将尝试撤销当前交易对属于此机器人的未成交委托。OKX 确认终态前，委托仍可能成交。</p>
      <p id="modal-notice" hidden role="alert"></p>
      <div class="actions"><button type="button" class="button subtle" data-close>返回</button>
      <button type="button" class="button ${live ? "danger" : "primary"}" data-apply>确认撤销</button></div>`,
    async () => {
      const result = await api(`/api/trade/${mode}/cancel`, {});
      applyStatus(result.status);
      if (result.error) setNotice(runnerNotice, result.error, "error");
      else setNotice(runnerNotice, result.requested ? `已提交 ${result.requested} 笔撤单，请留意 OKX 终态。` : "对账后已没有可撤销的机器人挂单。", "ok");
    });
  };
  document.querySelector("#trade-orders").onclick = (event) => {
    const button = event.target.closest("[data-recover-order]");
    if (!button || activeActions) return;
    const id = button.dataset.recoverOrder;
    openDialog(`<h2 id="modal-title">核实${name}委托</h2>
      <p>核实开始时会停止自动交易。程序将核对 OKX 的挂单、历史订单、成交和余额。</p>
      <p class="form-foot mono">${esc(id)}</p>
      <p id="modal-notice" hidden role="alert"></p>
      <div class="actions"><button type="button" class="button subtle" data-close>返回</button>
      <button type="button" class="button primary" data-apply>开始核实</button></div>`, async () => {
      const result = await api(`/api/trade/${mode}/recover`, { order: id });
      applyStatus(result.status);
      const blocked = result.status.status === "blocked";
      setNotice(runnerNotice, blocked ? result.status.message : result.message, blocked ? "error" : "ok");
    });
  };
  poll(true);
  view.poll = setInterval(poll, 5000);
}

function openDialog(markup, operation) {
  modal.innerHTML = markup;
  const apply = modal.querySelector("[data-apply]");
  const close = modal.querySelector("[data-close]");
  close.onclick = () => modal.close();
  apply.onclick = () => busy(apply, "处理中…", async () => {
    close.disabled = true;
    try {
      await operation();
      if (modal.open && modal.contains(apply)) modal.close();
    } catch (error) {
      setNotice(modal.querySelector("#modal-notice"), error.message, "error");
    } finally {
      close.disabled = false;
    }
  });
  modal.showModal();
}

function openLiveReview(checked, operation) {
  const quote = checked.pair.split("-")[1];
  const facts = [
    ["交易对", checked.pair],
    ["策略版本", `${checked.name} · v${checked.revision}`],
    ["K 线周期", view.data.bars[checked.bar]],
    ...Object.entries(limitLabels).map(([key, label]) => [label, `${checked.limits[key]} ${quote}`]),
  ];
  openDialog(`<h2 id="modal-title" class="neg">确认启动实盘</h2>
    <p>启动后，后台按照下列版本和限额提交真实现货委托。</p>
    <dl>${facts.map(([label, value]) => `<dt>${esc(label)}</dt><dd>${esc(value)}</dd>`).join("")}</dl>
    <label><input type="checkbox" id="live-ack"> 我已核对策略版本和风控限额，确认使用真实资金。</label>
    <p id="modal-notice" hidden role="alert"></p>
    <div class="actions"><button type="button" class="button subtle" data-close>返回修改</button>
    <button type="button" class="button danger" data-apply disabled>确认启动实盘</button></div>`, operation);
  modal.querySelector("#live-ack").onchange = (event) => {
    modal.querySelector("[data-apply]").disabled = !event.target.checked;
  };
}

function render() {
  if (!view.data) return;
  const [target, query] = location.hash.slice(1).split("?", 2);
  const params = new URLSearchParams(query);
  const page = pages.includes(target) ? target : "home";
  const selected = versionById(params.get("version"))?.id;
  const details = { portfolio: "组合与复盘", home: "总览", research: "对话回测", studio: "策略工作台", backtest: "历史回测", demo: "OKX 模拟盘", live: "实盘交易" };
  document.title = `${details[page]} · 量化交易台`;
  document.querySelectorAll(".nav a").forEach((link) => {
    if (link.dataset.page === page) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  clearInterval(view.poll);
  destroyCharts();
  view.comparisonChart?.destroy();
  view.comparisonChart = null;
  if (modal.open) modal.close();
  view.ticket += 1;
  view.page = page;
  if (page === "portfolio") renderPortfolio();
  if (page === "home") renderHome();
  if (page === "research") renderResearch();
  if (page === "studio") {
    const copy = versionById(params.get("copy"));
    if (location.hash !== view.lastStudioHash && copy) newEditor(copy, true);
    else if (selected || !view.editor) newEditor(versionById(selected || view.data.sample.version));
    view.lastStudioHash = location.hash;
    renderStudio();
  } else {
    view.lastStudioHash = null;
  }
  if (page === "backtest") {
    const report = params.get("report");
    if (report) {
      openSavedBacktest(report);
    } else {
      if (!view.backtest || (selected && selected !== view.backtest.version)) {
        view.backtest = backtestState(selected || view.data.sample.version);
      }
      renderBacktest();
    }
  }
  if (page === "demo" || page === "live") renderTrade(page, selected);
  window.scrollTo(0, 0);
}

window.addEventListener("hashchange", render);
api("/api/bootstrap").then((data) => {
  view.data = data;
  render();
}).catch((error) => {
  app.innerHTML = '<p class="notice error" role="alert"></p>';
  app.firstChild.textContent = error.message;
});

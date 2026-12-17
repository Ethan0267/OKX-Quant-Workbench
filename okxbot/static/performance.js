"use strict";

function performancePanel(report) {
  const { settings, provenance } = report;
  if (settings.market && (settings.market !== "futures" || settings.catalog !== "SWAP")) return "";
  const hasInputs = Boolean(provenance);
  const dayBars = Math.floor(report.candles.length * view.data.bar_steps[report.version.strategy.bar] / 86400000);
  const daily = report.version.strategy.bar === "1D";
  const testDays = Math.max(daily ? 2 : 1, Math.floor(dayBars / 4));
  const trainDays = Math.max(daily ? 2 : 1, Math.floor(dayBars * .5));
  return `<section class="panel" id="report-performance" aria-labelledby="performance-title">
    <div class="panel-title"><h2 id="performance-title">绩效分析</h2></div>
    <div data-performance-values role="status"><p class="form-foot">正在计算绩效…</p></div>
    <details class="trade-exceptions">
      <summary>AI 解读本报告</summary>
      <p class="form-foot">手动发起时仅将下列解读所需的报告指标发给所选连接。API 连接使用你的 API 额度。</p>
      <form class="actions" data-explain-form>
        <label>模型连接<select name="provider"><option value="chatgpt">ChatGPT</option><option value="api">OpenAI API</option></select></label>
        <button class="button secondary" type="submit">解读报告</button>
      </form>
      <p data-explain-result role="status"></p>
    </details>
    </section>
    ${hasInputs ? `<details class="panel trade-exceptions" id="report-optimization">
      <summary>成本压力与参数验证</summary>
      <form class="form-stack" data-cost-form>
        <div class="fields two">
          <label>手续费增量（百分点）<input name="fee_add" type="number" min="0" max="10" step="any" value="0.05" required></label>
          <label>滑点增量（百分点）<input name="slip_add" type="number" min="0" max="10" step="any" value="0.05" required></label>
        </div>
        <p class="form-foot">同一版策略和历史行情分别计算原成本、只增加手续费、只增加滑点、同时增加两项成本。</p>
        <div class="actions"><button type="submit" class="button secondary">运行成本压力测试</button></div>
      </form>
      <p class="form-foot">用本报告保存的行情运行。每轮先在训练期选参数，再锁定参数测试后面的行情。每段从空仓和原始资金重新开始。</p>
      <form class="form-stack" data-optimization-form>
        <div class="fields two">
          <label>验证方式<select name="mode"><option value="holdout">一次样本外测试</option><option value="rolling">滚动验证</option></select></label>
          <label>训练排名依据<select name="objective"><option value="risk_adjusted">净收益率减最大回撤</option><option value="return">净收益率</option></select></label>
          <label>训练天数<input name="train_days" type="number" min="${daily ? 2 : 1}" max="3650" required value="${trainDays}"></label>
          <label>样本外天数<input name="test_days" type="number" min="${daily ? 2 : 1}" max="3650" required value="${testDays}"></label>
          <label>评估开始日（可选）<input name="start" type="date"></label>
          <label>训练期最少完成交易数<input name="min_trades" type="number" min="1" max="1000" required value="2"></label>
          <label>参数一<select name="axis1" required></select></label>
          <label>参数一候选值<input name="values1" type="text" maxlength="300" placeholder="如 10, 20, 30" required></label>
          <label>参数二（可选）<select name="axis2"></select></label>
          <label>参数二候选值<input name="values2" type="text" maxlength="300" placeholder="如 0, 3, 5"></label>
        </div>
        <p class="form-foot">按北京时间的完整日期切分，最多 30 个候选组合。可填 0 关闭百分比止盈或止损。指标周期超出已有预热数据时，可后移评估开始日。</p>
        <div class="actions"><button type="submit" class="button primary" disabled>运行参数验证</button></div>
      </form>
      <p data-experiment-notice hidden role="status"></p>
      <label data-experiment-history hidden>历史验证记录<select aria-label="历史验证记录"></select></label>
      <div data-experiment-result></div>
    </details>` : ""}`;
}

function performanceValues(values, quote) {
  const percent = value => value == null ? "—" : `${signed(value)}%`;
  const loss = value => value == null ? "—" : `${num(value)}%`;
  const money = value => value == null ? "—" : `${num(value, 8)} ${quote}`;
  const fields = [
    ["净收益率", percent(values.net_return_pct)], ["价格涨跌基准", percent(values.benchmark_pct)],
    ["相对基准差", values.excess_return_pp == null ? "—" : `${signed(values.excess_return_pp)} 个百分点`],
    ["年化收益", percent(values.annualized_return_pct)], ["收盘最大回撤", loss(values.max_drawdown_pct)],
    ["最长回撤天数", num(values.max_drawdown_days)], ["夏普比率", num(values.sharpe)],
    ["索提诺比率", num(values.sortino)], ["卡玛比率", num(values.calmar)],
    ["完成交易", num(values.closed_trades, 0)], ["胜率", loss(values.win_rate_pct)],
    ["利润因子", num(values.profit_factor)], ["平均盈利", money(values.average_win)],
    ["平均亏损", money(values.average_loss)], ["单笔期望", money(values.expectancy)],
    ["最长连续亏损", num(values.max_losing_streak, 0)], ["完成交易净额", money(values.closed_trade_pnl)],
    ["手续费占初始资金", loss(values.fee_pct_initial)],
  ];
  return `<dl class="report-provenance-facts">${fields.map(([label, value]) =>
    `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>
    <p class="form-foot">收益基准为同区间价格涨跌，按无杠杆、无费用计算。夏普和索提诺采用完整日收益，共 ${num(values.daily_observations, 0)} 天，参考收益为 0，按 365 天年化。区间不足 30 天时隐藏年化收益。空值代表数据不足或分母为零。</p>
    <p class="form-foot">开仓至平仓计作一笔完成交易，含部分成交和交易费用。现货低于最小下单量的余量单独保留。全仓余额封底属于账户调整，计入权益收益。</p>
    ${values.monthly.length ? `<details class="trade-exceptions"><summary>查看各月收益</summary>
    <div class="table-wrap"><table><thead><tr><th>月份</th><th>完整天数</th><th>收益</th></tr></thead>
    <tbody>${values.monthly.map(row => `<tr><td>${esc(row.month)}</td><td>${num(row.days, 0)}</td><td>${percent(row.return_pct)}</td></tr>`).join("")}</tbody></table></div></details>` : ""}`;
}

function experimentMarkup(result, labels) {
  if (result.error) return `<p class="notice error">${esc(result.error)}</p>`;
  const pct = value => value == null ? "—" : `${signed(value)}%`;
  const drawdown = value => value == null ? "—" : `${num(value)}%`;
  if (result.mode === "cost") {
    const baseline = result.scenarios[0].net_return_pct;
    return `<h3>成本压力测试</h3><div class="table-wrap"><table>
      <thead><tr><th>情景</th><th>手续费</th><th>滑点</th><th>净收益</th><th>收益变化（百分点）</th><th>回撤</th><th>完成交易</th></tr></thead>
      <tbody>${result.scenarios.map(row => `<tr><td>${esc(row.label)}</td><td>${drawdown(row.fee_pct)}</td>
        <td>${drawdown(row.slip_pct)}</td><td>${pct(row.net_return_pct)}</td><td>${signed(row.net_return_pct - baseline)}</td>
        <td>${drawdown(row.max_drawdown_pct)}</td><td>${num(row.closed_trades, 0)}</td></tr>`).join("")}</tbody></table></div>`;
  }
  const axes = params => Object.entries(params).map(([key, value]) => `${labels[key] || key} = ${num(value, 8)}`).join(" · ");
  const interval = (a, b) => `${esc(a)} 至 ${esc(b)}`;
  return `<div class="panel-title"><h3>${result.mode === "rolling" ? "滚动验证结果" : "样本外测试结果"}</h3>
    <p>${stamp(result.created)} · ${result.objective === "return" ? "按训练净收益率排名" : "按训练净收益率减最大回撤排名"}</p></div>
    <dl class="report-provenance-facts">
      <div><dt>样本外分段复合收益</dt><dd>${pct(result.test_compound_pct)}</dd></div>
      <div><dt>原参数分段复合收益</dt><dd>${pct(result.baseline_compound_pct)}</dd></div>
      <div><dt>有合格参数的窗口</dt><dd>${result.tested_folds} / ${result.folds.length}</dd></div>
      <div><dt>样本外盈利窗口</dt><dd>${result.positive_folds}</dd></div>
    </dl>
    <p class="form-foot">每段独立评估，复合值按各段收益相乘。无合格候选的窗口按持有现金计 0%。如果已经看过这段行情或用它调整过参数，请留出一段全新的日期作最终验证。</p>
    <div class="table-wrap"><table><thead><tr><th>训练期</th><th>样本外期</th><th>锁定的参数</th><th>训练收益</th><th>样本外收益</th><th>样本外回撤</th><th>样本外完成交易</th><th>原参数样本外收益</th></tr></thead>
    <tbody>${result.folds.map(fold => {
      const selected = fold.selected;
      return `<tr><td>${interval(fold.train_start, fold.train_end)}</td><td>${interval(fold.test_start, fold.test_end)}</td>
        <td>${selected ? esc(axes(selected.params)) : "无合格组合"}</td><td>${pct(selected?.train.net_return_pct)}</td>
        <td>${pct(selected?.test.net_return_pct)}</td><td>${drawdown(selected?.test.max_drawdown_pct)}</td>
        <td>${num(selected?.test.closed_trades, 0)}</td><td>${pct(fold.baseline.net_return_pct)}</td></tr>`;
    }).join("")}</tbody></table></div>
    ${result.folds.map((fold, index) => `<details class="trade-exceptions">
      <summary>第 ${index + 1} 轮训练成绩 · ${fold.candidates.length} 个组合</summary>
      ${fold.selected?.neighbors?.length ? `<p class="form-foot">只改变一项参数的相邻候选（训练期）</p><ul>
        ${fold.selected.neighbors.map(row => `<li>${esc(axes(row.params))} · ${row.error ? esc(row.error)
          : `收益 ${pct(row.net_return_pct)} · 回撤 ${drawdown(row.max_drawdown_pct)} · 完成 ${num(row.closed_trades, 0)} 笔`}</li>`).join("")}</ul>` : ""}
      <div class="table-wrap"><table><thead><tr><th>候选参数</th><th>训练收益</th><th>训练回撤</th><th>完成交易</th><th>训练得分</th></tr></thead>
      <tbody>${fold.candidates.map(row => `<tr><td>${esc(axes(row.params))}</td><td>${pct(row.net_return_pct)}</td>
      <td>${drawdown(row.max_drawdown_pct)}</td><td>${row.closed_trades == null ? "—" : num(row.closed_trades, 0)}</td>
      <td>${row.error ? esc(row.error) : row.score == null ? "交易数不足" : num(row.score, 4)}</td></tr>`).join("")}</tbody></table></div></details>`).join("")}`;
}

async function bindPerformancePanel(report) {
  const panel = document.querySelector("#report-performance");
  if (!panel) return;
  const target = panel.querySelector("[data-performance-values]");
  const optimization = document.querySelector("#report-optimization");
  const endpoint = `/api/backtests/${encodeURIComponent(report.id)}`;
  let values;
  try {
    values = await api(`${endpoint}/performance`);
    target.innerHTML = performanceValues(values, reportCurrency(report));
  } catch (error) {
    target.textContent = error.message;
    return;
  }
  const explain = panel.querySelector("[data-explain-form]");
  explain.onsubmit = event => {
    event.preventDefault();
    const result = panel.querySelector("[data-explain-result]");
    result.textContent = "";
    busy(explain.querySelector("button"), "正在解读…", async () => {
      try {
        const response = await api(`${endpoint}/explain`, { provider: explain.elements.provider.value });
        result.textContent = response.reply;
      } catch (error) {
        result.textContent = error.message;
      }
    });
  };
  if (!optimization?.isConnected) return;
  const form = optimization.querySelector("[data-optimization-form]");
  const cost = optimization.querySelector("[data-cost-form]");
  const submit = form.querySelector("button[type=submit]");
  const output = optimization.querySelector("[data-experiment-result]");
  const notice = optimization.querySelector("[data-experiment-notice]");
  const select = optimization.querySelector("[data-experiment-history] select");
  const labels = Object.fromEntries(values.parameters.map(({ key, label }) => [key, label]));
  const fields = Object.fromEntries(values.parameters.map(({ key, label, value }) => [key, `${label}（原值 ${value}）`]));
  form.elements.axis1.innerHTML = selectOptions(fields, "size_pct");
  form.elements.axis2.innerHTML = selectOptions({ "": "仅优化一个参数", ...fields }, "");
  submit.disabled = false;
  const root = `${endpoint}/experiments`;
  async function history(selected = "") {
    const rows = await api(root);
    select.parentElement.hidden = !rows.length;
    select.innerHTML = option("", "选择一条历史记录", selected) + rows.map(row => option(row.id,
      `${stamp(row.created)} · ${{ rolling: "滚动验证", holdout: "样本外测试", cost: "成本压力" }[row.mode] || row.mode}${row.outcome === "failed" ? " · 失败" : ""}`, selected)).join("");
  }
  select.onchange = async () => {
    if (!select.value) return;
    setNotice(notice);
    const requested = select.value;
    try {
      const result = await api(`${root}/${encodeURIComponent(requested)}`);
      if (select.value === requested) output.innerHTML = experimentMarkup(result, labels);
    } catch (error) {
      setNotice(notice, error.message, "error");
    }
  };
  const save = (button, payload) => {
    setNotice(notice);
    busy(button, "正在验证…", async () => {
      try {
        const result = await api(root, payload);
        output.innerHTML = experimentMarkup(result, labels);
        setNotice(notice, result.error ? "这次试验未完成，已保存失败原因。" : "验证完成，结果已保存。",
          result.error ? "error" : "ok");
        await history(result.id);
      } catch (error) {
        setNotice(notice, error.message, "error");
      }
    });
  };
  form.onsubmit = event => {
    event.preventDefault();
    const fields = Object.fromEntries(new FormData(form));
    const list = value => value.split(/[,，\s]+/).filter(Boolean);
    const axes = [{ key: fields.axis1, values: list(fields.values1) }];
    if (fields.axis2) axes.push({ key: fields.axis2, values: list(fields.values2) });
    const { mode, objective, start, train_days, test_days, min_trades } = fields;
    save(submit, { mode, objective, start, train_days, test_days, min_trades, axes });
  };
  cost.onsubmit = event => {
    event.preventDefault();
    save(cost.querySelector("button"), { ...Object.fromEntries(new FormData(cost)), mode: "cost" });
  };
  history().catch(error => setNotice(notice, error.message, "error"));
}

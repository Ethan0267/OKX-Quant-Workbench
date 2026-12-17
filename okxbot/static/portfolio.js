"use strict";

async function renderPortfolio() {
  const ticket = view.ticket;
  const call = (op, data = {}) => api("/api/portfolio", {op, ...data});
  const button = (key, text, style = "secondary") =>
    `<button type="button" class="button ${style}" data-p="${key}">${text}</button>`;
  const input = (name, label, value, type = "number") =>
    `<label class="field">${label}<input name="${name}" value="${esc(value)}" type="${type}" step="any"></label>`;
  const table = (labels, rows) => `<div class="table-wrap"><table><thead><tr>${labels.map(x=>`<th>${x}</th>`).join("")}</tr></thead>
    <tbody>${rows.map(row=>`<tr>${row.map(x=>`<td>${x}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  const field = (name, label, choices) => `<label class="field">${label}<select name="${name}">${choices}</select></label>`;
  const values = node => Object.fromEntries([...node.querySelectorAll("[name]")].map(el=>[el.name,el.value]));
  let doc, selected, chart, versions;
  const root = document.createElement("div");
  root.className="portfolio";
  app.replaceChildren(root);
  const find = selector => root.querySelector(selector);
  const member = (weight, m={}) => `<div class="fields pf-row">
    ${field("version","现货策略版本",versions.map(v=>option(v.id,
      `${v.strategy.name} · v${v.revision} · ${v.strategy.pair} · ${v.strategy.bar}`,m.version)).join(""))}
    ${input("weight","分配 %",weight)}${input("single","单笔买入上限",m.single||3000)}${input("loss","日亏上限",m.loss||300)}
    ${button("remove","移除","subtle")}</div>`;

  async function draw(result) {
    const history=await call("list");
    if (view.ticket!==ticket) return;
    destroyCharts();
    doc=result;
    selected=null;
    const b=doc?.book, kind=doc?.kind, paper=kind==="模拟", st=doc?.stats;
    const members=Object.entries(b?.members||{});
    root.innerHTML=`<div class="panel-title"><div><h1>组合与复盘</h1><p>USDT 现货 · 固定预算 · 本地模拟不向交易所发单</p></div>
      <div class="actions">${field("history","历史配置与报告",option("","选择记录")+history.map(h=>option(h.id,`${h.kind} · ${h.name} · ${h.id.slice(0,6)}`,doc?.id)).join(""))}
      ${button("open","打开")}${button("new","新建组合","primary")}</div></div>
      <section class="panel" id="pf-main"></section><div id="pf-data"></div>`;
    const main=find("#pf-main");
    if (!doc || kind==="配置") {
      main.innerHTML=`<h2>分配资金</h2><p class="muted">金额均为 USDT，未分配的资金留作备用。相同策略可以分开记账。</p>
        <div id="pf-budget" class="fields three">${input("name","组合名称",b?.name||"我的组合","text")}${input("total","总资金",b?.total||10000)}
        ${input("exposure","组合持仓上限",b?.exposure||10000)}${input("pair_limit","单品种上限",b?.pair_limit||8000)}
        ${input("loss","组合日亏上限",b?.loss||500)}${input("drawdown","最大回撤 %",b?.drawdown||20)}</div>
        <div id="pf-parts">${b?members.map(([,m])=>member(100*m.budget/b.total,m)).join(""):member(60)+member(40)}</div>
        <div class="actions">${button("add","＋ 添加策略")}${button("save",b?"另存新配置":"保存组合","primary")}</div>`;
      if (b) find("#pf-data").innerHTML=`<section class="panel"><h2>组合回测</h2>
        <p class="muted">未分配 ${num(b.reserve)} USDT。按上方已保存的配置运行，修改后请先另存。先卖后买，同方向按列表顺序，共享前一根成交量的 10%。预热只计算指标，最早在第二根开盘成交。</p>
        <div class="fields three" id="pf-period">${field("source","行情",option("sample","合成样例 · BTC 1H")+option("okx","OKX 公开历史行情"))}
        ${input("start","开始日期","2025-04-01","date")}${input("end","结束日期（含）","2025-04-30","date")}
        ${input("fee","手续费 %",0.1)}${input("slip","滑点 %",0.05)}${button("run","执行组合回测","primary")}</div></section>`;
      return;
    }
    const settings=doc.settings;
    const controls=k=>["运行","暂停","停止"].map(x=>button("ctrl:"+k+":"+x,x,"small secondary")).join(" ");
    main.innerHTML=`<div class="panel-title"><h2>${kind} · ${esc(b.name)}</h2>
      <div class="actions">${paper?(b.emergency?"已急停 · 余仓保留":b.finished?"模拟结束":controls("*")+button("ctrl:*:急停","组合急停","danger")):
        button("verify","快照复算")+button("paper","创建本地步进模拟","primary")}</div></div>
      <p class="muted">${settings.source==="sample"?"合成样例":"OKX 历史行情"} · ${stamp(settings.start)} 至 ${stamp(settings.end-1)} · 费率 ${num(settings.fee*100,5)}% · 滑点 ${num(settings.slip*100,5)}% · 初始 ${num(b.total)} · 备用 ${num(b.reserve)} USDT</p>
      <p class="muted">${doc.execution_version===2?"区间内收盘产生信号，下一根开盘执行。":"旧版快照按原规则复算，预热信号可在首根开盘执行。"}
        买入手续费按${doc.execution_version===2&&settings.source==="sample"?"USDT":"买入币种"}扣除，卖出手续费按 USDT 扣除。</p>
      ${paper?`<p>本地历史步进模拟 · 已推进 ${b.cursor||0} 个时点。启动后按需推进，不后台运行。急停后保留余仓，重新演练需另建模拟。</p>
      ${!b.emergency&&!b.finished?button("one","下一时点")+button("many","推进 100 个时点"):""}`:""}
      ${table(["策略 / 品种","预算","现金","持仓","组合内损益","独立损益","贡献","回撤期损益","费用 / 滑点","状态"],members.map(([k,m])=>{
        const v=st?.parts[k];
        return [`#${+k+1} ${esc(m.strategy.name)}<br>${esc(m.strategy.pair)} · ${esc(m.strategy.bar)}`,num(m.budget),num(m.cash),num(m.qty,10),num(v?.pnl),num(doc.solo?.[k]),v?num(v.contribution)+"%":"—",num(v?.decline),num(v?.fees,5)+" / "+num(v?.slip,5),
          paper?esc(m.status)+(!b.emergency&&!b.finished?controls(k):""):m.status==="暂停"?"暂停 · 查看风险事件":"回测结束"];
      }))}`;
    if (!st) return;
    const summary={final:"期末权益",net:"收益 %",drawdown:"最大回撤 %",annual:"年化 %",volatility:"波动率 %",sharpe:"夏普",sortino:"Sortino",calmar:"Calmar",usage:"期末资金使用 %",concentration:"最大品种占比 %",fees:"折算手续费",slip:"滑点成本"};

    const days=new Map();
    let last=Number(b.total);
    for(const point of b.curve.slice(1)){
      const day=stamp(point.ts-1).slice(0,10);
      days.set(day,(days.get(day)||0)+Number(point.equity)-last);
      last=Number(point.equity);
    }
    find("#pf-data").innerHTML=`<section class="panel"><h2>组合权益与风险</h2>
      <div class="pf-metrics">${Object.entries(summary).map(([k,label])=>`<div>${label}<strong>${num(st[k],4)}</strong></div>`).join("")}</div>
      <canvas id="pf-equity"></canvas><p class="muted">回撤区间 ${stamp(st.peak)} 至 ${stamp(st.trough)} · 完整交易日 ${st.days} 天 · 样本不足或分母为零显示 —</p>
      <p>日收益相关性 ${Object.entries(st.correlation).map(([k,v])=>k.split("/").map(x=>"#"+(+x+1)).join(" / ")+"　"+num(v,3)).join("　")||"—"}</p>
      <details><summary>滚动样本外验证 · 固定版本与权重，不调参</summary>
      ${doc.windows.length?table(["训练区间","收益 %","样本外区间","收益 %"],doc.windows.map(w=>[stamp(w.train.start)+" → "+stamp(w.train.end),num(w.train.pct),stamp(w.test.start)+" → "+stamp(w.test.end),num(w.test.pct)])):"区间不足"}</details></section>
      <section class="panel"><h2>交易日历 · 每日权益变化</h2><div class="pf-days">${button("all","全部")}
      ${[...days].map(([day,pnl])=>button("day:"+day,day+"<br>"+signed(pnl),pnl<0?"pf-loss":"pf-gain")).join("")}</div>
      <div id="pf-orders"></div><canvas id="pf-bars" hidden></canvas><div id="pf-detail"></div>
      <details><summary>风险事件 · ${b.events.length}</summary>${b.events.map(e=>`<p>${stamp(e.ts)} · #${+e.key+1} ${esc(e.reason)}</p>`).join("")}</details></section>
      <section class="panel"><h2>复盘助手</h2><p class="muted">先核对报告，再列出证据。使用 AI 时发送问题和指标，由模型选择相关证据。剔除策略会重跑历史回测，空余资金保留为现金。</p>
      <div class="fields two" id="pf-ask">${field("provider","分析方式",option("local","本地证据")+option("chatgpt","ChatGPT")+option("api","已配置的 API"))}
      ${field("exclude","假设重算",option("","原始报告")+(!paper&&members.length>1?members.map(([k,m])=>option(k,"剔除 #"+(+k+1)+" "+m.strategy.name)).join(""):""))}
      ${input("question","问题","哪些策略贡献了收益？","text")}${button("review","查询复盘","primary")}</div><p id="pf-answer"></p></section>`;
    view.charts.push(new WorkbenchCharts.Equity(find("#pf-equity"),b.curve.map(p=>[p.ts,+p.equity])));
    showOrders();
  }

  function showOrders(day) {
    const orders=Object.entries(doc.book.orders).filter(([,o])=>!day||stamp(o.ts).startsWith(day));
    find("#pf-orders").innerHTML=orders.length?table(["时间","策略","方向","委托","成交","状态","详情"],
      orders.map(([id,o])=>[stamp(o.ts),"#"+(+o.owner+1),sideLabel(o.side),num(o.qty,10),num(o.filled,10),esc(o.state),button("detail:"+id,"复盘","small secondary")])):"当天无委托";
    selected=null;
    find("#pf-bars").hidden=true;
    find("#pf-detail").innerHTML="";
    if (orders.length) detail(orders[0][0]);
  }

  function detail(id) {
    selected=id;
    const b=doc.book,o=b.orders[id],m=b.members[o.owner],bill=b.bills[id];
    const rows=doc.candles[o.owner], fills=Object.entries(b.orders).filter(([,v])=>v.owner===o.owner&&+v.filled>0);
    const canvas=find("#pf-bars");
    canvas.hidden=false;
    if(chart){chart.destroy();view.charts=view.charts.filter(x=>x!==chart);}
    chart=new WorkbenchCharts.Candles(canvas,rows,fills.map(([,v])=>v),{onFill:i=>detail(fills[i][0])});
    chart.select(o.ts);
    view.charts.push(chart);
    find("#pf-detail").innerHTML=`<h3>${stamp(o.ts)} · #${+o.owner+1} ${sideLabel(o.side)} ${esc(m.strategy.pair)}</h3>
    <p>版本 ${esc(m.version)} · ${esc(o.rules.join("，"))}</p><p>委托 ${esc(id)} · 开盘 ${esc(o.opening)} · 限价 ${esc(o.price)} · 成交 ${esc(o.filled)} · 撤余 ${num(o.qty-o.filled,10)} · 手续费 ${esc(bill?.fee||0)} ${bill?.base?esc(m.strategy.pair.split("-")[0]):"USDT"}</p>
    <div class="fields two">${input("note","交易笔记",doc.notes[id]||"","text")}${button("note","保存笔记")}</div>`;
  }

  root.oninput=e=>{
    if(e.target.closest("#pf-main")&&doc?.kind==="配置") find("#pf-data").innerHTML="<p>配置已更改，请另存后回测。</p>";
  };
  root.onclick=async e=>{
    const el=e.target.closest("[data-p]");
    if(!el)return;
    const [op,k,status]=el.dataset.p.split(":");
    const id=doc?.id;
    if(op==="all"||op==="day")return showOrders(k);
    try { await busy(el,"处理中…",async()=>{
      if(op==="new")return draw();
      if(op==="add"||op==="remove"){
        if(op==="add")find("#pf-parts").insertAdjacentHTML("beforeend",member(10));
        else el.closest(".pf-row").remove();
        if(doc)find("#pf-data").innerHTML="<p>请另存配置。</p>";
        return;
      }

      if(op==="detail")return detail(k);
      if(op==="verify"){await call(op,{id});return toast("快照逐笔复算一致");}
      if(op==="note"){
        doc=await call(op,{id,order:selected,note:find('[name="note"]').value});
        return toast("笔记已保存");
      }
      if(op==="review"){
        const r=await call(op,{id,order:selected,...values(find("#pf-ask"))});
        find("#pf-answer").textContent="报告 "+id.slice(0,8)+(r.exclude?" · 已剔除 #"+(+r.exclude+1)+" 重算":"")+"　"+r.references.map(f=>f.label+" "+num(f.value,8)+f.unit).join("　");
        return;
      }
      if(op==="open")return draw(await call(op,{id:find('[name="history"]').value}));
      if(op==="save")return draw(await call(op,{...values(find("#pf-budget")),parts:[...root.querySelectorAll(".pf-row")].map(values)}));
      if(op==="run")return draw(await call(op,{id,...values(find("#pf-period"))}));
      if(op==="ctrl")return draw(await call("control",{id,key:k,status}));
      if(op==="one"||op==="many")return draw(await call("step",{id,cursor:doc.book.cursor||0,steps:op==="one"?1:100}));
      if(op==="paper")return draw(await call(op,{id}));
    }); }catch(error){toast(error.message);}
  };
  try{versions=await call("versions");await draw();}catch(error){toast(error.message);}
}

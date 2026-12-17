# OKX Quant Workbench · 量化交易台

[English](README.en.md) · [对话界面](docs/idea.png) · [回测报告](docs/report0.png) · [买卖点与资金曲线](docs/report1.png)

**用中文描述交易规则，在本机检查每一笔模拟成交。** 面向想验证交易想法的中文用户，支持 AI 辅助编写策略、现货与永续合约研究回测、组合复盘。

假设你想知道「双均线交叉后买入，扣掉手续费还剩多少？」先跑一次内置策略，再只改手续费重跑。对照两份报告，从图上的买卖点找到对应成交，检查成交价、费用和持仓变化。这样就能看出结果对成本有多敏感。

![从参数设置到成交明细，使用内置合成行情](docs/demo.gif)

*演示使用合成数据。图中的收益仅用于核对软件输出。*

## 第一次回测，无需账户

在 macOS 上使用 Python 3.13，打开终端运行以下命令。

```bash
git clone https://github.com/mldwlp/OKX-Quant-Workbench.git
cd OKX-Quant-Workbench
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py --open
```

1. 打开 [本机交易台](http://127.0.0.1:8765/#backtest) 的「历史回测」，选择「BTC 双均线趋势 · v1」和「内置样例 · 离线」。
2. 点「用建议日期」，保留默认参数，点「开始回测」。2025 年 4 月的 720 根小时 K 线应产生 **7 笔成交**，初始 10,000 USDT，期末权益 10,507.82 USDT。
3. 展开「回测依据与复算」，检查输入。调整手续费后重跑，在「回测记录与对比」里查看差异。

按 Ctrl+C 停止服务。关闭网页后后台仍可能运行。本地数据保存在 data/，分享问题时请移除凭证、日志和账户信息。

## 从想法到组合

- **对话回测** · 配置模型后，用中文写出买卖条件，检查生成的规则。品种、周期、资金和成本由你单独设置。使用公开行情或外部模型需要联网。
- **策略工作台** · 用均线、MACD、布林带、ATR 或成交量表达条件，保存策略版本，让每份报告对应一套规则。
- **组合与复盘** · 查看多个策略如何分配同一笔资金，逐项追踪订单、部分成交与余仓。急停会保留持仓。

![用中文填写双均线示例](docs/idea.png)

## 代码导览

```mermaid
flowchart LR
  A[中文对话] --> B[策略版本]
  B --> C[回测引擎]
  D[合成或历史行情] --> C
  C --> E[绩效与复算]
  B --> F[组合回放]
  F --> G[共享资金与成交账本]
  G --> H[复盘]
```

从 [策略规则](okxbot/strategy.py)、[市场回测](okxbot/market_backtest.py)、[复算输入](okxbot/replay_bundle.py) 和 [组合回放](okxbot/portfolio_replay.py) 阅读实现。

公开版在 Python 3.13 上通过 132 项离线测试。运行 `.venv/bin/python -m unittest discover -s tests` 可自行验证。专用账户联调脚本未包含在公开版中。界面含交易入口，本版验证限于研究和离线测试，请勿接入实盘凭证。

后续计划优先改善大账本复盘速度，增加长时间运行与行情中断的恢复测试。欢迎在 Issues 中附上使用内置样例的复现步骤、预期和实际结果。

# OKX Quant Workbench

[中文](README.md) · [Strategy editor](docs/idea.png) · [Report](docs/report0.png) · [Charts](docs/report1.png)

A local Python workbench with a Chinese interface for researching spot and perpetual strategies. Describe a rule in Chinese with optional AI assistance, inspect its conditions, then trace simulated fills and costs. Portfolio replay shows how strategies share capital.

![Built-in synthetic backtest](docs/demo.gif)

## Reproduce the example without an account

On macOS with Python 3.13, follow the [setup commands](README.md#第一次回测无需账户). Open [历史回测](http://127.0.0.1:8765/#backtest), select BTC 双均线趋势 v1 and 内置样例 · 离线, click 用建议日期 and then 开始回测.

With defaults, 720 synthetic hourly bars for April 2025 yield seven fills and ending equity of 10,507.82 USDT from 10,000. These figures are reproducibility checks. Change only the fee and compare the two reports to see the impact of costs.

Press Ctrl+C to stop the service. Closing the tab leaves workers running. Keep data/ private. External models and public market data require network access. The interface includes trading controls. Use this build for research only and keep live credentials out of it.

## Development

See the [architecture diagram](README.md#代码导览). Run `.venv/bin/python -m unittest discover -s tests` to reproduce the 132 offline checks. Account-specific integration scripts are excluded. Next priorities include faster ledger replay and recovery tests for long sessions and market data interruptions. Issues with reproducible synthetic examples are welcome.

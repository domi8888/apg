# APG — Adaptive Profit Grid

BTCUSDC 永续、单向做多网格机器人框架，运行层适配 **NautilusTrader `v1.231.0`**。

本仓库只包含**框架代码**（策略引擎、回测器、NautilusTrader 适配层、运维 CLI、部署模板与通用测试）。**调优后的策略参数配置不在本仓库内**，请通过 `--config` 传入自己的配置 JSON。

> 仅供研究与工程参考，不构成投资建议。实盘前请先在测试网充分验证，自行承担交易风险。

## 结构

```text
apg/                     # 策略核心（不依赖 Nautilus，可脱离框架单测/回测）
├── core/                # 指标、状态机、渐进网格、成交频率、Lot/Runner 账本、止盈、风控、VIP
├── store/               # SQLite WAL 持久化（支持只读并发）
└── backtest/            # K 线级参考回放器、指标、通用对照变体、CLI

nautilus/                # NautilusTrader v1.231.0 运行层
├── strategy.py          # APGNautilusStrategy（事件路由、两阶段撤换、优雅停机、重启恢复）
├── live.py              # TradingNode 启动器（Binance USD-M Testnet/Live）
├── binance_rest.py      # 币安 /fapi/v1/userTrades 离线补账（零第三方依赖）
└── state.py             # 原子 state.latest.json / actions.jsonl / fail-closed control.json

configs/                 # 仅示例配置模板（真实策略配置请放仓库外）
tests/                   # pytest（策略核心 / 回测 / 存储 / 状态发布 / Nautilus 集成）
```

## 安装

需要 Python ≥ 3.12。

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
# 需要跑实盘/模拟盘运行层时，再安装 NautilusTrader v1.231.0：
# .venv/bin/pip install -e ".[nautilus]"
```

## 配置

所有策略参数定义在 `apg/core/config.py` 的 Pydantic 模型中，每个字段都有默认值。
`configs/example.json` 是最小示例，复制到**仓库外**再修改：

```bash
cp configs/example.json ~/my-strategy.json
```

`configs/*.json` 已被 `.gitignore` 忽略（`example.json` 除外），避免把个人策略配置误提交进仓库。

## 回测

准备 Binance 风格 1m K 线 CSV（文件名 `BTCUSDC-1m-YYYY-MM-DD.csv`，列含
`open_time,timestamp,open,high,low,close,volume`），放到任意目录：

```bash
.venv/bin/python -m apg.backtest.run \
  --data /path/to/csv-dir \
  --start 2024-01-04 --end 2024-07-04 \
  --config ~/my-strategy.json \
  --variants apg_full \
  --fill-mode trade_through \
  --out /path/to/output
```

- 不传 `--config` 时使用 `APGConfig` 默认值；`--variants` 可用 `fixed_grid,atr_grid,atr_ewma,apg_regime,apg_inventory,apg_no_fillrate,apg_no_sell_delay,apg_full`。
- 支持 `--fill-mode touch`、`--partial-fill 0.5`、`--timeframe 1m|5m|15m`，以及 `--set section.field=value` 临时覆盖参数。
- 输出：`summary.json`、每个变体的 `metrics.json` / `config.json` / `equity.csv` / `fills.csv` / `lots.csv` / `event_counts.json`。

## 模拟盘 / 实盘运行

密钥只从环境变量读取，不要写进仓库：

```bash
export BINANCE_TESTNET_API_KEY="..."
export BINANCE_TESTNET_API_SECRET="..."
# 实盘对应 BINANCE_API_KEY / BINANCE_API_SECRET

.venv/bin/python -m nautilus.live \
  --config ~/my-strategy.json \
  --env testnet \
  --data-dir ./runtime/testnet
```

- `--dry-run` 读取行情和账户，写本地状态，禁用提交订单、撤单、设置杠杆和切换保证金模式。请使用独立运行目录。
- `--env live` 使用币安经典 USD-M 合约账户，要求单向持仓，逐仓或全仓由配置指定。升级与异常处理见[实盘保护和重启核对](nautilus/README.md#实盘保护和重启核对)。
- 运行目录会生成 `apg.db`（SQLite WAL）、`state.latest.json`、`actions.jsonl`、`control.json` 和 `logs/`，均已被 `.gitignore` 忽略。

## 测试

```bash
.venv/bin/python -m pytest -q
```

Nautilus 集成测试在未安装 `nautilus_trader` 时自动跳过。

更多说明见 [nautilus/README.md](nautilus/README.md) 与 [configs/README.md](configs/README.md)。

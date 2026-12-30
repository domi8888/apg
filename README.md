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

每个 UTC 自然日准备一份 `BTCUSDC-1m-YYYY-MM-DD.csv`，包含 `open_time` 或 `timestamp`（毫秒或微秒）和 `open,high,low,close,volume`。日期范围含起始日、不含结束日。CLI 检查每日 1,440 根分钟线，缺日、断档、重复、乱序和无效 OHLCV 都会终止回测。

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
- 支持 `--fill-mode touch`、`--partial-fill 0.5`、`--timeframe 1m|5m|15m`。可以重复使用 `--set`，例如 `--set instrument.maker_fee_rate=0.0001`。各变体在覆盖后重新通过配置模型校验。
- 回测生成 `summary.json`，每个变体另存 `metrics.json`、`config.json`、`equity.csv`、`fills.csv`、`lots.csv` 和 `event_counts.json`。

### 回测口径

- 5m、15m 指标在最后一根分钟线收盘时更新。只有开盘时已生效的订单才参与当分钟撮合。默认延迟 1 秒会跳过下单后第一个不完整的分钟，零延迟可从下一根分钟线开始撮合。撤换分两轮处理，部分成交按剩余量核对。`--max-bar-volume-share 0.1` 限制同一分钟买卖合计不超过该分钟成交量的 10%，默认 0 表示不限。
- CLI 自动读取行情目录内的资金费文件 `BTCUSDC-fundingRate-YYYY-MM.csv`，也可重复传入 `--funding 文件名`。支持 Binance 月度文件的 `calc_time,funding_interval_hours,last_funding_rate`。回测用结算分钟开盘价近似标记价格，按该分钟撮合前的持仓计费。缺少全部资金费文件时打印警告并标记 `funding_included=false`，已提供的文件缺期或重复会报错。可用 `--no-funding` 显式排除。
- 可用保证金扣除仓位及未成交买单占用，新增买单整批预检。CLI 默认开启强平模拟，可用 `--no-simulate-liquidation` 关闭。Python 接口需设置 `BacktestConfig(simulate_liquidation=True)`。以分钟最低成交价近似强平检查价，逐仓触发时扣除该仓初始保证金，全仓触发时按账户权益归零处理，两者均提前结束回放。这是简化模型，未模拟逐档维持保证金、标记价格路径或强平清算费。
- `max_drawdown` 取逐分钟收盘权益回撤，`max_drawdown_intrabar_low_1m` 同时考虑分钟最低价。快照间隔只影响导出采样。`fills.csv` 每行是一笔库存分摊，合并止盈的多行共享 `execution_id`。`fills` 按成交次数计，`fill_rows` 按分摊行数计。净收益可按 `net_grid_pnl - funding_paid - liquidation_loss` 核对。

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

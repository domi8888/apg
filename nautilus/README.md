# nautilus — NautilusTrader 运行层

APG 的 NautilusTrader 专用适配层（对齐官方稳定版 **`v1.231.0`**）：只做「Nautilus 事件 ↔ `apg/` 策略核心」的翻译、订单生命周期管理与本地只读状态发布。

## 文件

- `state.py`：原子快照发布器（`state.latest.json`）、动作流（`actions.jsonl`）、不停机控制文件（`control.json`），零 Nautilus 依赖，供 CLI 与只读 Web 服务使用。
- `strategy.py`：`APGNautilusStrategy(Strategy)`——订阅 1m/5m bar 与 quote tick，启动拉取历史 K 线预热，全部策略计算委托 `apg/core/StrategyCore`，`Post-Only` 买单 + `Reduce-Only` 止盈/Runner 卖单，SQLite WAL 持久化，优雅停机时只撤买单、保留全部止盈/底仓卖单。
- `live.py`：`TradingNode` 入口，支持 `--env testnet|live`、逐仓/杠杆自动配置、启动对账（`reconciliation=True`）、`--dry-run`；策略配置通过 `--config` 从仓库外部传入。
- `binance_rest.py` 只读查询订单、成交、资金费、账户保证金、仓位和手续费折算价格。

## 实盘保护和重启核对

- 每个账户、环境、策略各用独立运行目录，`--dry-run` 也单独使用目录。启动器会检查已记录的环境、品种和策略 ID。旧库没有环境标记时会参考上次快照。程序无法据此识别同一环境下的不同交易账户。
- 升级前先停机并备份运行目录。首次打开数据库会自动增加费用表和索引。启动时撤销本策略的入场买单，保留已有卖单，预热指标并恢复库存、锚点、止盈、风控和成交限速状态。旧库中未记录的历史风控状态无法完整恢复。
- 实盘和测试网按本地订单编号核对归属，发现同品种外部挂单会暂停新买单，不会撤销外部订单。即使净仓位不变也会按成交编号补账。每天复查历史，确认无遗漏后再推进查询起点。
- `risk.max_quote_age_sec` 默认为 15 秒。`risk.bar_grace_sec` 默认为 15 秒，分别加在 1 分钟和指标周期之后。任一行情过期时撤销本策略的入场单，保留卖单。控制文件不存在时默认允许买入，已有文件无法读取或 `pause_buy` 不是 JSON 布尔值时暂停买入。
- 资金费按交易所流水编号记账，外币费用按对应交易对在费用发生前最后一根已收盘的 1 分钟 K 线收盘价估算。费用无法核实或折算时暂停买入并重试。全仓使用账户保证金与仓位信息，全部挂单成交后的强平价是基于当前其他仓位和配置维持保证金率的估算。

### 出现暂停或停机告警时

1. 查看 `state.latest.json` 的 `risk_reasons`、`preflight_reasons`、`external_orders`、`account_ready` 和 `costs_verified`。批量买单预检计入在途和待撤单，只提交符合预算、可用保证金和强平距离限制的部分。
2. 出现 `history_unverified`、`submit_unverified` 或 `cancel_unverified` 时，先核对交易所的订单、逐笔成交和本地库存，再重启复核。查询跨度超过程序设置的 89 天时会阻止自动恢复，包括旧库首次回补资金费的情况。保留原库和交易所历史记录供人工对账。
3. 停机后查看快照的 `shutdown_pending` 和 `actions.jsonl` 中的 `shutdown_unconfirmed`。停机等待期为 5 秒，仍未收到终态回报时需在交易所核对剩余买单。强制结束进程可能来不及写出告警。

## 约束

- 不在 Nautilus 回调里写策略逻辑（网格、止盈、Runner、风控都在 `apg/core/`）。
- 只有 `nautilus/` 可以 import `nautilus_trader`；`apg/` 不依赖本目录。
- 完整启动与运维命令见仓库根 `README.md`。

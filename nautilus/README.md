# nautilus — NautilusTrader 运行层

APG 的 NautilusTrader 专用适配层（对齐官方稳定版 **`v1.231.0`**）：只做「Nautilus 事件 ↔ `apg/` 策略核心」的翻译、订单生命周期管理与本地只读状态发布。

## 文件

- `state.py`：原子快照发布器（`state.latest.json`）、动作流（`actions.jsonl`）、不停机控制文件（`control.json`），零 Nautilus 依赖，供 CLI 与只读 Web 服务使用。
- `strategy.py`：`APGNautilusStrategy(Strategy)`——订阅 1m/5m bar 与 quote tick，启动拉取历史 K 线预热，全部策略计算委托 `apg/core/StrategyCore`，`Post-Only` 买单 + `Reduce-Only` 止盈/Runner 卖单，SQLite WAL 持久化，优雅停机时只撤买单、保留全部止盈/底仓卖单。
- `live.py`：`TradingNode` 入口，支持 `--env testnet|live`、逐仓/杠杆自动配置、启动对账（`reconciliation=True`）、`--dry-run`；策略配置通过 `--config` 从仓库外部传入。
- `binance_rest.py`：币安 `/fapi/v1/userTrades` 权威离线补账（零第三方依赖）。

## 约束

- 不在 Nautilus 回调里写策略逻辑（网格、止盈、Runner、风控都在 `apg/core/`）。
- 只有 `nautilus/` 可以 import `nautilus_trader`；`apg/` 不依赖本目录。
- 完整启动与运维命令见仓库根 `README.md`。

# AGENTS.md — APG 框架开发规则

BTCUSDC 永续单向做多网格框架，运行层专用 **NautilusTrader `v1.231.0`**。本仓库只包含框架代码、通用测试与示例配置模板；使用与启动命令见 [README.md](README.md)。

## 目录与依赖边界

- `apg/`（`core/`、`store/`、`backtest/`）：纯 Python + Pydantic + `Decimal`，**严禁 import `nautilus_trader` 或 `nautilus/`**，可脱离框架单测与回测。
- `nautilus/`：NautilusTrader `v1.231.0` 运行层适配与状态发布（见 [nautilus/README.md](nautilus/README.md)），只做事件翻译与订单管理，不写策略逻辑。
- `configs/`：仅保留示例模板 `example.json`（见 [configs/README.md](configs/README.md)）；真实策略配置通过 `--config` 从仓库外传入。
- `tests/`：pytest 单测与集成测试；不新增其他交易框架的适配层。

## 红线与开发约定

1. **不提交敏感与运行态资产**：严禁提交真实策略参数配置、API Key / `.env`、运行态产物（`apg.db`、`state.latest.json`、`actions.jsonl`、`control.json`、`logs/`、`runtime/`）、实盘收益、主机信息或本机绝对路径与用户名。
2. **本机不跑实盘，直接改本仓库工作区**，不要为试改再开 worktree 或旁路目录。只有本机真有进程占着这份代码时才另开 worktree。VPS 实盘不受本地修改影响，未获授权不要部署。
3. **不造数据**：禁止伪造 K 线、成交或权益序列；回测只用真实交易所历史行情。
4. **数值精度**：金额、数量、价格一律用 `Decimal`；指标计算内部可用 `float`，进入账本或下单前转 `Decimal`。
5. **参数入模型**：每个策略参数必须定义在 `apg/core/config.py` 的 Pydantic 模型中并带默认值。

## 测试与提交

- 提交前运行 `pytest -q`（虚拟环境内用 `<venv>/bin/python -m pytest -q`；未安装 `nautilus_trader` 时集成测试自动跳过）。
- 提交前先看 `git status`，只 `git add` 自己改的文件；不 `--amend` 他人提交、不 `reset --hard`、不 `push --force`。提交信息写清改了什么、为什么，末尾加两行自定义 trailer：

  ```
  Agent: <工具名>
  Model: <实际模型名>
  ```

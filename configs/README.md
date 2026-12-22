# configs

这里只放示例配置模板，**真实的策略参数配置不要放进本仓库**。

- `example.json`：最小可用配置模板，未填写的字段使用 `apg/core/config.py` 中 `APGConfig` 的默认值。
- 实际运行时通过 `--config /path/to/your_strategy.json` 从仓库外部传入，例如：

```bash
../.venv/bin/python -m nautilus.live --config /path/to/your_strategy.json --env testnet --data-dir /path/to/runtime
../.venv/bin/python -m apg.backtest.run --data /path/to/csv --start 2024-01-04 --end 2024-07-04 \
  --config /path/to/your_strategy.json --variants apg_full --out /path/to/output
```

完整的参数字段与默认值见 `apg/core/config.py`。

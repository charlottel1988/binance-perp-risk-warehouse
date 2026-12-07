# 数据处理流程与模块调用关系 (`PIPELINE_FLOW.md`)

## 1. 端到端数据流（Medallion 分层架构）

```
[Binance Vision S3 + FAPI]
          │
          ▼  (1) src/ingest/binance_vision.py
[Bronze: data/raw/*.zip + data/manifest.csv + data/universe.json]
          │
          ▼  (2) src/etl/parse.py  ←── 被 src/etl/build_silver.py 调用
[Silver: DuckDB data/warehouse.duckdb]
   ├── silver.klines_8h
   ├── silver.premium_8h
   ├── silver.funding
   ├── silver.metrics_5m
   ├── silver.dim_symbol
   ├── meta.etl_file_log    (增量幂等审计)
   └── meta.dq_results      (14 项自动化 DQ 审计 -> data/dq_report.md)
          │
          ▼  (3) src/mart/build_gold.py
[Gold: DuckDB data/warehouse.duckdb]
   ├── gold.perp_panel_8h       (8h 严格对齐特征宽表)
   ├── gold.risk_alerts_8h      (5 规则风控引擎 + 0-100 风险分 + 4 级分层)
   └── gold.delisting_pre_study (已下架合约退市前 30 天衰减汇总)
          │
          ▼  (4) src/analysis/market_risk_report.py
[Deliverables: reports/market_risk_report.md + reports/figures/*.png]
```

## 2. 模块职责与调用关系

| 执行顺序 | 模块路径 | 核心入口 | 关键工程特性 |
|---|---|---|---|
| Step 1 | `src/ingest/binance_vision.py` | `python -m src.ingest.binance_vision download --start 2023-01 --workers 16` | 多线程并发下载、SHA-256 `.CHECKSUM` 校验、`.part` 原子写入、404 记入 `manifest.csv` 防重复请求、包含已下架合约防幸存者偏差、API `HTTP 451` 自动回退复用本地 `universe.json` |
| Step 2 | `src/etl/parse.py` | 被 `build_silver.py` 调用（纯 pandas 无 DB 依赖，方便单测） | 兼容无表头旧 CSV、兼容 2025 微秒级时间戳、资金费毫秒抖动取整、5m 指标排序去重、零成交「僵尸 K 线」标记 `is_tradable = False` |
| Step 3 | `src/etl/build_silver.py` | `python -m src.etl.build_silver load` | 基于 `meta.etl_file_log` (path + sha256) 实现增量入库与 `INSERT OR REPLACE` 幂等更新；入库后自动重建 `silver.dim_symbol` 并跑 14 项 DQ 检查输出 `data/dq_report.md` |
| Step 4 | `src/mart/build_gold.py` | `python -m src.mart.build_gold` | 使用 DuckDB `time_bucket` 将动态 8h/4h/1h 资金费与 5m 持仓/多空比 $O(N)$ 哈希聚合到 8h K 线；对 DQ 检出的非正脏数据做防御性置空；生成无未来函数滚动特征、前向评估标签与 5 规则风控引擎 |
| Step 5 | `src/analysis/market_risk_report.py` | `python -m src.analysis.market_risk_report` | 回测规则引擎（分等级 + 单规则 + 阈值扫描）、样本外 OOT 训练 `HistGradientBoostingClassifier`、对比退市前兆、评估主流合约截面因子 Rank IC / ICIR / 多空毛收益，生成 Markdown 报告与 3 张图表 |
| Test | `tests/test_pipeline.py` | `pytest -v` | 验证无表头/微秒时间戳/僵尸 K 线、资金费抖动与动态间隔、5m 乱序去重、`time_bucket` 无未来函数对齐 |

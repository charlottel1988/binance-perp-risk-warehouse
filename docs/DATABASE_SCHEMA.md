# 数据库 Schema、DDL、数据字典与实际统计 (`warehouse.duckdb`)

所有字段类型、主键、行数与时间范围均直接从本地 `data/warehouse.duckdb` 实时查询导出。

## 表清单总览

| Schema | 表名 | 实际行数 | 粒度 / 主键 | 说明 |
|---|---|---|---|---|
| `silver` | `dim_symbol` | 469 | `(symbol)` | 合约维表（上市/最后可交易时间、僵尸 K 线数、是否已下架） |
| `silver` | `funding` | 814,397 | `(symbol, funding_time)` | 每次资金费率结算（含动态间隔 `interval_h`：8h/4h/1h） |
| `silver` | `klines_8h` | 751,605 | `(symbol, open_time)` | 8h K 线（OHLCV、主动买入额、僵尸 K 线标记 `is_tradable`） |
| `silver` | `metrics_5m` | 24,009,063 | `(symbol, ts)` | 5 分钟持仓量、大户多空比、全市场多空比、主动买卖比 |
| `silver` | `premium_8h` | 610,893 | `(symbol, open_time)` | 8h 永续溢价指数 K 线（基差） |
| `gold` | `delisting_pre_study` | 5 | `(lifecycle_bucket)` | 已下架合约退市前 30 天各时间窗风险与流动性衰减汇总表 |
| `gold` | `perp_panel_8h` | 569,348 | `(symbol, open_time)` | 8h 严格对齐特征与风险宽表（仅可交易 K 线，无未来函数） |
| `gold` | `risk_alerts_8h` | 569,348 | `(symbol, open_time)` | 市场风控规则引擎明细表（5 条规则 Flag + 0-100 风险分 + 分级） |
| `meta` | `dq_results` | 14 | `(run_at, tbl, check_name)` | 14 项自动化数据质量检查历史记录表 |
| `meta` | `etl_file_log` | 129,230 | `(path)` | 已入库文件 SHA-256 审计表（实现增量与幂等） |

## 表间关系（ER 逻辑）

- `silver.klines_8h (symbol, open_time)` 作为主事实表，左连接 `silver.premium_8h (symbol, open_time)` 与 `silver.dim_symbol (symbol)`。
- `silver.funding (symbol, funding_time)` 通过 `time_bucket(INTERVAL '8 hours', funding_time - INTERVAL '1 second')` 映射为 `(symbol, open_time)` 后左连接至 `silver.klines_8h`。
- `silver.metrics_5m (symbol, ts)` 通过 `time_bucket(INTERVAL '8 hours', ts)` 降频聚合为 `(symbol, open_time)` 后左连接至 `silver.klines_8h`。
- `gold.perp_panel_8h` 衍生 `gold.risk_alerts_8h`（1:1 映射），`gold.risk_alerts_8h` 按 `lifecycle_bucket` 聚合产出 `gold.delisting_pre_study`。

## `silver.dim_symbol`（共 `469` 行）

- **主键 / 粒度**：`(symbol)`
- **业务说明**：合约维表（上市/最后可交易时间、僵尸 K 线数、是否已下架）

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `symbol` | `VARCHAR` | YES |  |
| `first_bar` | `TIMESTAMP WITH TIME ZONE` | YES |  |
| `last_bar` | `TIMESTAMP WITH TIME ZONE` | YES |  |
| `first_tradable_bar` | `TIMESTAMP WITH TIME ZONE` | YES |  |
| `last_tradable_bar` | `TIMESTAMP WITH TIME ZONE` | YES |  |
| `n_bars` | `BIGINT` | YES |  |
| `n_zombie_bars` | `BIGINT` | YES |  |
| `total_quote_volume` | `DOUBLE` | YES |  |
| `n_funding_intervals` | `BIGINT` | YES |  |
| `current_interval_h` | `BIGINT` | YES |  |
| `is_delisted` | `BOOLEAN` | YES |  |

## `silver.funding`（共 `814,397` 行）

- **主键 / 粒度**：`(symbol, funding_time)`
- **业务说明**：每次资金费率结算（含动态间隔 `interval_h`：8h/4h/1h）

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `symbol` | `VARCHAR` | NO | PRI |
| `funding_time` | `TIMESTAMP WITH TIME ZONE` | NO | PRI |
| `interval_h` | `BIGINT` | YES |  |
| `funding_rate` | `DOUBLE` | YES |  |
| `raw_calc_ms` | `BIGINT` | YES |  |
| `source` | `VARCHAR` | YES |  |

## `silver.klines_8h`（共 `751,605` 行）

- **主键 / 粒度**：`(symbol, open_time)`
- **业务说明**：8h K 线（OHLCV、主动买入额、僵尸 K 线标记 `is_tradable`）

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `symbol` | `VARCHAR` | NO | PRI |
| `open_time` | `TIMESTAMP WITH TIME ZONE` | NO | PRI |
| `open` | `DOUBLE` | YES |  |
| `high` | `DOUBLE` | YES |  |
| `low` | `DOUBLE` | YES |  |
| `close` | `DOUBLE` | YES |  |
| `volume` | `DOUBLE` | YES |  |
| `quote_volume` | `DOUBLE` | YES |  |
| `n_trades` | `BIGINT` | YES |  |
| `taker_buy_quote` | `DOUBLE` | YES |  |
| `is_tradable` | `BOOLEAN` | YES |  |

## `silver.metrics_5m`（共 `24,009,063` 行）

- **主键 / 粒度**：`(symbol, ts)`
- **业务说明**：5 分钟持仓量、大户多空比、全市场多空比、主动买卖比

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `symbol` | `VARCHAR` | NO | PRI |
| `ts` | `TIMESTAMP WITH TIME ZONE` | NO | PRI |
| `oi_contracts` | `DOUBLE` | YES |  |
| `oi_usd` | `DOUBLE` | YES |  |
| `top_acct_ls` | `DOUBLE` | YES |  |
| `top_pos_ls` | `DOUBLE` | YES |  |
| `global_acct_ls` | `DOUBLE` | YES |  |
| `taker_buy_sell` | `DOUBLE` | YES |  |

## `silver.premium_8h`（共 `610,893` 行）

- **主键 / 粒度**：`(symbol, open_time)`
- **业务说明**：8h 永续溢价指数 K 线（基差）

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `symbol` | `VARCHAR` | NO | PRI |
| `open_time` | `TIMESTAMP WITH TIME ZONE` | NO | PRI |
| `prem_open` | `DOUBLE` | YES |  |
| `prem_high` | `DOUBLE` | YES |  |
| `prem_low` | `DOUBLE` | YES |  |
| `prem_close` | `DOUBLE` | YES |  |

## `gold.delisting_pre_study`（共 `5` 行）

- **主键 / 粒度**：`(lifecycle_bucket)`
- **业务说明**：已下架合约退市前 30 天各时间窗风险与流动性衰减汇总表

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `lifecycle_bucket` | `VARCHAR` | YES |  |
| `n_bars` | `BIGINT` | YES |  |
| `n_symbols` | `BIGINT` | YES |  |
| `median_8h_vol_usd` | `DOUBLE` | YES |  |
| `avg_vol_ratio_7d_30d` | `DOUBLE` | YES |  |
| `avg_rv_7d_ann` | `DOUBLE` | YES |  |
| `avg_abs_funding_bps` | `DOUBLE` | YES |  |
| `avg_abs_basis_bps` | `DOUBLE` | YES |  |
| `tail_risk_24h_rate` | `DOUBLE` | YES |  |
| `liquidity_dryup_flag_rate` | `DOUBLE` | YES |  |
| `avg_risk_score` | `DOUBLE` | YES |  |

## `gold.perp_panel_8h`（共 `569,348` 行）

- **主键 / 粒度**：`(symbol, open_time)`
- **业务说明**：8h 严格对齐特征与风险宽表（仅可交易 K 线，无未来函数）

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `symbol` | `VARCHAR` | YES |  |
| `open_time` | `TIMESTAMP WITH TIME ZONE` | YES |  |
| `open` | `DOUBLE` | YES |  |
| `high` | `DOUBLE` | YES |  |
| `low` | `DOUBLE` | YES |  |
| `close` | `DOUBLE` | YES |  |
| `volume` | `DOUBLE` | YES |  |
| `quote_volume` | `DOUBLE` | YES |  |
| `n_trades` | `BIGINT` | YES |  |
| `taker_buy_quote` | `DOUBLE` | YES |  |
| `taker_buy_ratio` | `DOUBLE` | YES |  |
| `prem_open` | `DOUBLE` | YES |  |
| `prem_high` | `DOUBLE` | YES |  |
| `prem_low` | `DOUBLE` | YES |  |
| `prem_close` | `DOUBLE` | YES |  |
| `funding_8h_sum` | `DOUBLE` | YES |  |
| `funding_annualized` | `DOUBLE` | YES |  |
| `n_settlements` | `BIGINT` | YES |  |
| `min_interval_h` | `BIGINT` | YES |  |
| `funding_regime_shifted` | `BOOLEAN` | YES |  |
| `oi_usd_close` | `DOUBLE` | YES |  |
| `oi_usd_mean` | `DOUBLE` | YES |  |
| `oi_usd_max` | `DOUBLE` | YES |  |
| `top_acct_ls_close` | `DOUBLE` | YES |  |
| `top_pos_ls_close` | `DOUBLE` | YES |  |
| `global_acct_ls_close` | `DOUBLE` | YES |  |
| `taker_buy_sell_mean` | `DOUBLE` | YES |  |
| `n_metrics_pts` | `BIGINT` | YES |  |
| `smart_money_divergence` | `DOUBLE` | YES |  |
| `oi_to_vol_ratio` | `DOUBLE` | YES |  |
| `is_delisted` | `BOOLEAN` | YES |  |
| `last_tradable_bar` | `TIMESTAMP WITH TIME ZONE` | YES |  |
| `days_to_delist` | `DOUBLE` | YES |  |
| `ret_8h` | `DOUBLE` | YES |  |
| `oi_change_8h` | `DOUBLE` | YES |  |
| `bar_range_8h` | `DOUBLE` | YES |  |
| `fwd_ret_8h` | `DOUBLE` | YES |  |
| `fwd_ret_24h` | `DOUBLE` | YES |  |
| `fwd_max_drawdown_24h` | `DOUBLE` | YES |  |
| `fwd_max_runup_24h` | `DOUBLE` | YES |  |
| `fwd_funding_8h` | `DOUBLE` | YES |  |
| `rv_7d_ann` | `DOUBLE` | YES |  |
| `funding_zscore_30d` | `DOUBLE` | YES |  |
| `basis_zscore_30d` | `DOUBLE` | YES |  |
| `oi_change_zscore_30d` | `DOUBLE` | YES |  |
| `quote_vol_7d_avg` | `DOUBLE` | YES |  |
| `quote_vol_30d_avg` | `DOUBLE` | YES |  |
| `vol_ratio_7d_30d` | `DOUBLE` | YES |  |
| `fwd_tail_risk_24h` | `BOOLEAN` | YES |  |
| `cross_sec_vol_rank` | `DOUBLE` | YES |  |

## `gold.risk_alerts_8h`（共 `569,348` 行）

- **主键 / 粒度**：`(symbol, open_time)`
- **业务说明**：市场风控规则引擎明细表（5 条规则 Flag + 0-100 风险分 + 分级）

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `symbol` | `VARCHAR` | YES |  |
| `open_time` | `TIMESTAMP WITH TIME ZONE` | YES |  |
| `close` | `DOUBLE` | YES |  |
| `quote_volume` | `DOUBLE` | YES |  |
| `quote_vol_7d_avg` | `DOUBLE` | YES |  |
| `cross_sec_vol_rank` | `DOUBLE` | YES |  |
| `is_delisted` | `BOOLEAN` | YES |  |
| `days_to_delist` | `DOUBLE` | YES |  |
| `funding_8h_sum` | `DOUBLE` | YES |  |
| `funding_annualized` | `DOUBLE` | YES |  |
| `funding_zscore_30d` | `DOUBLE` | YES |  |
| `funding_regime_shifted` | `BOOLEAN` | YES |  |
| `prem_close` | `DOUBLE` | YES |  |
| `basis_zscore_30d` | `DOUBLE` | YES |  |
| `oi_usd_close` | `DOUBLE` | YES |  |
| `oi_change_8h` | `DOUBLE` | YES |  |
| `oi_to_vol_ratio` | `DOUBLE` | YES |  |
| `top_pos_ls_close` | `DOUBLE` | YES |  |
| `smart_money_divergence` | `DOUBLE` | YES |  |
| `vol_ratio_7d_30d` | `DOUBLE` | YES |  |
| `rv_7d_ann` | `DOUBLE` | YES |  |
| `bar_range_8h` | `DOUBLE` | YES |  |
| `taker_buy_ratio` | `DOUBLE` | YES |  |
| `fwd_ret_24h` | `DOUBLE` | YES |  |
| `fwd_max_drawdown_24h` | `DOUBLE` | YES |  |
| `fwd_max_runup_24h` | `DOUBLE` | YES |  |
| `fwd_tail_risk_24h` | `BOOLEAN` | YES |  |
| `flag_extreme_funding` | `BOOLEAN` | YES |  |
| `flag_basis_depeg` | `BOOLEAN` | YES |  |
| `flag_leverage_squeeze` | `BOOLEAN` | YES |  |
| `flag_liquidity_dryup` | `BOOLEAN` | YES |  |
| `flag_extreme_vol` | `BOOLEAN` | YES |  |
| `risk_score` | `DOUBLE` | YES |  |
| `risk_tier` | `VARCHAR` | YES |  |

## `meta.dq_results`（共 `14` 行）

- **主键 / 粒度**：`(run_at, tbl, check_name)`
- **业务说明**：14 项自动化数据质量检查历史记录表

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `run_at` | `TIMESTAMP WITH TIME ZONE` | YES |  |
| `tbl` | `VARCHAR` | YES |  |
| `check_name` | `VARCHAR` | YES |  |
| `severity` | `VARCHAR` | YES |  |
| `n_bad` | `BIGINT` | YES |  |
| `n_total` | `BIGINT` | YES |  |
| `detail` | `VARCHAR` | YES |  |

## `meta.etl_file_log`（共 `129,230` 行）

- **主键 / 粒度**：`(path)`
- **业务说明**：已入库文件 SHA-256 审计表（实现增量与幂等）

| 字段名 | DuckDB 类型 | 可空 | 主键 |
|---|---|---|---|
| `path` | `VARCHAR` | NO | PRI |
| `sha256` | `VARCHAR` | YES |  |
| `target` | `VARCHAR` | YES |  |
| `n_rows` | `BIGINT` | YES |  |
| `loaded_at` | `TIMESTAMP WITH TIME ZONE` | YES |  |

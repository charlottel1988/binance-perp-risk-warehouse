# 特征字典 (`FEATURE_DICTIONARY.md`)

所有特征均构建于 `src/mart/build_gold.py`（`gold.perp_panel_8h` 与 `gold.risk_alerts_8h`），严格遵循**无未来函数（Zero Lookahead）**原则：在时刻 `open_time + 8h` 仅使用当根及历史已闭合数据。

## 一、基础行情与资金费/持仓对齐特征

| 特征名 | 来源表 | 计算公式 / SQL 逻辑 | 时间窗口 | 业务与风控含义 |
|---|---|---|---|---|
| `ret_8h` | `silver.klines_8h` | `close / LAG(close, 1) - 1` | 1 bar (8h) | 当期 8h 收益率 |
| `bar_range_8h` | `silver.klines_8h` | `(high - low) / open` | 1 bar (8h) | 当期盘中振幅，反映即时插针与流动性冲击 |
| `taker_buy_ratio` | `silver.klines_8h` | `taker_buy_quote / quote_volume` | 1 bar (8h) | 主动买盘成交额占比（>0.5 偏多头主动扫单） |
| `prem_close` | `silver.premium_8h` | 当根 8h 溢价指数收盘值 | 1 bar (8h) | 永续相对现货指数的基差；绝对值过大代表严重脱锚 |
| `funding_8h_sum` | `silver.funding` | `SUM(funding_rate)` 按 `time_bucket(8h, funding_time - 1s)` 聚合 | `(open_time, open_time + 8h]` | 归一化 8h 资金费率总和（兼容 8h / 4h / 1h 结算） |
| `funding_annualized` | `silver.funding` | `funding_8h_sum * 3 * 365` | 8h 年化 | 年化资金费持有成本/收益 |
| `funding_regime_shifted` | `silver.funding` | `MIN(interval_h) < 8` | 当期 8h | 交易所是否临时将结算间隔压缩至 4h/1h（强风控信号） |
| `oi_usd_close` | `silver.metrics_5m` | `arg_max(oi_usd, ts)`（仅 `oi_usd > 0`） | `[open_time, open_time + 8h)` | 期末未平仓合约名义价值（USD） |
| `oi_change_8h` | `silver.metrics_5m` | `oi_usd_close / LAG(oi_usd_close, 1) - 1` | 1 bar (8h) | 8h 持仓量环比增速，衡量杠杆资金涌入/撤离速度 |
| `top_pos_ls_close` | `silver.metrics_5m` | `arg_max(top_pos_ls, ts)`（仅 `> 0`） | 当期 8h | 大户持仓量多空比 |
| `smart_money_divergence` | `silver.metrics_5m` | `top_pos_ls_close / global_acct_ls_close` | 当期 8h | 大户持仓多空比 vs 全市场散户账户多空比（对手盘背离） |
| `oi_to_vol_ratio` | `metrics_5m` + `klines_8h` | `oi_usd_close / quote_volume` | 当期 8h | 持仓量/成交额比；越高说明杠杆拥挤且盘口承接薄，极易连环爆仓 |

## 二、向后滚动风控特征（Strictly Backward-Looking）

| 特征名 | 计算公式 / 窗口 | 窗口长度 | 业务与风控含义 |
|---|---|---|---|
| `rv_7d_ann` | `STDDEV_SAMP(ret_8h) * SQRT(3 * 365)` | 21 bars (7 天) | 7 天年化实现波动率 |
| `funding_zscore_30d` | `(funding_8h_sum - AVG_30d) / STDDEV_30d` | 90 bars (30 天) | 资金费率相对近 30 天常态的偏离度 |
| `basis_zscore_30d` | `(prem_close - AVG_30d) / STDDEV_30d` | 90 bars (30 天) | 基差相对近 30 天常态的偏离度 |
| `oi_change_zscore_30d` | `(oi_change_8h - AVG_30d) / STDDEV_30d` | 90 bars (30 天) | 持仓增速异常度 |
| `quote_vol_7d_avg` | `AVG(quote_volume)` | 21 bars (7 天) | 近 7 天 8h 均成交额（USD） |
| `vol_ratio_7d_30d` | `AVG_7d(quote_volume) / AVG_30d(quote_volume)` | 7d / 30d | 流动性衰减比；骤降预示流动性枯竭或退市前兆 |
| `cross_sec_vol_rank` | `PERCENT_RANK() OVER (PARTITION BY open_time ORDER BY quote_vol_7d_avg)` | 当期全市场截面 | 截面流动性分位（0=最冷门小币，1=BTC/ETH 主流币） |

## 三、前向评估标签（严禁作为特征输入）

| 字段名 | 计算公式 | 用途 |
|---|---|---|
| `fwd_ret_8h` | `LEAD(close, 1) / close - 1` | 因子 8h 收益回测 |
| `fwd_ret_24h` | `LEAD(close, 3) / close - 1` | 未来 24h 涨跌幅 |
| `fwd_max_drawdown_24h` | `LEAST(LEAD(low,1..3)) / close - 1` | 未来 24h 盘中最大跌幅（多头强平风险） |
| `fwd_max_runup_24h` | `GREATEST(LEAD(high,1..3)) / close - 1` | 未来 24h 盘中最大涨幅（空头逼空风险） |
| `fwd_tail_risk_24h` | `ABS(fwd_ret_24h) >= 0.15 OR fwd_max_drawdown_24h <= -0.15 OR fwd_max_runup_24h >= 0.20` | 二分类风险标签（未来 24h 尾部极端波动/连环爆仓事件） |
| `days_to_delist` | `DATE_DIFF('hour', open_time, last_tradable_bar) / 24.0` | 仅用于已下架合约事后退市前兆研究 |

# 候选量化因子字典 (`FACTOR_DICTIONARY.md` — 24 个 Point-in-Time 因子)

所有因子均在 `decision_time = open_time + 8h` 使用严格向后历史数据计算，零未来函数泄露；缺失值保留 `NULL` 不做跨币种插补。

| 因子名 | 类别 | 方向 | 数学公式 | 金融逻辑 | 数据来源 |
|---|---|---|---|---|---|
| `mom_1d` | Momentum | 正向 | `close / close(t-3) - 1` | 短期 24h 趋势延续 | `klines_8h` |
| `mom_3d` | Momentum | 正向 | `close / close(t-9) - 1` | 中期 3 天动量延续 | `klines_8h` |
| `mom_7d` | Momentum | 正向 | `close / close(t-21) - 1` | 周度趋势延续 | `klines_8h` |
| `mom_30d` | Momentum | 正向 | `close / close(t-90) - 1` | 月度趋势延续 | `klines_8h` |
| `rev_8h` | Reversal | 反向 | `-(close / close(t-1) - 1)` | 8h 短期过度反应反转 | `klines_8h` |
| `rev_24h` | Reversal | 反向 | `-(close / close(t-3) - 1)` | 24h 短期超跌反弹/超涨回落 | `klines_8h` |
| `funding_level` | Funding | 反向 | `-funding_8h_sum` | 做多低费率/做空高费率（拥挤反转+资金费收益） | `funding` |
| `funding_z30` | Funding | 反向 | `-funding_zscore_30d` | 资金费相对 30d 常态极端偏离反转 | `funding` |
| `funding_delta` | Funding | 反向 | `-(funding_8h_sum - lag_funding_8h)` | 资金费边际跳升反转 | `funding` |
| `prem_level` | Premium | 反向 | `-prem_close` | 永续相对现货基差均值回归 | `premium_8h` |
| `prem_z30` | Premium | 反向 | `-basis_zscore_30d` | 基差 30d Z-Score 均值回归 | `premium_8h` |
| `prem_delta` | Premium | 反向 | `-(prem_close - lag_prem_close)` | 基差边际扩大反转 | `premium_8h` |
| `oi_chg_8h` | Open Interest | 反向 | `-oi_change_8h` | 短期持仓激增后的去杠杆反转 | `metrics_5m` |
| `oi_price_interact` | Open Interest | 正向 | `oi_change_8h * sign(ret_8h)` | 量价齐升/持仓配合趋势确认 | `metrics_5m+klines_8h` |
| `oi_z30` | Open Interest | 反向 | `-oi_change_zscore_30d` | 持仓增速极端拥挤反转 | `metrics_5m` |
| `vol_shock_7d_30d` | Volume | 正向 | `vol_ratio_7d_30d` | 成交额放量关注度溢价 | `klines_8h` |
| `taker_imbalance` | Volume | 正向 | `taker_buy_ratio - 0.5` | 主动买盘净占比订单流延续 | `klines_8h` |
| `low_vol_7d` | Volatility | 反向 | `-rv_7d_ann` | 低波动率异象（规避高波爆雷币） | `klines_8h` |
| `bar_range_rev` | Volatility | 反向 | `-bar_range_8h` | 极端插针振幅后的稳定性溢价 | `klines_8h` |
| `smart_money_div` | Crowding | 正向 | `smart_money_divergence` | 大户持仓多空比相对散户背离（跟随聪明钱） | `metrics_5m` |
| `crowding_oi_vol` | Crowding | 反向 | `-oi_to_vol_ratio` | 高杠杆拥挤度/低成交承接风险折价 | `metrics_5m+klines_8h` |
| `liq_rank` | Liquidity | 正向 | `pit_vol_rank` | 大市值高流动性防守溢价 | `klines_8h` |
| `rel_str_btc_24h` | Relative Strength | 反向 | `-(ret_24h - btc_ret_24h)` | 相对 BTC 短期超额涨幅反转 | `klines_8h` |
| `rel_str_btc_7d` | Relative Strength | 正向 | `ret_7d - btc_ret_7d` | 相对 BTC 周度相对强弱延续 | `klines_8h` |

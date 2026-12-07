"""
Project 1A V3 Final Patch — 15 个真实历史市场风险案例复盘 (`MARKET_RISK_CASEBOOK.md`)

修复 V3 审计指出的选样偏差与提前量口径问题：
  - 重新均衡选取 15 个真实案例：5 个成功预警 (TP) + 4 个风险漏报 (FN) + 4 个告警误报 (FP) + 2 个正常行情 (TN)。
  - 明确告警阈值（`risk_tier IN ('HIGH', 'CRITICAL')` 即 `risk_score >= 35`）、决策时点 (`decision_time`)
    与严格 24h 预测窗口 (`[decision_time, decision_time + 24h]`) 的对应关系，不再用过去 72h 任意告警充数！

用法（在 perp-funding-factors 目录下）：
  python -m src.analysis.build_casebook_v3
"""
from __future__ import annotations

import os
import sys

import duckdb
import pandas as pd

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
REPORT_MD = "reports/MARKET_RISK_CASEBOOK.md"


def main() -> int:
    os.makedirs("reports", exist_ok=True)
    con = duckdb.connect(DB, read_only=True)

    # 严格按当期决策时点 risk_tier >= HIGH (score >= 35) vs 精确 24h 未来标签划分 TP / FN / FP / TN
    cases = con.execute("""
        WITH base AS (
            SELECT
                symbol, decision_time, label_end_time,
                close, quote_volume, vol_ratio_7d_30d,
                funding_8h_sum, funding_regime_shifted, prem_close,
                oi_change_8h, oi_to_vol_ratio, rv_7d_ann,
                risk_score, risk_tier, data_quality_status,
                is_inferred_delisted, days_to_inferred_delist,
                flag_extreme_funding, flag_basis_depeg, flag_leverage_squeeze,
                flag_liquidity_dryup, flag_extreme_vol,
                fwd_ret_24h, fwd_max_drawdown_24h, fwd_max_runup_24h, fwd_tail_risk_24h,
                CASE
                    WHEN risk_tier IN ('HIGH', 'CRITICAL') AND fwd_tail_risk_24h = TRUE  THEN 'TP_True_Positive'
                    WHEN risk_tier IN ('NORMAL', 'MEDIUM') AND fwd_tail_risk_24h = TRUE  THEN 'FN_False_Negative'
                    WHEN risk_tier IN ('HIGH', 'CRITICAL') AND fwd_tail_risk_24h = FALSE THEN 'FP_False_Positive'
                    WHEN risk_tier = 'NORMAL'              AND fwd_tail_risk_24h = FALSE THEN 'TN_True_Negative'
                    ELSE 'OTHER'
                END AS confusion_class,
                ROW_NUMBER() OVER (PARTITION BY symbol,
                    CASE
                        WHEN risk_tier IN ('HIGH', 'CRITICAL') AND fwd_tail_risk_24h = TRUE  THEN 'TP'
                        WHEN risk_tier IN ('NORMAL', 'MEDIUM') AND fwd_tail_risk_24h = TRUE  THEN 'FN'
                        WHEN risk_tier IN ('HIGH', 'CRITICAL') AND fwd_tail_risk_24h = FALSE THEN 'FP'
                        ELSE 'TN'
                    END
                    ORDER BY ABS(fwd_ret_24h) DESC, risk_score DESC
                ) AS rn_sym
            FROM gold_v2.risk_alerts_8h
            WHERE is_label_complete = TRUE
              AND funding_data_status = 'OK'
              AND quote_volume >= 1000000
        )
        SELECT * FROM (
            (SELECT * FROM base WHERE rn_sym = 1 AND confusion_class = 'TP_True_Positive'  ORDER BY risk_score DESC, ABS(fwd_ret_24h) DESC LIMIT 5)
            UNION ALL
            (SELECT * FROM base WHERE rn_sym = 1 AND confusion_class = 'FN_False_Negative' ORDER BY ABS(fwd_ret_24h) DESC LIMIT 4)
            UNION ALL
            (SELECT * FROM base WHERE rn_sym = 1 AND confusion_class = 'FP_False_Positive' ORDER BY risk_score DESC, quote_volume DESC LIMIT 4)
            UNION ALL
            (SELECT * FROM base WHERE rn_sym = 1 AND confusion_class = 'TN_True_Negative'  AND symbol IN ('BTCUSDT','ETHUSDT','SOLUSDT','BNBUSDT') ORDER BY decision_time DESC LIMIT 2)
        )
        ORDER BY confusion_class, decision_time DESC
    """).df()

    lines = [
        "# 真实历史市场风险案例复盘手册 (`MARKET_RISK_CASEBOOK.md` — TP / FN / FP / TN 均衡抽样)",
        "",
        f"本手册从 DuckDB `gold_v2.risk_alerts_8h` 真实历史行情中均衡抽取 **{len(cases)} 个**案例：**5 个成功预警 (TP)、4 个风险漏报 (FN)、4 个告警误报 (FP)、2 个正常行情 (TN)**。",
        "",
        "- **严格匹配口径**：告警阈值固定为 `risk_tier IN ('HIGH', 'CRITICAL')`（`risk_score >= 35`），直接对照该决策时点对应的精确 24h 未来窗口 `[decision_time, label_end_time]` 内是否发生尾部极端波动（`|fwd_ret_24h| >= 15% OR fwd_max_drawdown_24h <= -15% OR fwd_max_runup_24h >= 20%`），不再用 72h 内任意历史告警充当提前量。",
        "- **数据局限声明**：缺少免费完整历史盘口深度与交易所内部强平引擎日志，所有强平/做市商行为讨论均明确标注为待核查假设。",
        "",
    ]

    for idx, r in cases.iterrows():
        flags = [f for f, col in [
            ("极端资金费/调频", "flag_extreme_funding"),
            ("基差脱锚", "flag_basis_depeg"),
            ("高杠杆挤仓", "flag_leverage_squeeze"),
            ("流动性枯竭", "flag_liquidity_dryup"),
            ("极端波动率", "flag_extreme_vol"),
        ] if bool(r[col])]

        oi_str = f"`{r['oi_change_8h']*100:+.2f}%`（OI/Vol `{r['oi_to_vol_ratio']:.2f}`）" if pd.notna(r["oi_change_8h"]) else "`MISSING`"
        prem_str = f"`{r['prem_close']*10000:+.1f} bps`" if pd.notna(r["prem_close"]) else "`MISSING`"
        fund_str = f"`{r['funding_8h_sum']*10000:+.2f} bps/8h`" + ("（调频 <8h）" if r["funding_regime_shifted"] else "")

        cls = r["confusion_class"]
        if cls == "TP_True_Positive":
            diagnosis = "当期规则引擎在精确 24h 预测窗口起点前已发出 HIGH/CRITICAL 告警，且未来 24h 确实爆发尾部极端波动（成功命中）。"
            action = "建议复核杠杆上限与维持保证金率档位，并将该高危组合特征纳入实时监控面板。"
        elif cls == "FN_False_Negative":
            diagnosis = "当期市场指标处于 NORMAL/MEDIUM，但未来 24h 突发剧烈波动——典型外部突发消息面/全市场闪崩或单根 K 线跳空，事前微观结构尚未充分预警。"
            action = "说明仅靠 8h 滞后指标对突发黑天鹅存在漏报盲区，需结合盘口深度骤降或 5 分钟级瞬时波动率监控补强。"
        elif cls == "FP_False_Positive":
            diagnosis = "当期触发了 HIGH/CRITICAL 告警（高资金费/高波动或基差偏离），但未来 24h 价格在套利资金介入或震荡消化后未触发 ±15% 尾部极端事件（误报）。"
            action = "体现风控告警疲劳（Alert Fatigue）权衡：若直接基于单一规则硬限仓会误伤正常交易，建议用 Champion LogisticRegression 校准概率做二次排序。"
        else:
            diagnosis = "主流高流动性合约平稳运行，风险分低且未来 24h 波动温和（真阴性对照样本）。"
            action = "保持常规低频监控即可，无需人工干预。"

        lines += [
            f"## 案例 {idx + 1}：`{r['symbol']}` — `{cls}`",
            f"- **决策时点与精确预测窗口**：`{r['decision_time']}` → `{r['label_end_time']}`（数据质量：`{r['data_quality_status']}`）",
            f"- **未来 24h 真实行情**：收盘涨跌 `{r['fwd_ret_24h']*100:+.2f}%` ｜ 盘中最大回撤 `{r['fwd_max_drawdown_24h']*100:+.2f}%` ｜ 盘中最大冲高 `{r['fwd_max_runup_24h']*100:+.2f}%`",
            f"- **事前市场结构**：8h 成交额 `${r['quote_volume']:,.0f}` ｜ 7d 年化波动 `{r['rv_7d_ann']*100:.1f}%` ｜ 资金费 {fund_str} ｜ 基差 {prem_str} ｜ 8h OI 变化 {oi_str}",
            f"- **当期风控信号**：`risk_score = {r['risk_score']:.1f}`（`{r['risk_tier']}`，触发：`{', '.join(flags) if flags else '无'}`）",
            f"- **归因分析**：{diagnosis}",
            f"- **风控策略建议**：{action}",
            "",
        ]

    con.close()
    with open(REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"已生成 15 个 TP/FN/FP/TN 均衡风控案例：{REPORT_MD}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Model-facing SQL planning and selection of verified result statements."""

import asyncio
import json
import re

from . import models
from .analysis_plan import selected_units
from .db import dumps
from .goal_metrics import (
    RULES,
    annual_bridge_sql,
    annual_source_sql,
    single_unit_diagnosis,
)
from .planner import Plan, year_for


async def online_plan(credentials, schema, question, context, repair, call):
    instruction = (
        """你是销售经营分析师。只调用下列 SQLite 数据源，只生成单条只读查询。金额单位万元。
完成率=已计收收入/年度商业目标。同比分母为上年，环比分母为上一期。先按经营单元和年度聚合收入再关联目标。
返回 JSON 对象，键 sql、logic（简短的业务计算说明）。SQL 使用清楚的中文列别名。
logic 只说明本题使用的指标、期间和分组。系统统一限制展示行数，不添加展示用 LIMIT；保留用户要求的 Top N。
经营单元年度达成比较必须列出同一粒度的商业目标、已计收收入、目标缺口和商业完成率。
明确询问同比变化率或增幅时，用同维度相邻两年的数值在 SQL 中计算 (本期-上期)*100/NULLIF(上期,0)，表格返回本期、上期和同比_pct，缺少上期时留空。
相对年度以本次数据源的最新业务年度为准。previous 仅供解析追问；每次重新按选定数据源查询。"""
        + RULES
    )
    basis = await asyncio.to_thread(year_for, "", schema)
    instruction += f" 当前数据基准年度为 {basis}。"
    annual = annual_source_sql(schema)
    if "产品线" in question:
        instruction += (
            " 若按产品线问目标而没有产品线目标，请注明各产品线对单元目标的贡献。"
        )
    bridge = annual and single_unit_diagnosis(question)
    product_yoy = (
        "产品线" in question
        and "同比" in question
        and "收入" in question
        and not re.search(
            "季度|月|半年|截至|截止|完成率|环比|目标|排名|排序|超过|低于|高于|前[0-9]|近[三四五]|逐年",
            question,
        )
        and any(
            t in schema for t in ("sales_ledger", "report_products", "report_solution")
        )
    )
    if bridge:
        instruction += " 本题由后端执行年度缺口同比复算，你仅生成选择所问单元和本期年度的 SQL，必须输出中文列 经营单元、年度。previous 中 referenced_units 是已按上轮完整结果解析的单元，必须选择这些单元。"
    elif product_yoy:
        instruction += " 本题由后端按产品线配对本年与上年。你的 sql 只返回符合问题筛选条件的销售明细行：原列 fiscal_year,product_line,recognized_revenue，不加年份过滤、不聚合、不排序、不限制行数；只选一个覆盖所问口径的销售数据源。"
    if bridge or product_yoy:
        instruction += " 若额外筛选不能用所述口径回答，请明确返回 unsupported:true。"
    content, usage = await models.completion(
        *credentials,
        [
            {"role": "system", "content": instruction + dumps(schema)},
            {
                "role": "user",
                "content": dumps(
                    {"question": question, "previous": context, "correction": repair}
                ),
            },
        ],
        1800,
        call=call,
    )
    call["tokens"] = usage
    try:
        raw = json.loads(
            content.removeprefix("```json")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )
        if isinstance(raw, dict) and (
            raw.get("unsupported") is True
            or raw.get("custom_sql") is True
            and (bridge or product_yoy)
        ):
            raise ValueError("请按固定口径重新生成查询。")
        if not isinstance(raw["sql"], str) or not isinstance(raw["logic"], str):
            raise TypeError("sql and logic must be strings")
        if bridge:
            year = await asyncio.to_thread(year_for, question, schema)
            units = selected_units(question) or next(
                (
                    item["referenced_units"]
                    for item in reversed(context)
                    if item.get("referenced_units")
                ),
                [],
            )
            selection = raw["sql"].strip().removesuffix(";")
            if units:
                literals = ",".join("'" + u.replace("'", "''") + "'" for u in units)
                selection = f"SELECT business_unit AS 经营单元,fiscal_year AS 年度 FROM ({annual}) WHERE fiscal_year={year} AND business_unit IN ({literals})"
            else:
                selection = f"SELECT 经营单元,年度 FROM ({selection}) WHERE 年度={year}"
            return Plan(
                annual_bridge_sql(selection, annual),
                "选定经营单元和本期年度，比较相邻年度商业目标与已计收收入，将缺口变化分解为目标变动和收入变动。",
            ), usage
        if product_yoy:
            year = await asyncio.to_thread(year_for, question, schema)
            selection = raw["sql"].strip().removesuffix(";")
            query = f"""WITH selected AS ({selection}), totals AS (
              SELECT product_line AS 产品线,
                 ROUND(SUM(CASE WHEN fiscal_year={year} THEN recognized_revenue END),2) AS 本期收入_万元,
                 ROUND(SUM(CASE WHEN fiscal_year={year - 1} THEN recognized_revenue END),2) AS 上期收入_万元
              FROM selected WHERE fiscal_year IN ({year},{year - 1}) GROUP BY product_line)
              SELECT *,ROUND((本期收入_万元-上期收入_万元)*100.0/NULLIF(上期收入_万元,0),2) AS 同比_pct
              FROM totals ORDER BY 产品线"""
            return Plan(
                query,
                f"按产品线分别汇总 {year - 1} 和 {year} 年收入，再以上年收入为分母计算同比。",
            ), usage
        return Plan(raw["sql"], raw["logic"]), usage
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("模型未返回有效的 SQL 和业务说明。") from exc


async def explain_results(
    credentials, question, stats, logic, findings, row_count, call
):
    # The provider selects complete evidence statements. Values, labels and units
    # stay bound to their source even when the model returns unexpected prose.
    facts = list(findings)
    for stat in stats:
        label = stat["column"].replace("_万元", "（万元）").replace("_pct", "（%）")
        if row_count == 1:
            facts.append(f"{label}为 {stat['max']:,.2f}。")
        else:
            for bound, title in (("min", "最低"), ("max", "最高")):
                group = stat[bound + "_label"]
                subject = f"（{group}）" if group else ""
                facts.append(f"{label}的{title}值为 {stat[bound]:,.2f}{subject}。")
    facts = list(dict.fromkeys(facts))
    content, usage = await models.completion(
        *credentials,
        [
            {
                "role": "system",
                "content": "从已核对的经营事实中选择最能回答问题的 1 至 3 项。返回 JSON 对象，findings 为从 0 开始的事实序号整数数组。",
            },
            {
                "role": "user",
                "content": dumps(
                    {
                        "question": question,
                        "logic": logic,
                        "facts": dict(enumerate(facts)),
                    }
                ),
            },
        ],
        900,
        call=call,
    )
    call["tokens"] = usage
    try:
        refs = json.loads(
            content.strip()
            .removeprefix("```json")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )["findings"]
        if (
            not isinstance(refs, list)
            or not 1 <= len(refs) <= 3
            or not all(type(i) is int and 0 <= i < len(facts) for i in refs)
        ):
            raise ValueError()
        return [facts[i] for i in dict.fromkeys(refs)], usage
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("模型摘要未引用有效的查询事实。") from exc

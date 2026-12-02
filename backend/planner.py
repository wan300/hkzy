"""Deterministic Chinese business queries used when no compatible model is configured."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .db import INDUSTRIES, LINES, SOURCES, database
from .goal_metrics import (
    BASELINE,
    SOLUTION,
    SOLUTION_RATE,
    SOLUTION_REVENUE,
    TARGET,
    annual_bridge_sql,
    annual_source_sql,
    company_attainment,
    company_goal_question,
    company_total_sql,
    named_unit,
    single_unit_diagnosis,
)

METRICS = {
    "合同金额": "contract_amount",
    "销售额": "contract_amount",
    "应收": "receivable_amount",
    "回款": "received_payment",
    "台套": "quantity",
    "销量": "quantity",
    "收入": "recognized_revenue",
}
DIMS = {
    "型号": "product_model",
    "产品线": "product_line",
    "行业": "industry",
    "月": "month",
    "季度": "quarter",
    "经营单元": "business_unit",
    "代表处": "business_unit",
}
YEAR_PATTERN = r"(?<!\d)20\d{2}(?!\d)"


@dataclass
class SalesRequirements:
    metrics: list[str]
    dimensions: list[str]
    filters: list[str]
    ranking: tuple[int, str] | None
    aggregation: str = "SUM"

    def validate(self, columns, rows):
        if columns != self.dimensions + self.metrics:
            raise ValueError("结果列与问题指定的分组或指标不一致。")
        group_count = len(self.dimensions)
        if len({tuple(row[:group_count]) for row in rows}) != len(rows):
            raise ValueError("同一分组返回了多行，请核对聚合粒度。")
        if self.ranking:
            limit, direction = self.ranking
            amounts = [row[group_count] for row in rows if row[group_count] is not None]
            if len(rows) > limit or amounts != sorted(
                amounts, reverse=direction == "DESC"
            ):
                raise ValueError("客户排名的数量或排序与问题不一致。")


@dataclass
class Plan:
    sql: str
    logic: str
    requirements: SalesRequirements | None = None


def choose(scope, *options):
    for name in options:
        if name in scope:
            return name
    raise MissingSource(options[0] if options else "sales_ledger")


class MissingSource(ValueError):
    def __init__(self, source):
        self.source = source
        super().__init__(f"当前数据源缺少所需字段。请补选「{SOURCES[source]}」。")


def business_today():
    return datetime.now(timezone(timedelta(hours=8))).date()


def year_for(q, scope=None):
    years = list(dict.fromkeys(int(y) for y in re.findall(YEAR_PATTERN, q)))
    if "同比" in q and len(years) == 2 and abs(years[1] - years[0]) == 1:
        return max(years)
    if years:
        return years[0]
    with database(readonly=True) as db:
        years = []
        for table in scope if scope is not None else SOURCES:
            if table not in SOURCES:
                continue
            field = (
                "substr(expected_close_month,1,4)"
                if table == "ppl_projects"
                else "fiscal_year"
            )
            value = db.execute(f"SELECT MAX({field}) FROM {table}").fetchone()[0]
            if value:
                years.append(int(value))
    if not years:
        raise ValueError("所选范围没有可用业务年度。")
    return max(years) - int("去年" in q and not re.search("今年|本年", q))


def project_plan(q, scope, year, period=None, units=(), lines=(), industries=()):
    table = choose(scope, "ppl_projects")
    terms = []
    stage_text = q.replace("商业解决方案", "")
    stages = [w for w in ("方案", "投标", "商务", "签约", "交付") if w in stage_text]
    if "商机阶段" in q:
        stages.append("商机")
    if "在途" in q and not stages:
        stages = ["商机", "方案", "投标", "商务"]
    risks = [w for w in ("高风险", "中风险", "低风险") if w in q]
    for field, values in [
        ("stage", stages),
        ("risk_level", risks),
        ("business_unit", units),
        ("product_type", lines),
        ("industry_sub", industries),
    ]:
        if values:
            terms.append(
                field + " IN (" + ",".join("'" + w + "'" for w in values) + ")"
            )
    if "已排期" in q:
        terms.append("is_scheduled=1")
    if "未排期" in q:
        terms.append("is_scheduled=0")
    if period:
        terms.append(
            f"expected_close_month BETWEEN '{year}-{period[0]:02}' AND '{year}-{period[1]:02}'"
        )
    elif re.search(r"20\d{2}|今年|本年|去年", q):
        terms.append(f"substr(expected_close_month,1,4)='{year}'")
    where = " WHERE " + " AND ".join(terms) if terms else ""
    if "总金额" in q or "总额" in q:
        fields = "ROUND(SUM(amount),2) AS 商机总金额_万元"
    elif ("多少" in q or "数量" in q) and not any(
        w in q for w in ("列出", "明细", "名称")
    ):
        fields = "COUNT(*) AS 项目数"
    else:
        fields = "project_name AS 项目名称,business_unit AS 经营单元,amount AS 项目金额_万元,stage AS 阶段,risk_level AS 风险"
    return Plan(
        f"SELECT {fields} FROM {table}{where}",
        (
            "按指定预计落地期间"
            if period or re.search(r"20\d{2}|今年|本年|去年", q)
            else "覆盖台账全部预计落地年度"
        )
        + "，按商机阶段、风险筛选；金额为含税万元。",
    )


def annual_company_plan(q, scope, year):
    annual = annual_source_sql(scope)
    if annual and company_attainment(q):
        return Plan(
            company_total_sql(f"SELECT {year} AS 年度", annual),
            "按年度分别汇总所有单元的商业目标与收入，再计算整体完成率。",
        )
    return None


def local_plan(q, scope):
    year = year_for(q, scope)
    if re.search(r"(?<!专)项目|风险|商机|投标|商务阶段", q):
        return project_plan(q, scope, year)
    unit = named_unit(q)
    line = next((product for product in LINES if product in q), None)
    dim = next((en for zh, en in DIMS.items() if zh in q), None)
    requested_group = re.search(
        r"(?:各|按)(经营单元|产品线|产品型号|型号|行业|季度|月)", q
    )
    if requested_group:
        dim = DIMS.get(requested_group[1], "product_model")
    month = re.search(r"(?<!\d)(1[0-2]|0?[1-9])月", q)
    quarter = re.search(r"(?:第)?([1-4一二三四])季度", q)
    periods = []
    if month:
        periods.append(("month", int(month[1])))
    if quarter:
        value = quarter[1]
        periods.append(
            (
                "quarter",
                int(value) if value.isdecimal() else "一二三四".index(value) + 1,
            )
        )
    if "环比" in q and not dim:
        dim = "month"
    if not dim and ("单元" in q or "代表处" in q or "排名" in q):
        dim = "business_unit"
    zh_dim = {
        "product_model": "产品型号",
        "product_line": "产品线",
        "industry": "行业",
        "month": "月份",
        "quarter": "季度",
        "business_unit": "经营单元",
    }.get(dim)
    limit = re.search(r"(?:前|倒数|最多的?|TOP)\s*(\d+)", q, re.IGNORECASE)
    tail = f" LIMIT {max(1, int(limit[1]))}" if limit else ""
    direction = "ASC" if any(w in q for w in ("倒数", "最低", "升序")) else "DESC"
    goal = any(w in q for w in ("目标", "完成率", "达成", "差距", "缺口", "达标"))
    annual = annual_source_sql(scope)
    if plan := annual_company_plan(q, scope, year):
        return plan
    if annual and company_goal_question(q) and not unit and not requested_group:
        raise ValueError(
            "这些条件超出全公司年度汇总口径，请明确年度和筛选条件，或使用在线模型。"
        )
    if unit and annual and single_unit_diagnosis(q):
        select = f"SELECT business_unit AS 经营单元,fiscal_year AS 年度 FROM ({annual}) WHERE business_unit='{unit}' AND fiscal_year={year}"
        return Plan(
            annual_bridge_sql(select, annual),
            "按同一单元相邻年度比较商业目标、收入和缺口。",
        )
    if goal and unit and not periods and dim not in ("product_line", "product_model"):
        where = f"fiscal_year={year} AND business_unit='{unit}'"
        if "商解" in q and any(word in q for word in ("保底", "基线")):
            source = choose(
                scope, "business_goals", "report_units", "report_attainment"
            )
            return Plan(
                f"SELECT business_unit AS 经营单元,commercial_target AS {TARGET},solution_target AS {SOLUTION},baseline_target AS {BASELINE} FROM {source} WHERE {where}",
                "分别列出商业目标、商解专项目标和保底门槛。",
            )
        if ("商解" in q or "商业解决方案" in q) and any(
            word in q for word in ("收入", "完成", "达到", "达成")
        ):
            goals = choose(scope, "business_goals", "report_attainment", "report_units")
            sales = choose(scope, "sales_ledger", "report_products", "report_solution")
            return Plan(
                f"""SELECT g.business_unit AS 经营单元,g.solution_target AS {SOLUTION},
                ROUND(s.income,2) AS {SOLUTION_REVENUE},ROUND(100.0*s.income/NULLIF(g.solution_target,0),2) AS {SOLUTION_RATE}
                FROM (SELECT * FROM {goals} WHERE {where}) g CROSS JOIN
                (SELECT SUM(recognized_revenue) AS income FROM {sales} WHERE {where} AND product_line='商业解决方案') s""",
                "仅以商业解决方案产品线的已计收收入对比商解专项目标。",
            )
    metric = next(
        (col for word, col in METRICS.items() if word in q), "recognized_revenue"
    )
    if goal and dim not in ("product_line", "product_model"):
        target = (
            "solution_target"
            if "商解目标" in q
            else "baseline_target"
            if "保底" in q or "基线" in q
            else "commercial_target"
        )
        label = {
            "solution_target": "商解目标",
            "baseline_target": "保底目标",
            "commercial_target": "商业目标",
        }[target]
        simple = not any(
            w in q
            for w in (
                "收入",
                "完成",
                "达成",
                "差距",
                "缺口",
                "达标",
                "还差",
                "差多少",
                "超额",
            )
        )
        if simple:
            source = choose(
                scope, "business_goals", "report_attainment", "report_units"
            )
        elif "sales_ledger" in scope and "business_goals" in scope:
            source = """(SELECT g.*,ROUND(COALESCE(SUM(s.recognized_revenue),0),2) AS recognized_revenue
 FROM business_goals g LEFT JOIN sales_ledger s USING (business_unit,fiscal_year)
 GROUP BY g.business_unit,g.fiscal_year)"""
        elif set(scope) == {"business_goals"}:
            where = f"fiscal_year={year}" + (
                f" AND business_unit='{unit}'" if unit else ""
            )
            return Plan(
                f"SELECT business_unit AS 经营单元,{target} AS {label}_万元 FROM business_goals WHERE {where}",
                "仅选了目标台账。计算实际收入、缺口和完成率，还需勾选商业市场台账或整体达成报表。",
            )
        else:
            source = choose(scope, "report_attainment", "report_units")
        fields = f"business_unit AS 经营单元,{target} AS {label}_万元"
        order = target
        if not simple:
            fields += f",recognized_revenue AS 收入_万元,ROUND(100.0*recognized_revenue/NULLIF({target},0),2) AS 完成率_pct,ROUND({target}-recognized_revenue,2) AS 目标差距_万元"
            order = "目标差距_万元" if "差距" in q or "缺口" in q else "完成率_pct"
        where = f"fiscal_year={year}" + (f" AND business_unit='{unit}'" if unit else "")
        if "未达标" in q and not simple:
            where += f" AND {target}>recognized_revenue"
        return Plan(
            f"SELECT {fields} FROM {source} WHERE {where} ORDER BY {order} {direction}{tail}",
            f"{year} 年按经营单元核对{label}，完成率为已计收收入除以年度目标。",
        )
    if not any(
        w in q
        for w in (
            *METRICS,
            "销售",
            "占比",
            "同比",
            "环比",
            "达成",
            "分布",
            "趋势",
            "商业解决方案",
        )
    ):
        raise ValueError(
            "本地引擎尚不能解释该问题，请指定经营指标、维度和年份，或配置在线模型。"
        )
    if "产品线" in q and "行业" in q and "收入分布" in q:
        table = choose(
            scope,
            *(
                t
                for t, fields in scope.items()
                if {
                    "industry",
                    "product_line",
                    "recognized_revenue",
                    "business_unit",
                    "fiscal_year",
                }.issubset(fields)
            ),
        )
        where = f"fiscal_year={year}" + (f" AND business_unit='{unit}'" if unit else "")
        return Plan(
            f"SELECT product_line AS 产品线,industry AS 行业,ROUND(SUM(recognized_revenue),2) AS 收入_万元 FROM {table} WHERE {where} GROUP BY product_line,industry ORDER BY product_line,收入_万元 DESC",
            f"{year} 年按产品线和行业交叉汇总已计收收入。",
        )
    category = next((w for w in INDUSTRIES if w in q.replace(unit or "\0", "")), None)
    required = {metric, "fiscal_year", *(column for column, _ in periods)}
    for column, value in [
        (dim, dim),
        ("business_unit", unit),
        ("industry", category),
        ("industry_category", "政企" in q),
        ("product_line", line),
    ]:
        if value:
            required.add(column)
    tables = [
        "sales_ledger",
        "report_products",
        "report_industry",
        "report_attainment",
        "report_units",
        "report_solution",
    ]
    table = choose(
        scope, *(t for t in tables if t in scope and required.issubset(scope[t]))
    )
    filters = []
    if "环比" not in q:
        filters.extend(f"{column}={number}" for column, number in periods)
    for col, value in [
        ("product_line", line),
        ("business_unit", unit),
        ("industry", category),
        ("industry_category", "政企" if "政企" in q else None),
    ]:
        if value:
            filters.append(f"{col}='{value}'")
    dimension = f"{dim} AS {zh_dim}," if dim else ""
    grouping = f" GROUP BY {dim}" if dim else ""
    if "同比" in q:
        filters.append(f"fiscal_year IN ({year - 1},{year})")
        base = (
            f"SELECT {dimension} ROUND(SUM(CASE WHEN fiscal_year={year} THEN {metric} END),2) AS 本期_万元,ROUND(SUM(CASE WHEN fiscal_year={year - 1} THEN {metric} END),2) AS 上期_万元 FROM {table} WHERE "
            + " AND ".join(filters)
            + grouping
        )
        sql = f"SELECT *,ROUND((本期_万元-上期_万元)*100.0/NULLIF(上期_万元,0),2) AS 同比_pct FROM ({base})"
        drop = re.search(r"下滑(?:超过)?\s*(\d+(?:\.\d+)?)", q)
        if drop:
            sql += f" WHERE (本期_万元-上期_万元)*100.0/NULLIF(上期_万元,0)<-{float(drop[1])}"
        return Plan(
            sql + " ORDER BY 同比_pct " + direction + tail,
            f"比较 {year} 与 {year - 1} 同维度数据，同比以去年为基数。",
        )
    if "环比" in q:
        if dim not in ("month", "quarter"):
            raise ValueError("本地环比支持按月或按季度比较，请注明时间维度。")
        base = f"SELECT fiscal_year AS 年度,{dim} AS {zh_dim},ROUND(SUM({metric}),2) AS 本期 FROM {table} WHERE fiscal_year IN ({year - 1},{year})"
        if filters:
            base += " AND " + " AND ".join(filters)
        base += f" GROUP BY fiscal_year,{dim}"
        compare = (
            f"SELECT *,LAG(本期) OVER (ORDER BY 年度,{zh_dim}) AS 上期 FROM ({base})"
        )
        where_period = "".join(
            f" AND {zh_dim}={number}" for column, number in periods if column == dim
        )
        return Plan(
            f"SELECT *,ROUND((本期-上期)*100.0/NULLIF(上期,0),2) AS 环比_pct FROM ({compare}) WHERE 年度={year}{where_period} ORDER BY {zh_dim}",
            "按连续期间比较上一期，包括跨年衔接。",
        )
    filters.append(f"fiscal_year={year}")
    metric_label = {
        "contract_amount": "合同金额_万元",
        "recognized_revenue": "收入_万元",
        "received_payment": "已回款_万元",
        "receivable_amount": "应收未回款_万元",
        "quantity": "台套数",
    }[metric]
    if goal and dim == "product_line" and unit:
        goal_table = choose(
            scope, "business_goals", "report_attainment", "report_units"
        )
        target = f"(SELECT commercial_target FROM {goal_table} WHERE business_unit='{unit}' AND fiscal_year={year})"
        share = f",ROUND(100.0*SUM({metric})/NULLIF({target},0),2) AS 对单元年度目标贡献_pct"
        logic = "目标按经营单元制定；各产品线的已计收收入除以该单元年度商业目标，得到各线贡献。"
    else:
        share = (
            f",ROUND(100.0*SUM({metric})/NULLIF(SUM(SUM({metric})) OVER (),0),2) AS 占比_pct"
            if "占比" in q and dim
            else ""
        )
        logic = f"{year} 年，按{zh_dim or '全部记录'}汇总{metric_label}。占比以符合条件的分组总额为分母。"
    sql = (
        f"SELECT {dimension} ROUND(SUM({metric}),2) AS {metric_label}{share} FROM {table} WHERE "
        + " AND ".join(filters)
        + grouping
    )
    bounds = re.search(r"(\d+)万?\s*[-至到~]\s*(\d+)万?", q)
    if bounds:
        sql += f" HAVING SUM({metric}) BETWEEN {int(bounds[1])} AND {int(bounds[2])}"
    if dim:
        sql += (
            f" ORDER BY {dim}"
            if dim in ("month", "quarter")
            else f" ORDER BY {metric_label} {direction}"
        )
    return Plan(sql + tail, logic)

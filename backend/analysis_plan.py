"""Local plans for explicit periods, comparison cohorts and cross-ledger questions."""

import re
from datetime import date
from math import isclose

from .attainment import metric_name
from .db import INDUSTRIES, LINES, UNITS, database
from .goal_metrics import (
    annual_source_sql,
    company_attainment,
    single_unit_diagnosis,
    validate_goal_metrics,
)
from .planner import (
    METRICS,
    YEAR_PATTERN,
    Plan,
    SalesRequirements,
    annual_company_plan,
    business_today,
    choose,
    project_plan,
)

LABELS = {
    "contract_amount": "合同金额_万元",
    "recognized_revenue": "收入_万元",
    "received_payment": "已回款_万元",
    "receivable_amount": "应收未回款_万元",
    "quantity": "台套数",
}
DIMENSIONS = {
    "经营单元": "business_unit",
    "产品线": "product_line",
    "行业": "industry",
    "型号": "product_model",
    "月份": "month",
    "季度": "quarter",
    "客户": "end_customer",
}


def selected_units(q):
    return [u for u in UNITS if u.removesuffix("代表处").removesuffix("办事处") in q]


def period(q, year):
    if re.search(
        r"(?:\d{1,2}\s*月?\s*[-~至到]\s*\d{1,2}\s*月)|(?:\d+月\d+[日号])|(?:近|过去|最近)[一二三四五六七八九十\d]+[年月天周]|上月|本月|本季度|上季度",
        q,
    ):
        raise LocalPlanLimit(
            "请明确一个月份、季度、半年或截至月份，分别查询其他时间范围。"
        )
    months = {int(m) for m in re.findall(r"(?<!\d)(1[0-2]|0?[1-9])月", q)}
    quarters = {
        int(n) if n.isdecimal() else "一二三四".index(n) + 1
        for numeral, q_number in re.findall(
            r"(?:第)?([一二三四1-4])季度|[Qq]([1-4])", q
        )
        for n in (numeral or q_number,)
    }
    halves = set(re.findall(r"[上下]半年", q))
    if sum(map(len, (months, quarters, halves))) > 1:
        raise LocalPlanLimit(
            "本地引擎支持一次查询一个期间。请分别查询，或改为按月或季度看趋势。"
        )
    month = next(iter(months), None)
    quarter = next(iter(quarters), None)
    half = next(iter(halves), None)
    if re.search("截至|截止|至今|年初至今", q):
        iso = re.search(r"(?:截至|截止)(20\d{2}-\d{2}-\d{2})", q)
        if iso:
            try:
                day = date.fromisoformat(iso[1])
            except ValueError as exc:
                raise ValueError("截止日期无效，请输入有效日期。") from exc
            return 1, day.month, f"截至{day.isoformat()}"
        if month:
            return 1, month, f"{year}年截至{month}月"
        if quarter:
            return 1, quarter * 3, f"{year}年截至第{quarter}季度"
        if half:
            return 1, 6 if half == "上半年" else 12, f"{year}年截至{half}末"
        if not re.search("目前|现在|今日|今天|至今", q):
            raise ValueError("请注明截止月份或季度，例如「截至10月」。")
        day = min(business_today(), date(year, 12, 31))
        if day.year < year:
            raise ValueError("查询年度尚未开始，请指定已有业务期间。")
        return 1, day.month, f"截至{day.isoformat()}"
    if month:
        return month, month, f"{year}年{month}月"
    if quarter:
        return quarter * 3 - 2, quarter * 3, f"{year}年第{quarter}季度"
    if half:
        return (
            (1, 6, f"{year}年上半年")
            if half == "上半年"
            else (7, 12, f"{year}年下半年")
        )
    return None


def describe_period(question, year, sql, tables, logic):
    try:
        requested = period(question, year)
    except ValueError:
        # Published and online plans can express periods beyond the local parser.
        return logic or "见实际查询条件"
    if requested:
        return requested[2]
    if re.search("历年|全部年度|所有年度|全部年份|所有年份", question):
        return "全部业务年度"
    years = sorted(set(re.findall(YEAR_PATTERN, sql)))
    if years:
        return "、".join(years) + "年"
    return "全部预计落地年度" if tables == ["ppl_projects"] else "见实际查询条件"


def inherited(q, previous):
    if not previous:
        return q
    base = previous.get("effective_question", "")
    if not base:
        return q
    new_units = selected_units(q)
    if (
        new_units
        and re.fullmatch(
            r"(?:那|换成|看看|只看|改成)?[\u4e00-\u9fff]{2,12}(?:呢|的呢)?[？?。]?", q
        )
        and not any(w in q for w in (*METRICS, "目标", "商机", "缺口", "完成率"))
    ):
        new = new_units[0]
        old = selected_units(base)
        if len(new_units) == 1 and len(old) <= 1:
            if not old:
                return new + " " + base
            alias = old[0].removesuffix("代表处").removesuffix("办事处")
            return base.replace(old[0] if old[0] in base else alias, new)
    if re.fullmatch(r"(只看|仅看)未达标的?[？?。]?", q):
        return base + " 仅看未达标"
    if re.fullmatch(
        r"(?:按|拆到|拆成)(行业|产品线|经营单元|月)(?:看看|看|拆分)?[？?。]?", q
    ):
        dimension = re.search("行业|产品线|经营单元|月", q)[0]
        return (
            re.sub(r"(?:各|按)(经营单元|行业|产品线|月)", "", base) + " 按" + dimension
        )
    return q


class LocalPlanLimit(ValueError):
    """A supported data domain needs a more expressive query planner."""


_EXCLUSION = re.compile(
    r"排除|剔除|去掉|去除|扣除|不计入|不考虑|不包含|不包括|不算|不含(?!税)|除了|除(?=[^，。？]{1,30}外)"
)
_ENTITIES = {name: ("industry", name) for name in INDUSTRIES}
_ENTITIES.update({name: ("product_line", name) for name in LINES})
for _unit in UNITS:
    _ENTITIES[_unit] = _ENTITIES[
        _unit.removesuffix("代表处").removesuffix("办事处")
    ] = ("business_unit", _unit)
_ENTITY = re.compile("|".join(map(re.escape, sorted(_ENTITIES, key=len, reverse=True))))
_OUTSIDE = re.compile(rf"({_ENTITY.pattern})(行业|产品线)?(?:以外|之外)")


def exclusion_filters(question):
    """Remove only understood exclusion terms before matching positive filters."""
    if re.search("覆盖|弥补|补上", question) and re.search("管道|商机|在途", question):
        # The pipeline report explicitly calculates both gross and risk-adjusted coverage.
        question = re.sub(r"(?:剔除|排除)高风险(?:商机|项目)?", "", question)
    if not _EXCLUSION.search(question):
        question = _OUTSIDE.sub(r"排除\1\2外", question)
    if re.search("以外|之外", question) and not _EXCLUSION.search(question):
        raise ValueError("请明确要排除的经营单元、行业或产品线名称。")
    excluded = {}

    def clause(marker):
        pos = marker.end()
        while True:
            while pos < len(question) and question[pos].isspace():
                pos += 1
            match = _ENTITY.match(question, pos)
            if not match:
                raise ValueError("请明确要排除的经营单元、行业或产品线名称。")
            field, value = _ENTITIES[match[0]]
            excluded.setdefault(field, []).append(value)
            pos = match.end()
            suffix = re.match(r"(?:行业|产品线)?(?:以外|之外|外)?", question[pos:])
            pos += suffix.end()
            join = re.match(r"(?:、|以及|和|及|与)", question[pos:])
            if not join:
                break
            pos += join.end()
        if not re.match(
            r"$|[\s,，。？！?；;）)]|后|的|再|按|各|合计|汇总|收入|总|统计|计算|查询|以外|还有|有多少",
            question[pos:],
        ):
            raise ValueError("无法确认排除范围，请将排除对象单独列出。")
        return pos

    parts = []
    pos = 0
    while marker := _EXCLUSION.search(question, pos):
        parts.append(question[pos : marker.start()])
        pos = clause(marker)
    return " ".join([*parts, question[pos:]]), excluded


def customer_ranking(question):
    if "客户" not in question or not re.search(
        r"前\s*[0-9一二两三四五六七八九十百千万]|倒数|最高|最低|最多|最少|排名|排行|top",
        question,
        re.IGNORECASE,
    ):
        return None
    match = re.search(
        r"(?:倒数(?:第)?|前|top|最[高低多少]的?)\s*([0-9]+|[一二两三四五六七八九十]+)",
        question,
        re.IGNORECASE,
    )
    if match:
        if re.search(r"倒数第|第\s*[一二两三四五六七八九十0-9]", question) or re.match(
            r"[百千万.%％]", question[match.end() :]
        ):
            raise LocalPlanLimit("请指定客户排名数量，例如「收入最低的三个客户」。")
        value = match[1].replace("两", "二")
        digits = "零一二三四五六七八九"
        if value.isdecimal() and len(value) <= 5:
            count = int(value)
        elif re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", value):
            tens, ones = value.split("十")
            count = (digits.index(tens) if tens else 1) * 10 + (
                digits.index(ones) if ones else 0
            )
        elif len(value) == 1 and value in digits:
            count = digits.index(value)
        else:
            raise LocalPlanLimit("请用数字明确客户排名数量。")
    elif re.search(r"最[高低多少]的?(?:终端)?客户", question):
        count = 1
    else:
        raise LocalPlanLimit("请指定客户排名的指标和数量，例如「收入最高的三个客户」。")
    if not 1 <= count <= 20000:
        raise ValueError("客户排名数量须在 1 至 20,000 之间。")
    direction = "ASC" if re.search("最低|最少|倒数|从低到高", question) else "DESC"
    return count, direction


def aggregation_requested(question):
    return bool(
        re.search(
            "平均|均值|笔均|均额|[日月年季]均|中位数|中位值|分位数|标准差", question
        )
    )


def extended_plan(q, scope, year, *, filters=None, ranking=None):
    selection, excluded = filters if filters is not None else exclusion_filters(q)
    units = selected_units(selection)
    if filters is None:
        ranking = customer_ranking(q)
    metrics = list(dict.fromkeys(value for word, value in METRICS.items() if word in q))
    if not metrics and re.search(r"(?:每笔|单笔|每份)合同的?(?:平均|笔均)?金额", q):
        metrics = ["contract_amount"]
    clean = selection
    for unit in units:
        clean = clean.replace(unit, "")
    dimensions = []
    clean = re.sub(r"(各|按|每个)单元", r"\1经营单元", clean)
    for label, field in DIMENSIONS.items():
        if re.search(
            r"(?:各|按|每|逐|分|拆到|×|\+|和|及|、)(?:个)?(?:产品)?"
            + ("月" if label == "月份" else label),
            clean,
        ):
            if label == "行业" and "政企行业" in clean and "各行业" not in clean:
                continue
            dimensions.append((label, field))
    for word in (
        "净利润",
        "利润",
        "毛利率",
        "毛利",
        "投资回报率",
        "利润率",
        "净利",
        "成本",
        "ROI",
    ):
        if word.lower() in q.lower():
            raise ValueError(
                f"缺少计算「{word}」所需的成本或收益数据。可单独查询收入、合同金额和回款。"
            )
    years = sorted({int(y) for y in re.findall(YEAR_PATTERN, q)})
    if len(years) > 1 and (
        "同比" not in q or len(years) != 2 or years[1] - years[0] != 1
    ):
        raise LocalPlanLimit(
            "本地同比支持相邻两个年度。请指定一个年度，或选择相邻年度。"
        )
    p = period(q, year)
    goal = bool(re.search("目标|完成率|达成|缺口|未达标", q))
    pipeline = bool(
        re.search("商机|项目|管道|在途", q)
        and re.search("覆盖率|覆盖.*缺口|缺口.*覆盖|弥补|补上|影响.*目标|风险.*缺口", q)
    )
    health = bool(re.search("漏斗|资金健康|履约健康|回款率|计收率|转化率", q))
    detail = bool(re.search("销售明细|合同明细|销售台账明细|合同清单", q))
    all_years = bool(re.search("历年|全部年度|所有年度|全部年份|所有年份|跨年度", q))
    if all_years and not detail and not re.search("项目|商机", q):
        raise LocalPlanLimit("请指定比较年度，或查询全部年度的销售明细。")
    projects = bool(re.search(r"(?<!专)项目|商机|投标|商务阶段", q))
    lines = [v for v in LINES if v in selection]
    industries = [v for v in INDUSTRIES if v in clean]
    complex_sales = (
        len(metrics) > 1
        or len(dimensions) > 1
        or len(units) > 1
        or len(lines) > 1
        or len(industries) > 1
    )
    if re.search("华东|华北|华南|西南|东北大区", q) and not units:
        raise ValueError("缺少大区与经营单元的对应关系，请指定单元或配置业务术语。")
    if rollup := annual_company_plan(q, scope, year):
        return rollup
    average = bool(re.search("平均|均值|笔均|均额|[日月年季]均", q))
    if average:
        # Only select a local average when all qualifiers have a place in this plan.
        residual = clean
        for term in [*units, *lines, *industries, *(d[0] for d in dimensions)]:
            residual = residual.replace(term, "")
        residual = re.sub(
            r"20\d{2}年?|今年|本年|去年|年度|(?:[1-9]|1[0-2])月|第?[一二三四1-4]季度|[上下]半年|"
            r"合同金额|销售额|平均值?|均值|笔均|均额|每笔|每份|单笔|合同|金额|每个|统计|计算|"
            r"请问|查询|分别|分组|多少|全公司|政企|[的各按和与及为是、，,？?。\s]",
            "",
            residual,
        )
        if metrics != ["contract_amount"] or residual:
            raise LocalPlanLimit(
                "本地平均值支持每笔合同金额。请明确分母或使用在线模型。"
            )
    elif re.search("中位数|中位值|分位数|标准差", q):
        raise LocalPlanLimit("本地规则无法核对该聚合方式，请使用在线模型。")
    goal_dimensions = {field for _, field in dimensions}
    if goal and (
        goal_dimensions & {"industry", "product_model", "end_customer"}
        or ("product_line" in goal_dimensions and len(units) != 1)
    ):
        raise ValueError(
            "目标按经营单元和年度编制，没有该细分维度的目标。可指定一个经营单元查看各产品线对年度目标的收入贡献。"
        )
    if pipeline and all_years:
        raise ValueError(
            "商机覆盖率需要同一年度的目标、收入和在途金额，请指定一个年度。"
        )
    if goal and not p and any(f in ("quarter", "month") for _, f in dimensions):
        raise ValueError(
            "没有按月或季度编制的目标。请指定月份查收入及其对年度目标的贡献。"
        )
    if ranking and ("客户", "end_customer") not in dimensions:
        dimensions.append(("客户", "end_customer"))
    if (excluded or ranking) and (
        projects
        or pipeline
        or goal
        or health
        or detail
        or not metrics
        or re.search(
            r"同比|环比|占比|超过|低于|高于|以上|以下|大于|小于|介于|大区|省份|中位|平均|分别排名|并列|客户数|不同的?客户|第[一二三四五六七八九十0-9]+名|去年同期",
            q,
        )
        or (ranking and (len(dimensions) != 1 or len(metrics) != 1))
        or (
            excluded
            and not ranking
            and re.search("最高|最低|排名|前[一二三四五六七八九十0-9]|倒数", q)
        )
    ):
        raise LocalPlanLimit("当前无法完整核对该组合，请拆开筛选、比较或排名条件。")
    if not (
        pipeline
        or health
        or projects
        or detail
        or complex_sales
        or average
        or any(field == "end_customer" for _, field in dimensions)
        or excluded
        or ranking
        or (p and (goal or projects or p[0] != p[1] or "截至" in q or "截止" in q))
    ):
        return None
    if not ranking and re.search("同比|环比|排名|前[0-9]|倒数|占比|范围以外", q):
        raise LocalPlanLimit(
            "这组条件还包含排名、占比或比较计算。请先查询当前分组金额，再单独查询排名或变化率。"
        )

    def in_list(field, values):
        return field + " IN (" + ",".join("'" + v + "'" for v in values) + ")"

    unit_filter = in_list("business_unit", units) if units else ""
    conditions = [] if all_years else [f"fiscal_year={year}"]
    if "政企" in clean:
        conditions.append("industry_category='政企'")
    if unit_filter:
        conditions.append(unit_filter)
    if lines:
        conditions.append(in_list("product_line", lines))
    if industries:
        conditions.append(in_list("industry", industries))
    if ranking:
        conditions.extend(
            ["NULLIF(TRIM(end_customer),'') IS NOT NULL", f"{metrics[0]} IS NOT NULL"]
        )
    for field, values in excluded.items():
        choices = ",".join("'" + v.replace("'", "''") + "'" for v in values)
        conditions.append(f"({field} IS NULL OR {field} NOT IN ({choices}))")
    if p:
        conditions.append(f"month BETWEEN {p[0]} AND {p[1]}")
        if p[2].startswith("截至"):
            conditions.append(f"sign_date<='{p[2][2:]}'")
    where = " AND ".join(conditions) or "1=1"
    when = p[2] if p else "全部业务年度" if all_years else f"{year}年"
    if projects and not pipeline:
        if p and p[2].startswith("截至"):
            raise ValueError("商机台账按预计落地月份记录，请指定截止月份或季度。")
        if dimensions and not re.search("列出|名称|明细", q):
            raise LocalPlanLimit(
                "商机汇总可按具体阶段、单元及预计落地期筛选，请明确一个对象。"
            )
        return project_plan(q, scope, year, p, units, lines, industries)
    if pipeline:
        if p or lines or industries or any(f != "business_unit" for _, f in dimensions):
            raise ValueError("管道覆盖按年度和经营单元核对，请选择年度及经营单元。")
        for t in ("sales_ledger", "business_goals", "ppl_projects"):
            choose(scope, t)
        pipeline_filters = ["stage IN ('商机','方案','投标','商务')"]
        stages = [v for v in ("投标", "商务", "方案") if v in q]
        if stages:
            pipeline_filters.append(in_list("stage", stages))
        if "已排期" in q:
            pipeline_filters.append("is_scheduled=1")
        if "未排期" in q:
            pipeline_filters.append("is_scheduled=0")
        sql = f"""WITH sales AS (SELECT business_unit,SUM(recognized_revenue) AS income FROM sales_ledger
          WHERE {where} GROUP BY business_unit), pipe AS (
          SELECT business_unit,SUM(amount) AS amount,SUM(CASE WHEN risk_level='高风险' THEN amount ELSE 0 END) AS high
          FROM ppl_projects WHERE substr(expected_close_month,1,4)='{year}' AND {" AND ".join(pipeline_filters)}
          GROUP BY business_unit), base AS (
          SELECT g.business_unit AS 经营单元,ROUND(g.commercial_target-COALESCE(s.income,0),2) AS 年度净缺口_万元,
          ROUND(COALESCE(p.amount,0),2) AS 在途金额_万元,ROUND(COALESCE(p.high,0),2) AS 高风险金额_万元
          FROM business_goals g LEFT JOIN sales s USING(business_unit) LEFT JOIN pipe p USING(business_unit)
          WHERE g.fiscal_year={year} {("AND g." + unit_filter) if units else ""})
          SELECT *,CASE WHEN 年度净缺口_万元>0 THEN ROUND(100*在途金额_万元/年度净缺口_万元,2) END AS 管道覆盖率_pct,
          CASE WHEN 年度净缺口_万元>0 THEN ROUND(100*(在途金额_万元-高风险金额_万元)/年度净缺口_万元,2) END AS 剔除高风险覆盖率_pct FROM base"""
        return Plan(
            sql,
            when
            + "预计落地的签约前商机含税金额 ÷ 同单元正收入缺口。为名义覆盖情景，项目金额未折算为可确认收入。",
        )
    if goal and (
        lines
        or industries
        or any(f != "business_unit" for _, f in dimensions)
        or any(m != "recognized_revenue" for m in metrics)
    ):
        raise ValueError("目标按经营单元和年度编制。请分开查询细分销售指标和年度目标。")
    if goal and p:
        if "同比" in q or "未达标" in q or "缺口" in q:
            raise ValueError(
                "台账仅有年度目标。可查询本期收入或本期收入对年度目标的贡献。"
            )
        choose(scope, "sales_ledger")
        goals = choose(scope, "business_goals", "report_attainment", "report_units")
        target = (
            "solution_target"
            if "商解" in q
            else "baseline_target"
            if "保底" in q
            else "commercial_target"
        )
        if target == "solution_target":
            where += " AND product_line='商业解决方案'"
        sql = f"""WITH sales AS (SELECT business_unit,SUM(recognized_revenue) AS income FROM sales_ledger WHERE {where} GROUP BY business_unit)
          SELECT g.business_unit AS 经营单元,ROUND(COALESCE(income,0),2) AS 本期收入_万元,g.{target} AS 年度目标_万元,
          ROUND(100.0*COALESCE(income,0)/NULLIF(g.{target},0),2) AS 本期收入对年度目标贡献_pct
          FROM {goals} g LEFT JOIN sales USING(business_unit) WHERE g.fiscal_year={year} {("AND g." + unit_filter) if units else ""}"""
        if re.search("全公司|公司整体|合计|全司", q) and not dimensions:
            sql = f"""WITH units AS ({sql}) SELECT ROUND(SUM(本期收入_万元),2) AS 本期收入_万元,
            ROUND(SUM(年度目标_万元),2) AS 年度目标_万元,
            ROUND(100.0*SUM(本期收入_万元)/NULLIF(SUM(年度目标_万元),0),2) AS 本期收入对年度目标贡献_pct FROM units"""
        return Plan(
            sql,
            when
            + "已计收收入。缺少同期目标，无法计算同期完成率；贡献率的分母是全年目标。",
        )
    if goal:
        raise LocalPlanLimit(
            "当前目标分析支持逐单元查询或全体经营单元对比。请分别选择目标口径和单元。"
        )
    if (health or units) and not dimensions and not excluded and not average:
        dimensions = [("经营单元", "business_unit")]
    if health:
        metrics = [
            "contract_amount",
            "recognized_revenue",
            "received_payment",
            "receivable_amount",
        ]
    if not metrics:
        metrics = ["recognized_revenue"]
    required = {"fiscal_year", *metrics, *excluded, *(f for _, f in dimensions)}
    for field, values in [
        ("business_unit", units),
        ("product_line", lines),
        ("industry", industries),
        ("month", p),
    ]:
        if values:
            required.add(field)
    if p and p[2].startswith("截至"):
        required.add("sign_date")
    if "政企" in clean:
        required.add("industry_category")
    if detail or average:
        required.add("contract_no")
    sales_sources = (
        "sales_ledger",
        "report_products",
        "report_industry",
        "report_attainment",
        "report_units",
        "report_solution",
    )
    table = choose(
        scope,
        *(t for t in sales_sources if required.issubset(scope.get(t, ()))),
        "sales_ledger",
    )
    if detail:
        return Plan(
            f"SELECT contract_no AS 合同编号,sign_date AS 签约日,business_unit AS 经营单元,end_customer AS 客户,contract_amount AS 合同金额_万元,recognized_revenue AS 收入_万元,received_payment AS 回款_万元 FROM {table} WHERE {where} ORDER BY sign_date,contract_no",
            when + "按合同逐笔列示。",
        )
    aggregate = "AVG" if average else "SUM"
    labels = [("平均" if average else "") + LABELS[m] for m in metrics]
    fields = [f"{field} AS {label}" for label, field in dimensions] + [
        f"ROUND({aggregate}({metric}),2) AS {label}"
        for metric, label in zip(metrics, labels)
    ]
    if health:
        fields += [
            "ROUND(100.0*SUM(recognized_revenue)/NULLIF(SUM(contract_amount),0),2) AS 计收率_pct",
            "ROUND(100.0*SUM(received_payment)/NULLIF(SUM(contract_amount),0),2) AS 合同回款率_pct",
        ]
    groups = ",".join(f for _, f in dimensions)
    logic = when + "按所选条件汇总" + "、".join(LABELS[m] for m in metrics)
    if average:
        logic = when + "按每笔非空合同金额计算算术平均值。"
    if excluded:
        logic += "，排除" + "、".join(v for values in excluded.values() for v in values)
    ordering = " ORDER BY " + groups if groups else ""
    if ranking:
        count, direction = ranking
        ordering = (
            f" ORDER BY SUM({metrics[0]}) {direction}, end_customer LIMIT {count}"
        )
        logic += f"，按客户{('升序' if direction == 'ASC' else '降序')}取前 {count} 名，同额按客户名称排序"
    if health:
        logic += "。计收率和回款率均以合同金额为分母。"
    return Plan(
        "SELECT "
        + ",".join(fields)
        + f" FROM {table} WHERE {where}"
        + (" GROUP BY " + groups if groups else "")
        + ordering,
        logic,
        SalesRequirements(
            labels,
            [label for label, _ in dimensions],
            conditions,
            ranking,
            aggregate,
        )
        if excluded or ranking or average
        else None,
    )


def full_unit_comparison(question):
    """Only require the complete cohort for an unfiltered annual comparison."""
    residual = re.sub(
        r"20\d{2}年?|今年|去年|本年|年度|各个?|不同|所有|全部|每个|逐个|经营单元|单元|"
        r"商业目标|年度目标|总目标|目标缺口|目标|缺口|已计收收入|收入|商业完成率|完成率|达成率|"
        r"从高到低|从低到高|升序|降序|排序|排列|排名|逐一|比较|对比|分别|列出|"
        r"全公司|合同金额|销售额|回款|应收|销量|台套数|客户数|客户|统计|情况|分别有|有多少个|"
        r"给我|查一下|请问|查询|查看|是多少|多少|怎样|如何|[按的请及与和是、，,？?。\s]",
        "",
        question,
    )
    return not residual


def validate_result(question, schema, cols, rows, tables, referenced_units, year):
    normalized = [metric_name(c) for c in cols]
    validate_goal_metrics(normalized, rows, tables)
    by_unit = bool(
        re.search(r"(?:各个?|所有|全部|每个|不同|按|逐个)(?:经营)?单元", question)
    )
    count_units = re.search(
        r"(?:多少个|几个|多少家)(?:经营)?单元|单元(?:个数|数量)", question
    ) or (
        re.search(r"(?:经营)?单元(?:当中|之中|中|里面|里)", question)
        and re.search(
            r"的(?:一共|共有|有)?(?:多少|几)(?:个|家)(?:呢|吗)?[？?。\s]*$", question
        )
        and not re.search(
            r"(?:客户|合同|项目|产品线|型号|行业)(?:数|数量|分别|各|一共|共有|有|的|\s)*(?:多少|几)",
            question,
        )
    )
    combined = (
        company_attainment(question)
        or count_units
        or re.search(
            r"(?:所有|全体|各个?|全部)(?:经营)?单元(?:汇总后|加总后|合起来)", question
        )
    )
    if not by_unit or combined:
        by_unit = False
    elif "经营单元" not in normalized:
        raise ValueError("问题要求按经营单元列示，请在结果中返回经营单元及所问指标。")
    else:
        unit_index = normalized.index("经营单元")
        units = [r[unit_index] for r in rows]
        # Synthetic labels (e.g. a product line aliased as a business unit)
        # must not pass a column-name check. Source views can have distinct cohorts.
        complete_year = (
            full_unit_comparison(question)
            and len(set(re.findall(YEAR_PATTERN, question))) <= 1
        )
        unit_tables = [table for table in tables if "business_unit" in schema[table]]
        annual_cohort = (
            complete_year
            and unit_tables
            and all("fiscal_year" in schema[t] for t in unit_tables)
        )
        known = set()
        with database(readonly=True) as db:
            for table in unit_tables:
                sql = f"SELECT DISTINCT business_unit FROM {table}"
                records = (
                    db.execute(sql + " WHERE fiscal_year=?", (year,))
                    if annual_cohort
                    else db.execute(sql)
                )
                known.update(record[0] for record in records)
        if any(
            not isinstance(u, str) or not u.strip() or u not in known for u in units
        ):
            raise ValueError("结果包含台账中不存在的经营单元，请按真实单元重新查询。")
        if complete_year and len(set(units)) != len(units):
            raise ValueError("请按经营单元汇总，每个单元只返回一行。")
        if annual_cohort and set(units) != known:
            raise ValueError("结果缺少所选年度的经营单元，请返回全部单元。")
    if (
        annual_source_sql(schema)
        and by_unit
        and re.search("完成率|达成率", question)
        and len(set(re.findall(YEAR_PATTERN, question))) <= 1
        and not re.search(
            "商解|保底|产品|月|季度|半年|同比|环比|跨年|逐年|历年|每年|按年|近.{1,3}年|覆盖",
            question,
        )
    ):
        required = {
            "经营单元",
            "商业目标_万元",
            "已计收收入_万元",
            "商业完成率_pct",
            "目标缺口_万元",
        }
        if not required.issubset(normalized):
            raise ValueError(
                "请返回各经营单元的年度商业目标、已计收收入、目标缺口和商业完成率，以便核对。"
            )
        if len(set(units)) != len(rows):
            raise ValueError("请按经营单元汇总，每个单元只返回一行。")
        annual = annual_source_sql(schema)
        with database(readonly=True) as db:
            reference = {
                r[0]: (r[1], r[2])
                for r in db.execute(
                    f"SELECT business_unit,commercial_target,recognized_revenue FROM ({annual}) WHERE fiscal_year=?",
                    (year,),
                )
            }
        if set(units) - reference.keys():
            raise ValueError(
                "结果包含所选年度台账中不存在的经营单元，请按真实单元重新查询。"
            )
        if full_unit_comparison(question):
            if set(units) != reference.keys():
                raise ValueError("结果缺少所选年度的经营单元，请返回全部单元。")
            target = normalized.index("商业目标_万元")
            revenue = normalized.index("已计收收入_万元")
            for unit, row in zip(units, rows):
                for value, expected in zip(
                    (row[target], row[revenue]), reference[unit]
                ):
                    if value == expected:
                        continue
                    if not (
                        isinstance(value, (int, float))
                        and isinstance(expected, (int, float))
                        and isclose(value, expected, rel_tol=0, abs_tol=0.011)
                    ):
                        raise ValueError(
                            "单元的收入或目标与年度台账不符，请按同一年度和单元汇总。"
                        )
    if (
        rows
        and re.search(
            "同比(?:变化率|增幅|增长率|降幅|百分比|增速)",
            question,
        )
        and not any(
            re.search(
                "同比|增长率|变化率|增幅|降幅|增速|yoy",
                c,
                re.IGNORECASE,
            )
            for c in cols
        )
    ):
        raise ValueError(
            "请在结果表中返回用户要求的同比百分比列，并同时返回本期与上期收入。"
        )
    if (
        referenced_units
        and single_unit_diagnosis(question)
        and (
            "经营单元" not in cols
            or {r[cols.index("经营单元")] for r in rows} != set(referenced_units)
        )
    ):
        raise ValueError(
            "上轮完整数据中符合排名条件的单元为"
            + "、".join(referenced_units)
            + "，请仅查询这些单元。"
        )

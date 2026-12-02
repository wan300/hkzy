"""Business definitions shared by SQL planning, result validation and explanations."""

import re
from decimal import Decimal

from .db import UNITS

TARGET = "商业目标_万元"
REVENUE = "已计收收入_万元"
GAP = "目标缺口_万元"
RATE = "商业完成率_pct"
PREV_TARGET = "上年商业目标_万元"
PREV_REVENUE = "上年已计收收入_万元"
SOLUTION = "商解目标_万元"
BASELINE = "保底目标_万元"
SOLUTION_REVENUE = "商解收入_万元"
SOLUTION_RATE = "商解完成率_pct"

RULES = f"""经营口径：
- 库内所有金额字段的原始数值已经是万元。结果标为万元时直接 SUM，不要再除以 10000。金额和百分数展示保留两位小数。
- commercial_target 是经营单元年度商业目标，solution_target 是商业解决方案专项目标，baseline_target 是保底门槛。三个字段各有含义。商解与保底不能相加解释商业目标，也不能按两者拆分缺口。
- 年度商业完成率 = 100 * 已计收收入 / NULLIF(商业目标,0)。多个单元的整体完成率按收入之和除以目标之和，分组百分比不能相加。目标缺口 = 商业目标 - 已计收收入；负数表示超额。只求未达标单元缺口时，先逐单元筛选正缺口，再求和。
- 商解完成率分子只用 product_line='商业解决方案' 的已计收收入，保底门槛可与整个单元收入比较。先按单元和年度汇总销售额再关联唯一目标记录。销售额是合同金额，收入是 recognized_revenue，二者分开。
- 目标类查询中凡返回对应指标，列别名必须使用：{TARGET}、{REVENUE}、{GAP}、{RATE}、{SOLUTION}、{BASELINE}、{SOLUTION_REVENUE}、{SOLUTION_RATE}。返回商业完成率或商业缺口时同时返回同一粒度的 {TARGET} 和 {REVENUE}。返回商解完成率时同时返回 {SOLUTION} 和 {SOLUTION_REVENUE}。年份用“年度”，单元用“经营单元”。
- 问商解与保底能否拆分商业目标时，直接列出三种目标。问单元年度缺口原因时，首选本年收入、商业目标、缺口、完成率及同单元的 {PREV_TARGET}、{PREV_REVENUE} 做同比分解。没有上年可比记录必须为 NULL。已有台账能量化变化，不能从目标金额本身推断客户流失、延期或管理原因。
- 限定数据源缺少指标时只返回可获得的字段并在 logic 说明限制，不得把缺失字段替换为 0 或使用其他指标冒充。不把用户问题中的数字当作取数依据。"""


def _number(value):
    return Decimal(str(value)) if isinstance(value, (int, float)) else None


def validate_goal_metrics(columns, rows, sources):
    if set(sources) == {"business_goals"}:
        for i, col in enumerate(columns):
            if re.search("收入|完成率|达成率|缺口", col) and any(
                _number(row[i]) is not None for row in rows
            ):
                raise ValueError(
                    "目标表缺少实际收入。请只列已有目标，收入、缺口及实际达成率应留空。"
                )
    for output, target, revenue in (
        (GAP, TARGET, REVENUE),
        (RATE, TARGET, REVENUE),
        (SOLUTION_RATE, SOLUTION, SOLUTION_REVENUE),
    ):
        if output not in columns:
            continue
        if target not in columns or revenue not in columns:
            raise ValueError(f"请返回计算 {output} 使用的 {target} 和 {revenue}。")
        for row in rows:
            goal, actual, value = (
                row[columns.index(k)] for k in (target, revenue, output)
            )
            goal, actual = _number(goal), _number(actual)
            expected = None
            if goal is not None and actual is not None:
                if output == GAP:
                    expected = goal - actual
                elif goal:
                    expected = 100 * actual / goal
            if expected is None and value is None:
                continue
            if (
                expected is None
                or _number(value) is None
                or abs(expected - _number(value)) > Decimal("0.011")
            ):
                raise ValueError(
                    f"{output} 与同一行的收入和目标复算不符，请按经营口径重新取数。"
                )


def asks_why(question):
    return bool(re.search("原因|归因|为何|为什么|导致|拖累|驱动|造成", question))


def named_unit(question):
    return next(
        (
            unit
            for unit in UNITS
            if unit.removesuffix("代表处").removesuffix("办事处") in question
        ),
        None,
    )


def ranked_units(question, answer):
    """Resolve explicit references against the whole previous result, independent of row order."""
    metric = re.search(
        r"(完成率|达成率|已计收收入|收入)(?:排名)?(最低|最高|最少|最多|倒数第一)",
        question,
    )
    if not metric or not re.search("刚才|上一|上表|那个|其中|该表|上轮", question):
        return []
    aliases = (
        (RATE, "完成率_pct", "完成率百分比")
        if "率" in metric[1]
        else (REVENUE, "收入_万元", "已计收收入万元")
    )
    columns = answer["columns"]
    value_col = next((columns.index(k) for k in aliases if k in columns), None)
    if value_col is None or "经营单元" not in columns:
        return []
    rows = [r for r in answer["rows"] if _number(r[value_col]) is not None]
    if not rows:
        return []
    extreme = max if metric[2] in ("最高", "最多") else min
    value = extreme(r[value_col] for r in rows)
    return sorted(
        {
            r[columns.index("经营单元")]
            for r in rows
            if r[value_col] == value and isinstance(r[columns.index("经营单元")], str)
        }
    )


def single_unit_diagnosis(question):
    return (
        asks_why(question)
        and re.search("目标|缺口|达标|完成率|差距", question)
        and (
            named_unit(question)
            or re.search("那个|这个|该单元|该部门|最低的|最高的", question)
        )
        and not re.search(
            "产品|行业|商解|保底|基线|季度|月|截至|截止|按周|项目|半年度|上半年|下半年|去年同期",
            question,
        )
    )


def company_goal_question(question):
    return bool(
        re.search("全公司|全体经营单元|所有经营单元.*汇总|公司整体", question)
        and re.search("商业目标|完成率|达成率", question)
    )


def company_attainment(question):
    """Recognize requests for a single annual company-wide commercial roll-up."""
    if not company_goal_question(question):
        return False
    # Every remaining word must fit the one-year whole-company formula.
    # An unknown qualifier must go back to planning with its wording intact.
    residual = re.sub(
        r"20\d{2}年?|今年|去年|本年|年度|全公司|全体经营单元|所有经营单元|公司|整体|"
        r"已计收收入|总收入|收入|商业目标|总目标|目标缺口|缺口|商业完成率|完成率|达成率|"
        r"汇总|合计|加总|分别|各是|是多少|多少|请问|查询|计算|给我|帮我|看一下|查一下|看看|万元|[请总？?（）()]|"
        r"[把后的、，,。？?：:及与和是\s]",
        "",
        question,
    )
    return (
        not residual.strip()
        and len(set(re.findall(r"20\d{2}|今年|去年|本年", question))) <= 1
    )


def annual_source_sql(scope):
    if "sales_ledger" in scope and "business_goals" in scope:
        return """SELECT g.business_unit,g.fiscal_year,g.commercial_target,
                  ROUND(COALESCE(SUM(s.recognized_revenue),0),2) AS recognized_revenue
                  FROM business_goals g LEFT JOIN sales_ledger s USING (business_unit,fiscal_year)
                  GROUP BY g.business_unit,g.fiscal_year"""
    report = next(
        (t for t in ("report_attainment", "report_units") if t in scope), None
    )
    if report:
        return f"SELECT business_unit,fiscal_year,commercial_target,recognized_revenue FROM {report}"
    return None


def annual_bridge_sql(selection, annual):
    """The model selects the cohort; the server owns the year-on-year arithmetic."""
    return f"""WITH selected AS ({selection.strip().removesuffix(";")}),
      cohort AS (SELECT DISTINCT 经营单元,年度 FROM selected), annual AS ({annual})
      SELECT a.business_unit AS 经营单元,a.fiscal_year AS 年度,a.commercial_target AS {TARGET},
       a.recognized_revenue AS {REVENUE},ROUND(a.commercial_target-a.recognized_revenue,2) AS {GAP},
       ROUND(100.0*a.recognized_revenue/NULLIF(a.commercial_target,0),2) AS {RATE},
       p.commercial_target AS {PREV_TARGET},p.recognized_revenue AS {PREV_REVENUE}
      FROM cohort c JOIN annual a ON a.business_unit=c.经营单元 AND a.fiscal_year=c.年度
      LEFT JOIN annual p ON p.business_unit=a.business_unit AND p.fiscal_year=a.fiscal_year-1"""


def company_total_sql(selection, annual):
    return f"""WITH selected AS ({selection.strip().removesuffix(";")}), annual AS ({annual})
      SELECT fiscal_year AS 年度, ROUND(SUM(commercial_target),2) AS {TARGET},
        ROUND(SUM(recognized_revenue),2) AS {REVENUE},
        ROUND(SUM(commercial_target)-SUM(recognized_revenue),2) AS {GAP},
        ROUND(100.0*SUM(recognized_revenue)/NULLIF(SUM(commercial_target),0),2) AS {RATE}
      FROM annual WHERE fiscal_year IN (SELECT 年度 FROM selected) GROUP BY fiscal_year ORDER BY fiscal_year"""


def goal_findings(question, columns, rows, sources):
    """Use executed values for target arithmetic and attribution, including follow-ups."""
    if not rows:
        return []
    records = [dict(zip(columns, row)) for row in rows]
    first = records[0]
    facts = []
    if set(sources) == {"business_goals"} and re.search(
        "收入|完成率|达标|缺口|差距", question
    ):
        facts.append(
            "本次仅查询目标台账，缺少已计收收入，无法计算实际完成率、收入缺口或判断未达标原因。"
        )
    if TARGET in first and REVENUE in first:
        complete = [
            r
            for r in records
            if all(_number(r[k]) is not None for k in (TARGET, REVENUE))
        ]
        if complete:
            # Only combine comparable units from a single period. A detail query may
            # repeat the same annual target across products, periods or customers.
            units = [r.get("经营单元") for r in complete]
            can_total = len(complete) == len(records) and (
                len(records) == 1
                or (
                    all(units)
                    and len(set(units)) == len(units)
                    and len({r.get("年度") for r in complete}) == 1
                    and set(columns)
                    <= {
                        TARGET,
                        REVENUE,
                        GAP,
                        RATE,
                        "经营单元",
                        "年度",
                        SOLUTION,
                        BASELINE,
                        PREV_TARGET,
                        PREV_REVENUE,
                    }
                )
            )
            if can_total:
                goal = sum(_number(r[TARGET]) for r in complete)
                actual = sum(_number(r[REVENUE]) for r in complete)
                name = (
                    str(first.get("经营单元") or "查询范围")
                    if len(records) == 1
                    else f"返回的 {len(records)} 个经营单元合计"
                )
                gap = goal - actual
                attainment = (
                    f"，完成率 {100 * actual / goal:,.2f}%"
                    if goal
                    else "，目标为零，完成率无定义"
                )
                variance = (
                    f"距目标还差 {gap:,.2f} 万元"
                    if gap > 0
                    else f"超额 {-gap:,.2f} 万元"
                    if gap < 0
                    else "恰好完成目标"
                )
                facts.append(
                    f"{name}已计收收入 {actual:,.2f} 万元，商业目标 {goal:,.2f} 万元{attainment}，{variance}。"
                )
    if len(rows) == 1:
        if all(_number(first.get(k)) is not None for k in (SOLUTION, BASELINE, TARGET)):
            solution, baseline, target = (
                _number(first[k]) for k in (SOLUTION, BASELINE, TARGET)
            )
            facts.append(
                f"商解专项目标 {solution:,.2f} 万元，保底门槛 {baseline:,.2f} 万元。两数相加为 {solution + baseline:,.2f} 万元，年度商业目标为 {target:,.2f} 万元。保底是门槛，这两项不能用于拆分年度目标或分摊缺口。"
            )
        if all(_number(first.get(k)) is not None for k in (SOLUTION, SOLUTION_REVENUE)):
            goal, actual = (_number(first[k]) for k in (SOLUTION, SOLUTION_REVENUE))
            if goal:
                facts.append(
                    f"商业解决方案已计收收入 {actual:,.2f} 万元，专项商业解决方案目标 {goal:,.2f} 万元，商解完成率 {actual * 100 / goal:,.2f}%。"
                )
        if all(
            _number(first.get(k)) is not None
            for k in (TARGET, REVENUE, PREV_TARGET, PREV_REVENUE)
        ):
            goal, actual, old_goal, old_actual = (
                _number(first[k]) for k in (TARGET, REVENUE, PREV_TARGET, PREV_REVENUE)
            )
            change = goal - actual - (old_goal - old_actual)
            facts.append(
                f"上年目标缺口为 {old_goal - old_actual:,.2f} 万元。本年缺口同比变动 {change:+,.2f} 万元，其中目标变动贡献 {goal - old_goal:+,.2f} 万元，收入变动贡献 {old_actual - actual:+,.2f} 万元。正值表示缺口扩大。"
            )
        elif PREV_TARGET in first and PREV_REVENUE in first:
            facts.append("上年可比目标或收入缺失，本次无法量化缺口的同比变化。")
    if facts and REVENUE in first and asks_why(question):
        facts.append(
            "这些金额可量化经营差距。确认具体业务原因还需核对对应订单的签约、交付和收入确认记录。"
        )
    return facts

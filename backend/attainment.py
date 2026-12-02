"""Describe comparable annual unit rows using the amounts actually returned."""

import re
from decimal import Decimal
from typing import NamedTuple

from .goal_metrics import GAP, RATE, REVENUE, TARGET

UNIT_LOGIC = "按经营单元对比同年度目标和已计收收入。缺口为目标减收入，整体完成率按所列单元的总收入除以总目标计算。"


class UnitResult(NamedTuple):
    name: str
    target: Decimal
    income: Decimal
    rate: Decimal
    gap: Decimal


def metric_name(column):
    name = re.sub(r"[_\s（）()%％]", "", column.lower())
    name = re.sub(r"(万元|百分比|百分数|pct)$", "", name)
    aliases = {
        "商业目标": TARGET,
        "年度商业目标": TARGET,
        "目标": TARGET,
        "commercialtarget": TARGET,
        "收入": REVENUE,
        "已计收收入": REVENUE,
        "recognizedrevenue": REVENUE,
        "完成率": RATE,
        "达成率": RATE,
        "商业完成率": RATE,
        "商业目标完成率": RATE,
        "目标完成率": RATE,
        "completionrate": RATE,
        "目标差距": GAP,
        "目标缺口": GAP,
        "缺口": GAP,
        "经营单元": "经营单元",
        "businessunit": "经营单元",
        "年度": "年度",
        "年份": "年度",
        "fiscalyear": "年度",
    }
    metric = aliases.get(name, column)
    if metric in (TARGET, GAP, REVENUE) and is_percentage(column):
        return column
    return metric


def is_percentage(column):
    return bool(
        re.search(
            r"pct|percent|_rate|百分比|百分数|[%％]|占比|率|同比增幅|环比增幅",
            column,
            re.IGNORECASE,
        )
    )


def unit_report(question, columns, rows, year=None):
    names = [metric_name(c) for c in columns]
    required = {"经营单元", TARGET, REVENUE, RATE}
    if (
        len(rows) < 2
        or len(rows) >= 500
        or not required.issubset(names)
        or set(names) - required - {"年度", GAP}
        or len(names) != len(set(names))
    ):
        return None
    from .planner import year_for

    if "年度" in names:
        years = {r[names.index("年度")] for r in rows}
        if len(years) != 1 or None in years:
            return None
        year = years.pop()
    else:
        if (
            re.search(r"跨年|历年|逐年|近.{1,2}年|同比|环比|季度|月份|半年", question)
            or len(set(re.findall(r"20\d{2}", question))) > 1
        ):
            return None
        year = year or year_for(question)
    units = []
    gaps = []
    for row in rows:
        unit, target, income = (
            row[names.index(k)] for k in ("经营单元", TARGET, REVENUE)
        )
        if (
            not unit
            or not all(isinstance(v, (float, int)) for v in (target, income))
            or target <= 0
        ):
            return None
        target, income = Decimal(str(target)), Decimal(str(income))
        gap = target - income
        units.append(UnitResult(unit, target, income, 100 * income / target, gap))
        gaps.append(float(gap))
    if len({u.name for u in units}) != len(units):
        return None
    ordered = sorted(units, key=lambda u: (-u.rate, u.name))
    total = sum(u.target for u in units)
    revenue = sum(u.income for u in units)
    net = total - revenue
    met = [u for u in ordered if u.gap <= 0]
    behind = [u for u in reversed(ordered) if u.gap > 0]
    near = [u for u in ordered if 90 <= u.rate < 100]
    count = len(units)

    def listing(group):
        return "、".join(f"{u.name}（{u.rate:,.2f}%）" for u in group[:3])

    best_income = max(units, key=lambda u: u.income)
    head = listing(met) + "达标。" if met else "本次范围内暂无达标单元。"
    head += f"{best_income.name}收入最高，为 {best_income.income:,.2f} 万元。"
    tail = "全部单元已达标。"
    if behind:
        worst = behind[0]
        tail = f"{listing(behind)}完成率最低。{worst.name}缺口 {worst.gap:,.2f} 万元"
        if net > 0:
            tail += f"，占本次范围净缺口的 {100 * worst.gap / net:,.2f}%"
        tail += "。"
    watch = f"{len(near)} 个单元的完成率在 90% 至不足 100% 之间"
    if near:
        watch += f"，最接近达标的是{near[0].name}（{near[0].rate:,.2f}%），尚差 {near[0].gap:,.2f} 万元"
    cards = [
        {"label": "总收入", "value": f"{revenue:,.2f} 万元"},
        {"label": "总目标", "value": f"{total:,.2f} 万元"},
        {
            "label": "整体完成率",
            "value": f"{100 * revenue / total:,.2f}%",
            "detail": f"{'净缺口' if net >= 0 else '净超额'} {abs(net):,.2f} 万元",
        },
        {
            "label": "达标单元",
            "value": f"{len(met)} / {count}",
            "detail": f"达标占比 {100 * len(met) / count:.2f}% · 未达标 {len(behind)} 个",
        },
    ]
    title = (
        question
        if re.search(r"排名前|前\s*\d|倒数|最低|未达标|筛选|仅|排除", question)
        else f"{year} 年各经营单元收入与完成率"
    )
    return {
        "title": title,
        "cards": cards,
        "findings": [
            "头部表现｜" + head,
            "尾部表现｜" + tail,
            "临界区间｜" + watch + "。",
        ],
        "focus_unit": ordered[-1].name,
        "gaps": gaps if GAP not in names else None,
    }

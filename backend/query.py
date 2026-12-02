import math
import re
import sqlite3
import time
from contextlib import closing
from decimal import Decimal

from .attainment import is_percentage, metric_name
from .db import LINES, SOURCES, UNITS, database, dumps
from .goal_metrics import GAP, RATE, REVENUE, TARGET

FUNCTIONS = {
    "round",
    "sum",
    "total",
    "count",
    "avg",
    "min",
    "max",
    "abs",
    "coalesce",
    "nullif",
    "ifnull",
    "substr",
    "strftime",
    "date",
    "julianday",
    "cast",
    "lower",
    "upper",
    "like",
    "lag",
    "lead",
    "row_number",
    "rank",
    "dense_rank",
    "printf",
    "length",
    "trim",
    "iif",
}
MAX_ROWS = 500
MAX_RESULT_BYTES = 8_000_000


def catalog(scope):
    with database(readonly=True) as con:
        fields = {
            t: [r["name"] for r in con.execute(f"PRAGMA table_info({t})")]
            for t in scope
        }
        dates = {}
        for t in scope:
            date_col = {
                "sales_ledger": "sign_date",
                "ppl_projects": "expected_close_month",
                "report_products": "fiscal_year",
                "report_solution": "fiscal_year",
                "report_industry": "fiscal_year",
            }.get(t, "as_of_date")
            dates[t] = con.execute(f"SELECT MAX({date_col}) FROM {t}").fetchone()[0]
    return fields, dates


def execute(sql, scope, include_goal_gap=False, full=False, *, review=False):
    sql = sql.strip().removesuffix(";").strip()
    if not re.match(r"^(SELECT|WITH)\b", sql, re.IGNORECASE) or len(sql) > 16000:
        raise ValueError("仅支持单条只读 SELECT 查询。")
    if not scope or not set(scope) <= SOURCES.keys():
        raise ValueError("请选择有效的数据源。")
    accessed = set()

    def authorize(action, name, field, db, origin):
        if action == sqlite3.SQLITE_READ:
            allowed = name in scope
            if name in scope:
                accessed.add(name)
        elif action == sqlite3.SQLITE_FUNCTION:
            allowed = field.lower() in FUNCTIONS
        else:
            allowed = action == sqlite3.SQLITE_SELECT
        return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY

    # Validate the single original statement as well as the final bounded query.
    # A simple final LIMIT 500 is supplied by the outer guard. Preserve business
    # limits (Top N), offsets, and all limits inside subqueries.
    inner = sql if full else re.sub(r"\s+LIMIT\s+500\s*$", "", sql, flags=re.IGNORECASE)
    from_query = f"FROM (\n{inner}\n) AS 取数结果"
    # Materialize only authorized datasets. Platform tables, keys, and backing rows
    # of filtered report views are physically absent from the execution database.
    with closing(sqlite3.connect(":memory:")) as con, database(readonly=True) as source:
        deadline = time.monotonic() + 3

        def expired():
            return int(time.monotonic() > deadline)

        con.set_progress_handler(expired, 1000)
        source.set_progress_handler(expired, 1000)
        con.execute("PRAGMA max_page_count=16384")
        for table in scope:
            schema = source.execute(f"PRAGMA table_info({table})").fetchall()
            definition = ", ".join(r["name"] + " " + r["type"] for r in schema)
            con.execute(f"CREATE TABLE {table} ({definition})")
            placeholders = ",".join("?" * len(schema))
            con.executemany(
                f"INSERT INTO {table} VALUES ({placeholders})",
                source.execute(f"SELECT * FROM {table}"),
            )
        con.execute("PRAGMA query_only=ON")
        if hasattr(con, "setlimit"):
            con.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)
            con.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 80)
        con.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 100)
        con.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 50)
        con.set_authorizer(authorize)
        # Check the compiled statement so literals and comments stay data.
        operations = {op[1] for op in con.execute("EXPLAIN " + sql)}
        if review and "OffsetLimit" in operations:
            raise ValueError("校对预览不支持偏移分页。")
        if "Concat" in operations:
            raise ValueError("查询暂不支持字符串拼接运算。")
        projection = "*"
        if include_goal_gap:
            fields = con.execute(f"SELECT * {from_query} LIMIT 0").description
            aliases = {
                metric_name(f[0]): '"' + f[0].replace('"', '""') + '"' for f in fields
            }
            if {TARGET, REVENUE, RATE}.issubset(aliases) and GAP not in aliases:
                projection += f",ROUND({aliases[TARGET]}-{aliases[REVENUE]},2) AS {GAP}"
        bounded = f"SELECT {projection} {from_query} LIMIT {MAX_ROWS}"
        result_sql = f"SELECT {projection} {from_query}"
        cursor = con.execute(result_sql + " LIMIT 20001" if full else bounded)
        columns = [c[0] for c in cursor.description]
        rows = []
        characters = 0
        result_bytes = len(dumps(columns).encode("utf-8"))
        for row in cursor:
            if any(
                isinstance(v, bytes) or isinstance(v, float) and not math.isfinite(v)
                for v in row
            ):
                raise ValueError("结果包含不支持的数值或二进制字段。")
            result_bytes += len(dumps(row).encode("utf-8")) + 2
            characters += sum(len(v) for v in row if isinstance(v, str))
            if (
                characters > 5_000_000
                or result_bytes > MAX_RESULT_BYTES
                or len(rows) >= 20_000
            ):
                raise ValueError("结果超过单次完整快照容量，请缩小期间或范围后查询。")
            rows.append(list(row))
        if full:
            bounded = result_sql
    if not accessed:
        raise ValueError("查询须引用已选业务数据源。")
    return bounded, columns, rows, sorted(accessed)


def summarize(columns, rows):
    stats = []
    dimensions = [
        i
        for i, c in enumerate(columns)
        if re.search(
            r"(?:年份|年度)$|^(月份|季度|month|quarter|fiscal_year|year)$",
            c,
            re.IGNORECASE,
        )
        or any(isinstance(r[i], str) for r in rows)
    ]
    labels = [i for i in dimensions if len({r[i] for r in rows}) > 1] or dimensions[:1]
    for i, col in enumerate(columns):
        values = [(r[i], r) for r in rows if r[i] is not None]
        if (
            i in dimensions
            or not values
            or not all(isinstance(v, (int, float)) for v, _ in values)
        ):
            continue
        total = sum(Decimal(str(v)) for v, _ in values)
        low, lr = min(values, key=lambda p: p[0])
        high, hr = max(values, key=lambda p: p[0])
        stats.append(
            {
                "column": col,
                "total": float(total),
                "additive": not is_percentage(col)
                and not re.search("平均|均值|均额|笔均", col),
                "mean": float(total / len(values)),
                "min": low,
                "max": high,
                "min_label": " · ".join(str(lr[i])[:128] for i in labels)[:512],
                "max_label": " · ".join(str(hr[i])[:128] for i in labels)[:512],
            }
        )
    return stats


def presentation(q, columns, rows, stats, sources, suggest, schema=None, focus_unit=""):
    if "饼图" in q:
        chart = "pie"
    elif "折线" in q:
        chart = "line"
    elif "条形" in q:
        chart = "horizontal"
    elif "柱状" in q:
        chart = "bar"
    elif "占比" in q:
        chart = "pie"
    elif any(w in q for w in ("趋势", "同比", "环比", "每月")):
        chart = "line"
    else:
        chart = "bar"
    from .planner import year_for

    year = year_for(q, schema or sources)
    years = (
        sorted(
            {
                str(r[columns.index("年度")])
                for r in rows
                if r[columns.index("年度")] is not None
            }
        )
        if "年度" in columns
        else []
    )
    period = "、".join(years) + " 年，" if years else ""
    findings = [
        f"{period}从{'、'.join(SOURCES[s] for s in sources)}返回 {len(rows)} 条记录。"
    ]
    if stats:
        s = next(
            (
                s
                for s in stats
                if s["column"]
                in (
                    "商业完成率_pct",
                    "商解完成率_pct",
                    "完成率_pct",
                    "同比_pct",
                    "环比_pct",
                )
            ),
            stats[0],
        )
        display = s["column"].replace("_万元", "（万元）").replace("_pct", "（%）")
        if len(rows) == 1:
            findings.append(f"{display}为 {s['max']:,.2f}。")
        elif s["min"] == s["max"]:
            findings.append(f"各条有值记录的{display}均为 {s['max']:,.2f}。")
        else:
            findings.append(
                f"{display}最高为 {s['max']:,.2f}（{s['max_label'] or '最高记录'}），最低为 {s['min']:,.2f}（{s['min_label'] or '最低记录'}）。"
            )
    if not rows:
        findings.append("当前筛选范围内没有匹配记录。")

    if not suggest:
        return chart, findings, []
    lead = focus_unit or next((v for r in rows[:1] for v in r if v in UNITS), "")
    line = next((v for r in rows[:1] for v in r if v in LINES), "")
    fields = list((schema or {}).values())

    def has(*required):
        return any(set(required).issubset(table) for table in fields)

    candidates = []
    if focus_unit:
        if has("industry", "product_line", "recognized_revenue"):
            candidates.append(f"{year}年{lead}按产品线和行业的收入分布")
        elif has("product_line", "recognized_revenue"):
            candidates.append(f"{year}年{lead}各产品线的收入分布")
        if has("risk_level", "amount"):
            candidates.append(f"列出{year}年{lead}高风险项目的名称和金额")
        candidates.append(f"{year}年未达标经营单元的目标缺口排名前5，分别差多少？")
    if "ppl_projects" in sources:
        project_period = f"{year}年" if re.search("年", q) else ""
        candidates.extend(
            [
                f"{project_period}{lead}高风险项目的总金额是多少？",
                f"列出{lead}投标阶段项目明细",
                f"{project_period}商务阶段有多少项目？",
            ]
        )
    if has("commercial_target") and any(
        t in sources for t in ("business_goals", "report_units", "report_attainment")
    ):
        candidates.extend(
            [
                f"{year}年{lead}的商解目标是多少？",
                f"{year}年保底目标排名前5的经营单元",
                f"{year - 1}年各经营单元的商业目标",
            ]
        )
    if has("industry", "recognized_revenue"):
        candidates.extend([f"{year}年各行业收入排名", f"{year}年各行业收入同比变化"])
    if has("product_model", "recognized_revenue"):
        candidates.append(f"{year}年{lead}{line}各型号收入占比")
    if has("month", "contract_amount"):
        candidates.append(f"{year}年{lead}{line}每月合同金额趋势")
    if has("business_unit", "recognized_revenue"):
        candidates.append(f"{year}年各经营单元收入同比变化")
    return chart, findings, list(dict.fromkeys(candidates))[:3]

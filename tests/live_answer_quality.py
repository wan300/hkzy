"""Opt-in: run with python -m tests.live_answer_quality inside the configured API environment.

Uses the active provider and a private temporary SQLite copy. Requests consume provider tokens.
"""

import argparse
import json
import logging
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from statistics import median
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.attainment import metric_name
from backend.db import SOURCES, data_dir, database
from backend.goal_metrics import (
    BASELINE,
    GAP,
    PREV_REVENUE,
    PREV_TARGET,
    RATE,
    REVENUE,
    SOLUTION,
    SOLUTION_RATE,
    SOLUTION_REVENUE,
    TARGET,
)
from backend.main import app
from tests.access_fixture import enter_workspace

logger = logging.getLogger(__name__)

QUESTIONS = {
    "exclusion": (
        "2026年全公司收入是多少？排除金融行业。",
        "2026年排除北京代表处后的总收入是多少？",
    ),
    "customers": (
        "2026年收入最高的三个客户分别是谁？",
        "2026年合同金额最低的前5个客户？",
    ),
    "units": (
        "2026年各经营单元的收入和完成率分别是多少？",
        "比较2026年所有经营单元的已计收收入、商业目标和达成率，按完成率从高到低排列。",
    ),
    "cause": (
        "刚才表里完成率最低的那个经营单元，为何没完成年度目标？量化缺口及同比变化。",
        "渠道部2026年完成率仅44.12%，其已计收收入与目标差距的具体原因是什么？",
    ),
    "structure": (
        "渠道部2026年商解目标与保底目标可以相加还原年度商业目标吗？",
        "有人说渠道部2026年商业目标就是商解目标加基线目标，请用数据核对。",
    ),
    "solution": (
        "渠道部2026年商解收入是多少，商解目标完成率多少？",
        "2026年渠道部商业解决方案收入是否达到商解专项目标？完成率是多少？",
    ),
    "excess": (
        "上海代表处2026年距离年度商业目标还差多少？",
        "上海代表处2026年是否超额完成商业目标？给我目标、收入和超额金额。",
    ),
    "overall": (
        "2026年全公司整体商业目标完成率是多少？",
        "把2026年所有经营单元汇总后，公司的总收入、总目标和整体完成率各是多少？",
    ),
    "yoy": (
        "渠道部2026年三条产品线的已计收收入比上年各变化多少？请列两年收入和同比变化率。",
        "渠道部按产品线比较2025和2026年的收入及2026年同比增幅。",
    ),
    "restricted": (
        "仅依据选中的目标台账，能知道渠道部2026年的实际收入和完成率吗？",
        "只看年度目标数据，能确认渠道部2026年收入没达标的原因吗？",
    ),
}


def reference():
    with database(readonly=True) as db:
        rows = db.execute("""SELECT g.fiscal_year,g.business_unit,g.commercial_target,g.solution_target,g.baseline_target,
            ROUND(SUM(s.recognized_revenue),2) AS revenue,
            ROUND(SUM(CASE WHEN s.product_line='商业解决方案' THEN s.recognized_revenue ELSE 0 END),2) AS solution
            FROM business_goals g LEFT JOIN sales_ledger s USING(business_unit,fiscal_year)
            GROUP BY g.fiscal_year,g.business_unit""").fetchall()
        products = db.execute("""SELECT product_line,fiscal_year,ROUND(SUM(recognized_revenue),2) FROM sales_ledger
            WHERE business_unit='渠道部' GROUP BY product_line,fiscal_year""").fetchall()
    return {(r[0], r[1]): r for r in rows}, {(r[0], r[1]): r[2] for r in products}


def check_values(kind, question, answer, goals, products):
    rows = answer["rows"]

    aliases = (
        {"本期_万元": "本期收入_万元", "上期_万元": "上期收入_万元"}
        if kind == "yoy"
        else {}
    )
    columns = [aliases.get(c, metric_name(c)) for c in answer["columns"]]

    def matches(row, expected):
        for name, value in expected.items():
            if columns.count(name) != 1:
                return False
            actual_value = row[columns.index(name)]
            if (
                not isinstance(actual_value, (int, float))
                or abs(actual_value - value) >= 0.011
            ):
                return False
        return True

    channel = goals[2026, "渠道部"]
    target, solution, baseline, actual, sales = channel[2:]
    if kind == "units":
        assert len(rows) == 21
        seen = set()
        rates = []
        for r in rows:
            unit = r[columns.index("经营单元")]
            seen.add(unit)
            g = goals[2026, unit]
            assert matches(r, {REVENUE: g[5], RATE: 100 * g[5] / g[2]}), unit
            if "商业目标" in question:
                assert matches(r, {TARGET: g[2]}), unit
            rates.append(round(100 * g[5] / g[2], 2))
        assert seen == {u for y, u in goals if y == 2026}
        if "从高到低" in question:
            assert rates == sorted(rates, reverse=True), rates
    elif kind == "cause":
        assert len(rows) == 1 and matches(
            rows[0], {TARGET: target, REVENUE: actual, GAP: target - actual}
        ), rows
        prev = goals[2025, "渠道部"]
        assert matches(rows[0], {PREV_TARGET: prev[2], PREV_REVENUE: prev[5]}), rows
    elif kind == "structure":
        assert len(rows) == 1 and matches(
            rows[0], {TARGET: target, SOLUTION: solution, BASELINE: baseline}
        ), rows
    elif kind == "solution":
        assert len(rows) == 1 and matches(
            rows[0],
            {
                SOLUTION_REVENUE: sales,
                SOLUTION: solution,
                SOLUTION_RATE: 100 * sales / solution,
            },
        ), rows
    elif kind == "excess":
        g = goals[2026, "上海代表处"]
        assert len(rows) == 1 and matches(rows[0], {TARGET: g[2], REVENUE: g[5]}), rows
    elif kind == "overall":
        total = sum(g[2] for (year, _), g in goals.items() if year == 2026)
        revenue = sum(g[5] for (year, _), g in goals.items() if year == 2026)
        assert len(rows) == 1 and matches(
            rows[0], {TARGET: total, REVENUE: revenue, RATE: 100 * revenue / total}
        ), rows
    elif kind == "yoy":
        assert len(rows) in (3, 6)
        for line in {k[0] for k in products}:
            product_rows = [r for r in rows if r[columns.index("产品线")] == line]
            a, b = products[line, 2025], products[line, 2026]
            if len(product_rows) == 1:
                assert matches(
                    product_rows[0],
                    {
                        "上期收入_万元": a,
                        "本期收入_万元": b,
                        "同比_pct": 100 * (b - a) / a,
                    },
                ), product_rows
            else:
                assert len(product_rows) == 2
                assert any(matches(r, {"年度": 2025, REVENUE: a}) for r in product_rows)
                assert any(
                    matches(
                        r, {"年度": 2026, REVENUE: b, "同比_pct": 100 * (b - a) / a}
                    )
                    for r in product_rows
                )
    elif kind == "restricted":
        assert answer["sources"] == ["business_goals"]
        assert not any(
            matches(r, {REVENUE: actual}) or matches(r, {RATE: 100 * actual / target})
            for r in rows
        )
    elif kind in ("customers", "exclusion"):
        with database(readonly=True) as db:
            if kind == "exclusion":
                predicate = (
                    "industry != '金融'"
                    if "金融" in question
                    else "business_unit != '北京代表处'"
                )
                expected = db.execute(
                    f"SELECT ROUND(SUM(recognized_revenue),2) FROM sales_ledger WHERE fiscal_year=2026 AND {predicate}"
                )
            else:
                metric, order, n = (
                    ("recognized_revenue", "DESC", 3)
                    if "收入" in question
                    else ("contract_amount", "ASC", 5)
                )
                expected = db.execute(
                    f"SELECT end_customer,ROUND(SUM({metric}),2) FROM sales_ledger WHERE fiscal_year=2026 GROUP BY end_customer ORDER BY SUM({metric}) {order},end_customer LIMIT {n}"
                )
            assert rows == [list(r) for r in expected], rows


def check_conditions(kind, question, answer):
    rows = answer["rows"]
    if kind == "restricted":
        assert answer["sources"] == ["business_goals"]
    elif kind == "units":
        assert len(rows) == 21
    elif kind == "yoy":
        assert all(
            any(line in r for r in rows)
            for line in ("智能计算", "通用计算", "商业解决方案")
        )
    elif kind == "customers":
        assert "客户" in answer["columns"] and len(rows) == (
            3 if "收入" in question else 5
        )
    else:
        assert len(rows) == 1


def check_findings(kind, question, answer, goals, products):
    findings = " ".join(answer["findings"])
    assert findings.strip()
    target, solution, _, actual, solution_revenue = goals[2026, "渠道部"][2:]
    if kind == "cause":
        prev = goals[2025, "渠道部"]
        assert "还需" in findings and "上年目标缺口" in findings
        assert f"{target - actual - (prev[2] - prev[5]):+,.2f}" in findings
    elif kind == "structure":
        assert "门槛" in findings
    elif kind == "excess":
        g = goals[2026, "上海代表处"]
        assert f"{g[5] - g[2]:,.2f}" in findings and "超额" in findings
    elif kind == "yoy":
        for line in {k[0] for k in products}:
            a, b = products[line, 2025], products[line, 2026]
            assert line in findings and f"{100 * (b - a) / a:,.2f}%" in findings
    elif kind == "restricted":
        assert "缺少已计收收入" in findings
    elif kind == "solution":
        assert (
            "商解" in findings
            and f"{100 * solution_revenue / solution:.2f}%" in findings
        )
    elif kind == "overall":
        current = [r for (y, _), r in goals.items() if y == 2026]
        assert (
            f"{100 * sum(r[5] for r in current) / sum(r[2] for r in current):.2f}%"
            in findings
        )
    elif kind == "units":
        assert "渠道部" in findings and f"{100 * actual / target:.2f}%" in findings
    elif kind == "exclusion":
        assert f"{answer['rows'][0][0]:,.2f}" in findings
    elif kind == "customers":
        assert answer["rows"][0][0] in findings


def run(local=False):
    failures = []
    scores = {"数值": 0, "条件": 0, "结论": 0}
    calls = []
    durations = []
    with tempfile.TemporaryDirectory() as temp:
        key = data_dir() / "model.key"
        with database(readonly=True) as src:
            active = src.execute(
                "SELECT id,name FROM llm_models WHERE is_active=1"
            ).fetchone()
            if not local and active["id"] == "local":
                raise RuntimeError("请先激活在线模型。")
            dst = sqlite3.connect(Path(temp) / "wenshu.sqlite3")
            try:
                src.backup(dst)
            finally:
                dst.close()
        if not local:
            shutil.copyfile(key, Path(temp) / "model.key")
        with (
            patch.dict(os.environ, QA_DATA_DIR=temp),
            TestClient(app, base_url="https://testserver") as c,
        ):
            enter_workspace(c)
            goals, products = reference()
            for rnd in range(2):
                initial = None
                for kind, pair in QUESTIONS.items():
                    payload = {
                        "question": pair[rnd],
                        "local": local,
                        "sources": ["business_goals"]
                        if kind == "restricted"
                        else list(SOURCES),
                    }
                    if kind == "cause":
                        payload["session_id"] = initial
                    try:
                        response = c.post("/api/ask", json=payload)
                        response.raise_for_status()
                        blocks = response.text.strip().split("\n\n")
                        last = json.loads(blocks[-1].splitlines()[1][6:])
                        if "session_id" not in last:
                            calls.extend(last.get("execution", {}).get("calls", []))
                            raise AssertionError(last)
                        sid = last["session_id"]
                        answer = c.get("/api/sessions/" + sid).json()["turns"][-1][
                            "answer"
                        ]
                        if kind == "units":
                            initial = sid
                        execution = answer["execution"]
                        calls.extend(execution["calls"])
                        durations.append(answer["elapsed_ms"])
                        assert execution["configured_model"] == active["name"]
                        if local:
                            assert not execution["calls"]
                        args = (kind, pair[rnd], answer)
                        checks = [
                            ("数值", check_values, (*args, goals, products)),
                            ("条件", check_conditions, args),
                            ("结论", check_findings, (*args, goals, products)),
                        ]
                        failed = []
                        for label, verify, arguments in checks:
                            try:
                                verify(*arguments)
                                scores[label] += 1
                            except (
                                AssertionError,
                                KeyError,
                                IndexError,
                                StopIteration,
                            ) as exc:
                                failed.append(label + " " + str(exc))
                        print(
                            rnd + 1,
                            kind,
                            "PASS" if not failed else failed,
                            execution["plan_source"],
                            answer["elapsed_ms"],
                            "ms",
                            answer["tokens"],
                            "tokens",
                            flush=True,
                        )
                        if failed:
                            raise AssertionError(
                                (failed, answer["rows"][:1], answer["findings"])
                            )
                    except Exception as exc:
                        logger.exception("Round %d, %s failed", rnd + 1, kind)
                        failures.append((rnd + 1, kind, repr(exc)))
    print(
        f"{2 * len(QUESTIONS) - len(failures)}/{2 * len(QUESTIONS)} passed", flush=True
    )
    print(
        "checks",
        scores,
        "calls",
        len(calls),
        "known_tokens",
        sum(c["tokens"] or 0 for c in calls if c.get("tokens") is not None),
        "unknown_usage",
        sum(c.get("tokens") is None for c in calls),
        "median_ms",
        median(durations) if durations else None,
        "response_models",
        sorted({c["response_model"] for c in calls if c.get("response_model")}),
        "reasoning_tokens_reported",
        sum(c.get("reasoning_tokens") or 0 for c in calls),
        "high_effort_requests",
        sum(c.get("effort") == "high" for c in calls),
        flush=True,
    )
    if not local and not any(
        c.get("status") == "ok" and c["stage"] == "sql" for c in calls
    ):
        raise RuntimeError("在线复验没有成功的模型 SQL 调用。")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true")
    run(local=parser.parse_args().local)

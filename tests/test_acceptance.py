"""Run with python -m unittest discover -s tests -v from the repository root."""

import asyncio
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from collections import defaultdict
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.chat import persist
from backend.db import SOURCES, database, dumps, initialize
from backend.goal_metrics import (
    BASELINE,
    GAP,
    PREV_REVENUE,
    PREV_TARGET,
    RATE,
    REVENUE,
    SOLUTION,
    TARGET,
    goal_findings,
    ranked_units,
    validate_goal_metrics,
)
from backend.main import app
from backend.query import execute
from tests.access_fixture import enter_workspace


def grouped(rows, dimension, metric):
    totals = defaultdict(Decimal)
    for row in rows:
        totals[row[dimension]] += Decimal(str(row[metric]))
    return {k: float(v) for k, v in totals.items()}


class Platform(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, QA_DATA_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.client = self.enterContext(TestClient(app, base_url="https://testserver"))
        enter_workspace(self.client)

    def ask(self, q, **kwargs):
        response = self.client.post(
            "/api/ask", json={"question": q, "sources": list(SOURCES), **kwargs}
        )
        self.assertEqual(response.status_code, 200, response.text)
        events = [
            (b.splitlines()[0][7:], json.loads(b.splitlines()[1][6:]))
            for b in response.text.strip().split("\n\n")
        ]
        self.assertEqual(events[-1][0], "result", events)
        self.assertEqual(
            {v["index"] for k, v in events if k == "step" and v["state"] == "done"},
            set(range(5)),
        )
        session = self.client.get("/api/sessions/" + events[-1][1]["session_id"]).json()
        turn = next(
            (t for t in session["turns"] if t["id"] == kwargs.get("turn_id")),
            session["turns"][-1],
        )
        return session["id"], turn

    def test_periods_comparisons_and_scope(self):
        with database(readonly=True) as db:
            for period, first, last in [
                ("10月", 10, 10),
                ("上半年", 1, 6),
                ("第三季度", 7, 9),
                ("截至10月", 1, 10),
            ]:
                _, t = self.ask(f"2026年{period}各经营单元的收入和完成率分别是多少？")
                answer = t["answer"]
                expected = dict(
                    db.execute(
                        "SELECT business_unit,round(sum(recognized_revenue),2) FROM sales_ledger WHERE fiscal_year=2026 AND month BETWEEN ? AND ? GROUP BY business_unit",
                        (first, last),
                    )
                )
                self.assertEqual({r[0]: r[1] for r in answer["rows"]}, expected)
                self.assertIn("缺少同期目标", " ".join(answer["criteria"]))
                self.assertTrue(
                    all(abs(r[3] - 100 * r[1] / r[2]) < 0.006 for r in answer["rows"])
                )
            _, t = self.ask("各单元的合同金额、收入和回款")
            self.assertEqual(len(t["answer"]["rows"]), 21)
            self.assertEqual(len(t["answer"]["columns"]), 4)
            _, t = self.ask("各产品线每月收入")
            self.assertEqual(len(t["answer"]["rows"]), 36)
            _, t = self.ask("对比北京和上海代表处的收入")
            self.assertEqual(
                {r[0] for r in t["answer"]["rows"]}, {"北京代表处", "上海代表处"}
            )
            _, t = self.ask("2026年各经营单元商机缺口覆盖率")
            bj = next(r for r in t["answer"]["rows"] if r[0] == "北京代表处")
            pipe = db.execute(
                "SELECT sum(amount) FROM ppl_projects WHERE substr(expected_close_month,1,4)='2026' AND business_unit='北京代表处' AND stage IN ('商机','方案','投标','商务')"
            ).fetchone()[0]
            self.assertAlmostEqual(bj[2], pipe or 0, places=2)
            self.assertAlmostEqual(bj[4], 100 * bj[2] / bj[1], delta=0.006)
            _, t = self.ask("2026年各经营单元签单计收回款健康度漏斗")
            for _, contract, income, paid, receivable, ir, pr in t["answer"]["rows"]:
                self.assertAlmostEqual(ir, 100 * income / contract, delta=0.006)
                self.assertAlmostEqual(pr, 100 * paid / contract, delta=0.006)
        failed = self.client.post(
            "/api/ask",
            json={"question": "各行业收入与投资回报率", "sources": list(SOURCES)},
        )
        self.assertIn("缺少计算", failed.text)
        failed = self.client.post(
            "/api/ask",
            json={"question": "各经营单元完成率", "sources": ["report_solution"]},
        )
        self.assertIn("补选", failed.text)
        self.assertIn("business_goals", failed.text)
        _, t = self.ask("各产品线收入占比", sources=["report_solution"])
        self.assertIn("占比分母", " ".join(t["answer"]["criteria"]))
        self.assertEqual(t["answer"]["rows"][0][-1], 100)

    def test_exclusion_and_customer_rank_preserve_scope(self):
        q = "2026年排除北京和上海代表处后的收入最高的三个客户"
        with database(readonly=True) as db:
            expected = [
                list(row)
                for row in db.execute("""
                SELECT end_customer, ROUND(SUM(recognized_revenue),2) FROM sales_ledger
                WHERE fiscal_year=2026 AND business_unit NOT IN ('北京代表处','上海代表处')
                GROUP BY end_customer ORDER BY SUM(recognized_revenue) DESC,end_customer LIMIT 3
            """)
            ]
        answer = self.ask(q, sources=["report_solution", "sales_ledger"])[1]["answer"]
        self.assertEqual(answer["rows"], expected)
        self.assertEqual(answer["filter_labels"], ["排除北京代表处、上海代表处"])
        self.assertEqual(answer["execution"]["calls"], [])
        self.assertEqual(answer["tokens"], 0)
        requirements = answer["execution"]["requirements"]
        self.assertEqual(requirements["ranking"], [3, "DESC"])
        self.assertEqual(requirements["dimensions"], ["客户"])
        self.assertEqual(requirements["metrics"], ["收入_万元"])
        # A saved correction with the same question and scope can become inconsistent.
        with database() as db:
            db.execute(
                "INSERT INTO qa_examples VALUES(?,?,?,?,?)",
                (
                    q,
                    "SELECT SUM(recognized_revenue) FROM sales_ledger",
                    "旧口径",
                    dumps(sorted(["report_solution", "sales_ledger"])),
                    2026,
                ),
            )
        result = self.client.post(
            "/api/ask",
            json={"question": q, "sources": ["sales_ledger", "report_solution"]},
        )
        self.assertIn("核准 SQL", result.text)
        self.assertIn("event: error", result.text)
        for question in (
            "2026年收入排除火星地区",
            "2026年排除金融和未知行业的收入",
            "2026年按行业分别排名收入前三的客户",
            "2026年收入前3%的客户",
        ):
            result = self.client.post(
                "/api/ask", json={"question": question, "sources": list(SOURCES)}
            )
            self.assertIn("event: error", result.text, question)

    def test_online_multi_month_query_keeps_confirmed_results(self):
        question = "2026年3月和4月的收入分别是多少？"
        scope = ["sales_ledger"]
        logic = "按月份分别汇总2026年3月和4月的收入。"
        sql = """SELECT month AS 月份, ROUND(SUM(recognized_revenue),2) AS 收入_万元
                 FROM sales_ledger WHERE fiscal_year=2026 AND month IN (3,4)
                 GROUP BY month ORDER BY month"""
        local = self.client.post(
            "/api/ask", json={"question": question, "sources": scope, "local": True}
        )
        self.assertIn("本地引擎支持一次查询一个期间", local.text)
        with (
            patch(
                "backend.chat.models.active",
                return_value=("fixture", ("base", "model", "key")),
            ),
            patch(
                "backend.chat.models.completion",
                new=AsyncMock(
                    side_effect=[
                        (json.dumps({"sql": sql, "logic": logic}), 1),
                        (json.dumps({"findings": ["已分别汇总两个月的收入。"]}), 1),
                    ]
                ),
            ),
        ):
            _, turn = self.ask(question, sources=scope)
        answer = turn["answer"]
        with database(readonly=True) as db:
            self.assertEqual(answer["rows"], [list(row) for row in db.execute(sql)])
        self.assertEqual(answer["period_label"], logic)

    def test_stream_writes_run_outside_the_event_loop(self):
        written = []

        def check_thread(request, answer):
            with self.assertRaises(RuntimeError):
                asyncio.get_running_loop()
            written.append(answer["kind"])
            return persist(request, answer)

        with patch("backend.chat.persist", side_effect=check_thread):
            response = self.client.post("/api/ask", json={"question": "你好"})
            self.assertIn("event: result", response.text)
            self.ask("2026年销售明细", sources=["sales_ledger"])
        self.assertEqual(written, ["text", "query"])

    def test_full_snapshot_drill_branch_and_workbook(self):
        import zipfile
        from io import BytesIO

        c = self.client
        sid, t = self.ask("2026年销售明细")
        a = t["answer"]
        self.assertEqual(len(a["rows"]), 756)
        _, all_years = self.ask("全部年度销售明细")
        self.assertEqual(len(all_years["answer"]["rows"]), 1512)
        self.assertEqual(all_years["answer"]["period_label"], "全部业务年度")
        with database(readonly=True) as db:
            total = db.execute(
                "SELECT sum(recognized_revenue) FROM sales_ledger WHERE fiscal_year=2026"
            ).fetchone()[0]
        income = next(s for s in a["stats"] if s["column"] == "收入_万元")
        self.assertAlmostEqual(income["total"], total, places=2)
        workbook = c.get("/api/answers/" + t["answer_id"] + "/workbook?version=1")
        self.assertEqual(workbook.status_code, 200)
        with zipfile.ZipFile(BytesIO(workbook.content)) as archive:
            self.assertIn(b'r="757"', archive.read("xl/worksheets/sheet1.xml"))
            self.assertIn("口径与来源", archive.read("xl/workbook.xml").decode())
        sid, first = self.ask("2025年北京代表处收入是多少")
        _, second = self.ask("那上海呢？", session_id=sid)
        self.assertEqual(second["answer"]["rows"][0][0], "上海代表处")
        self.assertIn("2025", second["answer"]["effective_question"])
        fork, _ = self.ask(
            "2026年每月收入",
            session_id=sid,
            turn_id=first["id"],
            version=1,
            branch=True,
        )
        self.assertNotEqual(fork, sid)
        self.assertEqual(len(c.get("/api/sessions/" + sid).json()["turns"]), 2)
        self.assertEqual(len(c.get("/api/sessions/" + fork).json()["turns"]), 1)
        request = "cancel-before-commit"
        c.post("/api/requests/" + request + "/stop")
        result = c.post(
            "/api/ask",
            json={
                "question": "各产品线收入占比",
                "sources": list(SOURCES),
                "request_id": request,
            },
        )
        self.assertIn("已停止生成", result.text)

    def test_review_knowledge_and_pins(self):
        c = self.client
        sid, t = self.ask("各产品线收入占比")
        payload = {"message_id": t["answer_id"], "version": 1, "category": "口径错误"}
        c.post("/api/feedback", json=payload)
        c.post("/api/feedback", json=payload)
        records = c.get("/api/feedback").json()
        self.assertEqual(records["total"], 1)
        fid = records["items"][0]["id"]
        correction = {
            "sql": "SELECT product_line AS 产品线, ROUND(SUM(recognized_revenue),2) AS 核准收入_万元 FROM sales_ledger WHERE fiscal_year=2026 GROUP BY product_line",
            "logic": "核准 2026 年收入",
            "publish": True,
        }
        verified = c.post("/api/feedback/" + fid + "/verify", json=correction)
        self.assertEqual(verified.json()["total"], 3)
        self.assertEqual(verified.json()["publication"], "pending")
        enter_workspace(c, "复核员", "reviewer")
        self.assertEqual(
            c.post("/api/feedback/" + fid + "/verify", json=correction).json()[
                "publication"
            ],
            "published",
        )
        enter_workspace(c)
        self.assertEqual(
            c.get("/api/sessions/" + sid).json()["turns"][0]["feedback"]["status"],
            "已处理",
        )
        _, new = self.ask("各产品线收入占比")
        self.assertIn("核准收入_万元", new["answer"]["columns"])
        c.put("/api/pins", json=payload)
        self.assertEqual(len(c.get("/api/pins").json()), 1)
        c.put("/api/terms", json={"term": "销售实收", "meaning": "回款"})
        _, term = self.ask("各经营单元销售实收")
        self.assertIn("回款", term["answer"]["columns"][-1])

    def test_six_scenarios_twelve_document_questions_and_mom(self):
        with database() as db:
            sales = [dict(r) for r in db.execute("SELECT * FROM sales_ledger")]
            goals = {
                r["business_unit"]: r["commercial_target"]
                for r in db.execute(
                    "SELECT * FROM business_goals WHERE fiscal_year=2026"
                )
            }
            projects = [dict(r) for r in db.execute("SELECT * FROM ppl_projects")]
        current = [r for r in sales if r["fiscal_year"] == 2026]
        prior = [r for r in sales if r["fiscal_year"] == 2025]

        def revenue(group, rows=current):
            return grouped(rows, group, "recognized_revenue")

        def result(q):
            _, turn = self.ask(q)
            return turn["answer"]

        rows = result("2026年各经营单元的收入和完成率分别是多少？用柱状图展示")["rows"]
        self.assertEqual(len(rows), 21)
        for unit, target, amount, pct, gap in rows:
            self.assertEqual(amount, revenue("business_unit")[unit])
            self.assertEqual(target, goals[unit])
            self.assertAlmostEqual(pct, 100 * amount / target, delta=0.0051)
            self.assertAlmostEqual(gap, target - amount, places=2)
        rows = result("2026年商业目标排名前5的经营单元")["rows"]
        self.assertEqual(
            rows, [list(x) for x in sorted(goals.items(), key=lambda it: -it[1])[:5]]
        )
        answer = result(
            "筛选政企行业收入在3000万-5000万的数据，按收入降序并用饼图展示各经营单元占比"
        )
        expected = sorted(
            (
                (k, v)
                for k, v in revenue(
                    "business_unit",
                    [r for r in current if r["industry_category"] == "政企"],
                ).items()
                if 3000 <= v <= 5000
            ),
            key=lambda p: -p[1],
        )
        self.assertTrue(expected)
        self.assertEqual([(r[0], r[1]) for r in answer["rows"]], expected)
        self.assertEqual(answer["chart"], "pie")
        for _, v, p in answer["rows"]:
            self.assertAlmostEqual(
                p, 100 * v / sum(v for _, v in expected), delta=0.0051
            )
        answer = result("各产品线收入占比")
        self.assertEqual({r[0]: r[1] for r in answer["rows"]}, revenue("product_line"))
        self.assertAlmostEqual(sum(r[2] for r in answer["rows"]), 100, delta=0.02)
        answer = result("2026年销售最多的3个产品型号是什么？用条形图展示销售额和占比")
        expected = sorted(
            grouped(current, "product_model", "contract_amount").items(),
            key=lambda p: -p[1],
        )
        self.assertEqual([tuple(r[:2]) for r in answer["rows"]], expected[:3])
        self.assertEqual(answer["chart"], "horizontal")
        rows = result("通用计算产品线下各型号的收入分布")["rows"]
        self.assertEqual(
            dict(rows),
            revenue(
                "product_model", [r for r in current if r["product_line"] == "通用计算"]
            ),
        )
        answer = result("2026年各产品线的同比变化情况，用折线图展示")
        for dim, cur, old, yoy in answer["rows"]:
            self.assertEqual(
                (cur, old),
                (revenue("product_line")[dim], revenue("product_line", prior)[dim]),
            )
            self.assertAlmostEqual(yoy, (cur - old) * 100 / old, delta=0.0051)
        self.assertEqual(answer["chart"], "line")
        rows = result("2026年每月合同金额趋势")["rows"]
        self.assertEqual(dict(rows), grouped(current, "month", "contract_amount"))
        self.assertEqual([r[0] for r in rows], list(range(1, 13)))
        answer = result("目前有多少高风险项目？列出项目名称、经营单元和金额")
        self.assertEqual(
            sorted(tuple(r[:3]) for r in answer["rows"]),
            sorted(
                (r["project_name"], r["business_unit"], r["amount"])
                for r in projects
                if r["risk_level"] == "高风险"
            ),
        )
        rows = result("处于投标和商务阶段的商机总金额是多少")["rows"]
        self.assertAlmostEqual(
            rows[0][0],
            sum(r["amount"] for r in projects if r["stage"] in ("投标", "商务")),
            places=2,
        )
        rows = result("北京代表处今年各产品线达成情况")["rows"]
        bj = [
            r
            for r in sales
            if r["fiscal_year"] == max(row["fiscal_year"] for row in sales)
            and r["business_unit"] == "北京代表处"
        ]
        self.assertEqual({r[0]: r[1] for r in rows}, revenue("product_line", bj))
        for _, v, p in rows:
            self.assertAlmostEqual(p, 100 * v / goals["北京代表处"], delta=0.0051)
        rows = result("哪些经营单元同比下滑超过20%？")["rows"]
        u = revenue("business_unit")
        old = revenue("business_unit", prior)
        self.assertEqual({r[0] for r in rows}, {k for k in u if u[k] < old[k] * 0.8})
        rows = result("2026年每月收入环比")["rows"]
        self.assertEqual(rows[0][3], revenue("month", prior)[12])
        self.assertEqual(rows[-1][3], rows[-2][2])

    def test_result_statistics_idempotent_seed_and_limits(self):
        with database() as db:
            count = db.execute("SELECT COUNT(*) FROM sales_ledger").fetchone()[0]
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(DISTINCT industry) FROM sales_ledger"
                ).fetchone()[0],
                14,
            )
        initialize()
        with database() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM sales_ledger").fetchone()[0], count
            )
        a = self.ask("2026年各产品线收入占比")[1]["answer"]
        for s in a["stats"]:
            i = a["columns"].index(s["column"])
            values = [r[i] for r in a["rows"]]
            self.assertAlmostEqual(s["total"], sum(values))
            self.assertAlmostEqual(s["mean"], sum(values) / len(values))
            self.assertEqual(s["max"], max(values))
            self.assertEqual(s["min"], min(values))
        self.assertEqual(
            len(execute("SELECT contract_no FROM sales_ledger", ["sales_ledger"])[2]),
            500,
        )
        with self.assertRaises((ValueError, sqlite3.Error)):
            execute("UPDATE sales_ledger SET quantity=1", ["sales_ledger"])
        with self.assertRaises((ValueError, sqlite3.Error)):
            execute("SELECT contract_no FROM sales_ledger;SELECT 1", ["sales_ledger"])
        for table in ("app_configs", "llm_models", "sales_ledger"):
            with self.assertRaises((ValueError, sqlite3.Error)):
                execute("SELECT * FROM " + table, ["report_solution"])
        _sid, t = self.ask("各产品线收入占比", sources=["report_solution"])
        self.assertEqual([r[0] for r in t["answer"]["rows"]], ["商业解决方案"])
        response = self.client.post(
            "/api/ask", json={"question": "高风险项目数量", "sources": ["sales_ledger"]}
        )
        self.assertIn("event: error", response.text)
        self.assertEqual(len(self.client.get("/api/sessions").json()), 2)
        self.assertEqual(
            self.client.post(
                "/api/ask", json={"question": "收入", "sources": []}
            ).status_code,
            422,
        )

    def test_history_round_replacement_feedback_quick_and_settings(self):
        c = self.client
        orig = c.get("/api/config").json()
        for k in ("greeting", "suggest", "hot", "tts", "stt", "model"):
            self.assertFalse(c.patch("/api/config", json={k: False}).json()[k])
        self.assertEqual(c.patch("/api/config", json={"threshold": 0}).status_code, 422)
        self.assertEqual(
            c.patch("/api/config", json={"starters": ["a"] * 11}).status_code, 422
        )
        self.assertEqual(c.patch("/api/config", json={"intro": "  "}).status_code, 422)
        q = "各产品线收入占比"
        sid, t = self.ask(q)
        self.assertEqual(t["answer"]["followups"], [])
        self.assertEqual(len(c.get("/api/quick").json()["hot"]), 0)
        self.assertEqual(
            c.patch(
                "/api/config", json=orig | {"threshold": 1, "starters": [" ", "收入"]}
            ).json()["starters"],
            ["收入"],
        )
        self.assertIn(q, c.get("/api/quick").json()["hot"])
        self.assertEqual(
            c.put("/api/favorites", json={"question": q, "selected": True}).status_code,
            200,
        )
        self.assertEqual(c.get("/api/quick").json()["favorites"], [q])
        c.put("/api/favorites", json={"question": q, "selected": False})
        self.assertEqual(c.get("/api/quick").json()["favorites"], [])
        self.assertEqual(
            c.post(
                "/api/feedback", json={"message_id": t["answer_id"], "reason": "请核对"}
            ).status_code,
            200,
        )
        _, second = self.ask("高风险项目数量", session_id=sid)
        _, revised = self.ask(
            "2026年每月合同金额趋势",
            session_id=sid,
            turn_id=t["id"],
            version=1,
            branch=False,
        )
        self.assertEqual(revised["version"], 2)
        self.assertEqual(c.get("/api/sessions/" + sid).json()["turns"][1], second)
        self.assertEqual(
            c.post(
                "/api/ask",
                json={
                    "question": q,
                    "sources": list(SOURCES),
                    "session_id": sid,
                    "turn_id": t["id"],
                    "version": 1,
                },
            ).status_code,
            409,
        )
        f = c.get("/api/feedback?status=待处理&user=管理&q=收入&page=1&size=5").json()
        self.assertEqual(f["total"], 1)
        self.assertNotIn("ai_reply_snapshot", f["items"][0])
        f = c.get("/api/feedback/" + f["items"][0]["id"]).json()
        self.assertEqual(f["ai_reply_snapshot"], t["answer"])
        self.assertEqual(f["sql_snapshot"], t["answer"]["sql"])
        self.assertEqual(
            c.patch(
                "/api/feedback/" + f["id"],
                json={"status": "已处理", "remark": "核对完毕"},
            ).status_code,
            200,
        )
        self.assertEqual(c.get("/api/feedback?status=待处理").json()["total"], 0)
        c.patch("/api/sessions/" + sid, json={"is_pinned": True, "title": "季报"})
        self.assertEqual(c.get("/api/sessions?q=季报").json()[0]["message_count"], 4)
        with database() as db:
            db.execute(
                "UPDATE qa_sessions SET created_at='2025-01-01' WHERE id=?", (sid,)
            )
        self.assertEqual(c.get("/api/sessions").json(), [])
        self.assertEqual(
            c.get("/api/sessions?days=all&user=管理员").json()[0]["is_pinned"], 1
        )
        self.assertEqual(c.get("/api/sessions?days=all&user=普通用户").json(), [])
        c.delete("/api/sessions/" + sid)
        self.assertEqual(c.get("/api/sessions/" + sid).status_code, 404)
        self.assertEqual(
            c.get("/api/feedback/" + f["id"]).json()["ai_reply_snapshot"], t["answer"]
        )

    def test_goal_contract_and_comparable_periods(self):
        with self.assertRaises(ValueError):
            validate_goal_metrics(
                [TARGET, REVENUE, GAP], [[100, 40, -60]], ["report_units"]
            )
        with self.assertRaises(ValueError):
            validate_goal_metrics([RATE], [[40]], ["report_units"])
        with self.assertRaises(ValueError):
            validate_goal_metrics([REVENUE], [[0]], ["business_goals"])
        validate_goal_metrics(
            [TARGET, REVENUE, GAP, RATE], [[0, 40, -40, None]], ["report_units"]
        )
        only_targets = goal_findings(
            "能知道收入吗？",
            [TARGET, BASELINE, SOLUTION],
            [[100, 80, 24]],
            ["business_goals"],
        )
        self.assertIn("缺少已计收收入", "".join(only_targets))
        self.assertIn("104.00", "".join(only_targets))
        example = {
            "columns": ["经营单元", RATE],
            "rows": [["甲", 60], ["乙", 30], ["丙", 30], ["丁", 80]],
        }
        self.assertEqual(
            ranked_units("刚才表里完成率最低的那个单元", example), ["丙", "乙"]
        )
        _, turn = self.ask("渠道部2026年未完成商业目标的原因是什么？")
        result = turn["answer"]
        values = dict(zip(result["columns"], result["rows"][0]))
        for col, v in [
            (GAP, 7182.24),
            (RATE, 44.12),
            (PREV_TARGET, 12554),
            (PREV_REVENUE, 9147.99),
        ]:
            self.assertEqual(values[col], v)
        self.assertIn("+3,776.23", "".join(result["findings"]))
        _, turn = self.ask(
            "2025年渠道部未完成商业目标的原因是什么？", sources=["report_units"]
        )
        cols = turn["answer"]["columns"]
        self.assertIsNone(turn["answer"]["rows"][0][cols.index(PREV_REVENUE)])
        self.assertNotIn("缺口同比变动", "".join(turn["answer"]["findings"]))
        _, turn = self.ask("渠道部2026年商解收入是多少，商解目标完成率多少？")
        self.assertIn("59.82%", "".join(turn["answer"]["findings"]))

    def test_conversation_without_sources_and_contextual_ranking(self):
        def text_turn(q, **args):
            response = self.client.post(
                "/api/ask", json={"question": q, "sources": [], **args}
            )
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("event: step", response.text)
            sid = json.loads(response.text.splitlines()[1][6:])["session_id"]
            return sid, self.client.get("/api/sessions/" + sid).json()["turns"][-1]

        with (
            patch("backend.chat.catalog", side_effect=AssertionError),
            patch("backend.chat.models.active", side_effect=AssertionError),
        ):
            sid, turn = text_turn("你好")
            self.assertEqual(turn["answer"]["kind"], "text")
            _, formula = text_turn("请问完成率的计算公式是什么？", session_id=sid)
            self.assertIn("商业目标", formula["answer"]["findings"][0])
            self.assertEqual(formula["answer"]["sql"], "")
            self.assertEqual(
                self.client.post(
                    "/api/feedback", json={"message_id": turn["answer_id"]}
                ).status_code,
                200,
            )
        response = self.client.post(
            "/api/ask", json={"question": "你好，北京今年收入是多少？", "sources": []}
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("数据源", response.json()["detail"])
        sid, _ = self.ask("2026年各产品线收入占比")
        _, prompt = text_turn("哪个最高？", session_id=sid, sources=list(SOURCES))
        self.assertIn("哪一列", prompt["answer"]["findings"][0])
        _, result = self.ask("按收入", session_id=sid)
        self.assertEqual(result["answer"]["rows"][0][:2], ["智能计算", 71761.04])

    def test_unit_overview_aliases_scope_and_historical_answers(self):
        question = "2026年各经营单元的收入和完成率分别是多少？"
        query = """SELECT business_unit AS 经营单元,fiscal_year AS 年度,recognized_revenue AS 已计收收入万元,
            commercial_target AS 年度商业目标万元,ROUND(100.0*recognized_revenue/commercial_target,2) AS 完成率百分比
            FROM report_units WHERE fiscal_year=2026 ORDER BY 5 DESC LIMIT 500"""
        reply = json.dumps({"sql": query, "logic": "无产品线目标，故不按产品线拆分"})
        with (
            patch(
                "backend.chat.models.active",
                return_value=("fixture", ("base", "name", "key")),
            ),
            patch(
                "backend.chat.models.completion", new=AsyncMock(return_value=(reply, 7))
            ) as provider,
        ):
            sid, turn = self.ask(question)
            provider.assert_awaited_once()
        a = turn["answer"]
        self.assertEqual(
            [c["value"] for c in a["cards"]],
            ["214,730.39 万元", "227,430.00 万元", "94.42%", "9 / 21"],
        )
        self.assertIn("12,699.61", a["cards"][2]["detail"])
        self.assertIn("未达标 12", a["cards"][3]["detail"])
        self.assertEqual(len(a["findings"]), 3)
        self.assertIn("6 个", a["findings"][2])
        self.assertIn("7,182.24", a["findings"][1])
        self.assertNotIn("产品线", a["steps"][1]["detail"])
        self.assertEqual(a["sql"].upper().count("LIMIT 500"), 0)
        self.assertIn(GAP, a["columns"])
        self.assertIn(GAP, a["sql"])
        self.assertFalse(
            next(s for s in a["stats"] if s["column"] == "完成率百分比")["additive"]
        )
        self.assertIn("年度商业目标万元", [s["column"] for s in a["stats"]])
        for q in a["followups"]:
            answer = self.ask(q)[1]["answer"]
            self.assertTrue(answer["rows"])
            if "前5" in q:
                self.assertEqual(len(answer["rows"]), 5)
                self.assertEqual(answer["rows"][0][0], "渠道部")
                self.assertTrue(all(row[-1] > 0 for row in answer["rows"]))
            elif "行业" in q:
                self.assertEqual(answer["columns"][:2], ["产品线", "行业"])
            else:
                self.assertEqual(answer["sources"], ["ppl_projects"])
        restricted = self.ask(question, sources=["report_units"])[1]["answer"]
        self.assertTrue(
            all(
                not any(w in q for w in ("项目", "行业", "产品线"))
                for q in restricted["followups"]
            )
        )

        legacy = a.copy()
        for k in ("kind", "title", "cards"):
            legacy.pop(k)
        legacy["columns"] = a["columns"][:-1]
        legacy["rows"] = [r[:-1] for r in a["rows"]]
        legacy["findings"] = ["历史摘要"]
        with database() as db:
            db.execute(
                "UPDATE qa_messages SET result_json=? WHERE id=?",
                (json.dumps(legacy), turn["answer_id"]),
            )
        display = self.client.get("/api/sessions/" + sid).json()["turns"][0]["answer"]
        self.assertEqual(display["cards"], a["cards"])
        self.assertEqual(display["rows"], a["rows"])
        self.client.post("/api/feedback", json={"message_id": turn["answer_id"]})
        self.assertEqual(
            self.client.get(
                "/api/feedback/"
                + self.client.get("/api/feedback").json()["items"][0]["id"]
            ).json()["ai_reply_snapshot"],
            display,
        )
        with database() as db:
            self.assertEqual(
                json.loads(
                    db.execute(
                        "SELECT result_json FROM qa_messages WHERE id=?",
                        (turn["answer_id"],),
                    ).fetchone()[0]
                ),
                legacy,
            )

    def test_feedback_pagination_and_history_ranges(self):
        c = self.client
        sid, t = self.ask("各产品线收入占比")
        for i in range(12):
            if i:
                _, t = self.ask("各产品线收入占比", session_id=sid)
            c.post(
                "/api/feedback", json={"message_id": t["answer_id"], "reason": str(i)}
            )
        pages = [c.get(f"/api/feedback?size=5&page={n}").json() for n in (1, 2, 3)]
        self.assertEqual([len(p["items"]) for p in pages], [5, 5, 2])
        self.assertTrue(all(p["total"] == 12 for p in pages))
        self.assertEqual(len({f["id"] for p in pages for f in p["items"]}), 12)
        self.assertEqual(c.get("/api/feedback?q=无匹配问题").json()["total"], 0)
        with database() as db:
            db.execute(
                "UPDATE qa_sessions SET created_at=strftime('%Y-%m-%dT%H:%M:%f+00:00','now','-45 days') WHERE id=?",
                (sid,),
            )
        for days, expected in [(7, 0), (30, 0), (90, 1), ("all", 1)]:
            self.assertEqual(len(c.get(f"/api/sessions?days={days}").json()), expected)

    def test_model_connection_rejects_malformed_success_responses(self):
        import httpx

        for payload in ([], {"choices": ["unexpected"]}, {"choices": [{}]}):
            with self.subTest(payload=payload):
                transport = httpx.MockTransport(
                    lambda request, body=payload: httpx.Response(200, json=body)
                )
                with patch(
                    "backend.models.ModelTransport",
                    return_value=transport,
                ):
                    response = self.client.post(
                        "/api/models/test",
                        json={
                            "base_url": "https://api.openai.com/v1",
                            "model_name": "fixture",
                            "api_key": "fixture",
                        },
                    )
                self.assertEqual(response.status_code, 400)
                self.assertIn("模型响应", response.json()["detail"])

    def test_claude_official_compatibility(self):
        import asyncio

        import httpx

        from backend import models

        preset = next(
            m for m in self.client.get("/api/models").json() if "Claude" in m["name"]
        )
        self.assertEqual(preset["base_url"], "https://api.anthropic.com/v1")

        def respond(request):
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(
                request.headers["anthropic-workspace-id"], "test-workspace"
            )
            self.assertEqual(request.headers["authorization"], "Bearer fixture")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "claude-sonnet-4-6")
            self.assertNotIn("temperature", payload)
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "OK"}}]}
            )

        with (
            patch.dict(os.environ, ANTHROPIC_WORKSPACE_ID="test-workspace"),
            patch.object(
                models,
                "ModelTransport",
                return_value=httpx.MockTransport(respond),
            ),
        ):
            self.assertEqual(
                asyncio.run(
                    models.completion(
                        preset["base_url"],
                        preset["model_name"],
                        "fixture",
                        [{"role": "user", "content": "test"}],
                        12,
                    )
                ),
                ("OK", None),
            )

    def test_model_http_credential_binding_crud_and_retry(self):
        class Gateway(BaseHTTPRequestHandler):
            tries = 0

            def log_message(self, *args):
                pass

            def do_POST(self):
                payload = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                if (
                    self.path != "/v1/chat/completions"
                    or self.headers.get("Authorization") != "Bearer test-secret"
                ):
                    self.send_error(401)
                    return
                if len(payload["messages"]) == 1:
                    content = "OK"
                elif "findings" in payload["messages"][0]["content"]:
                    content = json.dumps(
                        {
                            "findings": ["结果汇总了所选目标台账。"],
                            "followups": [
                                "各单元目标是多少？",
                                "目标前五是哪些？",
                                "保底目标是多少？",
                            ],
                        }
                    )
                else:
                    Gateway.tries += 1
                    sql = (
                        "SELECT unknown_column FROM business_goals"
                        if Gateway.tries == 1
                        else "SELECT SUM(solution_target) AS 商解目标 FROM business_goals"
                    )
                    content = json.dumps({"logic": "汇总商解目标", "sql": sql})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "choices": [{"message": {"content": content}}],
                            "usage": {"total_tokens": 7},
                        }
                    ).encode()
                )

        with (
            ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server,
            patch.dict(
                os.environ,
                QA_ALLOW_LOOPBACK_MODEL="1",
                QA_MODEL_BASE_URLS=f"http://127.0.0.1:{server.server_port}/v1",
            ),
        ):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                c = self.client
                form = {
                    "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                    "model_name": "fixture",
                    "api_key": "test-secret",
                }
                self.assertEqual(c.post("/api/models", json=form).status_code, 400)
                self.assertEqual(
                    c.post(
                        "/api/models/test", json=form | {"api_key": "wrong"}
                    ).status_code,
                    400,
                )
                tested = c.post("/api/models/test", json=form).json()
                self.assertGreaterEqual(tested["latency_ms"], 0)
                form["proof"] = tested["proof"]
                self.assertEqual(
                    c.post(
                        "/api/models", json=form | {"model_name": "changed"}
                    ).status_code,
                    400,
                )
                first = c.post("/api/models", json=form).json()["id"]
                second = c.post("/api/models", json=form).json()["id"]
                self.assertNotEqual(first, second)
                edit = form | {
                    "existing_id": second,
                    "api_key": "",
                    "model_name": "renamed-fixture",
                }
                edit["proof"] = c.post("/api/models/test", json=edit).json()["proof"]
                self.assertEqual(
                    c.put("/api/models/" + second, json=edit).status_code, 200
                )
                wrong_service = edit | {"base_url": "http://localhost:1/v1"}
                self.assertEqual(
                    c.post("/api/models/test", json=wrong_service).status_code, 400
                )
                self.assertEqual(
                    c.put("/api/models/" + second, json=form).status_code, 200
                )
                self.assertNotIn("test-secret", c.get("/api/models").text)
                with database() as db:
                    self.assertNotIn(
                        "test-secret",
                        db.execute(
                            "SELECT api_key_encrypted FROM llm_models WHERE id=?",
                            (first,),
                        ).fetchone()[0],
                    )
                c.post("/api/models/" + first + "/activate")
                answer = self.ask("商解目标合计", sources=["business_goals"])[1][
                    "answer"
                ]
                self.assertEqual(
                    (answer["tokens"], answer["model"], Gateway.tries),
                    (21, "fixture", 2),
                )
                trace = answer["execution"]
                self.assertEqual(trace["repairs"], 1)
                self.assertEqual(trace["configured_model"], "fixture")
                self.assertEqual(
                    [(c["stage"], c["status"], c["tokens"]) for c in trace["calls"]],
                    [("sql", "error", 7), ("sql", "ok", 7), ("summary", "ok", 7)],
                )
                self.assertTrue(
                    all(c["requested_model"] == "fixture" for c in trace["calls"])
                )
                with database() as db:
                    self.assertEqual(
                        answer["rows"][0][0],
                        db.execute(
                            "SELECT SUM(solution_target) FROM business_goals"
                        ).fetchone()[0],
                    )
                c.patch("/api/config", json={"model": False})
                self.assertEqual(self.ask("各产品线收入占比")[1]["answer"]["tokens"], 0)
                c.delete("/api/models/" + first)
                self.assertEqual(
                    next(
                        r["id"] for r in c.get("/api/models").json() if r["is_active"]
                    ),
                    "local",
                )
            finally:
                server.shutdown()
                thread.join()

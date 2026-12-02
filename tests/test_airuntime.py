"""Exercise the public question workflow with a temporary database and a controlled provider."""

import asyncio
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.airuntime import Ask, QuestionRun
from backend.db import database
from backend.main import app
from tests.access_fixture import enter_workspace


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, QA_DATA_DIR=temp))
        self.client = self.enterContext(TestClient(app, base_url="https://testserver"))
        enter_workspace(self.client)
        self.enterContext(
            patch(
                "backend.models.active",
                return_value=("fixture", ("base", "model", "key")),
            )
        )

    def ask(self, question, sources, **body):
        return self.client.post(
            "/api/ask", json={"question": question, "sources": sources, **body}
        )

    def saved(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        last = response.text.strip().split("\n\n")[-1].splitlines()
        self.assertEqual(last[0], "event: result", response.text)
        sid = json.loads(last[1][6:])["session_id"]
        turn = self.client.get("/api/sessions/" + sid).json()["turns"][-1]
        return sid, turn

    def test_contract_average_uses_ledger_grain_and_matches_each_group(self):
        q = "2026年按行业和产品线统计每笔合同的平均合同金额"
        with database(readonly=True) as db:
            expected = [
                list(r)
                for r in db.execute("""SELECT product_line,industry,ROUND(AVG(contract_amount),2)
                FROM sales_ledger WHERE fiscal_year=2026 GROUP BY product_line,industry ORDER BY product_line,industry""")
            ]
        with patch(
            "backend.models.completion",
            new_callable=AsyncMock,
            return_value=('{"findings":[1]}', 1),
        ) as gateway:
            _, turn = self.saved(self.ask(q, ["sales_ledger"]))
            a = turn["answer"]
            self.assertEqual(a["execution"]["requirements"]["aggregation"], "AVG")
            self.assertEqual(a["columns"], ["产品线", "行业", "平均合同金额_万元"])
            self.assertEqual(a["rows"], expected)
            self.assertFalse(a["stats"][0]["additive"])
            self.assertEqual(gateway.await_args.kwargs["call"]["stage"], "summary")
            misleading = "SELECT product_line AS 产品线, industry AS 行业, ROUND(SUM(contract_amount),2) AS 平均合同金额_万元 FROM sales_ledger WHERE fiscal_year=2026 GROUP BY product_line,industry"
            with database() as db:
                db.execute(
                    "INSERT INTO qa_examples VALUES(?,?,?,?,?)",
                    (q, misleading, "平均金额", '["sales_ledger"]', 2026),
                )
            self.assertIn("核准 SQL 的结果", self.ask(q, ["sales_ledger"]).text)

    def test_missing_dimension_and_duplicate_grain_enter_repair(self):
        good = """SELECT business_unit AS 经营单元, commercial_target AS 商业目标_万元,
            recognized_revenue AS 收入_万元, ROUND(100*recognized_revenue/NULLIF(commercial_target,0),2) AS 完成率_pct
            FROM report_units WHERE fiscal_year=2026"""
        for wrong in (
            "SELECT SUM(recognized_revenue) AS 收入_万元 FROM report_units",
            good + " UNION ALL " + good,
        ):
            with (
                self.subTest(sql=wrong),
                patch(
                    "backend.models.completion",
                    new_callable=AsyncMock,
                    side_effect=[
                        (json.dumps({"sql": s, "logic": "比较经营单元"}), 1)
                        for s in (wrong, good)
                    ],
                ) as gateway,
            ):
                _, t = self.saved(
                    self.ask("2026年各经营单元的商业目标与完成率", ["report_units"])
                )
                a = t["answer"]
                self.assertEqual(a["execution"]["repairs"], 1)
                self.assertEqual(gateway.await_count, 2)
                self.assertEqual(len({r[0] for r in a["rows"]}), len(a["rows"]))
                self.assertGreater(len(a["rows"]), 1)

    def test_sales_only_unit_query_repairs_a_missing_dimension(self):
        queries = [
            "SELECT SUM(recognized_revenue) AS 收入_万元 FROM sales_ledger",
            "SELECT business_unit AS 经营单元, ROUND(SUM(recognized_revenue),2) AS 收入_万元 FROM sales_ledger WHERE fiscal_year=2026 GROUP BY business_unit",
        ]
        replies = [
            (json.dumps({"logic": "按经营单元汇总", "sql": sql}), 1) for sql in queries
        ]
        with patch(
            "backend.models.completion", side_effect=[*replies, ('{"findings":[1]}', 1)]
        ):
            _, t = self.saved(self.ask("2026年各经营单元收入", ["sales_ledger"]))
            self.assertEqual(t["answer"]["columns"], ["经营单元", "收入_万元"])
            self.assertEqual(t["answer"]["execution"]["repairs"], 1)

    def test_unit_count_and_group_labels_follow_question_shape(self):
        count_sql = """SELECT COUNT(*) AS 单元数 FROM report_units
            WHERE fiscal_year=2026 AND recognized_revenue>commercial_target"""
        with patch(
            "backend.models.completion",
            side_effect=[
                (json.dumps({"sql": count_sql, "logic": "统计超额单元数量"}), 1),
                ('{"findings":[1]}', 1),
            ],
        ):
            _, turn = self.saved(
                self.ask(
                    "2026年各经营单元中，完成率超过100%的有多少个？", ["report_units"]
                )
            )
            self.assertEqual(turn["answer"]["execution"]["repairs"], 0)
            with database(readonly=True) as db:
                self.assertEqual(
                    turn["answer"]["rows"], [[db.execute(count_sql).fetchone()[0]]]
                )

        sql = """SELECT business_unit AS 经营单元,ROUND(SUM(recognized_revenue),2) AS 收入_万元
            FROM sales_ledger WHERE fiscal_year=2026 GROUP BY business_unit"""
        wrong = sql.replace("business_unit", "product_line")
        with patch(
            "backend.models.completion",
            side_effect=[
                (json.dumps({"sql": query, "logic": "分组"}), 1)
                for query in (wrong, sql)
            ]
            + [('{"findings":[1]}', 1)],
        ):
            _, turn = self.saved(self.ask("2026年各经营单元收入", ["sales_ledger"]))
            self.assertEqual(turn["answer"]["execution"]["repairs"], 1)

    def test_complete_sales_cohort_and_per_unit_customer_count(self):
        unit_income = """SELECT business_unit AS 经营单元, ROUND(SUM(recognized_revenue),2) AS 收入_万元
            FROM sales_ledger WHERE fiscal_year=2026 GROUP BY business_unit ORDER BY 收入_万元 DESC"""
        customers = """SELECT business_unit AS 经营单元, COUNT(DISTINCT end_customer) AS 客户数
            FROM sales_ledger WHERE fiscal_year=2026 GROUP BY business_unit ORDER BY business_unit"""
        for question, wrong, correct in (
            ("2026年各经营单元收入", unit_income + " LIMIT 1", unit_income),
            (
                "2026年各经营单元的客户分别有多少个？",
                "SELECT COUNT(DISTINCT end_customer) AS 客户数 FROM sales_ledger WHERE fiscal_year=2026",
                customers,
            ),
        ):
            with (
                self.subTest(question=question),
                patch(
                    "backend.models.completion",
                    side_effect=[
                        (json.dumps({"sql": s, "logic": "按单元统计"}), 1)
                        for s in (wrong, correct)
                    ]
                    + [('{"findings":[1]}', 1)],
                ),
            ):
                _, t = self.saved(self.ask(question, ["sales_ledger"]))
                self.assertEqual(t["answer"]["execution"]["repairs"], 1)
                with database(readonly=True) as db:
                    self.assertEqual(
                        t["answer"]["rows"], [list(r) for r in db.execute(correct)]
                    )

    def test_average_phrasings_and_false_unit_labels(self):
        with patch(
            "backend.models.completion",
            new_callable=AsyncMock,
            return_value=('{"findings":[1]}', 1),
        ):
            for q in (
                "2026年平均每笔合同金额是多少？",
                "2026年每笔合同的平均金额",
                "2026年各单元的平均合同金额",
            ):
                _, t = self.saved(self.ask(q, ["sales_ledger"]))
                self.assertEqual(
                    t["answer"]["execution"]["requirements"]["aggregation"], "AVG"
                )
        good = """SELECT business_unit AS 经营单元, commercial_target AS 商业目标_万元,
            recognized_revenue AS 收入_万元, ROUND(100*recognized_revenue/NULLIF(commercial_target,0),2) AS 完成率_pct
            FROM report_units WHERE fiscal_year=2026"""
        for wrong in (
            good.replace("business_unit AS", "'全公司合计' AS") + " LIMIT 1",
            good + " LIMIT 1",
        ):
            with patch(
                "backend.models.completion",
                side_effect=[
                    (json.dumps({"sql": sql, "logic": "逐单元"}), 1)
                    for sql in (wrong, good)
                ],
            ):
                _, t = self.saved(
                    self.ask("2026年不同经营单元的商业目标与完成率", ["report_units"])
                )
                self.assertEqual(t["answer"]["execution"]["repairs"], 1)

    def test_invalid_or_free_text_summary_falls_back(self):
        q = "2026年每笔合同的平均合同金额"
        for refs in (["收入为0.01万元"], [999], [True]):
            with (
                self.subTest(refs=refs),
                patch(
                    "backend.models.completion",
                    new_callable=AsyncMock,
                    return_value=(json.dumps({"findings": refs}), 1),
                ),
            ):
                _, t = self.saved(self.ask(q, ["sales_ledger"]))
                a = t["answer"]
                self.assertEqual(a["execution"]["summary_source"], "本地统计")
                self.assertIn(f"{a['rows'][0][0]:,.2f}", " ".join(a["findings"]))

    def test_concurrent_replay_shares_completion_and_replays_before_version_check(self):
        entered, resume, observing = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )

        def observe(run):
            observing.set()
            return original_result(run)

        async def complete(*args, call):
            entered.set()
            self.assertTrue(await asyncio.to_thread(resume.wait, 15))
            return '{"findings":[1]}', 2

        original_result = QuestionRun.result
        sid, first = self.saved(self.ask("你好", []))
        payload = {
            "request_id": "same",
            "session_id": sid,
            "turn_id": first["id"],
            "version": first["version"],
        }

        def send():
            return self.ask("2026年每笔合同的平均合同金额", ["sales_ledger"], **payload)

        with (
            patch("backend.models.completion", side_effect=complete) as gateway,
            patch.object(QuestionRun, "result", observe),
            ThreadPoolExecutor(2) as pool,
        ):
            one = pool.submit(send)
            try:
                self.assertTrue(entered.wait(10))
                two = pool.submit(send)
                self.assertTrue(observing.wait(10))
                changed = self.ask("谢谢", [], **payload)
                self.assertEqual(changed.status_code, 409)
            finally:
                resume.set()
            for response in (one.result(), two.result(), send()):
                result_sid, turn = self.saved(response)
                self.assertEqual(result_sid, sid)
                self.assertEqual(turn["version"], first["version"] + 1)
            gateway.assert_awaited_once()

    def test_disconnect_keeps_the_owner_alive_until_replay_receives_the_result(self):
        sid, _ = self.saved(self.ask("你好", []))

        async def disconnected_reader():
            run = QuestionRun(
                Ask(question="你好", request_id="disconnect"), "管理员", "owner"
            )
            run.claim()
            resume = asyncio.Event()

            async def events():
                yield "planning"
                await resume.wait()
                with database() as db:
                    run.finish(db, sid)
                yield "result"

            stream = run.stream(events())
            self.assertEqual(await anext(stream), "planning")
            await stream.aclose()
            replay = QuestionRun(run.ask, "管理员", "duplicate")
            replay.claim()
            self.assertFalse(replay.executing)
            resume.set()
            await run.worker
            with database(readonly=True) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT session_id FROM qa_requests WHERE id='disconnect'"
                    ).fetchone()[0],
                    sid,
                )

        asyncio.run(disconnected_reader())

    def test_multi_year_unit_comparison_can_repeat_units_across_years(self):
        sql = """SELECT fiscal_year AS 年度, business_unit AS 经营单元, commercial_target AS 商业目标_万元,
            recognized_revenue AS 收入_万元, ROUND(100*recognized_revenue/NULLIF(commercial_target,0),2) AS 完成率_pct
            FROM report_units WHERE fiscal_year IN (2025,2026)"""
        with patch(
            "backend.models.completion",
            side_effect=[
                (json.dumps({"sql": sql, "logic": "按年和经营单元比较"}), 1),
                ('{"findings":[1]}', 1),
            ],
        ):
            _, t = self.saved(
                self.ask("2025年和2026年各经营单元的商业目标和完成率", ["report_units"])
            )
            with database(readonly=True) as db:
                self.assertEqual(
                    len(t["answer"]["rows"]), len(db.execute(sql).fetchall())
                )
            self.assertEqual(t["answer"]["execution"]["repairs"], 0)

    def test_failed_attempt_can_retry_and_running_stop_fences_commit(self):
        q = "2026年各产品线收入"
        failure = AsyncMock(side_effect=ValueError("模拟网关失败"))
        with patch("backend.models.completion", failure):
            self.assertIn(
                "event: error", self.ask(q, ["sales_ledger"], request_id="retry").text
            )
        sql = "SELECT product_line AS 产品线, SUM(recognized_revenue) AS 收入_万元 FROM sales_ledger WHERE fiscal_year=2026 GROUP BY product_line"
        with patch(
            "backend.models.completion",
            side_effect=[
                (json.dumps({"sql": sql, "logic": "汇总"}), 1),
                ('{"findings":[1]}', 1),
            ],
        ):
            self.saved(self.ask(q, ["sales_ledger"], request_id="retry"))
        entered, resume = threading.Event(), threading.Event()

        async def block(*args, call):
            entered.set()
            self.assertTrue(await asyncio.to_thread(resume.wait, 15))
            return '{"findings":[1]}', 1

        with (
            patch("backend.models.completion", side_effect=block),
            ThreadPoolExecutor(1) as pool,
        ):
            active = pool.submit(
                self.ask,
                "2026年每笔合同的平均合同金额",
                ["sales_ledger"],
                request_id="stop",
            )
            try:
                self.assertTrue(entered.wait(10))
                self.assertIsNone(
                    self.client.post("/api/requests/stop/stop").json()["session_id"]
                )
            finally:
                resume.set()
            self.assertIn("event: error", active.result().text)
        self.assertEqual(len(self.client.get("/api/sessions").json()), 1)

    def test_abandoned_attempt_can_be_claimed_without_a_late_commit(self):
        body = Ask(question="你好", request_id="abandoned")
        old, new = (QuestionRun(body, "管理员", token) for token in ("first", "second"))
        old.claim()
        with database() as db:
            db.execute("UPDATE qa_requests SET expires_at=0 WHERE id='abandoned'")
        new.claim()
        self.assertTrue(new.executing)
        old.release()
        with database() as db:
            with self.assertRaises(ValueError):
                old.finish(db, "unused")
            self.assertEqual(
                db.execute(
                    "SELECT attempt FROM qa_requests WHERE id='abandoned'"
                ).fetchone()[0],
                "second",
            )

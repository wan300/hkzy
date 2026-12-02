"""Regression checks for reviewed service boundaries and historical data."""

import json
import os
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from datetime import date
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from backend import models
from backend.db import SOURCES, database, initialize
from backend.main import app
from backend.planner import year_for
from backend.query import execute
from tests.access_fixture import enter_workspace


class SiteReview(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, QA_DATA_DIR=tmp, QA_MODEL_BASE_URLS="")
        )
        self.client = self.enterContext(TestClient(app, base_url="https://testserver"))
        enter_workspace(self.client)

    def ask(self, question, **body):
        return self.client.post(
            "/api/ask", json={"question": question, "sources": list(SOURCES), **body}
        ).text

    def test_scoped_business_year_and_goal_grain(self):
        with patch("backend.planner.business_today", return_value=date(2031, 1, 1)):
            self.assertEqual(year_for("今年的收入", ["sales_ledger"]), 2026)
            self.assertEqual(year_for("去年收入", ["sales_ledger"]), 2025)
        for q in (
            "各行业完成率",
            "各型号目标",
            "各产品线完成率",
            "历年商机覆盖目标缺口",
        ):
            self.assertIn("event: error", self.ask(q), q)
        self.assertIn("event: result", self.ask("北京代表处今年各产品线达成情况"))

    def test_model_destination_and_proof_are_validated_before_transport(self):
        data = {
            "model_name": "fixture",
            "api_key": "fixture",
            "base_url": "https://new.example/v1",
        }
        with patch("backend.models.httpx.AsyncClient") as transport:
            self.assertEqual(
                self.client.post("/api/models/test", json=data).status_code, 400
            )
            transport.assert_not_called()
        approved = data | {
            "base_url": "https://api.openai.com/v1",
            "proof": "9999999999.无效签名",
        }
        self.assertEqual(
            self.client.post("/api/models", json=approved).status_code, 400
        )
        with patch.dict(os.environ, QA_MODEL_BASE_URLS=data["base_url"]):
            self.assertEqual(
                models.allowed_model_base(data["base_url"]), data["base_url"]
            )
            with self.assertRaises(ValueError):
                models.allowed_model_base(data["base_url"] + "/other")

    def test_quality_checker_rejects_values_under_swapped_headings(self):
        from tests.live_answer_quality import check_values, reference

        goals, products = reference()
        rows = []
        for product in {name for name, _ in products}:
            current, prior = products[product, 2026], products[product, 2025]
            rows.append([product, current, prior, 100 * (current - prior) / prior])
        answer = {
            "columns": ["产品线", "本期_万元", "上期_万元", "同比_pct"],
            "rows": rows,
        }
        check_values("yoy", "产品线收入同比", answer, goals, products)
        answer["columns"][1:3] = reversed(answer["columns"][1:3])
        with self.assertRaises(AssertionError):
            check_values("yoy", "产品线收入同比", answer, goals, products)

    def test_fixed_rollup_stays_bound_to_requested_year(self):
        with (
            patch(
                "backend.chat.models.active",
                side_effect=AssertionError("固定年度汇总无需加载在线密钥"),
            ),
            patch.object(models, "completion", new_callable=AsyncMock) as gateway,
        ):
            for year in (2025, 2026):
                with database() as db:
                    db.execute(
                        "INSERT INTO qa_examples VALUES(?,?,?,?,?)",
                        (
                            f"请给我{year}年全公司商业目标与完成率",
                            "SELECT SUM(recognized_revenue) FROM report_units",
                            "仅汇总收入",
                            '["report_units"]',
                            year,
                        ),
                    )
                response = self.ask(
                    f"请给我{year}年全公司商业目标与完成率", sources=["report_units"]
                )
                sid = json.loads(response.strip().splitlines()[-1][6:])["session_id"]
                answer = self.client.get("/api/sessions/" + sid).json()["turns"][0][
                    "answer"
                ]
                self.assertEqual(answer["rows"][0][0], year)
                self.assertEqual(answer["execution"]["plan_source"], "本地规则")
            gateway.assert_not_awaited()

    def test_budget_counts_numeric_results_and_limits_page_parameters(self):
        with (
            patch("backend.query.MAX_RESULT_BYTES", 40),
            self.assertRaisesRegex(ValueError, "容量"),
        ):
            execute("SELECT fiscal_year FROM sales_ledger", ["sales_ledger"], full=True)
        self.assertEqual(
            self.client.get("/api/feedback", params={"page": 10**22}).status_code, 422
        )

    def test_model_response_budget_and_capacity_recovery(self):
        from backend.capacity import reserve_capacity

        with ExitStack() as stack:
            for _ in range(4):
                stack.enter_context(contextmanager(reserve_capacity)())
            self.assertEqual(
                self.client.post("/api/ask", json={"question": "你好"}).status_code, 429
            )
        self.assertIn("event: result", self.ask("你好"))
        body = {"choices": [{"message": {"content": "OK"}}]}
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, content=json.dumps(body).encode())
        )
        with (
            patch("backend.models.MAX_RESPONSE_BYTES", 8),
            patch(
                "backend.models.ModelTransport",
                return_value=transport,
            ),
        ):
            response = self.client.post(
                "/api/models/test",
                json={
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "fixture",
                    "model_name": "fixture",
                },
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("容量", response.json()["detail"])

    def test_request_id_cannot_be_reused_for_other_content(self):
        first = self.ask("你好", request_id="one")
        self.assertIn("event: result", first)
        self.assertIn("event: result", self.ask("你好", request_id="one"))
        self.assertIn("请求标识已使用", self.ask("谢谢", request_id="one"))
        self.assertEqual(self.client.get("/api/sessions").json()[0]["message_count"], 2)

    def test_damaged_turn_does_not_hide_history_or_block_new_questions(self):
        self.ask("你好")
        sid = self.client.get("/api/sessions").json()[0]["id"]
        with database() as db:
            db.execute("UPDATE qa_messages SET result_json=NULL WHERE role='assistant'")
        self.assertIn(
            "历史快照",
            self.client.get("/api/sessions/" + sid).json()["turns"][0]["answer"][
                "findings"
            ][0],
        )
        self.assertIn("event: result", self.ask("谢谢", session_id=sid))
        for _ in range(20):
            self.ask("你好", session_id=sid)
        last = self.client.get("/api/sessions/" + sid).json()
        older = self.client.get(
            "/api/sessions/" + sid, params={"before": last["next_before"]}
        ).json()
        self.assertEqual((len(last["turns"]), len(older["turns"])), (20, 2))
        self.assertEqual(len({t["id"] for t in older["turns"] + last["turns"]}), 22)

    def test_upgrade_of_legacy_example_and_request_schemas_is_repeatable(self):
        with database() as db:
            db.execute("ALTER TABLE qa_requests DROP COLUMN request_hash")
            db.execute("ALTER TABLE qa_examples DROP COLUMN basis")
            db.execute(
                "INSERT INTO qa_examples(question,sql,logic,scope) VALUES('q','sql','logic','[]')"
            )
        initialize()
        initialize()
        with database() as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM qa_examples WHERE question='q' AND basis IS NULL"
                ).fetchone()[0],
                1,
            )
            self.assertIn(
                "request_hash",
                {r[1] for r in db.execute("PRAGMA table_info(qa_requests)")},
            )

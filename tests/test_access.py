import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from backend.access import COOKIE, digest, issue
from backend.db import database
from backend.main import app
from backend.models import ModelTransport
from backend.query import execute
from tests.access_fixture import enter_workspace


class AccessTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, QA_DATA_DIR=tmp))
        self.client = self.enterContext(TestClient(app, base_url="https://testserver"))

    def test_business_routes_require_identity(self):
        c = self.client
        # Includes future business routes, with authentication before body validation.
        for path, methods in app.openapi()["paths"].items():
            if path in {"/api/health", "/api/access/exchange"}:
                continue
            for method in methods:
                with self.subTest(path=path, method=method):
                    response = c.request(method, path)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(c.get("/api/health").status_code, 200)

    def test_ticket_is_single_use_cookie_expires_and_writes_require_same_origin(self):
        c = self.client
        ticket = issue()
        c.headers["X-QA-Request"] = "1"
        response = c.post("/api/access/exchange", json={"ticket": ticket})
        self.assertEqual(response.status_code, 200)
        cookie = response.headers["set-cookie"].lower()
        for flag in ("httponly", "secure", "samesite=strict", "path=/api"):
            self.assertIn(flag, cookie)
        self.assertEqual(
            c.post("/api/access/exchange", json={"ticket": ticket}).status_code, 401
        )
        self.assertEqual(
            c.patch(
                "/api/config", json={}, headers={"Origin": "https://other.example"}
            ).status_code,
            403,
        )
        del c.headers["X-QA-Request"]
        self.assertEqual(c.patch("/api/config", json={}).status_code, 403)
        with database() as db:
            db.execute(
                "UPDATE qa_access SET expires=0 WHERE hash=?",
                (digest(c.cookies[COOKIE]),),
            )
        self.assertEqual(c.get("/api/access/me").status_code, 401)

    def test_session_message_artifacts_and_request_ids_are_private(self):
        c = self.client
        enter_workspace(c, "甲", "user")
        payload = {
            "question": "各产品线收入占比",
            "sources": ["sales_ledger"],
            "request_id": "first",
        }
        self.assertIn("event: result", c.post("/api/ask", json=payload).text)
        sid = c.get("/api/sessions").json()[0]["id"]
        answer = c.get("/api/sessions/" + sid).json()["turns"][0]["answer_id"]
        c.put(
            "/api/favorites", json={"question": "甲的收藏", "selected": True}
        ).raise_for_status()
        c.post("/api/feedback", json={"message_id": answer}).raise_for_status()
        c.put("/api/pins", json={"message_id": answer, "version": 1}).raise_for_status()
        fid = c.get("/api/feedback").json()["items"][0]["id"]
        enter_workspace(c, "乙", "user")
        self.assertEqual(c.get("/api/sessions").json(), [])
        self.assertEqual(c.get("/api/pins").json(), [])
        self.assertEqual(c.get("/api/quick").json(), {"hot": [], "favorites": []})
        self.assertEqual(c.get("/api/feedback").json()["total"], 0)
        self.assertEqual(c.get("/api/feedback/" + fid).status_code, 404)
        for response in (
            c.get("/api/sessions/" + sid),
            c.patch("/api/sessions/" + sid, json={"title": "新标题"}),
            c.post("/api/ask", json=payload | {"session_id": sid}),
            c.post("/api/feedback", json={"message_id": answer}),
            c.delete("/api/sessions/" + sid),
        ):
            self.assertEqual(response.status_code, 404)
        self.assertEqual(
            c.get(f"/api/answers/{answer}/workbook?version=1").status_code, 409
        )
        self.assertIsNone(c.post("/api/requests/first/stop").json()["session_id"])
        enter_workspace(c, "甲", "user")
        self.assertEqual(c.post("/api/requests/first/stop").json()["session_id"], sid)
        self.assertEqual(
            c.get(f"/api/answers/{answer}/workbook?version=1").status_code, 200
        )

    def test_permissions_and_independent_approval(self):
        c = self.client
        enter_workspace(c, "甲", "user")
        c.post(
            "/api/ask",
            json={"question": "各产品线收入占比", "sources": ["sales_ledger"]},
        ).raise_for_status()
        sid = c.get("/api/sessions").json()[0]["id"]
        aid = c.get("/api/sessions/" + sid).json()["turns"][0]["answer_id"]
        c.post("/api/feedback", json={"message_id": aid}).raise_for_status()
        fid = c.get("/api/feedback").json()["items"][0]["id"]
        path = f"/api/feedback/{fid}/verify"
        correction = {
            "sql": "SELECT count(*) FROM sales_ledger",
            "logic": "记录数",
            "publish": True,
        }
        self.assertEqual(c.post(path, json=correction).status_code, 403)
        for name, role in [("甲", "user"), ("校对甲", "reviewer")]:
            enter_workspace(c, name, role)
            for response in (
                c.patch("/api/config", json={}),
                c.put("/api/terms", json={"term": "A", "meaning": "B"}),
                c.get("/api/models"),
                c.post("/api/models/local/activate"),
            ):
                self.assertEqual(response.status_code, 403)
        self.assertEqual(c.post(path, json=correction).json()["publication"], "pending")
        self.assertEqual(c.post(path, json=correction).status_code, 409)
        enter_workspace(c, "校对乙", "reviewer")
        revised = correction | {"logic": "更改后的说明"}
        self.assertEqual(c.post(path, json=revised).json()["publication"], "pending")
        with database() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM qa_examples").fetchone()[0], 0
            )
        enter_workspace(c, "校对甲", "reviewer")
        self.assertEqual(c.post(path, json=revised).json()["publication"], "published")
        with database() as db:
            self.assertEqual(
                tuple(
                    db.execute("SELECT author,approver FROM qa_publications").fetchone()
                ),
                ("校对乙", "校对甲"),
            )

    def test_limiter_and_compiled_sql_policy(self):
        c = self.client
        enter_workspace(c)
        # Use the same limiter as real traffic without waiting a minute or issuing a burst.
        with patch.object(
            app.state.limits,
            "allow",
            side_effect=lambda group, *args: group != "compute",
        ):
            response = c.post("/api/ask", json={"question": "你好"})
            self.assertEqual(response.status_code, 429)
            self.assertIn("Retry-After", response.headers)
        self.assertEqual(
            execute("SELECT '||' FROM sales_ledger LIMIT 1", ["sales_ledger"])[2],
            [["||"]],
        )
        with self.assertRaisesRegex(ValueError, "拼接"):
            execute(
                "SELECT product_line || '-' FROM sales_ledger LIMIT 1", ["sales_ledger"]
            )
        with self.assertRaisesRegex(ValueError, "分页"):
            execute(
                "SELECT product_line FROM sales_ledger LIMIT 1 OFFSET 1",
                ["sales_ledger"],
                review=True,
            )

    def test_transport_pins_public_ip_and_rejects_mixed_dns_before_connect(self):
        async def check():
            target = "https://fixture.example/v1"
            loop = asyncio.get_running_loop()

            def records(*ips):
                return [(0, 0, 0, "", (ip, 443)) for ip in ips]

            async with ModelTransport() as transport:
                with (
                    patch.object(
                        loop, "getaddrinfo", new_callable=AsyncMock
                    ) as resolve,
                    patch.object(
                        httpx.AsyncHTTPTransport,
                        "handle_async_request",
                        new_callable=AsyncMock,
                    ) as send,
                ):
                    resolve.return_value = records("8.8.8.8", "192.0.2.1")
                    with self.assertRaises(ValueError):
                        await transport.handle_async_request(
                            httpx.Request("POST", target)
                        )
                    send.assert_not_awaited()
                    resolve.return_value = records("8.8.8.8")
                    await transport.handle_async_request(httpx.Request("POST", target))
                    request = send.await_args.args[0]
                    self.assertEqual(request.url.host, "8.8.8.8")
                    self.assertEqual(request.headers["Host"], "fixture.example")
                    self.assertEqual(
                        request.extensions["sni_hostname"], "fixture.example"
                    )

        asyncio.run(check())

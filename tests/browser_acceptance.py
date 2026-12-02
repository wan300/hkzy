"""Browser acceptance against a temporary SQLite database and the local production build."""

import json
import os
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import uvicorn
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from playwright.sync_api import expect, sync_playwright

from backend.access import issue
from backend.db import SOURCES, database, dumps
from backend.main import app

DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"


class BrowserAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (DIST / "index.html").is_file():
            raise RuntimeError("Build frontend with npm ci and npm run build first.")
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        env = patch.dict(os.environ, QA_DATA_DIR=tmp.name)
        env.start()
        cls.addClassCleanup(env.stop)
        app.mount("/assets", StaticFiles(directory=DIST / "assets"))

        @app.get("/{route:path}")
        def frontend(route: str):
            return FileResponse(DIST / "index.html")

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        worker = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        worker.start()

        def finish():
            server.should_exit = True
            worker.join(10)
            sock.close()

        cls.addClassCleanup(finish)
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(
            channel=os.environ.get("QA_BROWSER", "chrome"), headless=True
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        ctx = self.browser.new_context(
            viewport={"width": 1360, "height": 850},
            permissions=["clipboard-read", "clipboard-write"],
        )
        self.addCleanup(ctx.close)
        self.page = ctx.new_page()
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on(
            "console",
            lambda m: self.errors.append(m.text) if m.type == "error" else None,
        )
        self.page.set_default_timeout(10000)
        self.page.set_default_navigation_timeout(30000)
        self.page.goto(self.url + "/ai-qa#access=" + issue())
        expect(
            self.page.get_by_role("heading", name="你好", exact=True)
        ).to_be_visible()

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def button(self, name):
        return self.page.get_by_role("button", name=name, exact=True)

    def title(self, name):
        return self.page.get_by_title(name, exact=True)

    def dialog(self):
        return self.page.get_by_role("dialog")

    def ask(self, q):
        expect(self.dialog()).not_to_be_visible()
        self.page.get_by_placeholder("请写下您的想法…").fill(q)
        with self.page.expect_response(lambda r: "/api/ask" in r.url):
            self.button("发送").click()
        expect(self.page.locator(".user-bubble").last).to_have_text(q)
        expect(
            self.page.locator(".reply").last.get_by_title("反馈", exact=True)
        ).to_be_visible()

    def test_01_conversation_source_feedback_and_logs(self):
        p = self.page
        self.title("用户菜单").click()
        self.button("个人信息").click()
        expect(self.dialog()).to_contain_text("免登录")
        self.button("关闭").click()
        self.title("会话历史").click()
        self.button("开启新对话").click()
        self.button("开启新对话").click()
        self.assertEqual(p.request.get(self.url + "/api/sessions").json(), [])
        self.title("收起历史").click()
        self.title("选择数据源").click()
        self.button("取消全选").click()
        p.get_by_role("checkbox", name="产品分析", exact=True).check()
        self.button("确定").click()
        self.title("选择数据源").get_by_text("1", exact=True).wait_for()
        self.button("各产品线收入占比").click()
        expect(self.button("反馈")).to_be_visible()
        expect(p.locator("tbody tr")).to_have_count(3)
        expect(p.get_by_role("img", name="查询结果图表")).to_be_visible()
        p.get_by_label("图表类型").select_option("horizontal")
        p.locator(".analysis summary").click()
        expect(p.locator(".analysis ol li")).to_have_count(5)
        expect(p.locator(".analysis")).to_contain_text("在线调用 0 次")
        expect(p.locator(".analysis")).to_contain_text("SQL 来源 本地规则")
        self.title("复制 SQL").click()
        self.assertIn("report_products", p.evaluate("navigator.clipboard.readText()"))
        with p.expect_download() as dl:
            self.title("导出 CSV").click()
        self.assertIn("收入", Path(dl.value.path()).read_text(encoding="utf-8-sig"))
        self.title("复制回复").click()
        self.assertIn("数据统计", p.evaluate("navigator.clipboard.readText()"))
        self.title("收藏").click()
        self.button("快捷提问").click()
        p.locator(".tabs").get_by_role("button", name="收藏").click()
        expect(p.locator(".quick-pop")).to_contain_text("各产品线收入占比")
        self.button("关闭快捷提问").click()
        self.title("编辑").click()
        p.locator(".editor textarea").fill("临时问题")
        self.button("取消").click()
        expect(p.locator(".user-bubble")).to_have_text("各产品线收入占比")
        self.title("反馈").click()
        p.get_by_label("问题描述（可选）").fill("请核对经营口径")
        self.button("数据有误，提交反馈").click()
        expect(p.locator(".bell b")).to_have_text("1")
        self.title("编辑").click()
        p.locator(".editor textarea").fill("2026年每月合同金额趋势")
        self.button("重新发送").click()
        expect(p.locator("tbody tr")).to_have_count(12)
        self.title("重新发送").click()
        expect(p.locator(".answer-foot")).to_be_visible()
        p.reload()
        expect(p.locator(".user-bubble")).to_have_text("2026年每月合同金额趋势")
        self.title("会话历史").click()
        self.title("会话操作").click()
        self.button("置顶").click()
        self.title("会话操作").click()
        self.button("重命名").click()
        p.get_by_label("会话名称").fill("经营月报")
        self.button("确认").click()
        expect(p.locator(".chat-head>strong")).to_have_text("经营月报")
        self.title("对话日志").click()
        p.get_by_label("时间范围").select_option("all")
        p.get_by_placeholder("搜索会话标题").fill("经营月")
        self.button("经营月报").click()
        expect(self.dialog()).to_contain_text("2026年每月合同金额趋势")
        self.title("复制会话 ID").click()
        self.assertEqual(len(p.evaluate("navigator.clipboard.readText()")), 32)
        self.button("关闭").click()
        self.button("返回对话").click()
        self.title("消息通知").click()
        p.locator(".top-pop").get_by_role("button", name="各产品线收入占比").click()
        expect(self.dialog()).to_contain_text("请核对经营口径")
        expect(self.dialog()).to_contain_text("report_products")
        self.dialog().get_by_text("复核与修正 SQL", exact=True).click()
        logic = p.get_by_label("核准口径")
        logic.fill("第一次校对")
        held = []
        p.route("**/api/feedback/*/verify", lambda route: held.append(route))
        with p.expect_request(lambda r: r.url.endswith("/verify")):
            self.button("验证查询").click()
        logic.fill("修改后的口径")
        held[0].fulfill(json={"columns": ["结果"], "rows": [[1]], "total": 1})
        expect(self.button("验证查询")).to_be_enabled()
        expect(self.button("提交双人复核")).to_be_disabled()
        expect(self.dialog().get_by_text("命中 1 条，预览前 10 条")).to_have_count(0)
        p.unroute("**/api/feedback/*/verify")
        self.button("验证查询").click()
        expect(self.button("提交双人复核")).to_be_enabled()
        p.get_by_label("处理状态", exact=True).select_option("已处理")
        p.get_by_label("处理备注").fill("复核完成")
        self.button("确认").click()
        expect(p.locator(".bell b")).to_have_count(0)
        p.get_by_placeholder("搜索问题...").fill("收入")
        p.get_by_placeholder("搜索用户...").fill("管理员")
        p.get_by_label("处理状态筛选").select_option("已处理")
        p.get_by_label("每页条数").select_option("5")
        expect(p.locator("tbody")).to_contain_text("已处理")
        self.button("处理").click()
        expect(p.get_by_label("处理备注")).to_have_value("复核完成")
        self.button("取消").click()
        self.button("AI问数").click()
        self.title("删除当前会话").click()
        self.button("取消").click()
        self.title("删除当前会话").click()
        self.button("确认").click()
        expect(p.get_by_role("heading", name="你好", exact=True)).to_be_visible()
        self.assertEqual(p.request.get(self.url + "/api/feedback").json()["total"], 1)

    def test_02_settings_and_speech_states(self):
        p = self.page
        p.goto(self.url + "/system/app-config")
        expect(p.locator(".crumb")).to_contain_text("应用配置")
        expect(p.get_by_role("switch")).to_have_count(6)
        self.title("对话开场白设置").click()
        p.get_by_label("开场白文案").fill("查看本月经营数据。")
        self.button("添加开场问题").click()
        p.get_by_label("开场问题 4", exact=True).fill("2026年商业目标排名前5的经营单元")
        self.button("保存").click()
        self.title("常问设置设置").click()
        p.get_by_label("问题频次阈值").fill("1")
        self.button("保存").click()
        for k in [
            "对话开场白",
            "下一步问题建议",
            "文字转语音",
            "语音转文字",
            "模型配置",
            "常问设置",
        ]:
            switch = p.get_by_role("switch", name=k, exact=True)
            switch.click()
            expect(switch).not_to_be_checked()
        self.button("AI问数").click()
        expect(p.get_by_text("你可以这么问我")).to_have_count(0)
        expect(self.title("语音输入")).to_have_count(0)
        self.ask("各产品线收入占比")
        expect(self.title("语音播放")).to_have_count(0)
        expect(p.locator(".follow")).to_have_count(0)
        self.button("快捷提问").click()
        expect(p.locator(".tabs")).not_to_contain_text("常问")
        p.locator(".chat-head").click()
        expect(p.locator(".quick-pop")).to_have_count(0)
        p.goto(self.url + "/system/app-config")
        for k in [
            "对话开场白",
            "下一步问题建议",
            "文字转语音",
            "语音转文字",
            "模型配置",
            "常问设置",
        ]:
            sw = p.get_by_role("switch", name=k, exact=True)
            sw.click()
            expect(sw).to_be_checked()
        self.title("模型配置设置").click()
        expect(p.get_by_label("智能问数模型").locator("option")).to_have_count(9)
        self.button("新增模型").click()
        expect(self.button("添加")).to_be_disabled()
        p.get_by_label("Base URL").fill("http://127.0.0.1")
        p.get_by_label("API Key").fill("fixture")
        p.get_by_label("Model Name").fill("test")
        expect(self.button("测试连接")).to_be_enabled()
        self.button("取消").click()
        p.add_init_script("""class Recognizer {
            start(){window.testRecognizer=this;} stop(){this.onend?.();} abort(){}
        };window.SpeechRecognition=Recognizer;
        Object.defineProperty(window,'speechSynthesis',{value:{speak(u){window.spoken=u},cancel(){window.spoken=null}}});""")
        p.goto(self.url + "/ai-qa")
        self.title("语音输入").click()
        expect(self.title("正在聆听，点击停止")).to_be_visible()
        p.evaluate("testRecognizer.onresult({results:[[{transcript:'经营单元收入'}]]})")
        self.title("正在聆听，点击停止").click()
        expect(p.get_by_placeholder("请写下您的想法…")).to_have_value("经营单元收入")
        self.title("语音播放").click()
        self.assertEqual(p.evaluate("spoken.lang"), "zh-CN")
        self.assertIn("平均", p.evaluate("spoken.text"))
        self.title("停止播报").click()
        self.title("删除当前会话").click()
        self.button("确认").click()
        expect(p.get_by_text("查看本月经营数据。")).to_be_visible()
        p.set_viewport_size({"width": 390, "height": 844})
        expect(p.locator(".nav")).to_have_class("nav compact")
        self.assertLessEqual(p.evaluate("document.documentElement.scrollWidth"), 390)
        self.title("选择数据源").click()
        expect(self.dialog()).to_be_visible()
        self.button("取消").click()
        p.evaluate(
            "window.SpeechRecognition=undefined;window.webkitSpeechRecognition=undefined"
        )
        self.title("语音输入").click()
        expect(p.get_by_role("status")).to_contain_text("不支持语音识别", timeout=15000)

    def test_03_model_form_and_stop_generation(self):
        started = threading.Event()
        release = threading.Event()

        class Service(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if len(body["messages"]) > 1:
                    started.set()
                    release.wait(25)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                try:
                    self.wfile.write(b'{"choices":[{"message":{"content":"OK"}}]}')
                except (ConnectionError, OSError):
                    pass

        with (
            ThreadingHTTPServer(("127.0.0.1", 0), Service) as server,
            patch.dict(
                os.environ,
                QA_ALLOW_LOOPBACK_MODEL="1",
                QA_MODEL_BASE_URLS=f"http://127.0.0.1:{server.server_port}/v1",
            ),
        ):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                p = self.page
                p.goto(self.url + "/system/model")
                self.button("新增模型").click()
                p.get_by_label("Base URL").fill(
                    f"http://127.0.0.1:{server.server_port}/v1"
                )
                p.get_by_label("API Key").fill("ui-test-secret")
                p.get_by_label("Model Name").fill("联调模型")
                with p.expect_response(
                    lambda r: r.url.endswith("/api/models/test"), timeout=60000
                ) as tested:
                    self.button("测试连接").click()
                self.assertEqual(tested.value.status, 200)
                expect(self.button("添加")).to_be_enabled()
                self.button("添加").click()
                p.get_by_label("智能问数模型").select_option(label="联调模型")
                self.button("保存配置").click()
                self.button("确认启用").click()
                expect(
                    p.locator(".model-row").filter(has_text="联调模型")
                ).to_contain_text("已启用")
                self.button("AI问数").click()
                draft = p.get_by_placeholder("请写下您的想法…")
                draft.fill("2026年")
                draft.press("Shift+Enter")
                expect(draft).to_have_value("2026年\n")
                draft.fill("2026年收入")
                draft.press("Enter")
                expect(self.title("停止生成")).to_be_visible()
                self.assertTrue(started.wait(15))
                self.title("停止生成").click()
                release.set()
                expect(draft).to_have_value("2026年收入")
                p.goto(self.url + "/system/model")
                self.title("删除 联调模型").click()
                self.dialog().get_by_role("button", name="删除", exact=True).click()
                expect(
                    p.locator(".model-row").filter(has_text="本地演示引擎")
                ).to_contain_text("已启用")
            finally:
                release.set()
                server.shutdown()
                thread.join()

    def test_stop_connection_failure_restores_draft(self):
        self.page.evaluate("""() => {
          const original = window.fetch.bind(window)
          window.fetch = (url, init) => {
            if (url === '/api/ask') return new Promise((resolve, reject) =>
              init.signal.addEventListener('abort', () => reject(new DOMException('Aborted','AbortError')), {once: true}))
            if (String(url).endsWith('/stop')) return Promise.reject(new TypeError('offline'))
            return original(url, init)
          }
        }""")
        draft = self.page.get_by_placeholder("请写下您的想法…")
        draft.fill("2026年销售明细")
        self.button("发送").click()
        self.title("停止生成").click()
        expect(draft).to_have_value("2026年销售明细")
        expect(self.button("重试原请求")).to_be_visible()
        expect(self.page.locator("article[role=alert]")).to_contain_text("连接中断")

    def test_04_text_and_unit_dashboard(self):
        p = self.page
        self.title("选择数据源").click()
        self.button("取消全选").click()
        self.button("确定").click()
        self.ask("你好")
        expect(p.locator(".reply").last).to_contain_text("收入")
        expect(p.locator(".reply .analysis, .reply table")).to_have_count(0)
        self.ask("完成率的计算公式是什么？")
        expect(p.locator(".reply").last).to_contain_text("÷ 商业目标")
        self.title("选择数据源").click()
        self.button("全选").click()
        self.button("确定").click()
        expect(self.title("选择数据源")).to_contain_text("8")
        self.ask("2026年各经营单元的收入和完成率分别是多少？")
        report = p.locator(".reply").last
        expect(report.locator(".report-kpis")).to_contain_text("94.42%")
        expect(report.locator(".report-kpis")).to_contain_text("12,699.61")
        expect(report.locator(".rate.met")).to_have_count(9)
        expect(report.locator(".business-findings li")).to_have_count(3)
        report.locator(".detail-stats summary").click()
        expect(
            report.locator(".detail-stats li").filter(has_text="完成率")
        ).not_to_contain_text("平均")

        # Reopen a pre-upgrade reply with the aliases used by the deployed model.
        sid = p.evaluate("sessionStorage.getItem('qa.session')")
        with database() as db:
            mid, snapshot = db.execute(
                "SELECT id,result_json FROM qa_messages WHERE session_id=? AND role='assistant' ORDER BY rowid DESC LIMIT 1",
                (sid,),
            ).fetchone()
            a = json.loads(snapshot)
            for key in ("kind", "cards", "title"):
                a.pop(key)
            a.update(
                columns=[
                    "经营单元",
                    "年度",
                    "年度商业目标万元",
                    "已计收收入万元",
                    "完成率百分比",
                ],
                rows=[[r[0], 2026, *r[1:4]] for r in a["rows"]],
            )
            db.execute(
                "UPDATE qa_messages SET result_json=? WHERE id=?", (json.dumps(a), mid)
            )
        p.add_init_script("""window.drawnLabels = new Set();
        const draw = CanvasRenderingContext2D.prototype.fillText;
        CanvasRenderingContext2D.prototype.fillText = function(text, ...args) {
          window.drawnLabels.add(String(text)); return draw.call(this, text, ...args);
        };""")
        p.reload()
        expect(report.locator(".table-period")).to_have_text("年度 2026")
        expect(report.locator("table")).not_to_contain_text("2,026")
        expect(
            report.get_by_role("columnheader", name="年度商业目标（万元）")
        ).to_be_visible()
        expect(report.locator("table")).to_contain_text("116.30%")
        expect(report.locator("table")).to_contain_text("目标缺口（万元）")
        expect(report.locator(".chart-head")).to_contain_text(
            "2026 年各经营单元收入与完成率"
        )
        p.wait_for_function(
            "['渠道部','上海代表处','万元','100% 达标'].every(s => window.drawnLabels.has(s))"
        )
        p.set_viewport_size({"width": 390, "height": 844})
        self.assertLessEqual(p.evaluate("document.documentElement.scrollWidth"), 390)

    def test_05_review_repairs_through_chat(self):
        p = self.page
        self.ask("2026年10月各经营单元的收入和完成率分别是多少？")
        expect(p.locator(".query-criteria")).to_contain_text("缺少同期目标")
        p.get_by_label("搜索结果").fill("北京")
        expect(p.locator(".reply tbody tr")).to_have_count(1)
        p.locator(".reply tbody").get_by_role("button", name="北京代表处").click()
        self.button("按产品线查看").click()
        expect(p.locator(".user-bubble").last).to_contain_text("2026年10月 北京代表处")
        expect(p.locator(".answer-foot")).to_have_count(2)
        self.title("编辑").first.click()
        p.locator(".editor textarea").fill("2026年销售明细")
        self.button("从此轮新建分支").click()
        expect(p.locator(".answer-foot")).to_have_count(1)
        expect(p.locator(".result-tools")).to_contain_text("756")
        self.button("下一页").click()
        expect(p.locator(".result-tools")).to_contain_text("51–100")
        with p.expect_download() as dl:
            p.get_by_role("link", name="Excel 完整报告").click()
        self.assertTrue(dl.value.suggested_filename.endswith(".xlsx"))
        with p.expect_response(
            lambda r: r.url.endswith("/api/pins") and r.request.method == "PUT"
        ) as pinned:
            self.button("固定到首页").click()
        self.assertEqual(pinned.value.status, 200)
        self.title("会话历史").click()
        self.button("开启新对话").click()
        expect(p.locator(".pinned-queries")).to_contain_text("2026年销售明细")

    def test_06_percentage_units_and_sidebar_refresh_failure(self):
        question = "2026年3月和4月的收入占比"
        logic = "比较2026年3月和4月。"
        with database() as db:
            db.execute(
                "INSERT INTO qa_examples(question,sql,logic,scope,basis) VALUES(?,?,?,?,?)",
                (
                    question,
                    """SELECT month AS 月份, 25 AS 收入百分比, 75 AS 回款百分数,
                   SUM(recognized_revenue) AS 收入_万元 FROM sales_ledger
                   WHERE fiscal_year=2026 AND month IN (3,4) GROUP BY month""",
                    logic,
                    dumps(sorted(SOURCES)),
                    2026,
                ),
            )
        page = self.page
        page.route(
            "**/api/quick",
            lambda route: route.fulfill(
                status=200, content_type="application/json", body="{"
            ),
        )
        self.ask(question)
        expect(
            page.get_by_text("答案已保存，历史或快捷提问列表刷新失败")
        ).to_be_visible()
        expect(page.get_by_text("查询未完成", exact=True)).to_have_count(0)
        expect(page.get_by_placeholder("请写下您的想法…")).to_have_value("")
        table = page.locator(".reply table")
        for heading in ("收入（%）", "回款（%）", "收入（万元）"):
            expect(
                table.get_by_role("columnheader", name=heading, exact=True)
            ).to_be_visible()
        for value in ("25.00%", "75.00%"):
            expect(table.get_by_role("cell", name=value, exact=True)).to_have_count(2)
        sid = page.evaluate("sessionStorage.getItem('qa.session')")
        turns = page.request.get(self.url + "/api/sessions/" + sid).json()["turns"]
        self.assertEqual(len(turns), 1)
        answer = turns[0]["answer"]
        self.assertEqual(answer["period_label"], logic)
        self.assertEqual(
            {s["column"]: s["additive"] for s in answer["stats"]},
            {"收入百分比": False, "回款百分数": False, "收入_万元": True},
        )

    def test_07_reload_saved_answer_after_detail_read_fails(self):
        page = self.page
        page.route(
            "**/api/sessions/*",
            lambda route: route.fulfill(
                status=200, content_type="application/json", body="{"
            ),
            times=1,
        )
        question = "2026年各产品线收入占比"
        page.get_by_placeholder("请写下您的想法…").fill(question)
        self.button("发送").click()
        self.button("重新加载会话和数据源").click()
        expect(page.locator(".user-bubble")).to_have_text(question)
        expect(page.locator(".answer-foot")).to_have_count(1)
        expect(page.get_by_placeholder("请写下您的想法…")).to_have_value("")

    def test_08_open_older_turns_in_chat_and_logs(self):
        p = self.page
        sid = None
        for _ in range(21):
            response = p.request.post(
                self.url + "/api/ask",
                headers={"X-QA-Request": "1"},
                data={"question": "你好", "session_id": sid},
            )
            result = response.text().strip().split("\n\n")[-1].splitlines()
            self.assertEqual(result[0], "event: result")
            sid = json.loads(result[1][6:])["session_id"]
        p.request.patch(
            self.url + "/api/sessions/" + sid,
            headers={"X-QA-Request": "1"},
            data={"title": "历史翻页回归"},
        )
        p.evaluate("id => sessionStorage.setItem('qa.session',id)", sid)
        p.reload()
        expect(p.locator(".user-bubble")).to_have_count(20)
        self.button("加载更早对话").click()
        expect(p.locator(".user-bubble")).to_have_count(21)
        expect(self.button("加载更早对话")).to_have_count(0)
        self.title("对话日志").click()
        self.button("历史翻页回归").click()
        expect(self.dialog().locator("h3")).to_have_count(20)
        self.button("加载更早对话").click()
        expect(self.dialog().locator("h3")).to_have_count(21)

    def test_09_retry_interrupted_local_branch_preserves_request(self):
        self.ask("你好")
        self.ask("谢谢")
        requests = []

        def interrupt(route):
            requests.append(route.request.post_data_json)
            if len(requests) == 1:
                route.fulfill(
                    content_type="text/event-stream",
                    body='event: error\ndata: {"message":"请重试","local":true}\n\n',
                )
            elif len(requests) == 2:
                result = route.fetch()
                self.assertIn("event: result", result.text())
                route.fulfill(content_type="text/event-stream", body="")
            else:
                route.continue_()

        self.page.route("**/api/ask", interrupt)
        self.title("编辑").first.click()
        self.page.locator(".editor textarea").fill("你好呀")
        self.button("从此轮新建分支").click()
        self.button("本轮使用本地引擎重试").click()
        self.button("重试原请求").click()
        expect(self.page.locator(".user-bubble")).to_have_count(1)
        expect(self.page.locator(".user-bubble")).to_have_text("你好呀")
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[1], requests[2])
        self.assertTrue(requests[2]["branch"])
        self.assertTrue(requests[2]["local"])
        self.assertTrue(requests[2]["turn_id"])
        self.assertEqual(requests[2]["version"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)

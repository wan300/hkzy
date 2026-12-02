import asyncio
import re
import sqlite3
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from . import models
from .access import current
from .airuntime import QueryResult, QuestionRun, event, plan_query, question_run
from .analysis_plan import (
    describe_period,
    exclusion_filters,
    extended_plan,
    inherited,
    selected_units,
)
from .attainment import UNIT_LOGIC, metric_name, unit_report
from .conversation import conversation_reply
from .db import (
    INDUSTRIES,
    LINES,
    SOURCES,
    config,
    database,
    dumps,
    now,
    question_key,
    uid,
)
from .goal_metrics import (
    annual_source_sql,
    company_attainment,
    goal_findings,
    ranked_units,
)
from .model_analysis import explain_results
from .planner import MissingSource, local_plan, year_for
from .platform import get_session
from .query import catalog, presentation, summarize
from .snapshots import read_snapshot

router = APIRouter(prefix="/api")
STEPS = ["选择数据表与数据时效", "推理逻辑", "执行取数 SQL", "展示取数结果", "执行结束"]


def persist(run, answer):
    ask = run.ask
    stamp = answer["created_at"]
    snapshot = dumps({"snapshot_version": 1, **answer})
    if len(snapshot.encode("utf-8")) > 12_000_000:
        raise ValueError("答案快照过大，请缩小查询范围。")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        sid = ask.session_id or uid()
        if ask.session_id:
            get_session(db, sid)
        else:
            db.execute(
                "INSERT INTO qa_sessions(id,title,created_at,updated_at,user_name) VALUES(?,?,?,?,?)",
                (sid, ask.question[:20], stamp, stamp, current.get().name),
            )
        branch_requested = ask.branch
        if ask.turn_id and branch_requested is None:
            latest = db.execute(
                "SELECT id FROM qa_messages WHERE session_id=? AND role='user' ORDER BY rowid DESC LIMIT 1",
                (sid,),
            ).fetchone()
            branch_requested = latest and latest[0] != ask.turn_id
        if branch_requested and ask.turn_id:
            original = db.execute(
                "SELECT rowid,version FROM qa_messages WHERE id=? AND session_id=? AND role='user'",
                (ask.turn_id, sid),
            ).fetchone()
            if not original or original["version"] != ask.version:
                raise ValueError("原问题版本已更新，请重新打开会话。")
            branch = uid()
            db.execute(
                "INSERT INTO qa_sessions(id,title,created_at,updated_at,user_name) VALUES(?,?,?,?,?)",
                (
                    branch,
                    ask.question[:16] + " · 分支",
                    stamp,
                    stamp,
                    current.get().name,
                ),
            )
            for old in db.execute(
                "SELECT u.content,u.created_at,a.content,a.result_json,a.created_at FROM qa_messages u JOIN qa_messages a ON a.reply_to=u.id WHERE u.session_id=? AND u.rowid<? ORDER BY u.rowid",
                (sid, original["rowid"]),
            ):
                turn = uid()
                db.execute(
                    "INSERT INTO qa_messages(id,session_id,role,content,created_at) VALUES(?,?,'user',?,?)",
                    (turn, branch, old[0], old[1]),
                )
                db.execute(
                    "INSERT INTO qa_messages(id,session_id,role,content,reply_to,result_json,created_at) VALUES(?,?,'assistant',?,?,?,?)",
                    (uid(), branch, old[2], turn, old[3], old[4]),
                )
            sid = branch
        if ask.turn_id and not branch_requested:
            changed = db.execute(
                """UPDATE qa_messages SET content=?,version=version+1 WHERE id=? AND session_id=?
                                  AND role='user' AND version=?""",
                (ask.question, ask.turn_id, sid, ask.version),
            ).rowcount
            if not changed:
                raise ValueError("该轮已更新，请重新打开会话再试。")
            db.execute(
                "UPDATE qa_messages SET content=?,result_json=?,created_at=? WHERE reply_to=?",
                ("\n".join(answer["findings"]), snapshot, stamp, ask.turn_id),
            )
        else:
            turn = uid()
            db.execute(
                "INSERT INTO qa_messages(id,session_id,role,content,created_at) VALUES(?,?,'user',?,?)",
                (turn, sid, ask.question, stamp),
            )
            db.execute(
                "INSERT INTO qa_messages(id,session_id,role,content,reply_to,result_json,created_at) VALUES(?,?,'assistant',?,?,?,?)",
                (uid(), sid, "\n".join(answer["findings"]), turn, snapshot, stamp),
            )
        db.execute(
            "INSERT OR REPLACE INTO qa_scopes VALUES(?,?)", (sid, dumps(ask.sources))
        )
        db.execute("UPDATE qa_sessions SET updated_at=? WHERE id=?", (stamp, sid))
        run.finish(db, sid)
        if answer.get("kind") == "query":
            normalized = question_key(answer.get("effective_question", ask.question))
            db.execute(
                """INSERT INTO qa_query_stats VALUES(?,?,1,?,?) ON CONFLICT(owner,normalized_question) DO UPDATE SET
                ask_count=ask_count+1,display_question=excluded.display_question,last_asked_at=excluded.last_asked_at""",
                (
                    normalized,
                    answer.get("effective_question", ask.question),
                    stamp,
                    current.get().name,
                ),
            )
    return sid


@router.post("/requests/{rid}/stop")
def stop(rid: str):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO qa_requests(id,session_id,canceled,owner) VALUES(?,NULL,1,?) ON CONFLICT(owner,id) DO UPDATE SET canceled=1 WHERE session_id IS NULL",
            (rid, current.get().name),
        )
        return {
            "session_id": db.execute(
                "SELECT session_id FROM qa_requests WHERE id=? AND owner=?",
                (rid, current.get().name),
            ).fetchone()[0]
        }


def verified_findings(question, effective, cols, rows, tables, report):
    verified = (
        report["findings"]
        if report
        else goal_findings(question, [metric_name(c) for c in cols], rows, tables)
    )
    yoy_fields = ["产品线", "本期收入_万元", "上期收入_万元", "同比_pct"]
    if "收入" in effective and "同比" in effective:
        aliases = {"本期_万元": "本期收入_万元", "上期_万元": "上期收入_万元"}
        semantic_cols = [aliases.get(c, c) for c in cols]
    else:
        semantic_cols = cols
    if set(semantic_cols) == set(yoy_fields) and len(cols) == 4 and len(rows) <= 12:
        indices = [semantic_cols.index(c) for c in yoy_fields]
        for row in rows:
            product, current, prior, rate = (row[i] for i in indices)
            if current is None or prior is None:
                verified.append(f"{product}缺少可比期间收入，无法计算同比。")
            elif rate is None:
                verified.append(
                    f"{product}上年收入为零，本期收入 {current:,.2f} 万元，同比变化率无定义。"
                )
            else:
                verified.append(
                    f"{product}本期收入 {current:,.2f} 万元，上年 {prior:,.2f} 万元，同比 {rate:+,.2f}%。"
                )
    return verified


def result_criteria(
    effective, year, sql, tables, logic, scope, cols, selection, excluded
):
    period_label = describe_period(effective, year, sql, tables, logic)
    units = selected_units(selection)
    filter_labels = list(units)
    filter_labels += [
        v
        for v in (*LINES, *INDUSTRIES)
        if v in selection and not any(v in u for u in units)
    ]
    filter_labels += ["排除" + "、".join(values) for values in excluded.values()]
    return {
        "period_label": period_label,
        "criteria": [
            "业务期间：" + period_label,
            logic,
            "允许范围：" + "、".join(SOURCES[t] for t in scope),
            "实际取数：" + "、".join(SOURCES[t] for t in tables),
            "结果字段：" + "、".join(cols),
        ]
        + (
            ["占比分母为本次筛选范围内的总额：" + "、".join(SOURCES[t] for t in tables)]
            if any("占比" in c for c in cols)
            else []
        ),
        "filter_labels": filter_labels,
    }


def event_stream(events):
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def replay(run):
    try:
        while (sid := await asyncio.to_thread(run.result)) is None:
            await asyncio.sleep(0.25)
        yield event("result", {"session_id": sid})
    except HTTPException as exc:
        yield event("error", {"message": exc.detail})


@router.post("/ask")
def ask(run: Annotated[QuestionRun, Depends(question_run)]):
    if not run.executing:
        return event_stream(replay(run))
    req = run.ask
    scope = list(dict.fromkeys(req.sources))
    if not set(scope) <= SOURCES.keys():
        raise HTTPException(422, "无效数据源。")
    if req.turn_id and not req.session_id:
        raise HTTPException(422, "重发须指定会话。")
    with database() as db:
        cfg = config(db)
        configured_row = db.execute(
            "SELECT name FROM llm_models WHERE is_active=1"
        ).fetchone()
        configured_name = configured_row[0] if configured_row else models.LOCAL
        context = []
        referenced_units = []
        last_result = None
        pending_rank = None
        if req.session_id:
            get_session(db, req.session_id)
            if req.turn_id:
                row = db.execute(
                    "SELECT rowid,version FROM qa_messages WHERE session_id=? AND role='user' AND id=?",
                    (req.session_id, req.turn_id),
                ).fetchone()
                if not row or row["version"] != req.version:
                    raise HTTPException(409, "该轮已更新，请重新加载。")
            previous = db.execute(
                """SELECT u.content,a.result_json FROM qa_messages u JOIN qa_messages a ON a.reply_to=u.id
                   WHERE u.session_id=? AND u.rowid<? ORDER BY u.rowid DESC LIMIT 3""",
                (req.session_id, row["rowid"] if req.turn_id else 2**63 - 1),
            ).fetchall()
            for index, (question, snapshot) in enumerate(reversed(previous)):
                try:
                    answer = read_snapshot(snapshot)
                except HTTPException:
                    last_result = pending_rank = None
                    continue
                pending_rank = answer.get("pending_rank")
                entry = {"question": question}
                if answer.get("kind") != "text":
                    last_result = None
                if answer.get("kind") != "text" and set(answer["sources"]).issubset(
                    scope
                ):
                    last_result = answer
                    last_result.setdefault("effective_question", question)
                    entry.update(
                        columns=answer["columns"],
                        first_rows=answer["rows"][:2],
                        last_row=answer["rows"][-1:],
                    )
                    if index == len(previous) - 1:
                        referenced_units = ranked_units(req.question, answer)
                        if referenced_units:
                            entry["referenced_units"] = referenced_units
                context.append(entry)
        effective = inherited(req.question, last_result)
        terms = dict(
            db.execute("SELECT term,meaning FROM qa_terms ORDER BY length(term) DESC")
        )
        if terms:
            effective = re.sub(
                "|".join(map(re.escape, terms)), lambda m: terms[m[0]], effective
            )
        example = db.execute(
            "SELECT * FROM qa_examples WHERE question=? AND scope=?",
            (effective, dumps(sorted(scope))),
        ).fetchone()
        if (
            example
            and example["basis"] is not None
            and example["basis"] != year_for(effective, scope)
        ):
            example = None
        reply = conversation_reply(req.question, last_result, pending_rank)
        if (
            last_result
            and re.search("刚才|上轮|上表|那个", req.question)
            and not reply
            and len(referenced_units) == 1
            and not models.active(db, cfg["model"] and not req.local)[1]
        ):
            effective = (
                str(year_for(last_result.get("effective_question", ""), scope))
                + "年"
                + referenced_units[0]
                + " "
                + effective
            )
        if not isinstance(reply, str) and not scope:
            raise HTTPException(
                422, "查询经营数据需要至少一个数据源，请在上方选择相关台账或报表。"
            )
        if reply:
            model, credentials = "问数助手", None
        elif company_attainment(effective) and annual_source_sql(scope):
            example = None
            model, credentials = models.LOCAL, None
        else:
            model, credentials = models.active(db, cfg["model"] and not req.local)

    async def generate():
        start = time.perf_counter()
        steps = [{"title": t, "state": "waiting", "detail": ""} for t in STEPS]
        calls = []
        execution = {
            "configured_model": configured_name,
            "plan_source": "无查询",
            "summary_source": "未生成",
            "repairs": 0,
            "query_ms": 0,
            "calls": calls,
        }

        def step(i, state, detail):
            steps[i].update(state=state, detail=detail)
            return event("step", dict(index=i, **steps[i]))

        i = 0
        try:
            if isinstance(reply, str):
                execution["summary_source"] = "对话规则"
                answer = {
                    "kind": "text",
                    "findings": [reply],
                    "columns": [],
                    "rows": [],
                    "sql": "",
                    "sources": [],
                    "stats": [],
                    "steps": [],
                    "followups": [],
                    "chart": "bar",
                    "chart_reason": "",
                    "model": model,
                    "execution": execution,
                    "tokens": 0,
                    "elapsed_ms": round((time.perf_counter() - start) * 1000),
                    "created_at": now(),
                }
                if last_result and reply.startswith("上轮结果包含"):
                    answer["pending_rank"] = (
                        "哪个最高"
                        if re.search("最高|最多", req.question)
                        else "哪个最低"
                    )
                sid = await asyncio.to_thread(persist, run, answer)
                yield event("result", {"session_id": sid})
                return
            yield step(i, "running", "读取已选数据源和字段信息…")
            schema, dates = await asyncio.to_thread(catalog, scope)
            interpreted_year = await asyncio.to_thread(year_for, effective, scope)
            yield step(i, "done", "可用数据源：" + "、".join(SOURCES[s] for s in scope))
            i = 1
            yield step(i, "running", "正在核对问题、业务规则和已核准的查询…")
            filters = exclusion_filters(effective)
            async for update in plan_query(
                effective,
                schema,
                interpreted_year,
                filters,
                example,
                reply,
                credentials,
                context,
                scope,
                referenced_units,
                execution,
            ):
                if isinstance(update, QueryResult):
                    result = update
                else:
                    i, state, detail = update
                    yield step(i, state, detail)
            plan, sql, cols, rows, tables = (
                result.plan,
                result.sql,
                result.columns,
                result.rows,
                result.tables,
            )
            selection, excluded = filters
            yield step(
                0,
                "done",
                "；".join(f"{SOURCES[t]}（业务记录覆盖至 {dates[t]}）" for t in tables)
                + "。金额单位为万元。",
            )
            yield step(2, "done", sql)
            i = 3
            yield step(i, "running", "统计查询结果…")
            report = (
                await asyncio.to_thread(
                    unit_report, effective, cols, rows, interpreted_year
                )
                if not result.fixed
                else None
            )
            if report:
                plan.logic = UNIT_LOGIC
                yield step(1, "done", plan.logic)
            stats = await asyncio.to_thread(summarize, cols, rows)
            chart, findings, follow = await asyncio.to_thread(
                presentation,
                effective,
                cols,
                rows,
                stats,
                tables,
                cfg["suggest"],
                schema,
                report["focus_unit"] if report else "",
            )
            summary_note = ""
            execution["summary_source"] = "本地统计"
            verified = verified_findings(
                req.question, effective, cols, rows, tables, report
            )
            if verified:
                findings = verified
                execution["summary_source"] = "指标复算"
            elif credentials and rows:
                call = {"stage": "summary", "status": "error"}
                calls.append(call)
                try:
                    insights, _ = await explain_results(
                        credentials,
                        req.question,
                        stats,
                        plan.logic,
                        findings,
                        len(rows),
                        call,
                    )
                    findings = insights
                    execution["summary_source"] = "在线模型"
                    call["status"] = "ok"
                except ValueError as exc:
                    summary_note = f" {exc} 已根据查询数据生成统计摘要。"
            reason = (
                "单条记录使用指标卡。"
                if len(rows) == 1
                else {
                    "pie": "占比使用饼图展示构成。",
                    "line": "折线图展示趋势或对比变化。",
                    "bar": "柱状图比较不同维度的数值。",
                    "horizontal": "条形图方便横向对比排名。",
                }[chart]
            )
            if not rows:
                reason = "未查询到数据，省略图表。"
            if report:
                reason = "按完成率排序。左轴显示收入和目标（万元），右轴显示完成率和 100% 达标线。"
            yield step(
                i,
                "done",
                f"返回 {len(rows)} 行、{len(cols)} 列。" + reason + summary_note,
            )
            i = 4
            elapsed = round((time.perf_counter() - start) * 1000)
            last = step(i, "done", f"完成，耗时 {elapsed} ms。")
            answer = {
                "kind": "query",
                "title": report["title"] if report else req.question,
                "cards": report["cards"] if report else [],
                "effective_question": effective,
                "scope": scope,
                "total_rows": len(rows),
                **result_criteria(
                    effective,
                    interpreted_year,
                    sql,
                    tables,
                    plan.logic,
                    scope,
                    cols,
                    selection,
                    excluded,
                ),
                "sql": sql,
                "columns": cols,
                "rows": rows,
                "stats": stats,
                "findings": findings,
                "chart": chart,
                "chart_reason": reason,
                "followups": follow,
                "steps": steps,
                "execution": execution,
                "model": "、".join(
                    dict.fromkeys(
                        c.get("response_model") or c.get("requested_model") or model
                        for c in calls
                        if c["status"] == "ok"
                    )
                )
                or models.LOCAL,
                "elapsed_ms": elapsed,
                "tokens": sum(c["tokens"] for c in calls)
                if all(c.get("tokens") is not None for c in calls)
                else None,
                "created_at": now(),
                "sources": tables,
            }
            sid = await asyncio.to_thread(persist, run, answer)
            yield last
            yield event("result", {"session_id": sid})
        except (sqlite3.Error, ValueError, HTTPException) as exc:
            message = (
                "查询未通过校验或执行失败。"
                if isinstance(exc, sqlite3.Error)
                else exc.detail
                if isinstance(exc, HTTPException)
                else str(exc)
            )
            yield step(i, "error", message)
            needed = []
            if isinstance(exc, MissingSource):
                needed = [exc.source]
                try:
                    available, _ = await asyncio.to_thread(catalog, list(SOURCES))
                    probe = extended_plan(
                        effective,
                        available,
                        await asyncio.to_thread(year_for, effective, available),
                    ) or await asyncio.to_thread(local_plan, effective, available)
                    needed = [
                        t
                        for t in SOURCES
                        if t not in scope and re.search(r"\b" + t + r"\b", probe.sql)
                    ] or needed
                except ValueError:
                    pass
            yield event(
                "error",
                {
                    "message": message,
                    "source": needed,
                    "local": bool(credentials),
                    "execution": execution,
                },
            )

    events = generate()
    return event_stream(run.stream(events) if req.request_id else events)

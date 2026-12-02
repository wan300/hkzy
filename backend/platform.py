import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .access import admin, current, reviewer
from .attainment import UNIT_LOGIC, unit_report
from .capacity import reserve_capacity
from .db import SOURCES, config, database, dumps, now, uid
from .planner import year_for
from .query import catalog, execute, presentation, summarize
from .snapshots import read_snapshot, unavailable_answer

router = APIRouter(prefix="/api")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    greeting: bool
    suggest: bool
    tts: bool
    stt: bool
    model: bool
    hot: bool
    threshold: int = Field(ge=1, le=2147483647)
    intro: str = Field(min_length=1, max_length=4000)
    starters: list[str] = Field(max_length=10)

    @field_validator("intro")
    @classmethod
    def trimmed(cls, v):
        if not v.strip():
            raise ValueError("开场白不能为空")
        return v.strip()

    @field_validator("starters")
    @classmethod
    def questions(cls, v):
        if any(len(s.strip()) > 100 for s in v):
            raise ValueError("问题最多 100 字")
        return [s.strip() for s in v if s.strip()]


@router.get("/config")
def read_config():
    with database() as db:
        return config(db)


@router.patch("/config", dependencies=[Depends(admin)])
def update_config(changes: dict):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            updated = Settings.model_validate(config(db) | changes).model_dump()
        except ValueError as exc:
            raise HTTPException(
                422, "配置值无效，请检查文字、问题数及频次阈值。"
            ) from exc
        for key in changes:
            db.execute(
                "UPDATE app_configs SET config_value_json=?,updated_at=? WHERE config_key=?",
                (dumps(updated[key]), now(), key),
            )
        return updated


@router.get("/sources")
def sources():
    fields, dates = catalog(SOURCES)
    topics = {
        "business_goals": "年度目标",
        "report_attainment": "年度目标",
        "report_units": "年度目标",
        "ppl_projects": "商机管道",
    }
    return [
        {
            "id": k,
            "name": v,
            "group": "统计报表" if k.startswith("report_") else "台账数据",
            "topic": topics.get(k, "销售实绩"),
            "fields": fields[k],
            "coverage": dates[k],
            "description": {
                "report_units": "整体达成的同口径视图",
                "report_solution": "仅商业解决方案产品线",
                "ppl_projects": "按预计落地月，项目金额为含税万元",
                "sales_ledger": "合同、计收、回款、应收与台套数",
            }.get(
                k,
                "年度目标与收入按经营单元核对"
                if topics.get(k) == "年度目标"
                else "销售金额按万元汇总",
            ),
        }
        for k, v in SOURCES.items()
    ]


@router.get("/sessions")
def sessions(
    days: Literal["7", "30", "90", "all"] = "30",
    q: str = "",
    user: str = "",
    page: int | None = Query(None, ge=1, le=2147483647),
):
    where = ["s.title LIKE ?", "s.user_name LIKE ?"]
    args = ["%" + q + "%", "%" + user + "%"]
    where.append("s.user_name=?")
    args.append(current.get().name)
    if days != "all":
        where.append("s.created_at>=?")
        args.append((datetime.now(UTC) - timedelta(days=int(days))).isoformat())
    with database() as db:
        items = [
            dict(r)
            for r in db.execute(
                """SELECT s.*,
        (SELECT COUNT(*) FROM qa_messages m WHERE m.session_id=s.id) AS message_count,
        (SELECT COUNT(*) FROM qa_feedbacks f JOIN qa_messages m ON f.message_id=m.id WHERE m.session_id=s.id) AS feedback_count
        FROM qa_sessions s WHERE """
                + " AND ".join(where)
                + " ORDER BY is_pinned DESC,updated_at DESC,s.rowid DESC LIMIT 100 OFFSET ?",
                [*args, ((page or 1) - 1) * 100],
            )
        ]
        if page is None:
            return items
        total = db.execute(
            "SELECT COUNT(*) FROM qa_sessions s WHERE " + " AND ".join(where), args
        ).fetchone()[0]
        return {"items": items, "total": total}


def get_session(db, sid):
    row = db.execute(
        "SELECT * FROM qa_sessions WHERE id=? AND user_name=?",
        (sid, current.get().name),
    ).fetchone()
    if not row:
        raise HTTPException(404, "会话已删除。")
    return dict(row)


def displayed_answer(db, question, snapshot):
    answer = read_snapshot(snapshot)
    if "kind" in answer:
        return answer
    report = unit_report(question, answer["columns"], answer["rows"])
    if not report:
        return answer
    # Upgrade only the read projection. Submitted feedback keeps its original snapshot.
    if report["gaps"] is not None:
        answer["columns"].append("目标缺口_万元")
        for row, gap in zip(answer["rows"], report["gaps"]):
            row.append(gap)
    stats = summarize(answer["columns"], answer["rows"])
    sources = answer["sources"]
    schema = {
        t: [r["name"] for r in db.execute(f"PRAGMA table_info({t})")]
        for t in sources
        if t in SOURCES
    }
    _, _, follow = presentation(
        question,
        answer["columns"],
        answer["rows"],
        stats,
        sources,
        bool(answer["followups"]),
        schema,
        report["focus_unit"],
    )
    for step in answer["steps"]:
        if step["title"] == "推理逻辑":
            step["detail"] = UNIT_LOGIC
    return answer | {
        "cards": report["cards"],
        "title": report["title"],
        "findings": report["findings"],
        "stats": stats,
        "followups": follow,
        "chart_reason": "按完成率排序，金额与百分比分轴展示。",
    }


def historical_answer(db, question, raw):
    try:
        return displayed_answer(db, question, raw)
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        return unavailable_answer(exc.detail)


@router.get("/sessions/{sid}")
def detail(sid: str, before: str | None = None):
    with database(readonly=True) as db:
        db.execute("BEGIN")
        session = get_session(db, sid)
        bound = 2**63 - 1
        if before:
            cursor = db.execute(
                "SELECT rowid FROM qa_messages WHERE session_id=? AND role='user' AND id=?",
                (sid, before),
            ).fetchone()
            if not cursor:
                raise HTTPException(409, "历史记录已变化，请刷新会话。")
            bound = cursor[0]
        records = []
        size = 0
        next_before = None
        for turn in db.execute(
            """SELECT u.id,u.content,u.version,a.id,a.result_json FROM qa_messages u
            JOIN qa_messages a ON a.reply_to=u.id WHERE u.session_id=? AND u.rowid<? ORDER BY u.rowid DESC LIMIT 21""",
            (sid, bound),
        ):
            raw_size = len((turn[4] or "").encode("utf-8"))
            if records and (len(records) == 20 or size + raw_size > 8_000_000):
                next_before = records[-1]["id"]
                break
            size += raw_size
            feedback = db.execute(
                """SELECT message_id,answer_version,status,category,remark FROM qa_feedbacks
                WHERE message_id=? AND COALESCE(answer_version,1)=? ORDER BY created_at DESC LIMIT 1""",
                (turn[3], turn[2]),
            ).fetchone()
            records.append(
                {
                    "id": turn[0],
                    "question": turn[1],
                    "version": turn[2],
                    "answer_id": turn[3],
                    "answer": historical_answer(db, turn[1], turn[4]),
                    "feedback": dict(feedback) if feedback else None,
                }
            )
        scope = db.execute(
            "SELECT scope FROM qa_scopes WHERE session_id=?", (sid,)
        ).fetchone()
        return session | {
            "turns": records[::-1],
            "next_before": next_before,
            "scope": json.loads(scope[0]) if scope else None,
        }


class SessionEdit(BaseModel):
    scope: list[str] | None = None
    title: str | None = Field(default=None, min_length=1, max_length=100)
    is_pinned: bool | None = None


@router.patch("/sessions/{sid}")
def update_session(sid: str, edit: SessionEdit):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        get_session(db, sid)
        if edit.scope is not None:
            if not set(edit.scope) <= SOURCES.keys():
                raise HTTPException(422, "无效数据源。")
            db.execute(
                "INSERT OR REPLACE INTO qa_scopes VALUES(?,?)",
                (sid, dumps(list(dict.fromkeys(edit.scope)))),
            )
        if edit.title is not None:
            if not edit.title.strip():
                raise HTTPException(422, "名称不能为空。")
            db.execute(
                "UPDATE qa_sessions SET title=?,updated_at=? WHERE id=?",
                (edit.title.strip(), now(), sid),
            )
        if edit.is_pinned is not None:
            db.execute(
                "UPDATE qa_sessions SET is_pinned=? WHERE id=?", (edit.is_pinned, sid)
            )
    return {"ok": True}


@router.delete("/sessions/{sid}")
def delete_session(sid: str):
    with database() as db:
        get_session(db, sid)
        db.execute("DELETE FROM qa_sessions WHERE id=?", (sid,))
    return {"ok": True}


class Favorite(BaseModel):
    question: str = Field(min_length=1, max_length=3000)
    selected: bool


@router.put("/favorites")
def favorite(f: Favorite):
    with database() as db:
        if f.selected:
            db.execute(
                "INSERT OR IGNORE INTO qa_favorites VALUES(?,?,?)",
                (f.question, now(), current.get().name),
            )
        else:
            db.execute(
                "DELETE FROM qa_favorites WHERE question_text=? AND owner=?",
                (f.question, current.get().name),
            )
    return {"ok": True}


@router.get("/quick")
def quick():
    with database() as db:
        cfg = config(db)
        hot = (
            db.execute(
                "SELECT display_question FROM qa_query_stats WHERE owner=? AND ask_count>=? ORDER BY ask_count DESC,last_asked_at DESC LIMIT 15",
                (current.get().name, cfg["threshold"]),
            ).fetchall()
            if cfg["hot"]
            else []
        )
        return {
            "favorites": [
                r[0]
                for r in db.execute(
                    "SELECT question_text FROM qa_favorites WHERE owner=? ORDER BY created_at DESC",
                    (current.get().name,),
                )
            ],
            "hot": [r[0] for r in hot],
        }


Category = Literal["数据异常", "口径错误", "筛选遗漏", "图表不当", "理解偏差"]


class Feedback(BaseModel):
    category: Category = "数据异常"
    message_id: str
    reason: str = Field(default="", max_length=3000)
    version: int | None = None


@router.post("/feedback")
def submit(f: Feedback):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT a.result_json,u.content,u.version FROM qa_messages a JOIN qa_messages u ON a.reply_to=u.id
                          JOIN qa_sessions s ON s.id=a.session_id WHERE a.id=? AND s.user_name=?""",
            (f.message_id, current.get().name),
        ).fetchone()
        if not row:
            raise HTTPException(404, "找不到该回复。")
        if f.version is not None and f.version != row["version"]:
            raise HTTPException(409, "该轮回复已重新生成，请刷新并核对后提交。")
        duplicate = db.execute(
            "SELECT id FROM qa_feedbacks WHERE message_id=? AND COALESCE(answer_version,1)=?",
            (f.message_id, row["version"]),
        ).fetchone()
        if duplicate:
            return {"ok": True, "id": duplicate[0]}
        answer = displayed_answer(db, row[1], row[0])
        db.execute(
            "INSERT INTO qa_feedbacks(id,message_id,user_name,question,ai_reply_snapshot,sql_snapshot,reason,status,remark,created_at,updated_at,category,answer_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                f.message_id,
                current.get().name,
                row[1],
                dumps(answer),
                answer["sql"],
                f.reason,
                "待处理",
                "",
                now(),
                now(),
                f.category,
                row["version"],
            ),
        )
    return {"ok": True}


Status = Literal["待处理", "已处理"]


@router.get("/feedback")
def feedback(
    q: str = "",
    user: str = "",
    status: Status | None = None,
    page: int = Query(1, ge=1, le=2147483647),
    size: int = 10,
):
    if size not in (5, 10, 20):
        raise HTTPException(422, "每页支持 5、10 或 20 条。")
    cond = " WHERE question LIKE ? AND user_name LIKE ?"
    args = ["%" + q + "%", "%" + user + "%"]
    if current.get().role == "user":
        cond += " AND user_name=?"
        args.append(current.get().name)
    if status:
        cond += " AND status=?"
        args.append(status)
    with database() as db:
        total = db.execute("SELECT count(*) FROM qa_feedbacks" + cond, args).fetchone()[
            0
        ]
        rows = db.execute(
            "SELECT id,user_name,question,created_at,status FROM qa_feedbacks"
            + cond
            + " ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?",
            [*args, size, (page - 1) * size],
        )
        return {
            "total": total,
            "items": [dict(r) for r in rows],
        }


class Review(BaseModel):
    category: Category | None = None
    status: Status
    remark: str = Field(default="", max_length=5000)


@router.get("/feedback/{fid}")
def feedback_detail(fid: str):
    with database() as db:
        row = db.execute("SELECT * FROM qa_feedbacks WHERE id=?", (fid,)).fetchone()
        if (
            not row
            or current.get().role == "user"
            and row["user_name"] != current.get().name
        ):
            raise HTTPException(404, "反馈不存在。")
        pending = db.execute(
            "SELECT author,sql,logic,category FROM qa_proposals WHERE feedback_id=?",
            (fid,),
        ).fetchone()
        return dict(row) | {
            "ai_reply_snapshot": read_snapshot(row["ai_reply_snapshot"]),
            "proposal": dict(pending)
            if pending and current.get().role != "user"
            else None,
        }


@router.patch("/feedback/{fid}", dependencies=[Depends(reviewer)])
def review(fid: str, r: Review):
    with database() as db:
        if not db.execute(
            "UPDATE qa_feedbacks SET status=?,remark=?,category=COALESCE(?,category),updated_at=? WHERE id=?",
            (r.status, r.remark, r.category, now(), fid),
        ).rowcount:
            raise HTTPException(404, "反馈不存在。")
    return {"ok": True}


class Correction(BaseModel):
    category: Category = "数据异常"
    sql: str = Field(min_length=1, max_length=15500)
    logic: str = Field(min_length=1, max_length=1000)
    publish: bool = False


@router.post(
    "/feedback/{fid}/verify",
    dependencies=[Depends(reviewer), Depends(reserve_capacity)],
)
def verify(fid: str, correction: Correction):
    record = feedback_detail(fid)
    a = record["ai_reply_snapshot"]
    scope = a.get("scope", a["sources"])
    try:
        _, cols, rows, _ = execute(correction.sql, a["sources"], full=True, review=True)
    except (ValueError, sqlite3.Error) as exc:
        raise HTTPException(422, "查询未通过只读校验或超出结果限制。") from exc
    preview = {"columns": cols, "rows": rows[:10], "total": len(rows)}
    if correction.publish:
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute(
                "SELECT author,sql,logic,category FROM qa_proposals WHERE feedback_id=?",
                (fid,),
            ).fetchone()
            content = (correction.sql, correction.logic, correction.category)
            if not pending or tuple(pending)[1:] != content:
                db.execute(
                    "INSERT OR REPLACE INTO qa_proposals VALUES(?,?,?,?,?)",
                    (fid, current.get().name, *content),
                )
                return preview | {"publication": "pending"}
            if pending["author"] == current.get().name:
                raise HTTPException(409, "请由另一位校对人员复核相同的 SQL 和口径。")
            db.execute(
                "INSERT INTO qa_publications(feedback_id,author,approver,sql,logic,approved_at) VALUES(?,?,?,?,?,?)",
                (
                    fid,
                    pending["author"],
                    current.get().name,
                    correction.sql,
                    correction.logic,
                    now(),
                ),
            )
            db.execute("DELETE FROM qa_proposals WHERE feedback_id=?", (fid,))
            db.execute(
                "INSERT OR REPLACE INTO qa_examples VALUES(?,?,?,?,?)",
                (
                    a.get("effective_question", record["question"]),
                    correction.sql,
                    correction.logic,
                    dumps(sorted(scope)),
                    year_for(a.get("effective_question", record["question"]), scope),
                ),
            )
            db.execute(
                "UPDATE qa_feedbacks SET status='已处理',category=?,remark=?,updated_at=? WHERE id=?",
                (correction.category, correction.logic, now(), fid),
            )
    return preview | {"publication": "published" if correction.publish else None}


class Term(BaseModel):
    term: str = Field(min_length=1, max_length=80)
    meaning: str = Field(min_length=1, max_length=400)


@router.get("/terms")
def terms():
    with database() as db:
        return [dict(r) for r in db.execute("SELECT * FROM qa_terms ORDER BY term")]


@router.put("/terms", dependencies=[Depends(admin)])
def save_term(t: Term):
    if not t.term.strip() or not t.meaning.strip():
        raise HTTPException(422, "请输入术语与解释。")
    with database() as db:
        db.execute(
            "INSERT OR REPLACE INTO qa_terms VALUES(?,?)",
            (t.term.strip(), t.meaning.strip()),
        )
    return {"ok": True}


@router.delete("/terms/{term:path}", dependencies=[Depends(admin)])
def remove_term(term: str):
    with database() as db:
        db.execute("DELETE FROM qa_terms WHERE term=?", (term,))
    return {"ok": True}


@router.get("/answers/{aid}/workbook", dependencies=[Depends(reserve_capacity)])
def export_workbook(aid: str, version: int):
    from io import BytesIO
    from urllib.parse import quote

    import xlsxwriter
    from fastapi.responses import Response

    with database() as db:
        row = db.execute(
            "SELECT u.content,u.version,a.result_json FROM qa_messages a JOIN qa_messages u ON u.id=a.reply_to JOIN qa_sessions s ON s.id=a.session_id WHERE a.id=? AND s.user_name=?",
            (aid, current.get().name),
        ).fetchone()
        if not row or row[1] != version:
            raise HTTPException(409, "结果版本已变化，请刷新。")
        a = displayed_answer(db, row[0], row[2])
    output = BytesIO()
    with xlsxwriter.Workbook(
        output,
        {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False},
    ) as book:
        table = book.add_worksheet("完整结果")
        header = book.add_format({"bold": True, "bg_color": "#E4EBF5"})
        table.write_row(0, 0, a["columns"], header)
        for i, values in enumerate(a["rows"], 1):
            table.write_row(i, 0, values)
        table.freeze_panes(1, 0)
        table.set_column(0, max(0, len(a["columns"]) - 1), 24)
        if a["rows"]:
            table.autofilter(0, 0, len(a["rows"]), len(a["columns"]) - 1)
        notes = book.add_worksheet("口径与来源")
        notes.set_column(0, 0, 100)
        for i, line in enumerate(
            [
                row[0],
                a["created_at"],
                *a.get("criteria", [s["detail"] for s in a["steps"][:2]]),
                *a["findings"],
                a["sql"],
            ]
        ):
            notes.write(i, 0, line)
    filename = quote(row[0][:32] + "-" + a["created_at"][:10] + ".xlsx", safe="")
    return Response(
        output.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8\x27\x27" + filename
        },
    )


class Pin(BaseModel):
    message_id: str
    version: int


@router.get("/pins")
def pinned_queries():
    with database() as db:
        return [
            dict(r) | {"scope": json.loads(r["scope"])}
            for r in db.execute(
                "SELECT question,scope,headline,saved_at FROM qa_pins WHERE owner=? ORDER BY saved_at DESC",
                (current.get().name,),
            )
        ]


@router.put("/pins")
def pin_query(pin: Pin):
    with database() as db:
        row = db.execute(
            "SELECT u.content,u.version,a.result_json FROM qa_messages a JOIN qa_messages u ON u.id=a.reply_to JOIN qa_sessions s ON s.id=a.session_id WHERE a.id=? AND s.user_name=?",
            (pin.message_id, current.get().name),
        ).fetchone()
        if not row or row[1] != pin.version:
            raise HTTPException(409, "结果已更新，请刷新。")
        a = read_snapshot(row[2])
        if not a.get("sql"):
            raise HTTPException(422, "请选择数据查询结果。")
        title = a.get("effective_question", row[0])
        cards = a.get("cards", [])
        headline = " · ".join(
            c["label"] + " " + c["value"] for c in cards[:2]
        ) or " ".join(a["findings"][:2])
        db.execute(
            "INSERT OR REPLACE INTO qa_pins VALUES(?,?,?,?,?)",
            (
                title,
                dumps(sorted(a.get("scope", a["sources"]))),
                headline,
                a["created_at"],
                current.get().name,
            ),
        )
    return {"ok": True}


class Unpin(BaseModel):
    question: str
    scope: list[str]


@router.post("/pins/remove")
def unpin(pin: Unpin):
    with database() as db:
        db.execute(
            "DELETE FROM qa_pins WHERE question=? AND scope=? AND owner=?",
            (pin.question, dumps(sorted(pin.scope)), current.get().name),
        )
    return {"ok": True}

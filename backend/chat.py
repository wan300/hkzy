import asyncio
import hashlib
import json
import re
import sqlite3
import time
from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from . import models
from .access import current
from .analysis_plan import (
    LocalPlanLimit,
    customer_ranking,
    describe_period,
    exclusion_filters,
    extended_plan,
    inherited,
    selected_units,
)
from .attainment import UNIT_LOGIC, metric_name, unit_report
from .capacity import reserve_capacity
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
    RULES,
    annual_bridge_sql,
    annual_source_sql,
    company_attainment,
    company_total_sql,
    goal_findings,
    ranked_units,
    single_unit_diagnosis,
    validate_goal_metrics,
)
from .planner import MissingSource, Plan, local_plan, year_for
from .platform import get_session
from .query import catalog, execute, presentation, summarize
from .snapshots import read_snapshot

router = APIRouter(prefix="/api")
STEPS = ["选择数据表与数据时效", "推理逻辑", "执行取数 SQL", "展示取数结果", "执行结束"]
Question = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)
]


class Ask(BaseModel):
    question: Question
    sources: list[str] = Field(default_factory=list, max_length=8)
    session_id: str | None = None
    turn_id: str | None = None
    version: int | None = None
    branch: bool | None = None
    local: bool = False
    request_id: str | None = Field(None, max_length=80)


def persist(ask, answer):
    stamp = answer["created_at"]
    snapshot = dumps({"snapshot_version": 1, **answer})
    if len(snapshot.encode("utf-8")) > 12_000_000:
        raise ValueError("答案快照过大，请缩小查询范围。")
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if ask.request_id:
            request_hash = hashlib.sha256(
                ask.model_dump_json(exclude={"request_id"}).encode()
            ).hexdigest()
            state = db.execute(
                "SELECT session_id,canceled,request_hash FROM qa_requests WHERE id=? AND owner=?",
                (ask.request_id, current.get().name),
            ).fetchone()
            if state:
                if state["canceled"]:
                    raise ValueError("已停止生成。")
                if state["session_id"]:
                    if state["request_hash"] != request_hash:
                        raise ValueError("请求标识已使用，请重新发送。")
                    get_session(db, state["session_id"])
                    return state["session_id"]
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
        if ask.request_id:
            db.execute(
                "INSERT OR REPLACE INTO qa_requests(id,session_id,canceled,request_hash,owner) VALUES(?,?,0,?,?)",
                (ask.request_id, sid, request_hash, current.get().name),
            )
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


def event(name, data):
    return "event: " + name + "\ndata: " + dumps(data) + "\n\n"


async def online_plan(credentials, schema, question, context, repair, call):
    instruction = (
        """你是销售经营分析师。只调用下列 SQLite 数据源，只生成单条只读查询。金额单位万元。
完成率=已计收收入/年度商业目标。同比分母为上年，环比分母为上一期。先按经营单元和年度聚合收入再关联目标。
返回 JSON 对象，键 sql、logic（简短的业务计算说明）。SQL 使用清楚的中文列别名。
logic 只说明本题使用的指标、期间和分组。系统统一限制展示行数，不添加展示用 LIMIT；保留用户要求的 Top N。
经营单元年度达成比较必须列出同一粒度的商业目标、已计收收入、目标缺口和商业完成率。
明确询问同比变化率或增幅时，用同维度相邻两年的数值在 SQL 中计算 (本期-上期)*100/NULLIF(上期,0)，表格返回本期、上期和同比_pct，缺少上期时留空。
相对年度以本次数据源的最新业务年度为准。previous 仅供解析追问；每次重新按选定数据源查询。"""
        + RULES
    )
    basis = await asyncio.to_thread(year_for, "", schema)
    instruction += f" 当前数据基准年度为 {basis}。"
    annual = annual_source_sql(schema)
    if "产品线" in question:
        instruction += (
            " 若按产品线问目标而没有产品线目标，请注明各产品线对单元目标的贡献。"
        )
    bridge = annual and single_unit_diagnosis(question)
    rollup = annual and company_attainment(question)
    product_yoy = (
        "产品线" in question
        and "同比" in question
        and "收入" in question
        and not re.search(
            "季度|月|半年|截至|截止|完成率|环比|目标|排名|排序|超过|低于|高于|前[0-9]|近[三四五]|逐年",
            question,
        )
        and any(
            t in schema for t in ("sales_ledger", "report_products", "report_solution")
        )
    )
    if bridge:
        instruction += " 本题由后端执行年度缺口同比复算，你仅生成选择所问单元和本期年度的 SQL，必须输出中文列 经营单元、年度。previous 中 referenced_units 是已按上轮完整结果解析的单元，必须选择这些单元。"
    elif rollup:
        instruction += " 本题由后端按选定年度汇总全部经营单元。你只需从授权的目标或达成数据源选择所问年度，输出列 年度。"
    elif product_yoy:
        instruction += " 本题由后端按产品线配对本年与上年。你的 sql 只返回符合问题筛选条件的销售明细行：原列 fiscal_year,product_line,recognized_revenue，不加年份过滤、不聚合、不排序、不限制行数；只选一个覆盖所问口径的销售数据源。"
    if bridge or rollup or product_yoy:
        instruction += " 若额外筛选不能用所述口径回答，请明确返回 unsupported:true。"
    content, usage = await models.completion(
        *credentials,
        [
            {"role": "system", "content": instruction + dumps(schema)},
            {
                "role": "user",
                "content": dumps(
                    {"question": question, "previous": context, "correction": repair}
                ),
            },
        ],
        1800,
        call=call,
    )
    call["tokens"] = usage
    try:
        raw = json.loads(
            content.removeprefix("```json")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )
        if isinstance(raw, dict) and (
            raw.get("unsupported") is True
            or raw.get("custom_sql") is True
            and (bridge or rollup or product_yoy)
        ):
            raise ValueError("请按固定口径重新生成查询。")
        if not isinstance(raw["sql"], str) or not isinstance(raw["logic"], str):
            raise TypeError("sql and logic must be strings")
        if bridge:
            year = await asyncio.to_thread(year_for, question, schema)
            units = selected_units(question) or next(
                (
                    item["referenced_units"]
                    for item in reversed(context)
                    if item.get("referenced_units")
                ),
                [],
            )
            selection = raw["sql"].strip().removesuffix(";")
            if units:
                literals = ",".join("'" + u.replace("'", "''") + "'" for u in units)
                selection = f"SELECT business_unit AS 经营单元,fiscal_year AS 年度 FROM ({annual}) WHERE fiscal_year={year} AND business_unit IN ({literals})"
            else:
                selection = f"SELECT 经营单元,年度 FROM ({selection}) WHERE 年度={year}"
            return Plan(
                annual_bridge_sql(selection, annual),
                "选定经营单元和本期年度，比较相邻年度商业目标与已计收收入，将缺口变化分解为目标变动和收入变动。",
            ), usage
        if rollup:
            return Plan(
                company_total_sql(
                    f"SELECT {await asyncio.to_thread(year_for, question, schema)} AS 年度",
                    annual,
                ),
                "同年度各单元的收入和商业目标分别汇总，按总收入除以总目标计算整体完成率。金额直接使用台账万元。",
            ), usage
        if product_yoy:
            year = await asyncio.to_thread(year_for, question, schema)
            selection = raw["sql"].strip().removesuffix(";")
            query = f"""WITH selected AS ({selection}), totals AS (
              SELECT product_line AS 产品线,
                 ROUND(SUM(CASE WHEN fiscal_year={year} THEN recognized_revenue END),2) AS 本期收入_万元,
                 ROUND(SUM(CASE WHEN fiscal_year={year - 1} THEN recognized_revenue END),2) AS 上期收入_万元
              FROM selected WHERE fiscal_year IN ({year},{year - 1}) GROUP BY product_line)
              SELECT *,ROUND((本期收入_万元-上期收入_万元)*100.0/NULLIF(上期收入_万元,0),2) AS 同比_pct
              FROM totals ORDER BY 产品线"""
            return Plan(
                query,
                f"按产品线分别汇总 {year - 1} 和 {year} 年收入，再以上年收入为分母计算同比。",
            ), usage
        return Plan(raw["sql"], raw["logic"]), usage
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("模型未返回有效的 SQL 和业务说明。") from exc


async def explain_results(
    credentials, question, columns, rows, stats, logic, schema, call
):
    instruction = (
        "根据已执行的查询结果，用中文概括最重要的经营发现。金额单位万元，占比和完成率为百分数。"
        "仅引用提供的数据、统计和业务口径，样例行不代表完整结果。返回 JSON 对象，"
        "findings 是 1 至 3 条互不重复的经营结论。金额用千分位和两位小数，百分比保留两位小数。"
        "追问由系统按所选数据源字段生成。只解释本题，不输出推荐问题或无关维度。"
        "严格区分描述、同比变化与业务因果。缺少成因证据时指出仍需哪些记录；"
        "仅用所给样本和统计支持的事实，勿把分组平均率当整体完成率。" + RULES
    )
    content, usage = await models.completion(
        *credentials,
        [
            {"role": "system", "content": instruction},
            {
                "role": "user",
                "content": dumps(
                    {
                        "question": question,
                        "logic": logic,
                        "selected_fields": schema,
                        "columns": columns,
                        "sample_rows": rows
                        if len(rows) <= 30
                        else rows[:15] + rows[-15:],
                        "row_count": len(rows),
                        "statistics": [
                            s
                            if s["additive"]
                            else {
                                k: v for k, v in s.items() if k not in ("mean", "total")
                            }
                            for s in stats
                        ],
                    }
                ),
            },
        ],
        900,
        call=call,
    )
    call["tokens"] = usage
    try:
        result = json.loads(
            content.removeprefix("```json")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )
        findings = result["findings"]
        if not isinstance(findings, list) or not 1 <= len(findings) <= 4:
            raise ValueError()
        if not all(
            isinstance(s, str) and s.strip() and len(s) <= 800 for s in findings
        ):
            raise ValueError()
        return list(dict.fromkeys(findings))[:3], usage
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("模型摘要格式无效。") from exc


@router.post("/requests/{rid}/stop")
def stop(rid: str):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT OR IGNORE INTO qa_requests(id,session_id,canceled,owner) VALUES(?,NULL,1,?)",
            (rid, current.get().name),
        )
        return {
            "session_id": db.execute(
                "SELECT session_id FROM qa_requests WHERE id=? AND owner=?",
                (rid, current.get().name),
            ).fetchone()[0]
        }


def validate_online_result(question, schema, cols, rows, tables, referenced_units):
    normalized = [metric_name(c) for c in cols]
    validate_goal_metrics(normalized, rows, tables)
    if (
        annual_source_sql(schema)
        and re.search("各经营单元|所有经营单元", question)
        and re.search("完成率|达成率", question)
        and "经营单元" in normalized
        and not re.search("商解|保底|产品|月|季度", question)
        and not {
            "商业目标_万元",
            "已计收收入_万元",
            "商业完成率_pct",
        }.issubset(normalized)
    ):
        raise ValueError(
            "请返回各经营单元的年度商业目标、已计收收入、目标缺口和商业完成率，以便核对。"
        )
    if (
        rows
        and re.search(
            "同比(?:变化率|增幅|增长率|降幅|百分比|增速)",
            question,
        )
        and not any(
            re.search(
                "同比|增长率|变化率|增幅|降幅|增速|yoy",
                c,
                re.IGNORECASE,
            )
            for c in cols
        )
    ):
        raise ValueError(
            "请在结果表中返回用户要求的同比百分比列，并同时返回本期与上期收入。"
        )
    if (
        referenced_units
        and single_unit_diagnosis(question)
        and (
            "经营单元" not in cols
            or {r[cols.index("经营单元")] for r in rows} != set(referenced_units)
        )
    ):
        raise ValueError(
            "上轮完整数据中符合排名条件的单元为"
            + "、".join(referenced_units)
            + "，请仅查询这些单元。"
        )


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


@router.post("/ask", dependencies=[Depends(reserve_capacity)])
def ask(req: Ask):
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
        model, credentials = (
            ("问数助手", None)
            if reply
            else models.active(db, cfg["model"] and not req.local)
        )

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
                sid = await asyncio.to_thread(persist, req, answer)
                yield event("result", {"session_id": sid})
                return
            yield step(i, "running", "读取已选数据源和字段信息…")
            schema, dates = await asyncio.to_thread(catalog, scope)
            interpreted_year = await asyncio.to_thread(year_for, effective, scope)
            yield step(i, "done", "可用数据源：" + "、".join(SOURCES[s] for s in scope))
            i = 1
            yield step(i, "running", "正在核对问题、业务规则和已核准的查询…")
            repair = ""
            selection, excluded = exclusion_filters(effective)
            ranking = customer_ranking(effective)
            constrained = bool(excluded or ranking)
            for attempt in range(2):
                call = None
                try:
                    fixed = None
                    if constrained or (not reply and not example):
                        try:
                            fixed = extended_plan(
                                effective,
                                schema,
                                interpreted_year,
                                filters=(selection, excluded),
                                ranking=ranking,
                            )
                        except LocalPlanLimit:
                            if constrained or not credentials:
                                raise
                    if example:
                        execution["plan_source"] = "已核准 SQL"
                        plan = Plan(example["sql"], example["logic"])
                    elif fixed:
                        execution["plan_source"] = "本地规则"
                        plan = fixed
                    elif isinstance(reply, Plan):
                        execution["plan_source"] = "对话规则"
                        plan = reply
                    elif credentials:
                        execution["plan_source"] = "在线模型"
                        execution["repairs"] = attempt
                        call = {"stage": "sql", "status": "error"}
                        calls.append(call)
                        plan, _ = await online_plan(
                            credentials, schema, effective, context, repair, call
                        )
                    else:
                        execution["plan_source"] = "本地规则"
                        plan = await asyncio.to_thread(local_plan, effective, schema)
                    if call is not None and not re.search(
                        "产品|商解|商业解决方案", req.question
                    ):
                        clauses = re.split(r"[。；;]", plan.logic)
                        relevant = [
                            s.strip()
                            for s in clauses
                            if s.strip()
                            and not re.search("产品线.{0,6}目标|按产品线拆分", s)
                        ]
                        if len(relevant) < len([s for s in clauses if s.strip()]):
                            plan.logic = (
                                "。".join(relevant or ["按本题所选范围执行取数 SQL"])
                                + "。"
                            )
                    # Some gateways append the old display cap even when the user asked for all records.
                    if call is not None and not re.search(
                        r"前\s*500|top\s*500|500\s*(?:条|个|名)",
                        effective,
                        re.IGNORECASE,
                    ):
                        plan.sql = re.sub(
                            r"\s+LIMIT\s+500\s*;?\s*$",
                            "",
                            plan.sql,
                            flags=re.IGNORECASE,
                        )
                    yield step(1, "done", plan.logic)
                    requirements = fixed.requirements if fixed else plan.requirements
                    if requirements:
                        execution["requirements"] = asdict(requirements)
                    i = 2
                    yield step(i, "running", plan.sql)
                    started_query = time.perf_counter()
                    try:
                        sql, cols, rows, tables = await asyncio.to_thread(
                            execute, plan.sql, scope, True, True
                        )
                        if example and constrained and fixed and plan.sql != fixed.sql:
                            _, reference_cols, expected, _ = await asyncio.to_thread(
                                execute, fixed.sql, scope, True, True
                            )
                            if len(cols) != len(reference_cols) or rows != expected:
                                raise ValueError(
                                    "核准 SQL 的结果与本题筛选或排名口径不符，请重新校对。"
                                )
                        if requirements:
                            requirements.validate(cols, rows)
                    finally:
                        execution["query_ms"] += round(
                            (time.perf_counter() - started_query) * 1000
                        )
                    if credentials and not fixed:
                        validate_online_result(
                            req.question, schema, cols, rows, tables, referenced_units
                        )
                    if call is not None:
                        call["status"] = "ok"
                    break
                except (sqlite3.Error, ValueError) as exc:
                    if (
                        isinstance(exc, (MissingSource, models.OutputLimit))
                        or call is None
                        or attempt
                    ):
                        raise
                    repair = (
                        f"{exc}。上一条查询：{plan.sql if 'plan' in locals() else '无'}"
                    )
                    yield step(2, "running", "首次生成未通过校验，正在重新生成。")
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
                if not fixed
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
                        cols,
                        rows,
                        stats,
                        plan.logic,
                        schema,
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
            sid = await asyncio.to_thread(persist, req, answer)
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

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

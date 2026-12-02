"""Coordinate request ownership, query planning, validation and repair."""

import asyncio
import hashlib
import re
import sqlite3
import time
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from typing import Annotated

from anyio import CancelScope
from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints

from . import models
from .access import current
from .analysis_plan import (
    LocalPlanLimit,
    aggregation_requested,
    customer_ranking,
    extended_plan,
    validate_result,
)
from .capacity import reserve_capacity
from .db import database, dumps, uid
from .model_analysis import online_plan
from .planner import MissingSource, Plan, local_plan
from .platform import get_session
from .query import execute


class Ask(BaseModel):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)
    ]
    sources: list[str] = Field(default_factory=list, max_length=8)
    session_id: str | None = None
    turn_id: str | None = None
    version: int | None = None
    branch: bool | None = None
    local: bool = False
    request_id: str | None = Field(None, max_length=80)


LEASE_SECONDS = 90


@dataclass
class QuestionRun:
    ask: Ask
    owner: str
    attempt: str | None
    executing: bool = True
    worker: asyncio.Task | None = None
    stop_message: str = ""

    @property
    def key(self):
        return self.owner, self.ask.request_id

    def claim(self):
        if not self.ask.request_id:
            return
        fingerprint = hashlib.sha256(
            self.ask.model_dump_json(exclude={"request_id"}).encode()
        ).hexdigest()
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM qa_requests WHERE owner=? AND id=?", self.key
            ).fetchone()
            if row:
                if row["canceled"]:
                    raise HTTPException(409, "已停止生成。")
                if row["request_hash"] != fingerprint:
                    raise HTTPException(409, "请求标识已使用，请重新发送。")
                if row["session_id"] or (row["expires_at"] or 0) > time.time():
                    self.executing = False
                    self.attempt = row["attempt"]
                    return
            db.execute(
                """INSERT INTO qa_requests(owner,id,request_hash,attempt,expires_at)
                VALUES(?,?,?,?,?) ON CONFLICT(owner,id) DO UPDATE SET
                attempt=excluded.attempt,expires_at=excluded.expires_at""",
                (*self.key, fingerprint, self.attempt, time.time() + LEASE_SECONDS),
            )

    def result(self):
        with database(readonly=True) as db:
            row = db.execute(
                "SELECT * FROM qa_requests WHERE owner=? AND id=?", self.key
            ).fetchone()
            if row and row["canceled"]:
                raise HTTPException(409, "已停止生成。")
            if row and row["attempt"] != self.attempt:
                raise HTTPException(409, "原请求已中断，请重新发送。")
            if row and row["session_id"]:
                get_session(db, row["session_id"])
                return row["session_id"]
            if not row or (row["expires_at"] or 0) <= time.time():
                raise HTTPException(409, "原请求已中断，请重新发送。")
            return None

    def finish(self, db, sid):
        if self.ask.request_id:
            changed = db.execute(
                """UPDATE qa_requests SET session_id=?,expires_at=NULL
                WHERE owner=? AND id=? AND attempt=? AND canceled=0""",
                (sid, *self.key, self.attempt),
            ).rowcount
            if not changed:
                raise ValueError("请求已停止或已由另一次执行接手。")

    def renew(self):
        with database() as db:
            return db.execute(
                """UPDATE qa_requests SET expires_at=?
                WHERE owner=? AND id=? AND attempt=? AND canceled=0 AND session_id IS NULL""",
                (time.time() + LEASE_SECONDS, *self.key, self.attempt),
            ).rowcount

    async def heartbeat(self):
        next_renewal = time.monotonic() + LEASE_SECONDS / 3
        while True:
            await asyncio.sleep(1)
            if self.worker and self.worker.done():
                return
            try:
                if await asyncio.to_thread(self.result):
                    return
            except HTTPException as exc:
                self.stop_message = exc.detail
                if self.worker:
                    self.worker.cancel()
                return
            if time.monotonic() >= next_renewal:
                await asyncio.to_thread(self.renew)
                next_renewal = time.monotonic() + LEASE_SECONDS / 3

    async def stream(self, events):
        # The producer has a bounded number of progress messages per question.
        # Its lifetime is the logical request, including when the HTTP reader leaves.
        queue = asyncio.Queue()

        async def produce():
            try:
                if not self.stop_message:
                    async for item in events:
                        queue.put_nowait(item)
            except asyncio.CancelledError:
                if not self.stop_message:
                    raise
            finally:
                if self.stop_message:
                    queue.put_nowait(event("error", {"message": self.stop_message}))
                queue.put_nowait(None)

        self.worker = asyncio.create_task(produce())
        while (item := await queue.get()) is not None:
            yield item
        await self.worker

    def release(self):
        with database() as db:
            db.execute(
                """UPDATE qa_requests SET attempt=NULL,expires_at=NULL WHERE owner=? AND id=? AND attempt=?
                AND session_id IS NULL AND canceled=0""",
                (*self.key, self.attempt),
            )


async def question_run(req: Ask):
    run = QuestionRun(req, current.get().name, uid())
    await asyncio.to_thread(run.claim)
    if not run.executing:
        yield run
        return
    heartbeat = None
    with ExitStack() as stack:
        try:
            stack.enter_context(contextmanager(reserve_capacity)())
            if req.request_id:
                heartbeat = asyncio.create_task(run.heartbeat())
            yield run
        finally:
            # Starlette cancels the response reader on disconnect. Keep ownership
            # and capacity until the producer commits, fails, or is explicitly stopped.
            with CancelScope(shield=True):
                try:
                    if run.worker:
                        await asyncio.shield(run.worker)
                finally:
                    if heartbeat:
                        heartbeat.cancel()
                        with suppress(asyncio.CancelledError):
                            await heartbeat
                    if req.request_id:
                        await asyncio.to_thread(run.release)


def event(name, data):
    return "event: " + name + "\ndata: " + dumps(data) + "\n\n"


@dataclass
class QueryResult:
    plan: Plan
    sql: str
    columns: list[str]
    rows: list
    tables: list[str]
    fixed: bool


async def plan_query(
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
    """Yield planning progress and a result only after the business checks pass."""
    repair = ""
    selection, excluded = filters
    ranking = customer_ranking(effective)
    constrained = bool(excluded or ranking)
    for attempt in range(2):
        call = None
        try:
            fixed = None
            if (
                constrained
                or not reply
                and (not example or aggregation_requested(effective))
            ):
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
                execution["calls"].append(call)
                plan, _ = await online_plan(
                    credentials, schema, effective, context, repair, call
                )
            else:
                execution["plan_source"] = "本地规则"
                plan = await asyncio.to_thread(local_plan, effective, schema)
            if call is not None and not re.search("产品|商解|商业解决方案", effective):
                clauses = re.split(r"[。；;]", plan.logic)
                relevant = [
                    s.strip()
                    for s in clauses
                    if s.strip() and not re.search("产品线.{0,6}目标|按产品线拆分", s)
                ]
                if len(relevant) < len([s for s in clauses if s.strip()]):
                    plan.logic = (
                        "。".join(relevant or ["按本题所选范围执行取数 SQL"]) + "。"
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
            yield 1, "done", plan.logic
            requirements = fixed.requirements if fixed else plan.requirements
            if requirements:
                execution["requirements"] = asdict(requirements)
            yield 2, "running", plan.sql
            started_query = time.perf_counter()
            try:
                sql, cols, rows, tables = await asyncio.to_thread(
                    execute, plan.sql, scope, True, True
                )
                if example and fixed and fixed.requirements and plan.sql != fixed.sql:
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
            await asyncio.to_thread(
                validate_result,
                effective,
                schema,
                cols,
                rows,
                tables,
                referenced_units,
                interpreted_year,
            )
            if call is not None:
                call["status"] = "ok"
            yield QueryResult(plan, sql, cols, rows, tables, fixed is not None)
            return
        except (sqlite3.Error, ValueError) as exc:
            if (
                isinstance(exc, (MissingSource, models.OutputLimit))
                or call is None
                or attempt
            ):
                raise
            repair = f"{exc}。上一条查询：{plan.sql if 'plan' in locals() else '无'}"
            yield 2, "running", "首次生成未通过校验，正在重新生成。"

"""Deployment-issued invitations. Only the local CLI can mint a new identity."""

import argparse
import hashlib
import logging
import re
import secrets
import time
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .db import database

router = APIRouter(prefix="/api/access")
COOKIE = "qa_access"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
SESSION_TTL = 8 * 3600
LOG = logging.getLogger("uvicorn.error")


@dataclass(frozen=True)
class Identity:
    name: str
    role: str


current: ContextVar[Identity] = ContextVar("qa_identity")


def admin():
    if current.get().role != "admin":
        raise HTTPException(403, "此操作需要管理员授权。")


def reviewer():
    if current.get().role not in {"admin", "reviewer"}:
        raise HTTPException(403, "此操作需要校对权限。")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def issue(name="管理员", role="admin"):
    if not re.fullmatch(r"[\w.-]{1,64}", name) or role not in {
        "admin",
        "reviewer",
        "user",
    }:
        raise ValueError("访问身份或角色无效。")
    if name == "管理员" and role != "admin":
        raise ValueError("历史演示身份仅可签发管理员链接。")
    ticket = secrets.token_urlsafe(32)
    now = int(time.time())
    with database() as db:
        db.execute("DELETE FROM qa_access WHERE expires<=?", (now,))
        db.execute(
            "INSERT INTO qa_access VALUES(?,?,?,?,?)",
            (digest(ticket), "ticket", name, role, now + 300),
        )
    return ticket


def identify(token):
    if not re.fullmatch(r"[\w-]{43}", token, re.ASCII):
        return None
    with database(readonly=True) as db:
        row = db.execute(
            "SELECT subject,role FROM qa_access WHERE hash=? AND kind='session' AND expires>?",
            (digest(token), int(time.time())),
        ).fetchone()
    return Identity(*row) if row else None


class Ticket(BaseModel):
    ticket: str = Field(min_length=43, max_length=43)


@router.post("/exchange")
def exchange(data: Ticket, request: Request, response: Response):
    secure = request.url.scheme == "https"
    now = int(time.time())
    with database() as db:
        row = db.execute(
            "DELETE FROM qa_access WHERE hash=? AND kind='ticket' AND expires>? RETURNING subject,role",
            (digest(data.ticket), now),
        ).fetchone()
        if not row:
            raise HTTPException(401, "演示链接已失效，请重新签发。")
        session = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO qa_access VALUES(?,?,?,?,?)",
            (digest(session), "session", *row, now + SESSION_TTL),
        )
    response.set_cookie(
        COOKIE,
        session,
        httponly=True,
        secure=secure,
        samesite="strict",
        max_age=SESSION_TTL,
        path="/api",
    )
    return {"name": row[0], "role": row[1]}


@router.get("/me")
def me():
    return current.get()


class RateLimits:
    """Fixed one-minute windows, bounded memory even for unknown peers."""

    def __init__(self):
        self.minute = -1
        self.counts = {}

    def allow(self, bucket, key, limit):
        minute = int(time.monotonic() // 60)
        if minute != self.minute:
            self.counts.clear()
            self.minute = minute
        entry = (bucket, key)
        if entry not in self.counts and len(self.counts) >= 8192:
            return False
        count = self.counts.get(entry, 0)
        self.counts[entry] = min(count + 1, limit)
        return count < limit


def rejected(status, detail):
    return JSONResponse(
        {"detail": detail},
        status_code=status,
        headers={"Retry-After": "60"} if status == 429 else {},
    )


async def guard(request, call_next):
    path = request.url.path
    limits = request.app.state.limits
    peer = request.client.host if request.client else "unknown"
    exchange_request = path == "/api/access/exchange" and request.method == "POST"
    if exchange_request and not limits.allow("exchange", peer, 16):
        return rejected(429, "访问过于频繁，请稍后重试。")
    if request.url.scheme != "https" and request.url.hostname not in LOCAL_HOSTS:
        return rejected(403, "请使用 HTTPS 或本机演示地址。")
    identity = None
    if not exchange_request:
        identity = await run_in_threadpool(identify, request.cookies.get(COOKIE, ""))
        if identity is None:
            if not limits.allow("anonymous", peer, 90):
                return rejected(429, "访问过于频繁，请稍后重试。")
            return rejected(401, "请打开部署方签发的演示链接。")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        if (
            origin and origin != str(request.base_url).rstrip("/")
        ) or request.headers.get("sec-fetch-site") == "cross-site":
            return rejected(403, "请从当前工作区发起操作。")
        if request.headers.get("x-qa-request") != "1":
            return rejected(403, "缺少同源请求标记。")
    if exchange_request:
        return await call_next(request)
    assert identity is not None
    expensive = path in {"/api/ask", "/api/models/test"} or path.endswith(
        ("/verify", "/workbook")
    )
    if not limits.allow("api", identity.name, 360) or (
        expensive and not limits.allow("compute", identity.name, 40)
    ):
        return rejected(429, "访问过于频繁，请稍后重试。")
    token = current.set(identity)
    try:
        response = await call_next(request)
        if request.method not in {"GET", "HEAD"} or path.endswith("/workbook"):
            route = request.scope.get("route")
            ref = (
                digest(str(sorted(request.path_params.items())))[:16]
                if request.path_params
                else "-"
            )
            LOG.info(
                "audit subject=%s role=%s method=%s route=%s ref=%s status=%s",
                identity.name,
                identity.role,
                request.method,
                getattr(route, "path", "unknown"),
                ref,
                response.status_code,
            )
        return response
    finally:
        current.reset(token)


async def protect(request, call_next):
    if request.url.path.startswith("/api/") and request.url.path != "/api/health":
        response = await guard(request, call_next)
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; frame-ancestors 'none'"
        )
    return response


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="签发五分钟内有效的一次性工作区链接")
    parser.add_argument("--origin", default="http://127.0.0.1:8080")
    parser.add_argument("--subject", default="管理员")
    parser.add_argument(
        "--role", choices=("admin", "reviewer", "user"), default="admin"
    )
    parser.add_argument(
        "--revoke", action="store_true", help="撤销该身份所有链接和访问凭据"
    )
    args = parser.parse_args()
    if args.revoke:
        with database() as db:
            count = db.execute(
                "DELETE FROM qa_access WHERE subject=?", (args.subject,)
            ).rowcount
        print(f"已撤销 {count} 项访问凭据。")
        raise SystemExit(0)
    url = urlsplit(args.origin)
    if (
        not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or not (
            url.scheme == "https"
            or url.scheme == "http"
            and url.hostname in LOCAL_HOSTS
        )
    ):
        parser.error("origin 须为 HTTPS 站点或本机 HTTP 地址。")
    print(args.origin.rstrip("/") + "/ai-qa#access=" + issue(args.subject, args.role))

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
import time
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr

from .access import LOCAL_HOSTS, admin
from .capacity import reserve_capacity
from .db import PRESETS, data_dir, database, now, uid

router = APIRouter(prefix="/api/models", dependencies=[Depends(admin)])
LOCAL = "本地演示引擎"


def master_key():
    path = data_dir() / "model.key"
    if not path.exists():
        # Atomic publication also works when two workers initialize at once.
        tmp = data_dir() / ("key-" + uid())
        try:
            with os.fdopen(
                os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
            ) as handle:
                handle.write(Fernet.generate_key())
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
        finally:
            tmp.unlink(missing_ok=True)
    return path.read_bytes()


class Credentials(BaseModel):
    base_url: str = Field(min_length=1, max_length=1024)
    model_name: str = Field(min_length=1, max_length=160)
    api_key: SecretStr
    proof: str = ""
    existing_id: str | None = None


MAX_RESPONSE_BYTES = 2_000_000


def allowed_model_base(value):
    base = value.strip().rstrip("/")
    u = urlsplit(base)
    if (
        u.scheme not in ("https", "http")
        or not u.hostname
        or u.username is not None
        or u.password is not None
        or "\\" in base
        or "%" in u.netloc
        or u.query
        or u.fragment
    ):
        raise ValueError("请输入有效的 HTTP(S) 模型服务地址。")
    configured = {url for _, _, url in PRESETS}
    configured.update(
        v.strip().rstrip("/")
        for v in os.getenv("QA_MODEL_BASE_URLS", "").split(",")
        if v.strip()
    )
    if base not in configured:
        raise ValueError("该模型服务地址未获部署方授权。")
    if u.scheme == "http" and not loopback_fixture(u.hostname):
        raise ValueError("远程模型服务须使用 HTTPS。")
    return base


def loopback_fixture(host):
    return host in LOCAL_HOSTS and os.getenv("QA_ALLOW_LOOPBACK_MODEL") == "1"


class ModelTransport(httpx.AsyncHTTPTransport):
    """Validate every DNS answer and connect to the approved IP with the original TLS name."""

    async def handle_async_request(self, request):
        url = request.url
        try:
            records = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(
                    url.host,
                    url.port or (443 if url.scheme == "https" else 80),
                    type=socket.SOCK_STREAM,
                ),
                timeout=5,
            )
            addresses = [ipaddress.ip_address(record[4][0]) for record in records]
        except (OSError, TimeoutError, ValueError) as exc:
            raise ValueError("模型服务不可用，请核对服务配置。") from exc
        for ip in addresses:
            if loopback_fixture(url.host) and ip.is_loopback:
                continue
            if (
                not ip.is_global
                or ip.is_multicast
                or ip.is_reserved
                or isinstance(ip, ipaddress.IPv6Address)
                and (ip.ipv4_mapped or ip.sixtofour or ip.teredo)
                or str(ip) == "168.63.129.16"
            ):
                raise ValueError("模型服务地址不符合出站策略。")
        if not addresses:
            raise ValueError("模型服务不可用，请核对服务配置。")
        # Host remains the original authority. The transport does no second hostname lookup.
        candidates = list(dict.fromkeys(addresses))[:4]
        for index, ip in enumerate(candidates):
            pinned = httpx.Request(
                request.method,
                url.copy_with(host=str(ip)),
                headers=request.headers,
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": url.host},
            )
            try:
                return await super().handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if index == len(candidates) - 1:
                    raise


def decrypt_key(encrypted):
    try:
        return Fernet(master_key()).decrypt(encrypted.encode()).decode()
    except (InvalidToken, ValueError, OSError) as exc:
        raise HTTPException(
            503, "模型凭据不可读取，请恢复密钥或重新配置模型。"
        ) from exc


def validated(c, existing_id=None):
    base = allowed_model_base(c.base_url)
    u = urlsplit(base)
    secret = c.api_key.get_secret_value().strip()
    if u.hostname == "api.anthropic.com" and c.model_name.startswith(
        "claude-3-5-sonnet"
    ):
        raise ValueError(
            "Claude Sonnet 3.5 已退役，请填写账号可用的模型，例如 claude-sonnet-4-6。"
        )
    if not secret and existing_id:
        with database() as db:
            row = db.execute(
                "SELECT base_url,api_key_encrypted FROM llm_models WHERE id=?",
                (existing_id,),
            ).fetchone()
        if row and row[1]:
            if row[0].rstrip("/") != base:
                raise ValueError("服务地址已更换，请输入新服务的 API Key。")
            secret = decrypt_key(row[1])
    if not secret or not c.model_name.strip():
        raise ValueError("API Key 和模型名称不能为空。")
    return base, c.model_name.strip(), secret


class OutputLimit(ValueError):
    """The provider exhausted the completion budget before producing a full answer."""


async def completion(base, model, key, messages, max_tokens, *, call=None):
    base = allowed_model_base(base)
    started = time.monotonic()
    high_effort = (
        urlsplit(base).hostname == "api.deepseek.com"
        and call is not None
        and call["stage"] == "sql"
        and os.getenv("DEEPSEEK_PLANNING_EFFORT") == "high"
    )
    if high_effort:
        max_tokens = 8192
    if call is not None:
        call.update(
            requested_model=model,
            response_model=None,
            tokens=None,
            effort="high" if high_effort else "default",
            max_tokens=max_tokens,
        )
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(120 if high_effort else 50, connect=5),
            follow_redirects=False,
            trust_env=False,
            transport=ModelTransport(trust_env=False),
        ) as client:
            headers = {"Authorization": "Bearer " + key}
            body = {"model": model, "messages": messages, "max_tokens": max_tokens}
            if base.rstrip("/") == "https://api.anthropic.com/v1":
                workspace = os.environ.get("ANTHROPIC_WORKSPACE_ID")
                if workspace:
                    headers["anthropic-workspace-id"] = workspace
            elif high_effort:
                body.update(thinking={"type": "enabled"}, reasoning_effort="high")
            else:
                body["temperature"] = 0
            headers["Accept-Encoding"] = "identity"
            async with client.stream(
                "POST", base + "/chat/completions", headers=headers, json=body
            ) as response:
                if not response.is_success:
                    raise ValueError("模型服务不可用，请核对服务配置。")
                raw = bytearray()
                async for chunk in response.aiter_bytes(65536):
                    if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise ValueError("模型响应超过单次容量限制。")
                    raw.extend(chunk)
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise TypeError("expected a JSON object")
            choices = payload.get("choices")
            if (
                not isinstance(choices, list)
                or not choices
                or not isinstance(choices[0], dict)
            ):
                raise ValueError("模型响应缺少有效的 choices。")
            choice = choices[0]
            usage = payload.get("usage") or {}
            tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
            tokens = tokens if type(tokens) is int and tokens >= 0 else None
            if call is not None:
                response_model = payload.get("model")
                call.update(
                    response_model=response_model
                    if isinstance(response_model, str)
                    else None,
                    tokens=tokens,
                )
                if isinstance(usage, dict):
                    details = usage.get("completion_tokens_details")
                    call["reasoning_tokens"] = (
                        details.get("reasoning_tokens")
                        if isinstance(details, dict)
                        else None
                    )
                    call["prompt_tokens"] = usage.get("prompt_tokens")
                    call["completion_tokens"] = usage.get("completion_tokens")
            if choice.get("finish_reason") == "length":
                raise OutputLimit(
                    f"本次模型输出达到 {max_tokens} token 上限，未生成完整结果。"
                )
            content = choice["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("模型返回了空回复。")
            return content, tokens
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise ValueError("模型服务不可用，请核对服务配置。") from exc
    except (KeyError, TypeError, IndexError, json.JSONDecodeError) as exc:
        raise ValueError("模型响应不符合 Chat Completions 协议。") from exc
    finally:
        if call is not None:
            call["elapsed_ms"] = round((time.monotonic() - started) * 1000)


def proof(values, expires):
    payload = json.dumps([*values, expires]).encode()
    return hmac.new(master_key(), payload, hashlib.sha256).hexdigest()


@router.post("/test", dependencies=[Depends(reserve_capacity)])
async def test_model(c: Credentials):
    try:
        values = validated(c, c.existing_id)
        started = time.monotonic()
        await completion(*values, [{"role": "user", "content": "Reply OK"}], 12)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    expires = int(time.time()) + 300
    return {
        "latency_ms": round((time.monotonic() - started) * 1000),
        "proof": f"{expires}.{proof(values, expires)}",
    }


def save(c, model_id=None):
    try:
        values = validated(c, model_id)
        if not re.fullmatch(r"[0-9]{1,12}\.[a-f0-9]{64}", c.proof):
            raise ValueError()
        expires, signature = c.proof.split(".", 1)
        expires = int(expires)
        if expires < time.time() or not hmac.compare_digest(
            signature, proof(values, expires)
        ):
            raise ValueError()
    except ValueError as exc:
        raise HTTPException(400, "请先用当前配置测试连接。") from exc
    base, model, key = values
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if model_id:
            row = db.execute(
                "SELECT * FROM llm_models WHERE id=?", (model_id,)
            ).fetchone()
            if not row or model_id == "local":
                raise HTTPException(400, "模型不可编辑。")
        display = row["name"] if model_id and row["model_name"] == model else model
        suffix = 2
        while db.execute(
            "SELECT 1 FROM llm_models WHERE name=? AND id!=?", (display, model_id or "")
        ).fetchone():
            display = f"{model} ({suffix})"
            suffix += 1
        encrypted = Fernet(master_key()).encrypt(key.encode()).decode()
        if model_id:
            db.execute(
                "UPDATE llm_models SET name=?,base_url=?,model_name=?,api_key_encrypted=? WHERE id=?",
                (display, base, model, encrypted, model_id),
            )
        else:
            model_id = uid()
            db.execute(
                "INSERT INTO llm_models VALUES(?,?,?,?,?,?,?,?)",
                (model_id, display, base, encrypted, model, 0, 0, now()),
            )
    return {"id": model_id}


@router.get("")
def models():
    with database() as db:
        rows = []
        for row in db.execute("SELECT * FROM llm_models ORDER BY created_at,rowid"):
            item = dict(row)
            encrypted = item.pop("api_key_encrypted")
            item["key_mask"] = "••••••••" if encrypted else ""
            rows.append(item)
        return rows


@router.post("")
def add(c: Credentials):
    return save(c)


@router.put("/{model_id}")
def edit(model_id: str, c: Credentials):
    return save(c, model_id)


@router.post("/{model_id}/activate")
def activate(model_id: str):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM llm_models WHERE id=?", (model_id,)).fetchone()
        if not row or model_id != "local" and not row["api_key_encrypted"]:
            raise HTTPException(400, "请先配置模型凭据并测试连接。")
        if model_id != "local":
            try:
                allowed_model_base(row["base_url"])
            except ValueError as exc:
                raise HTTPException(400, "该模型服务未获授权。") from exc
        db.execute("UPDATE llm_models SET is_active=0 WHERE is_active=1")
        db.execute("UPDATE llm_models SET is_active=1 WHERE id=?", (model_id,))
    return {"ok": True}


@router.delete("/{model_id}")
def delete(model_id: str):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM llm_models WHERE id=? AND is_default=0", (model_id,)
        ).fetchone()
        if not row:
            raise HTTPException(400, "仅可删除自定义模型。")
        db.execute("DELETE FROM llm_models WHERE id=?", (model_id,))
        if row["is_active"]:
            db.execute("UPDATE llm_models SET is_active=1 WHERE id='local'")
    return {"ok": True}


def active(db, enabled):
    row = db.execute("SELECT * FROM llm_models WHERE is_active=1").fetchone()
    if not enabled or not row or row["id"] == "local":
        return LOCAL, None
    key = decrypt_key(row["api_key_encrypted"])
    return row["name"], (row["base_url"], row["model_name"], key)

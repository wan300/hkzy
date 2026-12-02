"""Read persisted answers without changing the original audit records."""

import json

from fastapi import HTTPException

from .db import SOURCES


def read_snapshot(raw):
    try:
        answer = json.loads(raw)
        if not isinstance(answer, dict):
            raise TypeError("expected an answer object")
        if answer.get("snapshot_version", 1) != 1:
            raise ValueError("unknown snapshot version")
        columns, rows = answer["columns"], answer["rows"]
        if not isinstance(columns, list) or not all(
            isinstance(c, str) for c in columns
        ):
            raise ValueError("invalid columns")
        if not isinstance(rows, list) or not all(
            isinstance(r, list) and len(r) == len(columns) for r in rows
        ):
            raise ValueError("invalid rows")
        for key in ("sources", "findings", "followups", "steps", "stats"):
            if not isinstance(answer.setdefault(key, []), list):
                raise TypeError("invalid snapshot list")
        for key in ("sources", "findings", "followups"):
            if not all(isinstance(v, str) for v in answer[key]):
                raise TypeError("invalid snapshot text")
        if not set(answer["sources"]).issubset(SOURCES):
            raise ValueError("unknown source in snapshot")
        if any(
            not isinstance(v, (str, int, float, type(None)))
            for row in rows
            for v in row
        ):
            raise ValueError("invalid table cell")
        if any(
            not isinstance(step, dict)
            or not all(
                isinstance(step.get(k), str) for k in ("title", "detail", "state")
            )
            for step in answer["steps"]
        ):
            raise ValueError("invalid steps")
        if any(
            not isinstance(stat, dict) or "column" not in stat
            for stat in answer["stats"]
        ):
            raise ValueError("invalid statistics")
        for key, default in (
            ("sql", ""),
            ("chart", "bar"),
            ("chart_reason", ""),
            ("model", "历史记录"),
            ("elapsed_ms", 0),
            ("tokens", None),
            ("created_at", ""),
        ):
            answer.setdefault(key, default)
        return answer
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(409, "这轮历史快照不完整，请重新取数。") from exc


def unavailable_answer(message):
    return {
        "kind": "text",
        "findings": [message],
        "columns": [],
        "rows": [],
        "sources": [],
        "steps": [],
        "stats": [],
        "followups": [],
        "sql": "",
        "chart": "bar",
        "chart_reason": "",
        "created_at": "",
        "model": "历史记录",
        "tokens": None,
        "elapsed_ms": 0,
    }

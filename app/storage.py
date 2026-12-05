"""SQLite 持久化：作业会话、现场箭头状态、操作审计事件。

数据库路径由环境变量 ``SIGN_DB_PATH`` 决定（Docker Compose 中指向
``/app/data/signs.db`` 并挂载宿主机 ``./data``）；缺省为工作目录下
``data/signs.db``。每次操作使用独立短连接，配合进程内写锁，
足以支撑本演示与小规模馆员并发。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

_DEFAULT_DB_PATH = Path.cwd() / "data" / "signs.db"
_write_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id              TEXT PRIMARY KEY,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    objective       TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('active', 'sealed')),
    hall            TEXT NOT NULL,
    sealed_a        TEXT NOT NULL,
    sealed_b        TEXT NOT NULL,
    spec_json       TEXT NOT NULL,
    plan_json       TEXT NOT NULL,
    sealed_at       TEXT,
    seal_record_json TEXT
);

CREATE TABLE IF NOT EXISTS sign_states (
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    fork_id         TEXT NOT NULL,
    original_target TEXT NOT NULL,
    current_target  TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (session_id, fork_id)
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    ts          TEXT NOT NULL,
    kind        TEXT NOT NULL,
    fork_id     TEXT,
    from_target TEXT,
    to_target   TEXT,
    ok          INTEGER NOT NULL,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, id);
"""


def db_path() -> Path:
    raw = os.environ.get("SIGN_DB_PATH")
    return Path(raw) if raw else _DEFAULT_DB_PATH


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(SCHEMA)


def new_session_id() -> str:
    return "sess_" + uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------
# sessions
# ---------------------------------------------------------------------------


def create_session(
    *,
    session_id: str,
    objective: str,
    spec_dict: dict[str, Any],
    plan: dict[str, Any],
) -> None:
    now = _now()
    sealed = spec_dict["sealed_edge"]
    with _write_lock, get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sessions
                (id, created_at, updated_at, objective, status, hall,
                 sealed_a, sealed_b, spec_json, plan_json)
            VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                now,
                now,
                objective,
                spec_dict["hall"],
                sealed["a"],
                sealed["b"],
                json.dumps(spec_dict, ensure_ascii=False),
                json.dumps(plan, ensure_ascii=False),
            ),
        )
        for fork in spec_dict["forks"]:
            original = spec_dict["arrows"][fork]
            conn.execute(
                """
                INSERT INTO sign_states
                    (session_id, fork_id, original_target, current_target, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, fork, original, original, now),
            )
        conn.execute(
            """
            INSERT INTO events (session_id, ts, kind, ok, detail_json)
            VALUES (?, ?, 'session_created', 1, ?)
            """,
            (session_id, now, json.dumps({"objective": objective}, ensure_ascii=False)),
        )


def get_session_row(session_id: str) -> sqlite3.Row | None:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()


def list_session_rows() -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM sessions ORDER BY rowid DESC"
        ).fetchall()


def get_sign_states(session_id: str) -> dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT fork_id, current_target FROM sign_states WHERE session_id = ?",
            (session_id,),
        ).fetchall()
    return {r["fork_id"]: r["current_target"] for r in rows}


def get_original_arrows(session_id: str) -> dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT fork_id, original_target FROM sign_states WHERE session_id = ?",
            (session_id,),
        ).fetchall()
    return {r["fork_id"]: r["original_target"] for r in rows}


def update_sign_target(session_id: str, fork_id: str, target: str) -> None:
    with _write_lock, get_conn() as conn:
        cur = conn.execute(
            "SELECT current_target FROM sign_states WHERE session_id = ? AND fork_id = ?",
            (session_id, fork_id),
        ).fetchone()
        if cur is None:
            raise KeyError(f"sign state not found: {session_id}/{fork_id}")
        conn.execute(
            """
            UPDATE sign_states SET current_target = ?, updated_at = ?
            WHERE session_id = ? AND fork_id = ?
            """,
            (target, _now(), session_id, fork_id),
        )
        conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?", (_now(), session_id)
        )


def add_event(
    session_id: str,
    kind: str,
    *,
    ok: bool,
    fork_id: str | None = None,
    from_target: str | None = None,
    to_target: str | None = None,
    detail: dict[str, Any] | None = None,
) -> int:
    with _write_lock, get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO events
                (session_id, ts, kind, fork_id, from_target, to_target, ok, detail_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                _now(),
                kind,
                fork_id,
                from_target,
                to_target,
                1 if ok else 0,
                json.dumps(detail or {}, ensure_ascii=False),
            ),
        )
        conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?", (_now(), session_id)
        )
        return int(cur.lastrowid)


def list_events(session_id: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM events WHERE session_id = ? ORDER BY id", (session_id,)
        ).fetchall()
    result = []
    for r in rows:
        item = dict(r)
        item["ok"] = bool(item["ok"])
        try:
            item["detail"] = json.loads(item.pop("detail_json") or "{}")
        except json.JSONDecodeError:
            item["detail"] = {}
            item.pop("detail_json", None)
        result.append(item)
    return result


def mark_sealed(session_id: str, seal_record: dict[str, Any]) -> None:
    now = _now()
    with _write_lock, get_conn() as conn:
        conn.execute(
            """
            UPDATE sessions
               SET status = 'sealed', sealed_at = ?, seal_record_json = ?, updated_at = ?
             WHERE id = ?
            """,
            (now, json.dumps(seal_record, ensure_ascii=False), now, session_id),
        )


def ping() -> bool:
    with get_conn() as conn:
        conn.execute("SELECT 1").fetchone()
    return True

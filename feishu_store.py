"""飞书单实例的可选本地会话。每次事务独立打开，避免跨 SDK 线程共享连接。"""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from feishu_dpapi import ProtectionError, protect, unprotect

TTL = 1800
LIMIT = 512
HISTORY = 12
APP_ID = 0x54524950  # SQLite 文件标识 TRIP，防止误用其他应用的同版本文件。
VERSION = 2


class StorageError(Exception):
    """数据库状态未确认，调用方不能绕过记录直接发送。"""


def private_path():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state")
    path = (base / "langchain-travel-agent" / "feishu.sqlite3").resolve()
    if (not base.is_absolute() or not path.is_relative_to(base.resolve())
            or path.is_relative_to(Path(__file__).resolve().parent)):
        raise StorageError
    return path


def _identity(*parts):
    data = json.dumps(parts, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(data).digest()


def _decode(data):
    turns = json.loads(data)
    if (not isinstance(turns, list) or len(turns) > HISTORY or len(turns) % 2
            or any(not isinstance(t, str) or not t.strip() or len(t) > (3500 if i % 2 else 1000)
                   for i, t in enumerate(turns))):
        raise StorageError
    return turns


def _expire(db, now):
    db.execute("DELETE FROM trips WHERE updated<=? OR updated>?", (now - TTL, now))


def _upgrade(db, now):
    """沿用旧表和索引。SQLite 的 TEXT 亲和列对绑定的 bytes 保留 BLOB 存储类型。"""
    # v1 只有两张应用表，不迁移缺表、额外触发器等未知结构。
    objects = set(db.execute("SELECT type, name FROM sqlite_master WHERE type != 'index' "
                             "AND name NOT GLOB 'sqlite_*'"))
    if objects != {("table", "trips"), ("table", "deliveries")}:
        raise StorageError
    db.execute("SELECT mid, state FROM deliveries LIMIT 0")
    _expire(db, now)
    rows = db.execute("SELECT scope, turns FROM trips").fetchall()
    for scope, data in rows:
        if not isinstance(scope, bytes) or len(scope) != 32 or not isinstance(data, str):
            raise StorageError
        _decode(data)
        ciphertext = protect(scope, data.encode("utf-8"))
        changed = db.execute("UPDATE trips SET turns=? WHERE scope=?", (ciphertext, scope))
        if changed.rowcount != 1:
            raise StorageError
    if db.execute("SELECT 1 FROM trips WHERE typeof(turns)!='blob' LIMIT 1").fetchone():
        raise StorageError
    db.execute(f"PRAGMA user_version={VERSION}")


class SessionStore:
    def __init__(self, path, app, *, clock=time.time):
        self.path = Path(path)
        self.app = app
        self.clock = clock

    def prepare(self, *, verify_existing=False):
        """显式启用时先检查当前用户能否加解密，再迁移，避免等待第一条私聊。"""
        protect(b"probe", b"offline")
        with self._transaction(existing_only=verify_existing) as db:
            _expire(db, self.clock())
            if verify_existing:
                for scope, data in db.execute("SELECT scope, turns FROM trips"):
                    _decode(unprotect(scope, data))

    @contextmanager
    def _transaction(self, *, existing_only=False):
        try:
            target = self.path
            if existing_only:
                target = self.path.resolve().as_uri() + "?mode=rw"
            else:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(sqlite3.connect(target, timeout=.15, uri=existing_only)) as db, db:
                db.execute("PRAGMA secure_delete=ON")
                if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                    raise StorageError
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                app_id = db.execute("PRAGMA application_id").fetchone()[0]
                if (not existing_only and version == app_id == 0
                        and not db.execute("SELECT 1 FROM sqlite_master").fetchone()):
                    db.execute("CREATE TABLE trips (scope BLOB PRIMARY KEY, updated REAL, turns BLOB)")
                    db.execute("CREATE TABLE deliveries (mid BLOB UNIQUE, state TEXT)")
                    db.execute(f"PRAGMA user_version={VERSION}")
                    db.execute(f"PRAGMA application_id={APP_ID}")
                elif app_id != APP_ID or version not in (1, VERSION):
                    raise StorageError
                elif version == 1:
                    _upgrade(db, self.clock())
                yield db
        except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError) as exc:
            raise StorageError from exc

    def begin(self, key, message_id, reset):
        """先占用消息身份。事务提交后才允许规划，重复投递返回 None。"""
        scope = _identity(self.app, *key)
        mid = _identity(self.app, *key, message_id)
        now = self.clock()
        with self._transaction() as db:
            _expire(db, now)
            inserted = db.execute("INSERT INTO deliveries VALUES (?, 'processing') "
                                  "ON CONFLICT(mid) DO NOTHING", (mid,))
            if not inserted.rowcount:
                return None
            db.execute("DELETE FROM deliveries WHERE rowid IN "
                       "(SELECT rowid FROM deliveries ORDER BY rowid DESC LIMIT -1 OFFSET ?)", (LIMIT,))
            if reset:
                db.execute("DELETE FROM trips WHERE scope=?", (scope,))
            row = db.execute("SELECT turns FROM trips WHERE scope=?", (scope,)).fetchone()
            turns = _decode(unprotect(scope, row[0])) if row else []
            history = [{"role": "assistant" if i % 2 else "user", "content": t}
                       for i, t in enumerate(turns)]
            return (scope, mid), history

    def sending(self, token, turns=None):
        """发送前先在内存中加密候选行程，失败时不发出回复。"""
        ciphertext = None
        if turns:
            data = json.dumps([t["content"] for t in turns[-HISTORY:]], ensure_ascii=False)
            try:
                ciphertext = protect(token[0], data.encode("utf-8"))
            except (ProtectionError, UnicodeError):
                with self._transaction() as db:
                    db.execute("UPDATE deliveries SET state='failed' WHERE mid=? AND state='processing'",
                               (token[1],))
                raise ProtectionError from None
        with self._transaction() as db:
            changed = db.execute("UPDATE deliveries SET state='unknown' WHERE mid=? AND state='processing'",
                                 (token[1],))
            if not changed.rowcount:
                raise StorageError
        return ciphertext

    def finish(self, token, state, ciphertext=None):
        scope, mid = token
        with self._transaction() as db:
            changed = db.execute("UPDATE deliveries SET state=? WHERE mid=? AND state='unknown'",
                                 (state, mid))
            if not changed.rowcount:
                raise StorageError
            if state == "confirmed" and ciphertext is not None:
                if not isinstance(ciphertext, bytes):
                    raise StorageError
                db.execute("INSERT OR REPLACE INTO trips VALUES (?, ?, ?)",
                           (scope, self.clock(), ciphertext))

"""每次 restart 都使用独立 Python 解释器，数据库只存在于测试临时目录。"""
import asyncio
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

    def offline(name, args):
        if name == "socket.connect" and args[1][0] == "127.0.0.1":
            return
        if name in ("socket.connect", "socket.getaddrinfo") or (
                name == "open" and Path(str(args[0])).name.lower() == ".env"):
            raise AssertionError("要求离线执行")

    sys.addaudithook(offline)

import feishu_bot as fb  # noqa: E402
import feishu_dpapi as dpapi  # noqa: E402
import feishu_store as fs  # noqa: E402


def message(mid, text, owner="one", chat="alpha"):
    return Obj(chat_type="p2p", sender_is_bot=False, chat_id=chat, sender_id=owner,
               message_id=mid, content=Obj(kind="text", text=text))


async def replay(path, mid, text, mode="ok", owner="one", chat="alpha", app="demo", now=100):
    result = {"plans": [], "sent": [], "pid": os.getpid()}

    async def plan(history, question):
        result["plans"].append([m["content"] for m in history])
        if mode == "error":
            raise ValueError("private")
        if mode == "timeout":
            await asyncio.Event().wait()
        if mode == "stop_planning":
            os._exit(31)
        return "答-" + question

    async def reply(msg, payload):
        result["sent"].append(payload["text"])
        if mode == "stop_sending":
            os._exit(32)
        if mode == "unknown":
            await asyncio.Event().wait()
        return Obj(success=mode != "rejected")

    store = fb.SessionStore(Path(path), app, clock=lambda: now)
    if mode == "stop_migrating":
        import win32crypt
        protect = win32crypt.CryptProtectData

        def interrupt(data, *args):
            if b"beta" in data:
                os._exit(34)
            return protect(data, *args)

        win32crypt.CryptProtectData = interrupt
    if mode == "stop_confirming":
        store.finish = lambda *args: os._exit(33)
    bot = fb.TravelBot(owner, plan, store=store, timeout=.1, reply_timeout=.1)
    result["state"] = await bot.handle(message(mid, text, owner, chat), reply)
    return result


def legacy(path):
    """模拟旧版实际建表、摘要和正文格式，包含两条有效会话和一条已过期会话。"""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"PRAGMA application_id={fs.APP_ID}")
        db.execute("PRAGMA user_version=1")
        db.execute("CREATE TABLE trips (scope BLOB PRIMARY KEY, updated REAL, turns TEXT)")
        db.execute("CREATE TABLE deliveries (mid BLOB UNIQUE, state TEXT)")
        for chat, updated in [("alpha", 95), ("beta", 96), ("expired", -1700)]:
            body = json.dumps(["迁移问题" + chat, "旧版行程"], ensure_ascii=False)
            db.execute("INSERT INTO trips VALUES (?,?,?)",
                       (fs._identity("demo", chat, "one"), updated, body))
        for state in ("unknown", "confirmed", "processing", "failed"):
            db.execute("INSERT INTO deliveries VALUES (?,?)",
                       (fs._identity("demo", "alpha", "one", state), state))


class OptInTests(unittest.TestCase):
    def test_migrate_only_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "langchain-travel-agent" / "feishu.sqlite3"
            with patch.dict(os.environ, {"LOCALAPPDATA": tmp}), patch.object(sys, "argv", [
                    "feishu_bot.py", "--migrate-sessions"]):
                with self.assertRaisesRegex(SystemExit, "未找到"):
                    runpy.run_path(str(ROOT / "feishu_bot.py"), run_name="__main__")
                self.assertFalse(path.exists())

    def test_missing_provider_blocks_persistence_only(self):
        settings = dict.fromkeys(fb.CONFIG, "synthetic")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.db"
            with (patch.object(fb, "make_channel") as channel,
                  patch.object(fb, "private_path", return_value=path)):
                with patch.dict(sys.modules, {"win32crypt": None}):
                    fb.live(settings)
                    self.assertIsNone(channel.call_args.args[1].store)
                    with self.assertRaisesRegex(SystemExit, "初始化失败"):
                        fb.live(settings, persist=True)
                channel.assert_called_once()
                self.assertFalse(path.exists())


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 当前用户 DPAPI")
class RestartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "session.db"

    def restart(self, mid, text, code=0, **options):
        payload = json.dumps(dict(path=str(self.path), mid=mid, text=text, **options))
        child = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve())],
            input=payload, cwd=ROOT, text=True, encoding="utf-8", capture_output=True,
            timeout=12, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(child.returncode, code, child.stderr)
        if not code:
            return json.loads(child.stdout)

    def test_restart_replay_and_new_id(self):
        first = self.restart("a", "成都两天")
        self.assertEqual(first["state"], "confirmed")
        duplicate = self.restart("a", "成都两天")
        self.assertNotEqual(first["pid"], duplicate["pid"])
        self.assertEqual((duplicate["state"], duplicate["plans"], duplicate["sent"]), ("duplicate", [], []))
        self.assertEqual(self.restart("b", "成都两天")["plans"], [["成都两天", "答-成都两天"]])
        for other in [dict(owner="two"), dict(chat="beta"), dict(app="other")]:
            self.assertEqual(self.restart("a", "成都两天", **other)["plans"], [[]])

    def test_v1_upgrade_and_independent_read(self):
        legacy(self.path)
        self.assertIn("迁移问题".encode(), self.path.read_bytes())
        self.assertEqual(self.restart("unknown", "重投")["state"], "duplicate")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(db.execute("SELECT updated, typeof(turns) FROM trips ORDER BY updated")
                             .fetchall(), [(95, "blob"), (96, "blob")])
            self.assertEqual(db.execute("SELECT state FROM deliveries ORDER BY rowid").fetchall(),
                             [("unknown",), ("confirmed",), ("processing",), ("failed",)])
        self.assertNotIn("迁移问题".encode(), self.path.read_bytes())
        self.assertFalse(Path(str(self.path) + "-journal").exists())
        self.assertEqual(self.restart("next", "新问题")["plans"], [["迁移问题alpha", "旧版行程"]])
        self.assertEqual(self.restart("other", "继续", chat="beta")["plans"], [["迁移问题beta", "旧版行程"]])
        self.assertEqual(self.restart("expired", "继续", chat="expired")["plans"], [[]])

    def test_crash_during_migration(self):
        legacy(self.path)
        self.restart("id", "追问", mode="stop_migrating", code=34)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
            self.assertEqual(db.execute("SELECT count(*) FROM trips WHERE typeof(turns)='text'").fetchone(),
                             (3,))
        self.assertEqual(self.restart("id", "追问")["plans"], [["迁移问题alpha", "旧版行程"]])

    def test_v2_ciphertext_and_scoped_recovery(self):
        self.restart("a", "密文测试成都")
        self.restart("b", "上海", chat="beta")
        for marker in ["密文测试成都", "答-密文测试成都", "上海"]:
            self.assertNotIn(marker.encode(), self.path.read_bytes())
        scope = fs._identity("demo", "alpha", "one")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE trips SET turns=(SELECT turns FROM trips WHERE scope<>?) WHERE scope=?",
                       (scope, scope))
        failed = self.restart("c", "追问")
        self.assertEqual((failed["state"], failed["sent"], failed["plans"]), ("unavailable", [], []))
        self.assertEqual(self.restart("reset", "/reset")["state"], "confirmed")
        self.assertEqual(self.restart("a", "重投")["state"], "duplicate")
        self.assertEqual(self.restart("c", "追问")["plans"], [[]])
        self.assertEqual(self.restart("d", "追问", chat="beta")["plans"], [["上海", "答-上海"]])

    def test_reset_and_expiry(self):
        self.restart("a", "成都")
        self.restart("b", "杭州", chat="beta")
        self.restart("c", "/reset", mode="rejected")
        self.assertEqual(self.restart("a", "成都")["state"], "duplicate")
        self.assertEqual(self.restart("d", "继续")["plans"], [[]])
        self.assertEqual(self.restart("e", "继续", chat="beta", now=1899)["plans"], [["杭州", "答-杭州"]])
        self.assertEqual(self.restart("f", "继续", now=1900)["plans"], [[]])

    def test_failure_and_crash_windows(self):
        self.restart("a", "成都")
        for mode, state in [("error", "failed"), ("timeout", "failed"),
                            ("unknown", "unknown"), ("rejected", "failed")]:
            self.assertEqual(self.restart(mode, "北京", mode=mode)["state"], state)
            self.assertEqual(self.restart(mode, "北京")["sent"], [])
        for mode, code in [("stop_planning", 31), ("stop_sending", 32), ("stop_confirming", 33)]:
            self.restart(mode, "北京", mode=mode, code=code)
            retry = self.restart(mode, "北京")
            self.assertEqual((retry["plans"], retry["sent"]), ([], []))
        self.assertEqual(self.restart("last", "追问")["plans"], [["成都", "答-成都"]])

    def test_storage_recovers_after_lock(self):
        self.restart("a", "成都")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN EXCLUSIVE")
            blocked = self.restart("b", "继续")
            self.assertEqual((blocked["state"], blocked["plans"], blocked["sent"]), ("unavailable", [], []))
        self.assertEqual(self.restart("b", "继续")["plans"], [["成都", "答-成都"]])


@unittest.skipUnless(sys.platform == "win32", "需要 Windows 当前用户 DPAPI")
class StoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "session.db"
        self.now = 100
        self.store = fb.SessionStore(self.path, "demo", clock=lambda: self.now)
        self.plan = AsyncMock(return_value="已确认的行程")
        self.reply = AsyncMock(return_value=Obj(success=True))
        self.bot = fb.TravelBot("one", self.plan, store=self.store)

    async def send(self, mid, text="成都"):
        return await self.bot.handle(message(mid, text), self.reply)

    def rows(self, sql):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql).fetchall()

    async def test_migration_failure_rolls_back_all_rows(self):
        import win32crypt
        legacy(self.path)
        before = self.path.read_bytes()
        protect = win32crypt.CryptProtectData
        calls = []

        def second_fails(*args):
            calls.append(1)
            if len(calls) == 2:
                raise OSError("synthetic-error")
            return protect(*args)

        with patch.object(win32crypt, "CryptProtectData", second_fails):
            self.assertEqual(await self.send("migrate"), "unavailable")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.path.read_bytes(), before)
        self.plan.assert_not_called()
        self.reply.assert_not_called()
        self.assertEqual(await self.send("migrate"), "confirmed")
        self.assertEqual(self.rows("PRAGMA user_version"), [(2,)])

    async def test_migration_readback_and_invalid_legacy_data(self):
        legacy(self.path)
        before = self.path.read_bytes()
        with patch("win32crypt.CryptUnprotectData", return_value=("", b"mismatch")):
            self.assertEqual(await self.send("a"), "unavailable")
        self.assertEqual(self.path.read_bytes(), before)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE trips SET turns='[1,2]' WHERE updated=96")
        before = self.path.read_bytes()
        with self.assertRaises(fs.StorageError):
            self.store.prepare()
        self.assertEqual(self.path.read_bytes(), before)

    async def test_preflight_migrates_without_a_new_message(self):
        legacy(self.path)
        self.store.prepare()
        self.assertEqual(self.rows("PRAGMA user_version"), [(2,)])
        self.assertEqual(self.rows("SELECT count(*) FROM deliveries"), [(4,)])
        self.assertNotIn("旧版行程".encode(), self.path.read_bytes())
        self.assertEqual(self.rows("PRAGMA integrity_check"), [("ok",)])

    async def test_offline_command_twice_and_bad_ciphertext(self):
        legacy(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE trips SET updated=? WHERE updated>0", (time.time(),))
        output = io.StringIO()

        def migrate():
            with patch.object(sys, "argv", ["feishu_bot.py", "--migrate-sessions"]):
                with patch.object(fs, "private_path", return_value=self.path), redirect_stdout(output):
                    runpy.run_path(str(ROOT / "feishu_bot.py"), run_name="__main__")

        migrate()
        before = self.path.read_bytes()
        migrate()
        self.assertIn("v2", output.getvalue())
        self.assertNotIn("旧版行程", output.getvalue())
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.rows("SELECT count(*) FROM trips"), [(2,)])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE trips SET turns=x'12'")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(SystemExit, "失败"):
            migrate()
        self.assertEqual(self.path.read_bytes(), before)

    async def test_migration_refuses_incomplete_schema_or_ignored_write(self):
        legacy(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER ignored BEFORE UPDATE ON trips BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(fs.StorageError):
            self.store.prepare()
        self.assertEqual(self.rows("PRAGMA user_version"), [(1,)])
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TRIGGER ignored")
            db.execute("DROP TABLE deliveries")
        with self.assertRaises(fs.StorageError):
            self.store.prepare()
        self.assertEqual(self.rows("PRAGMA user_version"), [(1,)])

    async def test_wal_legacy_database_is_left_alone(self):
        legacy(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        before = self.path.read_bytes()
        with self.assertRaises(fs.StorageError):
            self.store.prepare()
        self.assertEqual(self.path.read_bytes(), before)

    async def test_corrupt_ciphertext_and_restored_copy(self):
        await self.send("first")
        ciphertext = self.rows("SELECT turns FROM trips")[0][0]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE trips SET turns=?", (ciphertext[:20],))
        self.assertEqual(await self.send("second"), "unavailable")
        self.assertEqual(self.rows("SELECT turns FROM trips"), [(ciphertext[:20],)])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE trips SET turns=?", (ciphertext,))
        self.assertEqual(await self.send("second"), "confirmed")
        self.assertEqual(self.plan.await_args.args[0][0]["content"], "成都")

    async def test_current_user_flags_and_no_plaintext_fallback(self):
        import win32crypt
        with patch.object(win32crypt, "CryptProtectData", wraps=win32crypt.CryptProtectData) as seal:
            with patch.object(win32crypt, "CryptUnprotectData", wraps=win32crypt.CryptUnprotectData) as read:
                self.assertEqual(await self.send("first"), "confirmed")
                self.assertEqual(seal.call_args.args[-1], 1)
                self.assertEqual(read.call_args.args[-1], 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE trips SET turns=?", (json.dumps(["valid", "text"]),))
        self.assertEqual(await self.send("second"), "unavailable")
        self.assertEqual(self.reply.await_count, 1)
        with patch.object(sys, "platform", "unsupported"), self.assertRaises(dpapi.ProtectionError):
            self.store.prepare()

    async def test_unprotect_failure_is_recoverable(self):
        await self.send("first", "上一版成都")
        before = self.path.read_bytes()
        with patch("win32crypt.CryptUnprotectData", side_effect=OSError("synthetic-error")):
            with self.assertLogs(fb.log, "WARNING") as logs:
                self.assertEqual(await self.send("second"), "unavailable")
        self.assertNotIn("synthetic-error", str(logs.output))
        self.assertNotIn("上一版成都", str(logs.output))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.plan.await_count, 1)
        self.assertEqual(self.reply.await_count, 1)
        self.assertEqual(await self.send("second"), "confirmed")
        self.assertEqual(self.plan.await_args.args[0][0]["content"], "上一版成都")

    async def test_protect_failure_stops_before_send(self):
        await self.send("first")
        old = self.rows("SELECT * FROM trips")
        with patch("win32crypt.CryptProtectData", side_effect=OSError("synthetic-error")):
            self.assertEqual(await self.send("second", "不能保存的正文"), "unavailable")
        self.assertEqual(self.reply.await_count, 1)
        self.assertEqual(self.rows("SELECT * FROM trips"), old)
        self.assertEqual(self.rows("SELECT state FROM deliveries ORDER BY rowid"),
                         [("confirmed",), ("failed",)])
        self.assertEqual(await self.send("second"), "duplicate")
        self.assertNotIn("不能保存的正文".encode(), self.path.read_bytes())
        self.assertEqual(await self.send("next"), "confirmed")
        self.assertEqual(self.plan.await_args.args[0][0]["content"], "成都")

    async def test_default_permissions_and_location(self):
        await self.bot.handle(message("a", "成都", owner="two"), self.reply)
        group = message("a", "成都")
        group.chat_type = "group"
        await self.bot.handle(group, self.reply)
        self.assertFalse(self.path.exists())
        self.plan.assert_not_called()
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.path.parent)}):
            self.assertTrue(fb.private_path().is_relative_to(self.path.parent.resolve()))
            self.assertFalse(fb.private_path().exists())
        with patch.dict(os.environ, {"LOCALAPPDATA": str(ROOT)}):
            with self.assertRaises(fb.StorageError):
                fb.private_path()

    async def test_bound_and_reset_only_clear_body(self):
        self.plan.return_value = "文" * 4000
        for i in range(8):
            await self.send(str(i), f"问题{i}")
        self.assertIsInstance(self.rows("SELECT turns FROM trips")[0][0], bytes)
        await self.send("check", "再问")
        data = [t["content"] for t in self.plan.await_args.args[0]]
        self.assertEqual(len(data), 12)
        self.assertEqual(data[0], "问题2")
        self.assertEqual(data[-1], self.reply.await_args.args[1]["text"])
        await self.send("9", "清空行程")
        self.assertEqual(self.rows("SELECT * FROM trips"), [])
        self.assertEqual(self.rows("SELECT count(*) FROM deliveries"), [(10,)])
        self.assertNotIn("问题".encode(), self.path.read_bytes())

    async def test_not_saved_when_planning_or_delivery_fails(self):
        await self.send("first")
        before = self.rows("SELECT * FROM trips")
        self.now += 1
        self.plan.side_effect = RuntimeError("private")
        await self.send("failed", "失败的问题")
        self.plan.side_effect = None
        self.reply.side_effect = TimeoutError()
        await self.send("unknown", "不确定的问题")
        self.assertEqual(self.rows("SELECT * FROM trips"), before)
        self.assertEqual(self.rows("SELECT state FROM deliveries ORDER BY rowid"),
                         [("confirmed",), ("failed",), ("unknown",)])
        for marker in ["private", "失败的问题", "不确定的问题", "alpha", "first"]:
            self.assertNotIn(marker.encode(), self.path.read_bytes())

    async def test_atomic_commit_failure_does_not_repeat(self):
        await self.send("first")
        before = self.rows("SELECT * FROM trips")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER fault BEFORE INSERT ON trips BEGIN SELECT RAISE(ABORT,'x'); END")
        self.assertEqual(await self.send("second", "杭州"), "unavailable")
        self.assertEqual(self.rows("SELECT state FROM deliveries ORDER BY rowid"),
                         [("confirmed",), ("unknown",)])
        self.assertEqual(await self.send("second", "杭州"), "duplicate")
        self.assertEqual(self.reply.await_count, 2)
        self.assertEqual(self.rows("SELECT * FROM trips"), before)

    async def test_expire_and_reject_bad_data(self):
        await self.send("first")
        self.now += 1800
        await self.send("help", "/help")
        self.assertEqual(self.rows("SELECT * FROM trips"), [])
        await self.send("second")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE trips SET turns='[1,2]'")
        self.assertEqual(await self.send("third"), "unavailable")
        self.assertEqual(await self.send("reset", "/reset"), "confirmed")
        self.assertEqual(await self.send("third"), "confirmed")
        self.assertEqual(self.plan.await_args.args[0], [])

    async def test_unknown_schema_and_foreign_database_not_overwritten(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE unrelated (content TEXT)")
        for version in [0, 1, 9]:
            with closing(sqlite3.connect(self.path)) as db:
                db.execute(f"PRAGMA user_version={version}")
            before = self.path.read_bytes()
            self.assertEqual(await self.send("id"), "unavailable")
            self.assertEqual(self.path.read_bytes(), before)
        self.plan.assert_not_called()
        self.reply.assert_not_called()

    async def test_secret_like_content_and_internal_blocks_are_not_persisted(self):
        for i, text in enumerate(["api_key=private-marker", "Bearer private-marker",
                                  "<think>private-marker</think>", "工具执行失败：private-marker"]):
            await self.send(str(i), text)
        self.plan.return_value = "token=private-marker"
        await self.send("answer")
        self.assertNotIn(b"private-marker", self.path.read_bytes())
        self.assertEqual(self.rows("SELECT * FROM trips"), [])

    async def test_live_adapter_opt_in_without_starting_sdk(self):
        settings = dict.fromkeys(fb.CONFIG, "synthetic-key")
        settings["TRAVEL_FEISHU_OPEN_ID"] = "one"
        seen = []

        def make(env, bot):
            seen.append(bot)
            return Obj(start=lambda: None)

        with patch.object(fb, "make_channel", make), patch.object(fb, "private_path", return_value=self.path):
            fb.live(settings)
            fb.live(settings, persist=True)
        self.assertIsNone(seen[0].store)
        seen[1].planner = self.plan
        await seen[1].handle(message("a", "synthetic-key"), self.reply)
        self.plan.assert_not_called()
        self.assertNotIn(b"synthetic-key", self.path.read_bytes())
        self.assertEqual(await seen[1].handle(message("b", "成都"), self.reply), "confirmed")

    async def test_dedup_limit_and_stale_transition(self):
        with patch("feishu_store.LIMIT", 3):
            for n in range(4):
                await self.send(str(n))
        self.assertEqual(self.rows("SELECT count(*) FROM deliveries"), [(3,)])
        other = fb.TravelBot("one", self.plan, store=self.store)
        self.assertEqual(await other.handle(message("3", "新正文"), self.reply), "duplicate")
        self.assertEqual(await other.handle(message("0", "成都"), self.reply), "confirmed")
        token, _ = self.store.begin(("alpha", "one"), "pending", False)
        with self.assertRaises(fb.StorageError):
            self.store.finish(token, "confirmed")
        self.store.sending(token)
        with self.assertRaises(fb.StorageError):
            self.store.sending(token)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(replay(**json.load(sys.stdin)))))

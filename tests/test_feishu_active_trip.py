"""飞书行程回归：检查送给图的实际输入，不用预设的回答代替验证。"""
import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest.mock import patch

from langchain_core.messages import AIMessage

import feishu_bot as fb


FISH = "青瓦四七号烤鱼"
POT = "南窗八二号火锅"
FIRST = f"## 第一天：到站\n- 晚餐：{FISH}\n## 第二天：户外\n- 上午：公园散步"
EDIT = "第二天下雨了，改成室内活动，第一天的安排不要变。"
ASK = "第一天晚上你推荐的那家烤鱼店叫什么来着？"


class FakeGraph:
    def __init__(self):
        self.inputs = []
        self.answer = ""

    def invoke(self, values, *, context, config):
        self.inputs.append("\n".join(m.content for m in values["messages"]))
        return {"messages": [AIMessage(content=self.answer)]}


class ActiveTripTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.graph = FakeGraph()
        self.n = 0
        self.now = 0

        async def planner(history, question):
            return fb.plan(history, question, self.graph)

        self.bot = fb.TravelBot("demo", planner, clock=lambda: self.now)

    async def send(self, text, answer="已收到。", *, chat="a", receipt=True):
        self.n += 1
        msg = Obj(message_id=str(self.n), chat_id=chat, sender_id="demo",
                  chat_type="p2p", sender_is_bot=False, content=Obj(kind="text", text=text))
        self.graph.answer = answer
        sent = []

        async def reply(_, payload):
            sent.append(payload["text"])
            if receipt is None:
                await asyncio.Event().wait()
            return Obj(success=receipt)

        await self.bot.handle(msg, reply)
        if not text.startswith("/") and not isinstance(self.bot.planner, fb.ProcessPlanner):
            self.assertIn(text, self.graph.inputs[-1])
        return sent[0]

    async def test_direct_followup_and_short_edit_with_or_without_full(self):
        for mode in ("direct", "short", "full"):
            with self.subTest(mode=mode):
                await self.send("成都两天", FIRST, chat=mode)
                if mode != "direct":
                    brief = await self.send(EDIT, "第二天：博物馆", chat=mode)
                    self.assertIn("/full", brief)
                    self.assertNotIn(FISH, brief)
                    if mode == "full":
                        before = len(self.graph.inputs)
                        self.assertIn(FISH, await self.send("/full", chat=mode))
                        self.assertEqual(len(self.graph.inputs), before)
                await self.send(ASK, chat=mode)
                self.assertIn(FISH, self.graph.inputs[-1])
                if mode != "direct":
                    self.assertIn("博物馆", self.graph.inputs[-1])
                    self.assertNotIn("公园散步", self.graph.inputs[-1])
                    history = self.bot.sessions[(mode, "demo")][1]
                    self.assertEqual(history[-3]["content"], brief)

    async def test_repeated_edits_and_plain_answers_preserve_only_current_trip(self):
        await self.send("成都两天", FIRST)
        for place in ("博物馆", "科技馆", "美术馆"):
            await self.send(f"第二天改去{place}", f"第二天：{place}")
        await self.send(ASK, "就在酒店旁边。")
        self.assertIn(FISH, self.graph.inputs[-1])
        self.assertIn("美术馆", self.graph.inputs[-1])
        self.assertNotIn("科技馆", self.graph.inputs[-1])
        await self.send("那第一晚吃什么？", "在附近吃晚饭。")
        self.assertIn(FISH, self.graph.inputs[-1])
        await self.send("第一天晚餐换成火锅，第二天不变", f"第一天：晚餐去{POT}")
        await self.send("两天分别怎么安排？")
        current = self.graph.inputs[-1]
        self.assertIn(POT, current)
        self.assertIn("美术馆", current)
        self.assertNotIn(FISH, current)
        self.assertNotIn(FISH, await self.send("/full"))

    async def test_failed_or_missing_receipt_preserves_last_confirmed_plan(self):
        for receipt in (False, None):
            with self.subTest(receipt=receipt):
                chat = str(receipt)
                await self.send("成都两天", FIRST, chat=chat)
                await self.send(EDIT, "第二天：博物馆", chat=chat)
                self.bot.reply_timeout = .03 if receipt is None else 2
                await self.send("第一天晚餐改一下", f"第一天：晚餐去{POT}",
                                chat=chat, receipt=receipt)
                self.bot.reply_timeout = 2
                await self.send(ASK, chat=chat)
                self.assertIn(FISH, self.graph.inputs[-1])
                self.assertNotIn(POT, self.graph.inputs[-1])
                self.assertIn("博物馆", await self.send("/full", chat=chat))

    async def test_chat_isolation_reset_and_expiry(self):
        await self.send("成都两天", FIRST)
        await self.send(EDIT, "第二天：博物馆")
        await self.send("成都两天", FIRST.replace(FISH, POT), chat="b")
        self.assertNotIn(FISH, self.graph.inputs[-1])
        await self.send("/reset")
        await self.send(ASK)
        self.assertNotIn(FISH, self.graph.inputs[-1])
        self.assertNotIn(POT, self.graph.inputs[-1])
        await self.send("第一天晚餐在哪？", chat="b")
        self.assertIn(POT, self.graph.inputs[-1])
        self.assertNotIn(FISH, self.graph.inputs[-1])
        self.now += 1801
        await self.send("第一天晚餐在哪？", chat="b")
        self.assertNotIn(POT, self.graph.inputs[-1])

    async def test_full_plan_survives_questions_and_history_rollover(self):
        first = await self.send("成都两天", FIRST)
        await self.send("第一天几点到？", "第一天：三点到。")
        self.assertEqual(first, await self.send("/full"))
        for n in range(7):
            await self.send(f"还有第{n + 1}个提示吗？", "请带好雨伞。")
        await self.send(ASK)
        self.assertIn("请带好雨伞", self.graph.inputs[-1])
        self.assertEqual(self.graph.inputs[-1].count(FISH), 1)
        self.assertIn("公园散步", self.graph.inputs[-1])
        self.assertEqual(len(self.bot.sessions[("a", "demo")][1]), fb.HISTORY)
        await self.send("改去杭州，整个行程重新规划", "第一天：西湖\n第二天：灵隐寺")
        await self.send("第二天去哪？")
        self.assertNotIn(FISH, self.graph.inputs[-1])
        self.assertIn("西湖", self.graph.inputs[-1])
        await self.send("改去上海玩三天", "先去外滩，再去豫园。")
        await self.send("怎么走？")
        self.assertNotIn("西湖", self.graph.inputs[-1])

    async def test_fact_questions_do_not_turn_into_edits(self):
        await self.send("成都两天", FIRST)
        await self.send(EDIT, "第二天：博物馆")
        full = await self.send("/full")
        for question, answer in (
            (ASK + "只说原来的店名，不要重新推荐。", FISH),
            (ASK + "别重新规划。", FISH),
            ("第一天会下雨吗？", "第一天：晴"),
            ("这两天天气怎么样？", "第一天：晴\n第二天：雨"),
            ("原来的安排是什么？", "未作调整。"),
        ):
            with self.subTest(question=question):
                self.assertEqual(await self.send(question, answer), answer)
                self.assertIn(FISH, self.graph.inputs[-1])
                self.assertEqual(await self.send("/full"), full)

    async def test_referencing_prior_changes_is_not_another_edit(self):
        for question, answer in (
            ("第一天坐地铁需要换乘吗？", "第一天：不用换乘"),
            ("你给我规划的第一天晚餐在哪里？", FISH),
            ("修改后的行程里第一天的店名？", FISH),
            ("第二天改去的博物馆在哪？", "第二天：在市中心"),
            ("第二天要换几次地铁？", "第二天：一次"),
            ("这两天一晚的行程，第一天几点到？", "第一天：下午三点"),
        ):
            with self.subTest(question=question):
                await self.send("成都两天", FIRST, chat=question)
                await self.send(EDIT, "第二天：博物馆", chat=question)
                original = await self.send("/full", chat=question)
                self.assertEqual(await self.send(question, answer, chat=question), answer)
                self.assertEqual(await self.send("/full", chat=question), original)

    async def test_explicit_edit_keeps_other_days_and_new_multi_night_trip_replaces_all(self):
        await self.send("成都两天", FIRST)
        brief = await self.send("第二天改去博物馆，其他天不变", "第二天：博物馆")
        self.assertIn("/full", brief)
        self.assertIn(FISH, await self.send("/full"))
        await self.send("杭州三天两晚", "第一天：西湖\n第二天：灵隐寺\n第三天：返程")
        await self.send("第一天怎么去？")
        self.assertIn("西湖", self.graph.inputs[-1])
        self.assertNotIn(FISH, self.graph.inputs[-1])

    async def test_first_evening_and_shortening_the_trip(self):
        await self.send("成都两天", FIRST)
        await self.send("第一晚换成火锅", f"第一天：晚餐去{POT}")
        updated = await self.send("/full")
        self.assertNotIn(FISH, updated)
        self.assertIn(POT, updated)
        self.assertIn("公园散步", updated)
        await self.send("把行程改成一天", "第一天：博物馆")
        await self.send("现在有哪些活动？")
        self.assertNotIn(POT, self.graph.inputs[-1])
        self.assertNotIn("公园散步", self.graph.inputs[-1])
        self.assertEqual(await self.send("/full"), "第一天：博物馆")

    async def test_new_destination_replaces_trip_without_change_keyword(self):
        await self.send("成都两天", FIRST)
        await self.send(EDIT, "第二天：博物馆")
        latest = await self.send("杭州三天", "第一天：西湖\n第二天：灵隐寺\n第三天：返程")
        self.assertEqual(await self.send("/full"), latest)
        await self.send("第一晚住哪里比较好？")
        self.assertNotIn(FISH, self.graph.inputs[-1])
        self.assertIn("西湖", self.graph.inputs[-1])

    async def test_late_plan_cannot_replace_the_current_trip(self):
        await self.send("成都两天", FIRST)
        await self.send(EDIT, "第二天：博物馆")
        confirmed = await self.send("/full")
        finished = asyncio.Event()

        async def late(history, question):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                finished.set()
                return f"第一天：晚餐去{POT}"

        msg = Obj(message_id="late", chat_id="a", sender_id="demo", chat_type="p2p",
                  sender_is_bot=False, content=Obj(kind="text", text="第一天改吃火锅"))

        async def reply(_, payload):
            self.assertIn("超时", payload["text"])
            return Obj(success=True)

        with patch.object(self.bot, "planner", late), patch.object(self.bot, "timeout", .03):
            self.assertEqual(await self.bot.handle(msg, reply), "failed")
            await asyncio.wait_for(finished.wait(), 2)
        self.assertEqual(await self.send("/full"), confirmed)
        await self.send(ASK)
        self.assertIn(FISH, self.graph.inputs[-1])
        self.assertNotIn(POT, self.graph.inputs[-1])

    async def test_process_planner_receives_the_current_trip(self):
        worker = """
from feishu_bot import serve_worker
def offline(history, question, report):
    if not history:
        return '第一天：青瓦四七号烤鱼\\n第二天：公园'
    if '室内' in question:
        return '第二天：博物馆'
    return history[-1]['content']
serve_worker(offline)
"""
        with patch.object(fb, "_WORKER_CODE", worker):
            planner = fb.ProcessPlanner({})
            self.addCleanup(planner.close)
            self.bot = fb.TravelBot("demo", planner, timeout=5)
            await self.send("成都两天")
            self.assertIn("/full", await self.send(EDIT))
            view = await self.send(ASK)
            self.assertIn(FISH, view)
            self.assertIn("博物馆", view)
            self.assertNotIn("公园", view)
            self.assertNotIn("/full", view)

    @unittest.skipUnless(sys.platform == "win32", "Windows 私聊存储")
    async def test_persistence_keeps_short_answer_but_not_hidden_state(self):
        with TemporaryDirectory() as tmp:
            store = fb.SessionStore(Path(tmp) / "demo.sqlite3", "demo", clock=lambda: self.now)
            self.bot.store = store
            await self.send("成都两天", FIRST)
            brief = await self.send(EDIT, "第二天：博物馆")
            await self.send(ASK, "未能确认。", receipt=False)
            self.assertIn(FISH, self.graph.inputs[-1])
            _, history = store.begin(("a", "demo"), "read", False)
            self.assertEqual(history[-1]["content"], brief)
            self.bot = fb.TravelBot("demo", self.bot.planner, store=store)
            self.assertIn("没有可展开", await self.send("/full"))
            await self.send(ASK)
            self.assertNotIn(FISH, self.graph.inputs[-1])

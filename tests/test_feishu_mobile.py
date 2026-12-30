"""飞书手机阅读测试，使用合成行程，不连接外部服务。"""
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from feishu_bot import TravelBot


FIRST = """# 成都两天
**天气参考**：晴
---
## 第一天：抵达
- **下午三点** 到东站，逛东郊记忆
## 第二天：户外
- 上午：武侯祠
- 下午：杜甫草堂"""
EDIT = """# 成都两日游
**天气参考**：多云
**调整说明**：第二天改为室内
## 第一天：抵达
改写了原来安排，去了别的景点
## 第二天：室内
- **上午**：成都博物馆
- **下午**：四川博物院
**小贴士**：若不想跑两处，只选成都博物馆即可。"""
CHANGE = "第二天下雨了，改成室内活动，第一天的安排不要变。"


class PhoneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0
        self.plan = AsyncMock(return_value=FIRST)
        self.reply = AsyncMock(return_value=Obj(success=True))
        self.bot = TravelBot("one", self.plan, clock=lambda: self.now)
        self.n = 0

    async def send(self, text, chat="a"):
        self.n += 1
        msg = Obj(message_id=str(self.n), chat_id=chat, sender_id="one",
                  chat_type="p2p", sender_is_bot=False, content=Obj(kind="text", text=text))
        await self.bot.handle(msg, self.reply)
        return self.reply.await_args.args[1]["text"]

    async def test_plain_first_then_change_and_full(self):
        first = await self.send("成都两天")
        for mark in ("##", "**", "---", "- "):
            self.assertNotIn(mark, first)
        self.assertIn("东郊记忆", first)
        self.plan.return_value = EDIT
        brief = await self.send(CHANGE)
        self.assertIn("成都博物馆", brief)
        self.assertIn("四川博物院", brief)
        self.assertIn("/full", brief)
        for word in ("天气参考", "改写", "东郊记忆", "武侯祠"):
            self.assertNotIn(word, brief)
        full = await self.send("/full")
        self.assertIn("东郊记忆", full)
        self.assertIn("成都博物馆", full)
        self.assertNotIn("武侯祠", full)
        self.assertNotIn("改写", full)
        self.assertEqual(self.plan.await_count, 2)
        self.assertEqual(self.bot.sessions[("a", "one")][1][-1]["content"], brief)

    async def test_receipt_isolation_reset_expiry(self):
        first = await self.send("成都两天")
        self.plan.return_value = EDIT
        for success in (False, None):
            self.reply.return_value = Obj(success=success)
            await self.send(CHANGE)
            self.reply.return_value = Obj(success=True)
            self.assertEqual(await self.send("完整行程"), first)
        await self.send(CHANGE)
        self.assertNotIn("成都博物馆", await self.send("/full", "b"))
        self.assertIn("成都博物馆", await self.send("/full"))
        await self.send("/reset")
        self.assertNotIn("成都博物馆", await self.send("/full"))
        await self.send("成都两天")
        await self.send(CHANGE)
        self.now += 1801
        self.assertNotIn("成都博物馆", await self.send("/full"))

    async def test_private_input_never_reaches_memory_planner(self):
        self.bot = TravelBot("one", self.plan, sensitive=["opaque-example-value"])
        for text in ("误粘贴 opaque-example-value", "密码：演示值"):
            self.assertIn("移除", await self.send(text))
        self.plan.assert_not_awaited()
        self.assertFalse(self.bot.sessions)

    async def test_first_failure(self):
        self.plan.side_effect = RuntimeError()
        self.assertNotIn("上一版", await self.send("成都两天"))



class FormatTests(unittest.TestCase):
    def test_days_and_multiple_changes(self):
        from feishu_mobile import mobile_reply, plain_text
        old = plain_text(FIRST)
        new = plain_text(EDIT)
        for q in ("第1天和第2天都改", "第二天不改", "整个行程重排", "那附近吃什么", "第三天改成博物馆"):
            self.assertEqual(mobile_reply(q, old, new), (new, new))
        for fallback in ("请补充日期。", new + "\n第二天：重复", "第三天：出城", new + "文"*3500):
            self.assertEqual(mobile_reply(CHANGE, old, fallback), (fallback, fallback))

    def test_global_and_cross_day_edits_never_freeze_other_days(self):
        from feishu_mobile import mobile_reply, plain_text
        old, new = plain_text(FIRST), plain_text(EDIT)
        for query in ("整个行程重新规划，第二天改室内", "第二天改室内，行程延长一天",
                      "把第二天的景点挪到第一天", "第二天改室内，其他天也重新安排"):
            with self.subTest(query=query):
                self.assertEqual(mobile_reply(query, old, new), (new, new))

    def test_overview_and_long_option(self):
        from feishu_mobile import mobile_reply, plain_text
        raw = "# Day 2: Rain\n- **上午**｜成都博物馆（" + "说明"*50 + "）\n"
        raw += "- **下午**｜四川博物院。\n" + "步行提示。"*30 + "若体力有限，只选成都博物馆。"
        brief, full = mobile_reply("第2天改室内，第1天不变", plain_text(FIRST), plain_text(raw))
        self.assertLess(len(brief), 240)
        self.assertIn("成都博物馆", brief)
        self.assertIn("四川博物院", brief)
        self.assertIn("只选成都博物馆", brief)
        self.assertNotIn("步行提示", brief)
        self.assertIn("步行提示", full)
        self.assertIn("东郊记忆", full)
        self.assertNotIn("武侯祠", full)

    def test_clean_links_lists_numbers(self):
        from feishu_mobile import plain_text
        self.assertEqual(plain_text("### **提醒**\n\n---\n- [地点](https://example.org)\n> 10-13℃"),
                         "提醒\n\n• 地点（https://example.org）\n10-13℃")
        self.assertEqual(plain_text("G1234\n\n* 午饭\n1. 下午\n2. 晚上"),
                         "G1234\n\n• 午饭\n1. 下午\n2. 晚上")

    def test_non_structured_and_single_long_line(self):
        from feishu_mobile import mobile_reply
        old = "第一天：公园\n第二天：看展"
        changes = "第二天：雨天\n" + "说明"*200
        brief, full = mobile_reply("第二天改成室内", old, changes)
        self.assertIn("…", brief)
        self.assertLess(len(brief), 300)
        self.assertIn(changes, full)
        self.assertEqual(mobile_reply(CHANGE, "", changes), (changes, changes))

    def test_day_inside_prose_is_not_a_heading(self):
        from feishu_mobile import mobile_reply
        old = "第一天：到站\n第二天：公园"
        text = "关于 Day 1，请先确认。\n第二天是否有车？"
        self.assertEqual(mobile_reply(CHANGE, old, text), (text, text))

    def test_repeated_change_and_large_detail(self):
        from feishu_mobile import mobile_reply, plain_text
        _, updated = mobile_reply(CHANGE, plain_text(FIRST), plain_text(EDIT))
        brief, full = mobile_reply("第一天改去熊猫基地", updated, "第一天：熊猫基地")
        self.assertIn("熊猫基地", brief)
        self.assertNotIn("东郊记忆", full)
        self.assertIn("四川博物院", full)
        self.assertNotIn("武侯祠", full)
        text = "第二天：" + "看展"*180
        self.assertLess(len(mobile_reply(CHANGE, updated, text)[0]), 300)

"""离线测试，不连飞书、模型和地图。"""
import asyncio
import subprocess
import sys
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
import feishu_bot as fb


def event(mid="1", text="成都两天", chat="alpha", sender="one"):
    return Obj(message_id=mid, chat_type="p2p", sender_is_bot=False, sender_id=sender,
               chat_id=chat, content=Obj(kind="text", text=text))


# 在真实的 Python 子进程内替换同步规划。所有输入均为测试合成数据。
WORKER_ENTRY = fb._WORKER_CODE
OFFLINE_SETUP = """
import os, sys, time
def offline(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo') or (
            event == 'open' and os.path.basename(str(args[0])) == '.env'):
        raise AssertionError('offline')
sys.addaudithook(offline)
import feishu_bot as fb
assert 'TRAVEL_FEISHU_APP_SECRET' not in os.environ
"""
FAKE_WORKER = OFFLINE_SETUP + """
def fake(history, question, report):
    if question == '阻塞':
        time.sleep(20)
        return '迟到结果'
    if question == '崩溃':
        os._exit(7)
    if question == '地图':
        raise fb.MapFailure('private')
    if question == '异常':
        raise RuntimeError('private')
    report(123, 36)
    return str(os.getpid()) + '/' + (history[0]['content'] if history else question)
fb.serve_worker(fake)
"""


class ProcessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(fb, "_WORKER_CODE", FAKE_WORKER))
        self.planner = fb.ProcessPlanner({"TRAVEL_FEISHU_APP_SECRET": "fake"})
        self.addCleanup(self.planner.close)
        self.bot = fb.TravelBot("one", self.planner, timeout=5)
        self.reply = AsyncMock(return_value=Obj(success=True))

    async def send(self, mid, text, chat="alpha"):
        await self.bot.handle(event(mid, text, chat), self.reply)
        return self.reply.await_args.args[1]["text"]

    async def test_timeout_reaps_before_reply_then_followup_uses_previous_trip(self):
        first = await self.send("1", "成都两天")
        child = self.planner.process
        self.assertEqual(first, f"{child.pid}/成都两天")
        self.assertEqual(await self.send("2", "第二天呢"), first)
        self.assertIs(self.planner.process, child)
        old = self.bot.sessions.copy()
        observed = []

        async def record(msg, payload):
            observed.append(child.poll())
            return Obj(success=True)

        self.reply.side_effect = record
        self.bot.timeout = .2
        response = await asyncio.wait_for(self.send("3", "阻塞"), 4)
        self.assertIn("超时", response)
        self.assertIsNotNone(observed[0])
        self.assertEqual(self.bot.sessions, old)
        self.bot.timeout = 5
        answer = await self.send("4", "继续")
        self.assertIsNot(self.planner.process, child)
        self.assertEqual(answer, f"{self.planner.process.pid}/成都两天")
        self.assertEqual(self.reply.await_count, 4)

    async def test_cancel_reaps_busy_worker(self):
        await self.send("1", "成都")
        child = self.planner.process
        task = asyncio.create_task(self.send("2", "阻塞"))
        await asyncio.sleep(.08)
        self.assertIn("忙", await self.send("3", "杭州", "beta"))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNotNone(child.poll())
        self.assertEqual(self.reply.await_count, 2)

    async def test_unconfirmed_exit_stops_admission(self):
        await self.send("1", "成都")
        child = self.planner.process
        self.bot.timeout = .15
        with patch.object(child, "wait", side_effect=subprocess.TimeoutExpired("fake", 2)):
            failed = await self.send("2", "阻塞")
        self.assertIn("暂停", failed)
        self.assertIn("暂停", await self.send("3", "继续"))
        self.assertIs(self.planner.process, child)
        self.assertEqual(len(self.bot.sessions[("alpha", "one")][1]), 2)
        self.assertIn("试试", await self.send("4", "/help"))

    async def test_timeout_in_startup_and_recovery(self):
        self.bot.timeout = .2
        with patch.object(fb, "_WORKER_CODE", "import time\ntime.sleep(20)"):
            self.assertIn("超时", await asyncio.wait_for(self.send("1", "成都"), 4))
        self.assertIsNone(self.planner.process)
        self.assertFalse(self.bot.sessions)
        self.bot.timeout = 5
        self.assertTrue((await self.send("2", "杭州")).endswith("/杭州"))

    async def test_large_request_and_reply_through_pipe(self):
        question = "第一天\n" + "🌊" * 950
        for i in range(8):
            answer = await self.send(str(i), question)
            self.assertEqual(answer, f"{self.planner.process.pid}/{question}")
        self.assertEqual(len(self.bot.sessions[("alpha", "one")][1]), 12)

    async def test_worker_entry_with_fake_graph_preserves_context(self):
        # 仅替换 Agent，实际运行进程入口、行程上下文和消息组装。
        setup = OFFLINE_SETUP + """
from types import SimpleNamespace
from langchain_core.messages import AIMessage
class FakeGraph:
    def invoke(self, values, context, config):
        text = '、'.join(context.cities) + context.days + '/' + str(len(values['messages']))
        return {'messages': [AIMessage(content=text)]}
sys.modules['agent'] = SimpleNamespace(agent=FakeGraph())
"""
        with patch.object(fb, "_WORKER_CODE", setup + WORKER_ENTRY):
            self.bot.timeout = 15
            self.assertEqual(await self.send("1", "成都两天"), "成都两天/1")
            self.assertEqual(await self.send("2", "第二天改室内"), "成都两天/3")
            self.assertEqual(await self.send("3", "杭州三天", "beta"), "杭州三天/1")

    async def test_failure_crash_and_recovery(self):
        with self.assertLogs("feishu_bot", level="INFO") as records:
            await self.send("1", "成都")
        self.assertIn("tokens=36", str(records.output))
        old = self.bot.sessions.copy()
        self.assertIn("地图", await self.send("2", "地图"))
        self.assertIn("保留", await self.send("3", "异常"))
        child = self.planner.process
        self.assertIn("保留", await self.send("4", "崩溃"))
        self.assertEqual(child.poll(), 7)
        self.assertEqual(self.bot.sessions, old)
        self.assertNotIn("private", str(self.reply.await_args_list))
        self.assertTrue((await self.send("5", "继续")).endswith("/成都"))
        child = self.planner.process
        self.planner.close()
        self.assertIsNotNone(child.poll())


class TripTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0
        self.plan = AsyncMock(return_value="成都旅行")
        self.reply = AsyncMock(return_value=Obj(success=True))
        self.bot = fb.TravelBot("one", self.plan, clock=lambda: self.now)

    async def send(self, *args, **kwargs):
        await self.bot.handle(event(*args, **kwargs), self.reply)

    async def test_permissions_and_input(self):
        for m in (event(sender="two"), event(text=" "), event(mid=""),
                  event(chat=""), event(sender="")):
            await self.bot.handle(m, self.reply)
        m = event()
        m.chat_type = "group"
        await self.bot.handle(m, self.reply)
        m = event()
        m.sender_is_bot = True
        await self.bot.handle(m, self.reply)
        m = event()
        m.content.kind = "image"
        await self.bot.handle(m, self.reply)
        self.reply.assert_not_called()
        for mid, text in enumerate(["帮助", "字"*1001, "/reset"]):
            await self.send(str(mid), text)
        self.plan.assert_not_called()
        self.assertEqual(self.reply.await_count, 3)
        self.assertRaises(ValueError, fb.TravelBot, "", self.plan)
        with self.assertRaises(SystemExit):
            fb.live({})

    async def test_history_bound_reset_expiry_duplicate(self):
        await self.send()
        await self.send()
        self.assertEqual(self.plan.await_count, 1)
        await self.send("2", "改成室内")
        self.assertEqual(self.plan.await_args.args[0][1]["content"], "成都旅行")
        await self.send("3", chat="beta")
        self.assertFalse(self.plan.await_args.args[0])
        await self.send("4", "/reset")
        await self.send("5")
        self.assertFalse(self.plan.await_args.args[0])
        for i in range(6, 17):
            await self.send(str(i))
        self.assertEqual(len(self.plan.await_args.args[0]), 12)
        self.now += 1801
        await self.send("17")
        self.assertFalse(self.plan.await_args.args[0])

    async def test_failures(self):
        self.plan.side_effect = [RuntimeError("secret"), asyncio.TimeoutError(), "", "OK", "OK"]
        await self.send()
        self.assertNotIn("secret", str(self.reply.await_args))
        await self.send("2")
        self.assertIn("超时", str(self.reply.await_args))
        await self.send("3")
        self.reply.return_value.success = False
        await self.send("4")
        self.reply.side_effect = TimeoutError()
        await self.send("5")
        self.assertFalse(self.bot.sessions)

    async def test_timeout_and_limit(self):
        self.bot.timeout = .01

        async def slow(*args):
            await asyncio.sleep(1)
        self.plan.side_effect = slow
        await self.send()
        self.assertIn("超时", str(self.reply.await_args))
        self.assertFalse(self.bot.sessions)

    async def test_history_contains_the_delivered_excerpt(self):
        self.plan.return_value = "文"*4000
        await self.send("2")
        sent = self.reply.await_args.args[1]["text"]
        self.assertLessEqual(len(sent), 3500)
        self.assertTrue(sent.startswith("文"*3450))
        self.assertIn("已截取", sent)
        await self.send("3", "再说一次")
        self.assertEqual(self.plan.await_args.args[0][-1]["content"], sent)

    async def test_followup_waits_for_receipt_without_blocking_other_chat(self):
        waiting, release = asyncio.Event(), asyncio.Event()

        async def reply(msg, payload):
            if msg.chat_id == "alpha" and msg.message_id == "1":
                waiting.set()
                await release.wait()
            return Obj(success=True)

        self.reply.side_effect = reply
        first = asyncio.create_task(self.send())
        await asyncio.wait_for(waiting.wait(), 2)
        second = asyncio.create_task(self.send("2", "第二天改成室内"))
        try:
            await asyncio.wait_for(self.send("1", "杭州三天", chat="beta"), 2)
            await asyncio.wait_for(self.send("1"), 2)  # 在途重投不等回执
        finally:
            release.set()
            await asyncio.gather(first, second)
        inputs = {call.args[1]: call.args[0] for call in self.plan.await_args_list}
        self.assertEqual(self.plan.await_count, 3)
        self.assertEqual(inputs["杭州三天"], [])
        self.assertEqual([m["content"] for m in inputs["第二天改成室内"]], ["成都两天", "成都旅行"])

    async def test_missing_receipt_does_not_stall_or_replace_previous_turn(self):
        await self.send()
        self.bot.reply_timeout = .02

        async def stalled(*args):
            await asyncio.Event().wait()
        self.reply.side_effect = stalled
        await asyncio.wait_for(self.send("2", "改去北京"), .5)
        self.bot.reply_timeout = 2
        self.reply.side_effect = None
        self.reply.return_value.success = False
        await self.send("3", "改去杭州")
        self.reply.return_value.success = True
        await self.send("3", "改去杭州")
        await self.send("4", "第二天呢")
        self.assertEqual(self.plan.await_count, 4)
        self.assertEqual([m["content"] for m in self.plan.await_args.args[0]], ["成都两天", "成都旅行"])

    async def test_map_error_and_incomplete_model_response_preserve_trip(self):
        await self.send()
        graph = Mock()

        async def planner(history, text):
            return fb.plan(history, text, graph)
        self.bot.planner = planner
        old = self.bot.sessions[("alpha", "one")]
        self.now = 12
        for i, messages in enumerate([
            [ToolMessage(content="工具执行失败：private", tool_call_id="t", name="maps_weather"),
             AIMessage(content="晴天")],
            [ToolMessage(content="private", status="error", tool_call_id="t"),
             AIMessage(content="晴天")],
            [ToolMessage(content='{"error":"城市注入失败"}', tool_call_id="t"),
             AIMessage(content="晴天")],
            [ToolMessage(content=[{"type": "text", "text": "工具执行失败：private"}],
                         tool_call_id="t"), AIMessage(content="晴天")],
            [AIMessage(content="晴天", response_metadata={"finish_reason": "length"})],
        ], 2):
            graph.invoke.return_value = {"messages": messages}
            await self.send(str(i), "改去杭州")
            payload = self.reply.await_args.args[1]["text"]
            self.assertNotIn("private", payload)
            self.assertNotIn("晴天", payload)
            self.assertIn("保留", payload)
            self.assertEqual(self.bot.sessions[("alpha", "one")], old)
        graph.invoke.return_value = {"messages": [
            ToolMessage(content='{"city":"成都"}', tool_call_id="t"), AIMessage(content="可以看展")]}
        await self.send("7", "第二天呢")
        self.assertEqual(graph.invoke.call_args.kwargs["context"].cities, ("成都",))
        self.assertEqual(self.reply.await_args.args[1]["text"], "可以看展")

    async def test_restart_has_no_history_or_duplicate_memory(self):
        await self.send()
        self.bot = fb.TravelBot("one", self.plan)
        await self.send()
        self.assertEqual(self.plan.await_count, 2)
        self.assertEqual(self.plan.await_args.args[0], [])

    async def test_late_positive_receipt_is_not_committed(self):
        await self.send()
        self.bot.reply_timeout = .02
        finished = asyncio.Event()

        async def late(*args):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                finished.set()
                return Obj(success=True)
        self.reply.side_effect = late
        await self.send("2", "改成杭州")
        await asyncio.wait_for(finished.wait(), 2)
        self.reply.side_effect = None
        self.bot.reply_timeout = 2
        await self.send("3", "第二天呢")
        self.assertEqual(self.plan.await_args.args[0][0]["content"], "成都两天")
        self.assertEqual(len(self.plan.await_args.args[0]), 2)

    def test_usage_logs_only_counts_from_this_turn(self):
        graph = Mock()

        def answer(tokens):
            return AIMessage(content="private", usage_metadata={
                "input_tokens": tokens, "output_tokens": 3, "total_tokens": tokens + 3})
        graph.invoke.return_value = {"messages": [
            answer(100), HumanMessage(content="private"), answer(20),
            ToolMessage(content="{}", tool_call_id="a"), answer(10)]}
        with self.assertLogs("feishu_bot", level="INFO") as logs:
            fb.plan([], "private", graph)
        self.assertIn("tokens=36", str(logs.output))
        self.assertNotIn("private", str(logs.output))
        graph.invoke.return_value = {"messages": [answer(20), AIMessage(content="private")]}
        with self.assertLogs("feishu_bot", level="INFO") as logs:
            fb.plan([], "private", graph)
        self.assertIn("tokens=unknown", str(logs.output))

    async def test_planner_returning_after_cancellation_is_not_sent(self):
        self.bot.timeout = .02

        async def late(*args):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "迟到的行程"
        self.plan.side_effect = late
        await self.send()
        self.assertIn("超时", self.reply.await_args.args[1]["text"])
        self.assertFalse(self.bot.sessions)

    def test_only_answer(self):
        graph = Mock()
        final = AIMessage(content='第二天看展。' + chr(96)*3 + 'json\n{"days":[]}\n' + chr(96)*3,
                          additional_kwargs={"reasoning_content": "secret"})
        graph.invoke.return_value = {"messages": [final]}
        history = [{"role": "user", "content": "成都两天"}, {"role": "assistant", "content": "去公园"}]
        self.assertEqual(fb.plan(history, "改成室内", graph), "第二天看展。")
        self.assertEqual(len(graph.invoke.call_args.args[0]["messages"]), 3)
        self.assertIn("成都", "".join(graph.invoke.call_args.kwargs["context"].cities))
        for m in [HumanMessage(content="bad"), AIMessage(content="<think>secret</think>")]:
            graph.invoke.return_value = {"messages": [m]}
            with self.assertRaises(ValueError):
                fb.plan([], "成都", graph)

    async def test_internal_output_does_not_become_next_answer(self):
        await self.send()
        graph = Mock()

        async def planner(history, text):
            return fb.plan(history, text, graph)

        self.bot.planner = planner
        raw = '{"days":[{"name":"private"}]}'
        fence = chr(96) * 3
        block = f"{fence}json\n{raw}\n{fence}"
        for i, text in enumerate([raw, "工具执行失败：private", "行程\n" + block + "\n" + block,
                                  "行程\n" + raw, "private</think>正文"], 2):
            with self.subTest(i=i):
                graph.invoke.return_value = {"messages": [AIMessage(content=text)]}
                await self.send(str(i), "换个地方")
                self.assertNotIn("private", self.reply.await_args.args[1]["text"])
                self.assertEqual(len(self.bot.sessions[("alpha", "one")][1]), 2)

    async def test_channel(self):
        try:
            from lark_channel.channel.types import Conversation, Identity, TextContent, InboundMessage
        except ModuleNotFoundError as exc:
            if exc.name == "lark_channel":
                self.skipTest("未安装飞书可选依赖")
            raise
        channel = fb.make_channel(dict.fromkeys(fb.CONFIG, "fake"), self.bot)
        from lark_channel import SendResult
        channel.sender.send = AsyncMock(return_value=SendResult(success=True, message_id='om_accepted'))
        msg = InboundMessage(id="om_fake", create_time=0, sender=Identity(open_id="one"),
                             conversation=Conversation("oc_test", "p2p"), content=TextContent(text="成都两天"))
        handler, = channel._handlers["message"]
        with self.assertLogs(fb.log, "INFO") as logs:
            await handler(msg)
            await handler(msg)
        summary = " ".join(logs.output)
        self.assertIn("action=plan result=confirmed", summary)
        self.assertIn("result=duplicate", summary)
        self.assertIn("elapsed_ms=", summary)
        for private in ("成都", "oc_test", "om_fake", "om_accepted"):
            self.assertNotIn(private, summary)
        channel.sender.send.assert_awaited_once()
        call = channel.sender.send.await_args
        self.assertEqual(call.kwargs["receive_id"], "oc_test")
        self.assertEqual(call.kwargs["reply_to"], "om_fake")
        self.assertEqual(call.args[0].text, "成都旅行")
        self.assertEqual(channel.config.policy.group_policy, 'disabled')
        self.assertEqual(self.bot.sessions[('oc_test', 'one')][1][-1]['content'], '成都旅行')

    async def test_demo(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), patch.object(fb.subprocess, "Popen") as start:
            await fb.demo()
        start.assert_not_called()
        _, first, brief, full, reset = buf.getvalue().split("模拟回复")
        self.assertIn("成都两天", first)
        self.assertIn("公园", first)
        self.assertIn("第一天沿用上一版", brief)
        self.assertIn("/full", brief)
        self.assertNotIn("到站", brief)
        self.assertIn("到站", full)
        self.assertIn("博物馆", full)
        self.assertNotIn("公园", full)
        self.assertIn("清空", reset)

    def test_worker_protocol_with_offline_agent(self):
        import io
        import json

        graph = Mock()
        graph.invoke.side_effect = [
            {"messages": [AIMessage(content="本地回答")]},
            fb.MapFailure("private"), RuntimeError("private"),
        ]
        stream = io.BytesIO((json.dumps([[], "成都两天"]) + "\n").encode() * 3)
        out = io.BytesIO()
        with patch.dict(sys.modules, {"agent": Obj(agent=graph)}), \
                patch.object(sys, "stdin", Obj(buffer=stream)), patch.object(sys, "stdout", Obj(buffer=out)):
            fb.serve_worker(fb._worker_plan)
        data = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["status"] for r in data], ["ok", "map", "failed"])
        self.assertEqual(data[0]["answer"], "本地回答")
        self.assertNotIn("private", str(data))

    async def test_live_wiring_without_network(self):
        seen = []

        def make(env, bot):
            def start():
                asyncio.run(bot.handle(event(), self.reply))
                seen.append(bot.planner.process)
                raise RuntimeError("模拟通道关闭")
            return Obj(start=start)

        with patch.object(fb, "_WORKER_CODE", FAKE_WORKER), patch.object(fb, "make_channel", make):
            with self.assertRaisesRegex(RuntimeError, "模拟通道关闭"):
                await asyncio.to_thread(fb.live, dict.fromkeys(fb.CONFIG, "one"))
        self.assertIsNotNone(seen[0].poll())
        self.assertEqual(self.reply.await_args.args[1]["text"], f"{seen[0].pid}/成都两天")

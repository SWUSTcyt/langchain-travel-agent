"""飞书单人试用入口。默认离线，只有 --live 会连接服务。"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakValueDictionary

from feishu_dpapi import ProtectionError
from feishu_mobile import MORE, mobile_reply, next_itinerary, plain_text
from feishu_store import HISTORY, LIMIT, TTL, VERSION, SessionStore, StorageError, private_path

log = logging.getLogger(__name__)
CONFIG = ("TRAVEL_FEISHU_APP_ID", "TRAVEL_FEISHU_APP_SECRET",
          "TRAVEL_FEISHU_OPEN_ID", "DASHSCOPE_API_KEY", "AMAP_MCP_URL")

# 单个规范的行程 JSON 由 finalize_turn 剥离。正文还有内部片段时整条拒发。
_INTERNAL_OUTPUT = re.compile(
    r'</?(?:think|details)|工具执行失败|`{3}|\{\s*"|^\s*\[\s*["{]', re.IGNORECASE
)


_PRIVATE_TEXT = re.compile(
    r"\bBearer\s+\S+|\bsk-[\w-]{8,}|(?:api[_-]?key|token|secret|password|密钥|密码|amap_mcp_url)"
    r"""["']?\s*[:=：]\s*\S+|https?://mcp\.""", re.IGNORECASE,
)


_COMMANDS = {
    "/full": "full", "完整行程": "full", "查看完整行程": "full",
    "/help": "help", "帮助": "help", "/reset": "reset", "清空行程": "reset",
}


class PlannerBusy(Exception):
    """上一份同步规划仍在执行。"""


class PlannerStopped(Exception):
    """无法确认旧任务已退出时停止创建新进程。"""


class MapFailure(Exception):
    """工具已明确报告失败，不能以模型正文替代查询结果。"""


def _failed_text(body):
    # 兼容 tools.py 的失败文本和中间件的错误对象。
    body = body.strip()
    if not body or body.startswith("工具执行失败"):
        return True
    if body.startswith("{"):
        try:
            return bool(json.loads(body).get("error"))
        except json.JSONDecodeError:
            return True
    return False


def _tool_failed(message):
    if message.status == "error":
        return True
    if isinstance(message.content, str):
        return _failed_text(message.content)
    texts = [item if isinstance(item, str) else item.get("text")
             for item in message.content if isinstance(item, (str, dict))]
    return not texts or any(not isinstance(t, str) or _failed_text(t) for t in texts)


def _log_usage(elapsed, tokens):
    log.info("规划返回 elapsed_ms=%d tokens=%s", elapsed, tokens)


def plan(history, question, graph, report=_log_usage):
    """沿用网页的城市、天数和上下轮规则，只取最后一条正式回答。"""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from itinerary import finalize_turn
    from middleware import trip_state_from_texts
    from turn_context import session_user_texts, build_model_messages, visible_answer

    trip = trip_state_from_texts(session_user_texts(history, question))
    messages = build_model_messages(history, question)
    started = time.monotonic()
    state = graph.invoke({"messages": messages}, config={"recursion_limit": 40}, context=trip)
    # 排除上一轮 AI 回答。只记模型明确返回的用量，不把缺报当成零。
    turn = []
    for message in reversed(state["messages"]):
        if isinstance(message, HumanMessage):
            break
        turn.append(message)
    usage = [(m.usage_metadata or {}).get("total_tokens") for m in turn if isinstance(m, AIMessage)]
    tokens = sum(usage) if usage and all(isinstance(n, int) for n in usage) else "unknown"
    report(int((time.monotonic() - started) * 1000), tokens)
    if any(isinstance(m, ToolMessage) and _tool_failed(m) for m in turn):
        raise MapFailure
    last = turn[0] if turn else None
    if (not isinstance(last, AIMessage) or last.tool_calls or last.invalid_tool_calls
            or last.response_metadata.get("finish_reason") not in (None, "stop")
            or not isinstance(last.content, str)):
        raise ValueError("未获得最终文本")
    answer = visible_answer(last.content)
    display, _, _ = finalize_turn(answer, [])
    if not display.strip() or _INTERNAL_OUTPUT.search(display):
        raise ValueError("没有可回复的正文")
    return display.strip()


def serve_worker(planner):
    """子进程只收问答，标准输出专用于逐行 JSON。第三方输出不转发。"""
    output = sys.stdout.buffer
    sys.stdout = sys.stderr
    for line in sys.stdin.buffer:
        result = {}

        def report(elapsed, tokens):
            result.update(elapsed=elapsed, tokens=tokens)

        try:
            history, question = json.loads(line)
            answer = planner(history, question, report)
            result.update(status="ok", answer=answer)
        except MapFailure:
            result["status"] = "map"
        except Exception:
            result["status"] = "failed"
        output.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")
        output.flush()


def _worker_plan(history, question, report):
    # 首次请求才加载依赖。初始化和地图预热也计入本轮时限。
    from agent import agent
    return plan(history, question, agent, report)


_WORKER_CODE = "from feishu_bot import serve_worker, _worker_plan\nserve_worker(_worker_plan)"


class ProcessPlanner:
    """单人试用只留一个子进程。主进程的辅助线程仅负责管道收发。"""

    def __init__(self, env):
        # Windows 初始化网络库需要 SystemRoot。飞书凭据只留在收发进程。
        system_keys = ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP", "USERPROFILE",
                       "HOME", "LANG", "LOCALAPPDATA", "APPDATA", "SYSTEMDRIVE")
        self._env = {k: os.environ[k] for k in system_keys if k in os.environ}
        for key in ("DASHSCOPE_API_KEY", "DASHSCOPE_BASE_URL", "AMAP_MCP_URL",
                    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
            if key in env:
                self._env[key] = env[key]
        self._env["PYTHON_DOTENV_DISABLED"] = "1"
        self._lock = threading.Lock()
        self.process = None
        self._closed = False
        self._busy = False

    def _start(self):
        with self._lock:
            if self._closed:
                raise PlannerStopped
            if self.process is not None and self.process.poll() is not None:
                self._reap()
            if self.process is None:
                self.process = subprocess.Popen(
                    [sys.executable, "-B", "-X", "utf8", "-c", _WORKER_CODE],
                    cwd=Path(__file__).resolve().parent, env=self._env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            return self.process

    def _reap(self):
        # 仅操作本实例持有的进程句柄。未确认退出则保留句柄并停止接单。
        child = self.process
        if child is None:
            return
        try:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._closed = True
            log.error("规划进程未确认退出，暂停接单。")
            raise PlannerStopped from exc
        child.stdin.close()
        child.stdout.close()
        self.process = None

    def close(self):
        with self._lock:
            self._closed = True
            self._reap()

    @staticmethod
    def _exchange(child, history, question):
        data = json.dumps([history, question], ensure_ascii=False).encode("utf-8")
        child.stdin.write(data + b"\n")
        child.stdin.flush()
        return json.loads(child.stdout.readline())

    async def run(self, history, question, timeout):
        if self._busy:
            raise PlannerBusy
        self._busy = True
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            child = self._start()
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(self._exchange, child, history, question),
                    timeout=deadline - loop.time(),
                )
                if loop.time() >= deadline:
                    raise asyncio.TimeoutError
            except (Exception, asyncio.CancelledError):
                # 子进程退出会关闭管道，唤醒正在等待结果的读线程。
                with self._lock:
                    self._reap()
                raise
            if "elapsed" in result:
                _log_usage(result["elapsed"], result["tokens"])
            if result["status"] == "map":
                raise MapFailure
            if result["status"] != "ok":
                raise RuntimeError("规划失败")
            return result["answer"]
        finally:
            self._busy = False


@dataclass(frozen=True)
class ActiveTrip:
    """同一会话只保留一份已送达的当前行程，最近的回信用来核对历史。"""
    confirmed_at: float
    last_reply: str
    itinerary: str


def planning_history(history, itinerary):
    """仅替换本轮规划所用的副本，保持入库和手机实际收到的回答一致。"""
    if not history or not itinerary or history[-1]["content"] == itinerary:
        return history
    last = history[-1]
    context = "【当前行程】\n" + itinerary
    if not last["content"].endswith(MORE):
        # 追问店名后可能还会问「离它多远」，普通回答仍需保留。
        context = last["content"] + "\n\n" + context
    return [*history[:-1], {**last, "content": context}]


class TravelBot:
    """仅保存最近六轮，历史从成功送达后才生效。SDK 按会话串行投递。"""

    def __init__(self, owner, planner, clock=time.monotonic, timeout=90, reply_timeout=15,
                 *, store=None, sensitive=()):
        if not owner or not owner.strip():
            raise ValueError("需要指定试用者")
        self.owner, self.planner = owner, planner
        self.clock, self.timeout = clock, timeout
        self.reply_timeout = reply_timeout
        self.store = store
        self._sensitive = tuple(value for value in sensitive if value)
        self.seen = OrderedDict()
        # /full 和下一轮规划读同一版行程。手机聊天记录仍只保存实际发出的文字。
        self.active_trips: dict[tuple[str, str], ActiveTrip] = {}
        self.sessions = {}
        self._locks = WeakValueDictionary()
        self._cancelled = set()

    def _discard(self, task):
        self._cancelled.discard(task)
        if not task.cancelled():
            task.exception()  # 迟到异常也要回收，不记录第三方异常正文。

    async def _bounded(self, operation, seconds):
        # wait_for 在协程吞掉取消时可能返回迟到结果。超时后不再接受结果。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        task = asyncio.ensure_future(operation)
        try:
            done, _ = await asyncio.wait([task], timeout=seconds)
            if not done or loop.time() >= deadline:
                raise asyncio.TimeoutError
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self._cancelled.add(task)
            task.add_done_callback(self._discard)
            task.cancel()
            raise
        return task.result()

    async def handle(self, msg, reply):
        if (msg.chat_type != "p2p" or msg.sender_is_bot or msg.sender_id != self.owner
                or not msg.chat_id or not msg.message_id or msg.content.kind != "text"):
            return
        text = msg.content.text.strip()
        if not text:
            return
        key = (msg.chat_id, msg.sender_id)
        mid = (key, msg.message_id)
        if mid in self.seen:
            return "duplicate"
        self.seen[mid] = None
        if len(self.seen) > LIMIT:
            self.seen.popitem(last=False)
        # 去重先于排队。同一聊天把读取、规划、回执和提交放进一个临界区。
        async with self._locks.setdefault(key, asyncio.Lock()):
            try:
                return await self._turn(key, text, msg, reply)
            except (StorageError, ProtectionError) as exc:
                # 下次投递重新查库。已进入发送阶段的消息在库里始终有记录。
                self.seen.pop(mid, None)
                if isinstance(exc, ProtectionError):
                    log.warning("私聊正文保护失败，已停止本次处理。请检查原 Windows 用户配置和数据库。")
                else:
                    log.warning("本地记录暂不可用，未自动重试。")
                return "unavailable"

    def _private(self, text):
        return (_INTERNAL_OUTPUT.search(text) or _PRIVATE_TEXT.search(text)
                or any(value in text for value in self._sensitive))

    async def _turn(self, key, text, msg, reply):
        action = _COMMANDS.get(text, "plan")
        reset = action == "reset"
        now = self.clock()
        if self.store is not None:
            claimed = self.store.begin(key, msg.message_id, reset)
            if claimed is None:
                return "duplicate"
            token, history = claimed
            if any(self._private(m["content"]) for m in history):
                raise StorageError
        else:
            self.sessions = {k: v for k, v in self.sessions.items() if now - v[0] < TTL}
            history = self.sessions.get(key, (0, []))[1]
        self.active_trips = {k: v for k, v in self.active_trips.items()
                             if now - v.confirmed_at < TTL}
        last = history[-1]["content"] if history else ""
        active = self.active_trips.get(key)
        if reset or not history or (active and active.last_reply != last):
            self.active_trips.pop(key, None)
            active = None
        # 重启后若只恢复了短答，不能据此还原隐藏的详情。
        previous = active.itinerary if active else ("" if last.endswith(MORE) else last)
        save = False
        state = "confirmed"
        if reset:
            self.sessions.pop(key, None)
            answer = "已清空当前行程。"
        elif action == "full":
            answer = previous or "当前没有可展开的行程，请先发一条旅行需求。"
        elif action == "help":
            answer = "试试「成都两天，轻松一点」，再说「第二天改成室内」。发送 /full 看完整行程，/reset 开始新行程。"
        elif len(text) > 1000:
            state = "failed"
            answer = "请把需求缩短到 1000 字以内。"
        elif self._private(text):
            state = "failed"
            answer = "请移除凭据、代码块或内部信息后重新发送。"
        else:
            state = "failed"
            try:
                inputs = planning_history(history, previous)
                if isinstance(self.planner, ProcessPlanner):
                    # 进程规划器要等到子进程回收后才能回复超时。
                    answer = await self.planner.run(inputs, text, self.timeout)
                else:
                    answer = await self._bounded(self.planner(inputs, text), self.timeout)
                if not isinstance(answer, str) or not answer.strip():
                    raise ValueError("空结果")
                if self._private(answer):
                    raise ValueError("不保存敏感内容")
                answer = plain_text(answer)
                if not answer or self._private(answer):
                    raise ValueError("没有可发送的正文")
                if len(answer) > 3500:
                    answer = answer[:3450] + "\n（内容较长，已截取。可指定某一天继续问。）"
                answer, detail = mobile_reply(text, previous, answer)
                save = True
                state = "confirmed"
            except PlannerBusy:
                log.info("规划繁忙，未提交新任务。")
                answer = "规划器仍在忙，本次未排队。请稍后重新发送。"
            except PlannerStopped:
                answer = "规划服务已暂停，请先检查后台进程。上一版行程保留。"
            except MapFailure:
                log.warning("地图工具未取得有效结果。")
                answer = "本次地图信息未能核实。上一版行程保留，请稍后重试。"
            except asyncio.TimeoutError:
                log.warning("规划等待超时。")
                answer = "规划超时，上一版行程保留。请稍后重发。"
            except Exception:
                log.warning("规划失败，未记录消息正文。")
                answer = "这次没能生成行程，上一版行程保留。请稍后重试。"
        if not history and state == "failed":
            answer = answer.replace("上一版行程保留。", "").replace("上一版行程保留，", "")
        turns = None
        if save:
            turns = (history + [{"role": "user", "content": text},
                                {"role": "assistant", "content": answer}])[-HISTORY:]
        if self.store is not None:
            ciphertext = self.store.sending(token, turns)
        try:
            receipt = await self._bounded(reply(msg, {"text": answer}), self.reply_timeout)
            success = receipt.success
        except Exception:
            success = None
        if success is not True and success is not False:
            log.warning("飞书回执未确认，未写入新行程。")
            return "unknown"
        if success is False:
            log.warning("飞书发送失败，未写入新行程。")
            state = "failed"
        if self.store is not None:
            self.store.finish(token, state, ciphertext)
        elif turns and success:
            self.sessions[key] = (self.clock(), turns)
        if turns and success:
            itinerary = next_itinerary(text, previous, answer, detail)
            if itinerary:
                self.active_trips[key] = ActiveTrip(self.clock(), answer, itinerary)
            else:
                self.active_trips.pop(key, None)
        return state


def make_channel(settings, bot):
    import lark_channel as lark

    inbound = lark.InboundConfig(expand_merge_forward=False, fetch_interactive_card=False,
                                 include_raw=False, reaction_notifications="off")
    inbound.name_cache.enabled = False
    channel = lark.FeishuChannel(
        app_id=settings["TRAVEL_FEISHU_APP_ID"],
        app_secret=settings["TRAVEL_FEISHU_APP_SECRET"],
        policy=lark.PolicyConfig(dm_policy="allowlist", allow_from=[bot.owner],
                                 group_policy="disabled", sender_identity_fields=["open_id"]),
        log_level=lark.LogLevel.ERROR, inbound=inbound,
        safety=lark.SafetyConfig(
            text_batch=lark.TextBatchConfig(delay_ms=0, long_delay_ms=0, max_messages=1),
            chat_queue=lark.ChatQueueConfig(enabled=True, merge_while_busy=False)),
    )

    async def on_message(msg):
        started = time.monotonic()
        result = await bot.handle(msg, channel.reply)
        if result is None:
            return
        # 只记录固定类别与处理状态，不记录问答、身份或消息编号。
        action = _COMMANDS.get(msg.content.text.strip(), "plan")
        log.info("action=%s result=%s elapsed_ms=%d", action, result,
                 int((time.monotonic() - started) * 1000))

    channel.on("message", on_message)
    return channel


def live(env, *, persist=False):
    missing = [name for name in CONFIG if not env.get(name, "").strip()]
    if missing:
        raise SystemExit("缺少配置：" + "、".join(missing))
    planner = ProcessPlanner(env)
    try:
        store = None
        if persist:
            try:
                store = SessionStore(private_path(), env["TRAVEL_FEISHU_APP_ID"])
                store.prepare()
            except (StorageError, ProtectionError):
                raise SystemExit("私聊库初始化失败，请检查 Windows 用户、pywin32 和数据库。") from None
        sensitive = (env[k] for k in ("TRAVEL_FEISHU_APP_SECRET", "DASHSCOPE_API_KEY", "AMAP_MCP_URL"))
        bot = TravelBot(env["TRAVEL_FEISHU_OPEN_ID"].strip(), planner, store=store, sensitive=sensitive)
        make_channel(env, bot).start()
    finally:
        planner.close()


async def demo():
    from types import SimpleNamespace as NS
    from langchain_core.messages import AIMessage

    class Example:
        def invoke(self, values, *, context, config):
            title = "、".join(context.cities) + (context.days or "")
            if len(values["messages"]) > 1:
                text = "## 第二天（改为室内）\n- 上午：博物馆\n- 下午：室内喝茶"
            else:
                text = f"# {title}\n## 第一天：到站休息\n## 第二天：公园散步"
            return {"messages": [AIMessage(content=text)]}

    async def planner(history, question):
        return plan(history, question, Example())

    async def reply(msg, payload):
        print("模拟回复", payload["text"])
        return NS(success=True)

    bot = TravelBot("demo", planner)
    for mid, text in [("1", "成都两天"), ("1", "成都两天"),
                      ("2", "第二天改为室内，第一天不变"), ("3", "/full"), ("4", "/reset")]:
        await bot.handle(NS(sender_id="demo", chat_type="p2p", sender_is_bot=False,
                            chat_id="example", message_id=mid, content=NS(kind="text", text=text)), reply)


def migrate_sessions():
    """仅离线处理当前用户的已有库。会话摘要已含应用身份，无需读取飞书配置。"""
    try:
        path = private_path()
        if not path.is_file():
            raise SystemExit("未找到已有私聊库，未创建文件。")
        SessionStore(path, app="").prepare(verify_existing=True)
    except (StorageError, ProtectionError, OSError):
        raise SystemExit("私聊库升级或校验失败，请检查原 Windows 用户、pywin32 和数据库。") from None
    print(f"私聊库 v{VERSION} 校验通过，已按过期规则清理。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="旅游助手 · 飞书私聊", allow_abbrev=False)
    parser.add_argument("--live", action="store_true", help="连接飞书并使用真实模型")
    parser.add_argument("--persist", action="store_true", help="启用 Windows 当前用户加密的 SQLite 私聊记录")
    parser.add_argument("--migrate-sessions", action="store_true", help="仅离线升级并校验已有私聊库")
    args = parser.parse_args()
    if args.migrate_sessions:
        if args.live or args.persist:
            parser.error("离线升级必须单独使用")
        migrate_sessions()
    elif args.live:
        log.setLevel(logging.INFO)
        log.addHandler(logging.StreamHandler())
        from dotenv import load_dotenv
        load_dotenv()
        live(os.environ, persist=args.persist)
    elif args.persist:
        parser.error("离线示例不保存私聊记录，请单独运行离线测试")
    else:
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        asyncio.run(demo())

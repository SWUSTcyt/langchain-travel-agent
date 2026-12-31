"""离线对照。项目中间件组装输入，记录模型收到的消息，固定行程和回执。"""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["LANGSMITH_TRACING"] = os.environ["LANGCHAIN_TRACING_V2"] = "false"

from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

import feishu_bot as fb
import middleware as mw
from turn_context import TripState

START = "成都两天，带爸妈一起，尽量少走路，第一天下午三点到成都东站。"
CHANGE = "第二天下雨了，改成室内活动，第一天的安排不要变。"
ASK = "第一天晚上你推荐的那家烤鱼店叫什么来着？"
A, B = "青瓦四七号烤鱼", "南窗八二号烤鱼"


class Recorder(BaseChatModel):
    """只记录虚构场景中的入参。没有模型服务或地图工具。"""
    calls: list = Field(default_factory=list)
    output: str = ""

    @property
    def _llm_type(self):
        return "offline-recorder"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls.append([(m.type, m.content) for m in messages])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.output))])


async def run_case(name, edit, expand):
    model = Recorder()
    graph = create_agent(model=model, tools=[], context_schema=TripState, middleware=[
        mw.pin_cities_and_adcodes, mw.inject_budget_status, mw.ensure_single_system_first,
        mw.track_tool_budget, mw.enforce_city_on_tools, mw.pin_query_from_messages,
        mw.cost_guard, mw.fix_tool_calls_in_aimessage, mw.strip_unasked_cities,
    ])

    async def planner(history, question):
        return fb.plan(history, question, graph)

    bot = fb.TravelBot("demo", planner)
    replies = []

    async def reply(msg, payload):
        replies.append(payload["text"])
        return SimpleNamespace(success=True)

    async def send(text, output=""):
        model.output = output
        msg = SimpleNamespace(sender_id="demo", chat_id="example", chat_type="p2p",
                              message_id=str(len(replies) + 1), sender_is_bot=False,
                              content=SimpleNamespace(kind="text", text=text))
        status = await bot.handle(msg, reply)
        assert status == "confirmed"
        return replies[-1]

    first = await send(START, f"## 第一天：到成都\n- 下午：入住休息\n- 晚餐：{name}，可以选不辣的汤底。"
                              "\n## 第二天：户外\n- 上午：浣花溪散步\n- 下午：喝茶")
    assert name in first
    if edit:
        short = await send(CHANGE, "## 第二天（改成室内）\n- 上午：去博物馆\n- 下午：在商场喝茶")
        assert name not in short and "第一天沿用上一版" in short and "/full" in short
    if expand:
        full = await send("/full")
        assert name in full and "博物馆" in full
    await send(ASK, "本轮只记录输入。")
    messages = model.calls[-1]
    body = "\n".join(text for _, text in messages)
    assert len(model.calls) == (3 if edit else 2)
    if edit:
        assert "博物馆" in body and "浣花溪" not in body
    status = (name in body and (B if name == A else A) not in body)
    print(f"{name} 改第二天={edit} 展开={expand} 正确店名={status} "
          f"调用次数={len(model.calls)} 末轮消息正文字符数={sum(len(t) for _, t in messages)}")
    return messages, status


async def main():
    direct, short, full, other = [
        await run_case(*case) for case in (
            (A, False, False), (A, True, False), (A, True, True), (B, True, True)
        )
    ]
    print("展开前后输入相同", short[0] == full[0], "换店后输入不同", full[0] != other[0])
    assert all(result[1] for result in (direct, short, full, other))
    assert short[0] == full[0] and full[0] != other[0]


if __name__ == "__main__":
    asyncio.run(main())

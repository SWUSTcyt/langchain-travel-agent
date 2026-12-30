"""飞书纯文本展示。仅在能定位单日修改时折叠，不额外调用模型。"""
from __future__ import annotations

import re


_NUMBER = r"(?:10|[1-9一二两三四五六七八九十])"
_DAY = re.compile(rf"第\s*({_NUMBER})\s*[天日]|\bDay\s*({_NUMBER})(?!\d)", re.I)
_TITLE = re.compile(r"^(?:[【📅🗓️•\s]+|\d+[.、]\s*)?" + "(?:" + _DAY.pattern + ")" +
                    r"(?=\s|[：:（(·｜|，,、—】\-]|$)", re.I)
MORE = "发送 /full 查看完整行程"
_CHANGE = re.compile(r"换|改|调整|取消|重新|变成|替换|增加|删|挪|下雨")
_KEEP = re.compile(r"不[要用必需]?(?:再)?[改动变换]|保持|照旧|原样|沿用|不做调整|维持")


# 涉及整体重排或增减天数时，不能擅自锁定其余日期。
_WHOLE_TRIP = re.compile(
    r"全程|整(?:个|趟|段|体)(?:的)?(?:行程|旅程|路线|旅行|重排|调整)|"
    r"(?:其他|其它|剩下|其余|所有|每)(?:的)?(?:几|[一二两三四五六七八九十\d]+)?天(?:也|都|全部|一起)|"
    r"延长|缩短|重排|全部重|(?:增[加添]?|加|多|减少?|少|删[除去]?|改为|改成|变为|变成)\s*[一二两三四五六七八九十\d]+天"
)


def plain_text(raw: str) -> str:
    """将行程中常见的 Markdown 转成适合飞书文本消息的段落。"""
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if re.fullmatch(r"[-_*]{3,}", line):
            line = ""
        heading = re.match(r"^#{1,6}\s*", line)
        if heading:
            line = line[heading.end():].rstrip("# ").strip()
            if lines and lines[-1]:
                lines.append("")
        line = re.sub(r"^>\s?", "", line)
        line = re.sub(r"^[-+*]\s+", "• ", line)
        line = re.sub(r"!?\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1（\2）", line)
        line = line.replace("**", "").replace("__", "").replace("`", "")
        line = re.sub(r"\*([^*\n]+)\*", r"\1", line)
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip()


def _number(match):
    value = (match[1] or match[2]).replace("两", "二")
    return int(value) if value.isdigit() else "零一二三四五六七八九十".index(value)


def _target(question):
    # 分清「第二天改室内，第一天不动」中的目标日和保留日。
    refs = list(_DAY.finditer(question))
    if not refs or not _CHANGE.search(question) or _WHOLE_TRIP.search(question):
        return None
    if len(refs) == 1:
        return None if _KEEP.search(question) else _number(refs[0])
    days = set()
    for i, ref in enumerate(refs):
        end = refs[i+1].start() if i+1 < len(refs) else len(question)
        clause = re.split(r"[，,。；;]", question[ref.end():end])[0]
        if not _KEEP.search(clause):
            days.add(_number(ref))
    return days.pop() if len(days) == 1 else None


def _sections(text):
    days = {}
    current = None
    for line in text.splitlines():
        match = _TITLE.match(line)
        if match:
            current = _number(match)
            if current in days:
                return {}
            days[current] = []
        if current is not None:
            days[current].append(line)
    return {day: "\n".join(lines).strip() for day, lines in days.items()}


def _short_day(section):
    if len(section) <= 210:
        return section
    # 先保留带时段的安排，再选轻松方案。只摘原句，不替模型增加事实。
    title, *lines = section.splitlines()
    if len(title) > 100:
        return section[:235].rstrip() + "…"
    schedule = []
    alternative = ""
    for line in lines:
        if re.search(r"只选|只去|二选一|不想跑|体力有限", line):
            alternative = next((s for s in re.split(r"(?<=[。！？])", line)
                                if re.search(r"只选|只去|二选一|不想跑|体力有限", s)), "")
        if not re.match(r"^[•\s\d.、]*(早上|早餐|上午|午饭|午餐|中午|下午|傍晚|晚餐|晚饭|晚上|\d{1,2}[:：]\d\d)", line):
            continue
        first = re.split(r"(?<=[。！？；])", line, maxsplit=1)[0]
        # 单独列出时段和地点，长括号说明留给完整版本。
        if len(first) > 42:
            first = re.sub(r"（[^（）]{14,}）", "", first)
        if len(first) > 66:
            # 优先停在自然分隔处。
            stop = max(first.rfind(mark, 8, 65) for mark in "，；（。")
            first = first[:stop if stop >= 8 else 65] + "…"
        schedule.append(first)
    if len(schedule) < 2:
        return section[:235].rstrip() + "…"
    parts = [title]
    for slot in schedule:
        if sum(map(len, parts)) + len(slot) > 235:
            break
        parts.append(slot)
    if alternative and len(alternative) <= 80 and alternative not in "\n".join(parts):
        parts.append(alternative)
    return "\n".join(parts)


def mobile_reply(question: str, previous: str, answer: str) -> tuple[str, str]:
    """返回手机正文和可按需查看的行程。歧义、非行程回答保留原文。"""
    day = _target(question) if previous else None
    if day is None:
        return answer, answer
    old, new = _sections(previous), _sections(answer)
    if (day not in old or day not in new or len(old) < 2
            or set(new) not in ({day}, set(old))):
        return answer, answer
    # 沿用已确认的其他天，即使模型顺手改写了它们。排除上一版的天气和开场白。
    old[day] = new[day]
    full = "\n\n".join(old.values())
    if len(full) > 3500:
        return answer, answer
    note = "其余天数沿用上一版"
    if len(old) == 2:
        kept = next(n for n in old if n != day)
        note = ("第一天" if kept == 1 else f"第{kept}天") + "沿用上一版"
    brief = f"{note}。\n\n{_short_day(new[day])}\n\n{MORE}"
    return brief, full

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""encode.py — 海马体的「提炼」：把几轮对话变成几条记忆胞体（lite 模型做，规则兜底）。

为什么不直接存原文：原文 history.db 已经存了。记忆要的是**一条一个信息、第三人称、
脱离上下文也看得懂**的句子 —— 「小明下周三考数学，挺紧张」，而不是「啊我下周三要考了烦死」。
这样检索时才能拼得起来，睡眠时才能合并成更抽象的认识（「小明是高三学生」）。
"""

from __future__ import annotations

import json
import re
import time

try:
    from history import importance_of as _importance_of
except Exception:  # pragma: no cover
    _importance_of = None


def importance_of(text: str) -> float:
    if _importance_of is not None:
        try:
            return float(_importance_of(text))
        except Exception:
            pass
    return 1.0


_TRANSIENT_TRADE_RE = re.compile(
    r"浮亏|浮盈|现价|买点|卖点|低开|高开|收盘位|止损位|涨停榜|跌停|"
    r"破[0-9一二三四五六七八九十]+日线|持有\d+只|总账.{0,4}[亏赚]|"
    r"(?:重仓|满仓|半仓|轻仓|空仓|仓位).{0,8}(?:[0-9一二三四五六七八九十百千万%％]+|成)"
)
_DURABLE_TRAIT_RE = re.compile(r"喜欢|习惯|性格|原则|风格|承诺|答应|打赌")
_COMPLETED_ACTION_RE = re.compile(
    r"建仓|开多|开空|开仓|平仓|止盈|止损|强平|爆仓|卖出|买入|买进|卖飞|成交|减仓|加仓|清仓|撤单|挂单成交|完成了|已执行|已发送"
)


def is_transient_snapshot(content: str) -> bool:
    """过滤实时仓位/浮亏/点位等瞬时交易快照，但已完成的动作是自传体事实，必须保留。"""
    text = (content or "").strip()
    if not text:
        return True
    if _COMPLETED_ACTION_RE.search(text):
        return False
    if not _TRANSIENT_TRADE_RE.search(text):
        return False
    # 纯性格/长期约定（且不带具体点位/盈亏数字）可以留
    if _DURABLE_TRAIT_RE.search(text) and not re.search(r"\d+(?:\.\d+)?[%％万块元点只]?|一万|几成|八成", text):
        return False
    return True


def _clock(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def extract_messages(turns: list[dict], open_loops: list[dict], self_name: str = "你",
                     owner_qq: str = "", recent_memories: list[dict] | None = None) -> list[dict]:
    lines = []
    for t in turns:
        who = t.get("name") or t.get("uid") or "?"
        tag = "（主人）" if owner_qq and str(t.get("uid")) == str(owner_qq) else ""
        lines.append(f"[{_clock(t['ts'])}] {who}{tag}(qq={t.get('uid')})：{str(t.get('q') or '')[:300]}")
        if t.get("a"):
            lines.append(f"[{_clock(t['ts'])}] {self_name}：{str(t['a'])[:300]}")
    loops = "\n".join(f"#{n['id']} {n['content']}" for n in open_loops) or "（无）"
    recent_block = "\n".join(f"#{n['id']} [{n.get('who') or '?'}] {n['content']}" for n in (recent_memories or [])) or "（无）"
    system = (
        f"你是「{self_name}」的海马体。下面是{self_name}刚经历的几段对话，"
        "把**值得长期记住**的东西提炼成记忆。\n"
        "规则：\n"
        "- 一条只写一个信息，第三人称、带上人名，脱离上下文也看得懂，30 字以内。\n"
        "- 值得记：个人信息、喜好厌恶、计划和约定、重要经历、关系变化、"
        f"别人对{self_name}的态度、{self_name}自己的感受和承诺，"
        f"以及{self_name}自己**已完成的动作**（建仓/平仓/止盈/止损/买卖成交/重要任务执行，who 填 self）。\n"
        "- 不值得记：寒暄、表情、纯玩梗、实时股价/涨跌/账户总资产/某次挂单或持仓数量与成本价/浮盈浮亏等"
        "瞬时行情/瞬时交易快照（以后查实时工具就行）、已经过时的事。"
        "注意区分：「现在浮亏多少/仓位几成」不值得记；「已经建仓/止盈平仓/卖出成交/完成了某事」值得记。"
        "没有就返回空数组。\n"
        "- importance 1~10（约定/生日/身份 ≥7，喜好 4~6，一般经历 2~4）；"
        f"valence 是{self_name}对这件事的感受 -1~1；arousal 是激动程度 0~1。\n"
        "- open=true 表示这件事**还没下文、以后值得追问**（明天面试、在等结果、生病了）。\n"
        "- who 填那个人的 qq；关于自己的填 self。\n"
        "- 下面「惦记中的事」如果在对话里有了下文，把编号放进 resolved。\n"
        "- 下面「已有相关记忆」如果被新消息推翻或已有更新状态（比如病情变化、换了工作、改了计划），"
        "把过时那条的编号放进 supersedes，新条只写最新状态。\n"
        "最多 4 条。只输出 JSON："
        '{"memories":[{"who":"123","content":"...","importance":5,"valence":0.2,'
        '"arousal":0.3,"open":false}],"resolved":[12],"supersedes":[34]}'
    )
    user = (
        "惦记中的事：\n" + loops
        + "\n\n已有相关记忆：\n" + recent_block
        + "\n\n对话：\n" + "\n".join(lines)
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _parse_id_list(raw: Any) -> list[int]:
    out: list[int] = []
    for x in raw or []:
        try:
            out.append(int(str(x).lstrip("#")))
        except (TypeError, ValueError):
            continue
    return out


def parse_extract_full(text: str) -> tuple[list[dict], list[int], list[int]]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return [], [], []
    try:
        obj = json.loads(m.group(0))
    except (ValueError, TypeError):
        return [], [], []
    out: list[dict] = []
    for it in (obj.get("memories") or [])[:4]:
        if not isinstance(it, dict):
            continue
        content = str(it.get("content") or "").strip()
        if not content or is_transient_snapshot(content):
            continue
        try:
            out.append({
                "who": str(it.get("who") or "").strip(),
                "content": content[:120],
                "importance": float(it.get("importance", 3) or 3),
                "valence": float(it.get("valence", 0) or 0),
                "arousal": float(it.get("arousal", 0) or 0),
                "open": bool(it.get("open", False)),
            })
        except (TypeError, ValueError):
            continue
    resolved = _parse_id_list(obj.get("resolved"))
    supersedes = _parse_id_list(obj.get("supersedes"))
    return out, resolved, supersedes


def parse_extract(text: str) -> tuple[list[dict], list[int]]:
    mems, resolved, _superseded = parse_extract_full(text)
    return mems, resolved


def rule_extract(turns: list[dict], threshold: float = 6.0) -> list[dict]:
    """LLM 挂了的兜底：只把「看起来重要」的原话记下来（数字/约定/承诺）。"""
    out: list[dict] = []
    for t in turns:
        q = str(t.get("q") or "").strip()
        imp = importance_of(q)
        if q and imp >= threshold:
            name = t.get("name") or t.get("uid") or "有人"
            out.append({"who": str(t.get("uid") or ""), "content": f"{name}说：{q[:80]}",
                        "importance": imp, "valence": 0.0, "arousal": 0.2, "open": False})
    return out[:4]


def consolidate_messages(who_name: str, items: list[str], self_name: str = "你",
                         existing_semantics: list[dict] | None = None) -> list[dict]:
    existing_block = "\n".join(
        f"#{s['id']} {s['content']}" for s in (existing_semantics or [])
    ) or "（无）"
    system = (
        f"你是「{self_name}」睡觉时整理记忆的大脑。下面是最近关于「{who_name}」的零散记忆，"
        "把它们归纳成 1~2 条更抽象、更持久的认识（这个人是什么样的、你们是什么关系、"
        "他在意什么）。不要重复单条事实，要的是规律和印象。每条 35 字以内。\n"
        "严格要求：\n"
        f"- 必须使用真实名字「{who_name}」和「{self_name}」，严禁使用「我」「你」「他」「她」「对方」等指代不明的代词。\n"
        "- 如果「已有长期认识」已经表达过类似意思，别重复造一条；只有发现新规律或变化时才输出，"
        "若旧认识已被补充或推翻，把旧条编号放进 supersedes。\n"
        '只输出 JSON：{"insights":[{"content":"...","importance":6,"valence":0.2}],"supersedes":[]}；'
        "没有实质新认识就返回空数组。"
    )
    user = (
        "已有长期认识：\n" + existing_block
        + "\n\n近期零散记忆：\n" + "\n".join(f"- {x}" for x in items[:20])
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def parse_consolidate_full(text: str) -> tuple[list[dict], list[int]]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return [], []
    try:
        obj = json.loads(m.group(0))
    except (ValueError, TypeError):
        return [], []
    out: list[dict] = []
    for it in (obj.get("insights") or [])[:2]:
        if isinstance(it, dict):
            content = str(it.get("content") or "").strip()
            if not content or is_transient_snapshot(content):
                continue
            try:
                out.append({"content": content[:120],
                            "importance": float(it.get("importance", 6) or 6),
                            "valence": float(it.get("valence", 0) or 0)})
            except (TypeError, ValueError):
                continue
    return out, _parse_id_list(obj.get("supersedes"))


def parse_consolidate(text: str) -> list[dict]:
    insights, _sup = parse_consolidate_full(text)
    return insights


def format_ago(days: float) -> str:
    if days < 1:
        return "今天"
    if days < 2:
        return "昨天"
    if days < 30:
        return f"{int(days)}天前"
    if days < 365:
        return f"{int(days // 30)}个月前"
    return "很久以前"


def consolidate_self_messages(items: list[str], self_name: str = "你",
                              existing_semantics: list[dict] | None = None) -> list[dict]:
    """夜间把 self 的近期行为整理成 1~2 条长期自我行动总结（与 consolidate_messages 同格式）。"""
    existing_block = "\n".join(
        f"#{s['id']} {s['content']}" for s in (existing_semantics or [])
    ) or "（无）"
    system = (
        f"你是「{self_name}」睡觉时整理记忆的大脑。下面是{self_name}最近**确实做过**的行为记录"
        "（建仓/平仓/止盈/止损/买卖成交/任务执行等），把它们归纳成 1~2 条更抽象、更持久的自我行动总结"
        "（例如一段时间的交易习惯、常用策略、执行某些任务的方式）。不要重复单条事实，要的是规律。每条 35 字以内。\n"
        "严格要求：\n"
        f"- 必须用「{self_name}」作主语，严禁使用「我」「你」「他」「她」等指代不明的代词。\n"
        "- 只写已经发生过的动作，不要编造还没做的事；当前状态为空仓不代表之前没买过或没平仓。\n"
        "- 如果「已有长期总结」已经表达过类似意思，别重复造一条；只有发现新规律或变化时才输出，"
        "若旧总结已被补充或推翻，把旧条编号放进 supersedes。\n"
        '只输出 JSON：{"insights":[{"content":"...","importance":6,"valence":0.2}],"supersedes":[]}；'
        "没有实质新认识就返回空数组。"
    )
    user = (
        "已有长期总结：\n" + existing_block
        + "\n\n近期实际动作：\n" + "\n".join(f"- {x}" for x in items[:20])
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def rem_replay_messages(items: list[dict], self_name: str = "你") -> list[dict]:
    """REM 睡眠跨领域重放（Diekelmann & Born 2010）：抽取跨人物/跨场景高显著记忆，提炼跨领域关联顿悟。"""
    lines = [
        f"#{it['id']} [{it.get('kind') or 'episodic'}] {it['content']}"
        for it in items[:12]
    ]
    system = (
        f"你是「{self_name}」在 REM 快速眼动睡眠阶段的大脑。下面混合了最近不同群聊、不同人物"
        f"以及{self_name}自己的高显著记忆。\n"
        "任务：找出 0~1 条真正有价值的**跨领域/跨事件关联顿悟**（比如把某次交易结果、别人的观点与自己的习惯联系起来），"
        "40 字以内。没有实质跨领域关联就返回空数组，严禁硬凑。\n"
        "只输出 JSON："
        '{"insights":[{"content":"...","importance":7,"valence":0.1,"bridge_ids":[12,34]}]}'
    )
    user = "近期高显著记忆碎片：\n" + "\n".join(lines)
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def parse_rem_replay(text: str) -> list[dict]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return []
    try:
        obj = json.loads(m.group(0))
    except (ValueError, TypeError):
        return []
    out: list[dict] = []
    for it in (obj.get("insights") or [])[:2]:
        if not isinstance(it, dict):
            continue
        content = str(it.get("content") or "").strip()
        if not content or is_transient_snapshot(content):
            continue
        try:
            out.append({
                "content": content[:140],
                "importance": float(it.get("importance", 7) or 7),
                "valence": float(it.get("valence", 0) or 0),
                "bridge_ids": _parse_id_list(it.get("bridge_ids")),
            })
        except (TypeError, ValueError):
            continue
    return out


def recall_note(items: list[dict], self_name: str = "你",
                stream_items: list[str] | None = None,
                meta: dict[str, Any] | None = None) -> str:
    meta = dict(meta or {})
    needs_mem = bool(meta.get("needs_memory"))
    conf = str(meta.get("confidence") or "")
    tot_hints = list(meta.get("tot_hints") or [])

    if not items and not stream_items:
        if not needs_mem:
            return ""
        if tot_hints:
            hint_lines = [
                f"- {h['content']}（{format_ago(float(h.get('ago_days') or 0))}）"
                for h in tot_hints[:2]
            ]
            return (
                "（元记忆提示：关于这件事你脑子里印象比较模糊，只有一点隐约碎片：\n"
                + "\n".join(hint_lines)
                + "\n不确定准不准；如果涉及持仓、成交、金额或具体事实，先调工具核查，"
                  "查不到就坦诚说记不太清，绝不要硬编肯定结论。）"
            )
        return (
            "（元记忆提示：关于这件事你脑子里没想起确切记录。如果涉及持仓、成交、历史操作或具体数字，"
            "先调工具查历史记录核实；查不到就直接说记不清了，不要凭当前空仓或猜测编造肯定回答。）"
        )

    action_items = [it for it in items if it.get("kind") == "action"]
    chat_items = [it for it in items if it.get("kind") != "action"]
    blocks: list[str] = []
    if action_items:
        lines = [
            f"- {it['content']}（{format_ago(float(it.get('ago_days') or 0))}）"
            for it in action_items
        ]
        blocks.append(
            "（你近期实际执行过的动作记录（这是你确实做过的事；当前空仓不代表之前没买过或没平仓）：\n"
            + "\n".join(lines)
            + "\n）"
        )
    if chat_items or stream_items:
        lines = [
            f"- {it['content']}（{format_ago(float(it.get('ago_days') or 0))}）"
            for it in chat_items
        ]
        for s in (stream_items or [])[:2]:
            lines.append(f"- {s}（刚刚）")
        blocks.append(
            "（你脑子里浮现的、跟这句话有关的记忆（跨所有群和私聊共享，是你自己记得的事，不是当前窗口里刚说的）：\n"
            + "\n".join(lines)
            + "\n对得上就自然地顺口带出，对不上就当没想起；涉及时间、数字或旧计划的往事可能已过时，"
              "一律以对方最新说法或实时工具结果为准；别说「我的记忆里」「根据记录」，也别一次全抖出来。）"
        )
    if needs_mem and conf == "low" and not action_items and not stream_items:
        blocks.append(
            "（元记忆提示：上面浮现的线索匹配度较低，不确定就是对方问的那件事；"
            "如果涉及具体成交、持仓或过往细节，先调工具核实，没把握就坦诚说记不太清。）"
        )
    return "\n".join(blocks)

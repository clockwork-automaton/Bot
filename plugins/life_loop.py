"""插件：生活循环 —— 每天几个时段，自己找一件小事做。

不是定时发广告，而是把“过日子”拆成低风险动作，按配额做：

  · sign        换 QQ 个性签名（一句话，按时段/精力挑）
  · qzone_post  发一条纯文字说说（默认好友可见，每天最多 1 条）
  · qzone_like  给好友动态点赞（每天最多 2 条，跳过今天赞过的）
  · share       把一个 B 站热门 / 抖音热榜话题发到指定群（每天最多 1 条）

硬约束：静默时段不动、每个动作每日配额、群分享必须显式配置 `share_groups`；
`qzone_post` / `sign` 由机器人结合自身人设、当前状态与近期记忆自主生成，
仅在模型不可用时才回落到兜底短句。

config.json::

    "life_loop": {
      "enable": true,
      "interval": 300,
      "quiet_hours": [23, 7],
      "qzone_ugc_right": 4,
      "share_groups": [],
      "max_per_day": {"sign": 1, "qzone_post": 1, "qzone_like": 2, "share": 1},
      "slots": [
        {"name": "morning", "start": 8,  "end": 10, "actions": ["sign", "share"]},
        {"name": "noon",    "start": 11, "end": 14, "actions": ["qzone_like", "share"]},
        {"name": "evening", "start": 19, "end": 22, "actions": ["qzone_post", "sign"]}
      ]
    }

主人可发 `/生活` 立即手动触发一次，`/生活 sign` 指定动作（调试用）。
"""

from __future__ import annotations

import asyncio
import datetime
import json
import random
import re
import time

import bili
import douyin
from config import is_owner_actor

PLUGIN = {"name": "生活循环", "enable": True, "interval": 300}

# 插件刚加载/刚重载时先安静两分钟：否则重启正落在某个时段里，会立刻发一条。
_STARTED = time.time()

# 公开内容的最低自检：模板是安全的，但热榜标题是外部内容，过一道底线。
# 除了色情/未成年，还挡时政、军事、灾难、命案 —— 这些话题自动发到群里只会惹事，
# 让模型在聊天里自己判断，别由生活循环替它开这个口。
_UNSAFE = re.compile(
    r"裸|色情|成人|未成年|萝莉控|约炮|迷奸|强奸|性行为|"
    r"美舰|军舰|军演|导弹|战争|南海|台湾|台海|"
    r"主席|总统|政府|选举|政治|政变|制裁|"
    r"坠机|空难|地震|洪水|疫情|死亡|杀人|命案|枪击",
    re.I,
)

_SIGNS = {
    "清晨": ["早起的人先看到今天。", "今天也要好好吃饭。"],
    "上午": ["把今天过慢一点。", "先做一件小事，剩下的再说。"],
    "中午": ["饭点到了，别拿咖啡糊弄。", "吃饭比什么都重要。"],
    "下午": ["下午容易困，撑一会儿。", "晒会儿太阳再回来。"],
    "傍晚": ["天快黑了，今天也算过完了。", "收工，去吃饭。"],
    "深夜": ["夜深了，该睡了。", "再刷五分钟就睡。"],
    "凌晨": ["这个点还醒着的，都不容易。"],
}

_POSTS = {
    "tired": ["今天有点累，先安静一会儿。", "忙了一天，脑子有点转不动了。"],
    "sleepy": ["有点困，但还想再待一会儿。", "这个点还没睡，明天又要赖床了。"],
    "happy": ["今天还行，看到大家说话就觉得挺好。", "心情不错，随便说一句。"],
    "calm": ["没什么大事，记录一下今天。", "普通的一天，也挺好。"],
}


def _cfg(ctx) -> dict:
    return (ctx.cfg.get("life_loop") or {}) if isinstance(ctx.cfg, dict) else {}


def _ok(res) -> bool:
    return isinstance(res, dict) and (
        str(res.get("status")) == "ok" or res.get("retcode") == 0
    )


def _today() -> str:
    return datetime.date.today().isoformat()


def _hour() -> int:
    return datetime.datetime.now().hour


def _in_quiet(cfg: dict) -> bool:
    quiet = cfg.get("quiet_hours") or [23, 7]
    try:
        start, end = int(quiet[0]), int(quiet[1])
    except (TypeError, ValueError, IndexError):
        return False
    h = _hour()
    return (h >= start or h < end) if start > end else (start <= h < end)


def _current_slot(cfg: dict) -> dict | None:
    h = _hour()
    for slot in cfg.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        try:
            start, end = int(slot.get("start")), int(slot.get("end"))
        except (TypeError, ValueError):
            continue
        if (start <= h < end) if start < end else (h >= start or h < end):
            return slot
    return None


def _count(ctx, action: str) -> int:
    store = getattr(getattr(ctx.bot, "life", None), "profiles", None)
    if store is None:
        return 0
    try:
        return int(store.get_kv(f"loopcount:{_today()}:{action}") or 0)
    except ValueError:
        return 0


def _bump(ctx, action: str) -> int:
    n = _count(ctx, action) + 1
    store = getattr(getattr(ctx.bot, "life", None), "profiles", None)
    if store is not None:
        store.set_kv(f"loopcount:{_today()}:{action}", str(n))
    return n


def _cap_ok(ctx, cfg: dict, action: str) -> bool:
    caps = cfg.get("max_per_day") or {}
    try:
        cap = int(caps.get(action, 1))
    except (TypeError, ValueError):
        cap = 1
    return cap <= 0 or _count(ctx, action) < cap


def _liked_today(ctx) -> set[str]:
    store = getattr(getattr(ctx.bot, "life", None), "profiles", None)
    if store is None:
        return set()
    return {x for x in store.get_kv(f"loop:liked:{_today()}").split(",") if x}


def _mark_liked(ctx, tid: str) -> None:
    store = getattr(getattr(ctx.bot, "life", None), "profiles", None)
    if store is not None:
        liked = _liked_today(ctx)
        liked.add(tid)
        store.set_kv(f"loop:liked:{_today()}", ",".join(sorted(liked)))


def _recent_texts(ctx, kind: str) -> list[str]:
    store = getattr(getattr(ctx.bot, "life", None), "profiles", None)
    if store is None:
        return []
    raw = store.get_kv(f"loop:recent:{kind}") or ""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [str(x) for x in data if str(x).strip()]
    except (ValueError, TypeError):
        pass
    return []


def _remember_text(ctx, kind: str, text: str, limit: int = 5) -> None:
    store = getattr(getattr(ctx.bot, "life", None), "profiles", None)
    if store is None or not text:
        return
    items = [x for x in _recent_texts(ctx, kind) if x != text]
    items.append(text)
    store.set_kv(f"loop:recent:{kind}", json.dumps(items[-limit:], ensure_ascii=False))


def _strip_outer_quotes(text: str) -> str:
    s = text.strip()
    for left, right in (('"', '"'), ("'", "'"), ("“", "”"), ("「", "」"), ("『", "』")):
        if len(s) >= 2 and s.startswith(left) and s.endswith(right):
            s = s[1:-1].strip()
    return s


async def _generate_text(
    ctx,
    kind: str,
    instruction: str,
    fallback_pool: list[str],
    *,
    max_chars: int = 500,
    single_line: bool = False,
) -> str:
    bot = getattr(ctx, "bot", None)
    ask_llm = getattr(bot, "_ask_llm", None)
    sys_prompt_fn = getattr(bot, "_system_prompt_full", None)
    if callable(ask_llm) and callable(sys_prompt_fn):
        try:
            life = getattr(bot, "life", None)
            emotion = getattr(bot, "emotion", None)
            brain = getattr(bot, "brain", None)
            life_note = life.prompt() if life and hasattr(life, "prompt") else ""
            emotion_note = emotion.prompt() if emotion and hasattr(emotion, "prompt") else ""
            brain_note = brain.mood_note() if brain and hasattr(brain, "mood_note") else ""
            recent = _recent_texts(ctx, kind)
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

            prompt_parts = [f"现在是 {now_str}。{instruction}"]
            if brain_note:
                prompt_parts.append(f"你当下的内在状态：{brain_note}")
            if recent:
                prompt_parts.append(
                    "你最近发过的内容（不要重复这些内容或句式）：\n"
                    + "\n".join(f"- {item}" for item in recent)
                )
            prompt_parts.append(
                "完全按你自己的性格、当下心情和脑子里的真实想法来写，想发什么就发什么，"
                "不要公式化、不要像模板日报，直接输出正文，不要加引号或解释。"
            )
            sys_prompt = sys_prompt_fn(
                with_tools=False,
                with_emoji=False,
                life_note=life_note,
                emotion_note=emotion_note,
            )
            messages = [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": "\n\n".join(prompt_parts)},
            ]
            resp = await asyncio.wait_for(
                ask_llm(messages, _use_tools=False, _no_think=True),
                timeout=15.0,
            )
            raw = str((resp or {}).get("content") or "")
            clean_fn = getattr(bot, "_clean_text", None)
            if callable(clean_fn):
                raw = clean_fn(raw)
            text = _strip_outer_quotes(raw)
            if single_line:
                text = " ".join(line.strip() for line in text.splitlines() if line.strip())
            if text:
                if len(text) > max_chars:
                    text = text[:max_chars].rstrip()
                _remember_text(ctx, kind, text)
                return text
        except Exception as exc:
            ctx.log("生活循环自主生成 %s 失败，回落兜底：%s", kind, exc)

    return random.choice(fallback_pool)


async def _sign(ctx) -> str:
    life = getattr(ctx.bot, "life", None)
    phase = life.snapshot()["phase"] if life else "下午"
    pool = _SIGNS.get(phase) or _SIGNS["下午"]
    text = await _generate_text(
        ctx,
        "sign",
        "你想顺手换一条新的 QQ 个性签名（简短自然，不超过 30 字）。",
        pool,
        max_chars=60,
        single_line=True,
    )
    res = await ctx.call("set_self_longnick", {"longNick": text})
    return "签名" if _ok(res) else "签名失败"


async def _post(ctx, cfg: dict) -> str:
    life = getattr(ctx.bot, "life", None)
    mood = "calm"
    if life:
        st = life.snapshot()
        if st["sleepy"]:
            mood = "sleepy"
        elif st["tired"]:
            mood = "tired"
        elif st["mood"] >= 0.35:
            mood = "happy"
    pool = _POSTS.get(mood) or _POSTS["calm"]
    text = await _generate_text(
        ctx,
        "qzone_post",
        "你想在自己的 QQ 空间发一条动态说说（好友可见）。",
        pool,
        max_chars=500,
    )
    res = await ctx.call("send_qzone_msg", {
        "content": text,
        "ugc_right": int(cfg.get("qzone_ugc_right", 4) or 4),
    })
    return "说说" if _ok(res) else "说说失败"


async def _like(ctx) -> str:
    res = await ctx.call("get_qzone_feeds", {"page_num": 1, "count": 8})
    if not _ok(res):
        return "点赞失败（拿不到动态）"
    feeds = ((res.get("data") or {}).get("feeds") or [])
    liked = _liked_today(ctx)
    for feed in feeds:
        if not isinstance(feed, dict):
            continue
        tid = str(feed.get("key") or "")
        uin = feed.get("uin")
        if not tid or tid in liked or not uin:
            continue
        got = await ctx.call("like_qzone", {
            "tid": tid,
            "target_uin": uin,
            "abstime": int(feed.get("time") or 0),
        })
        if _ok(got):
            _mark_liked(ctx, tid)
            return "点赞"
    return "点赞跳过（没有可赞的新动态）"


async def _share(ctx, cfg: dict) -> str:
    groups = [str(g) for g in (cfg.get("share_groups") or []) if str(g).strip()]
    if not groups:
        return "分享跳过（没配 share_groups）"
    video_cfg = (ctx.cfg.get("video") or {}) if isinstance(ctx.cfg, dict) else {}
    try:
        if random.random() < 0.5:
            items = await bili.hot(ctx.bot.http, video_cfg, 10)
            safe = [x for x in items if x.get("title") and not _UNSAFE.search(x["title"])]
            if not safe:
                return "分享跳过（热门没有安全标题）"
            item = random.choice(safe)
            text = f"B站这个挺有意思：{item['title']}\n{item['url']}"
        else:
            items = await douyin.hot(ctx.bot.http, video_cfg, 10)
            safe = [x for x in items if x.get("word") and not _UNSAFE.search(x["word"])]
            if not safe:
                return "分享跳过（热榜没有安全话题）"
            text = f"抖音热榜上在聊：{random.choice(safe)['word']}"
    except Exception as exc:
        return f"分享失败（{exc}）"
    await ctx.send_group(groups[0], text)
    return "分享"


_ACTIONS = {
    "sign": lambda ctx, cfg: _sign(ctx),
    "qzone_post": lambda ctx, cfg: _post(ctx, cfg),
    "qzone_like": lambda ctx, cfg: _like(ctx),
    "share": lambda ctx, cfg: _share(ctx, cfg),
}


async def _run(ctx, action: str) -> str:
    cfg = _cfg(ctx)
    if action not in _ACTIONS:
        return f"未知动作 {action}"
    if not _cap_ok(ctx, cfg, action):
        return f"{action} 今日额度已满"
    try:
        result = await _ACTIONS[action](ctx, cfg)
    except Exception as exc:
        result = f"{action} 出错（{exc}）"
    if result in ("签名", "说说", "点赞", "分享"):
        _bump(ctx, action)
    return result


async def on_interval(ctx):
    if time.time() - _STARTED < 120:
        return
    cfg = _cfg(ctx)
    if not cfg.get("enable", True) or _in_quiet(cfg):
        return
    slot = _current_slot(cfg)
    if not slot:
        return
    store = getattr(getattr(ctx.bot, "life", None), "profiles", None)
    if store is None:
        return
    key = f"loop:slot:{_today()}:{slot.get('name') or slot.get('start')}"
    if store.get_kv(key):
        return
    store.set_kv(key, "1")          # 先占位，失败也不在同一时段反复试
    actions = [a for a in (slot.get("actions") or []) if a in _ACTIONS]
    if not actions:
        return
    action = random.choice(actions)
    result = await _run(ctx, action)
    ctx.log("生活循环：%s → %s", slot.get("name"), result)


async def on_message(ctx, event):
    cfg = _cfg(ctx)
    if not cfg.get("enable", True):
        return None
    text = re.sub(r"\[CQ:[^\]]*\]", " ", str(event.get("raw_message") or "")).strip()
    if not text.startswith("/生活"):
        return None
    owner = str(((ctx.cfg.get("cli_bridge") or {}).get("owner_qq")) or "")
    if owner and not is_owner_actor(ctx.cfg, event, owner):
        await ctx.reply("这个只有主人能动。", event)
        return True
    parts = text.split()
    action = parts[1] if len(parts) > 1 else random.choice(list(_ACTIONS))
    result = await _run(ctx, action)
    await ctx.reply(f"（生活循环手动触发：{result}）", event)
    return True

"""插件：/状态 —— 看它现在的精力、心情和跟谁熟。

只给主人看：这是内部状态，群友看到“精力 30”会开始钻空子（“你累了就别说话”）。
群友想知道它累不累，让它自己在聊天里带出来。

config.json::

    "life": {
      "enable": true,
      "status_command": "/状态"
    }
"""

import re

from config import is_owner_actor

PLUGIN = {"name": "生命状态", "enable": True, "interval": 0}

_CQ_RE = re.compile(r"\[CQ:[^\]]*\]")


def _owner(ctx) -> str:
    bridge = (ctx.cfg.get("cli_bridge") or {}) if isinstance(ctx.cfg, dict) else {}
    return str(bridge.get("owner_qq") or "")


async def on_message(ctx, event):
    life_cfg = (ctx.cfg.get("life") or {}) if isinstance(ctx.cfg, dict) else {}
    if life_cfg.get("enable", True) is False:
        return None
    cmd = str(life_cfg.get("status_command") or "/状态").strip()
    raw = _CQ_RE.sub(" ", str(event.get("raw_message") or "")).strip()

    if not cmd or not raw.startswith(cmd):
        return None

    owner = _owner(ctx)
    if owner and not is_owner_actor(ctx.cfg, event, owner):
        await ctx.reply("这个只有主人能看。", event)
        return True

    life = getattr(ctx.bot, "life", None)
    if life is None:
        await ctx.reply("生命状态没开（config.json 的 life.enable）。", event)
        return True

    st = life.stats()
    line = f"{st['phase']} · 精力 {st['energy']}/100 · 心情{st['mood_label']} · 今天聊了 {st['chats_today']} 轮"
    if st.get("sleepy"):
        line += " · 有点困"
    elif st.get("tired"):
        line += " · 有点累"
    rels = st.get("relationships") or []
    if rels:
        line += "\n最熟的人：" + "、".join(f"{qq}（{v}）" for qq, v in rels[:5])
    else:
        line += "\n还没有记下跟谁熟。"
    # 短期情绪：此刻什么状态、因为什么。只给主人看 —— 群友知道「它现在烦」
    # 就会故意去撩，那是另一套玩法了。
    emo = getattr(ctx.bot, "emotion", None)
    if emo is not None:
        try:
            es = emo.stats()
            line += f"\n情绪：{es['label']}（{es['valence']:+.2f} / 来劲 {es['arousal']:.2f}）"
            for e in es.get("recent") or []:
                line += f"\n  · {e['kind']} {e['ago_min']} 分钟前 {e['reason']}".rstrip()
        except Exception:
            pass
    # 语气语料库攒了多少条 —— 只给主人看，用来确认「一直在学」这件事真的在跑
    voice = getattr(ctx.bot, "voice", None)
    if voice is not None:
        try:
            line += f"\n语气语料：{voice.stats().get('count', 0)} 条"
        except Exception:
            pass
    # 风格有效性：只有达标（样本够）的桶才列出来，避免看到一堆 1/1 的噪声
    style = getattr(ctx.bot, "style", None)
    if style is not None:
        try:
            rows = style.stats().get("rows") or []
            if rows:
                line += "\n风格（接住率）：" + "、".join(
                    f"{r['feature']} {r['hits']}/{r['total']}" for r in rows[:6]
                )
            note = style.stats().get("note") or ""
            if note:
                line += "\n" + note
        except Exception:
            pass
    await ctx.reply(line, event)
    return True

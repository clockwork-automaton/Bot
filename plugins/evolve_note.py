"""插件：自我笔记（进化）—— 定时攒经验 + /进化 查看、回滚。

只给主人看：笔记里写着「这个群怎么说话」，那是内部观察，群友看到会开始演。

config.json::

    "evolve": {
      "enable": true,
      "command": "/进化",
      "every_days": 7,
      "max_lines": 3,
      "keep": 8,
      "min_samples": 30,
      "min_new_samples": 20
    }
"""

import re

from config import is_owner_actor

PLUGIN = {"name": "自我笔记", "enable": True, "interval": 1800}

_CQ_RE = re.compile(r"\[CQ:[^\]]*\]")


def _cfg(ctx) -> dict:
    return (ctx.cfg.get("evolve") or {}) if isinstance(ctx.cfg, dict) else {}


def _owner(ctx) -> str:
    bridge = (ctx.cfg.get("cli_bridge") or {}) if isinstance(ctx.cfg, dict) else {}
    return str(bridge.get("owner_qq") or "")


async def on_interval(ctx):
    ev = getattr(ctx.bot, "evolve", None)
    if ev is None or not ev.enabled:
        return
    bot = ctx.bot

    async def ask(messages):
        resp = await bot._ask_llm(messages, _use_tools=False, _lite=True, _no_think=True)
        return resp.get("content") or ""

    try:
        note = await ev.maybe_run(ask)
    except Exception as exc:  # 进化失败不能影响聊天
        print(f"[evolve] 定时任务失败: {exc}")
        return
    if note:
        print("[evolve] 自我笔记已更新：\n" + note)


async def on_message(ctx, event):
    ev = getattr(ctx.bot, "evolve", None)
    if ev is None:
        return None
    cfg = _cfg(ctx)
    cmd = str(cfg.get("command") or "/进化").strip()
    raw = _CQ_RE.sub(" ", str(event.get("raw_message") or "")).strip()
    if not cmd or not raw.startswith(cmd):
        return None

    owner = _owner(ctx)
    if owner and not is_owner_actor(ctx.cfg, event, owner):
        await ctx.reply("这个只有主人能看。", event)
        return True

    arg = raw[len(cmd):].strip()
    if arg.startswith("回滚"):
        steps = 1
        num = re.search(r"\d+", arg)
        if num:
            steps = max(1, int(num.group()))
        note = ev.rollback(steps)
        if note:
            await ctx.reply(f"已回滚到上一版（{steps} 步前）：\n{note}", event)
        else:
            await ctx.reply("没有更早的版本可以回滚了。", event)
        return True

    note = ev.current()
    files = ev.versions()
    if not note:
        await ctx.reply(
            f"还没攒出经验（要 {cfg.get('min_samples', 30)} 条语料、"
            f"{cfg.get('every_days', 7)} 天一次）。现在有 {ctx.bot.voice.stats().get('count', 0) if getattr(ctx.bot, 'voice', None) else 0} 条。",
            event,
        )
        return True
    await ctx.reply(
        f"当前经验（共 {len(files)} 版）：\n{note}\n\n回滚：{cmd} 回滚 1",
        event,
    )
    return True

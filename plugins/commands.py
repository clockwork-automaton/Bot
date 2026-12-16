"""插件：一套自定义斜杠命令（命令路由框架）。

把多条命令集中登记在 ROUTES 里，on_message 统一解析前缀并分发。
改本文件保存即生效（热加载），不用重启机器人；命令在插件层就被消费掉，
不进大模型 —— **零 token**。

怎么加一条命令：
1. 写一个处理函数： async def cmd_xxx(ctx, event, arg) -> None
   arg 是命令后面那截参数（已 strip，没有就是空串）。
2. 在下面 ROUTES 里登记： 命令名 -> (处理函数, 说明)
   想要别名就多登记几行、指向同一个函数。

配置（config.json，可选；不配就用下面的默认值）::

    "commands": {
      "enable": true,
      "owner_only": false,      # true = 只有主人能用
      "owner_qq": "",           # 留空则继承 cli_bridge.owner_qq
      "prefixes": ["/"]         # 识别哪些前缀开头的算命令
    }

注：命令名要跟项目里已有的错开（内置有 /clear，插件有 /ping、/切换性格、
/shell、/cli、/继续、/停），撞了的话谁先被 dispatch 到谁赢。
"""

from __future__ import annotations

import time

from config import is_owner_actor

PLUGIN = {"name": "命令集", "enable": True}


def _cfg(ctx) -> dict:
    return (ctx.cfg.get("commands") or {}) if isinstance(ctx.cfg, dict) else {}


def _owner(cfg: dict, ctx) -> str:
    got = str(cfg.get("owner_qq") or "")
    if got:
        return got
    bridge = (ctx.cfg.get("cli_bridge") or {}) if isinstance(ctx.cfg, dict) else {}
    return str(bridge.get("owner_qq") or "")


# ---------------------------------------------------------------- 命令实现
# 约定：每个函数 async def cmd_xxx(ctx, event, arg)

async def cmd_help(ctx, event, arg):
    """把登记的命令列出来（同一个函数的别名只列一次）。"""
    lines = ["可用命令："]
    seen: set = set()
    for name, (fn, desc) in ROUTES.items():
        if fn in seen:
            continue
        seen.add(fn)
        lines.append(f"{name} —— {desc}")
    await ctx.reply("\n".join(lines), event)


_STATUS_CN = {"done": "完成", "failed": "失败", "needs_confirm": "等人确认", "running": "在跑"}


async def cmd_tasks(ctx, event, arg):
    """在跑的活 + 最近几条：读任务台账（logs/tasks.db），进程外也看得见。"""
    led = getattr(ctx.bot, "ledger", None)
    if led is None or not getattr(led, "enable", False):
        await ctx.reply("任务台账没开（配置里 tasks.enable）", event)
        return
    now = time.time()
    run = led.running()
    lines = [f"在跑 {len(run)} 条："] if run else ["手上没活。最近几条："]
    for r in run[:8]:
        mins = max(0, int((now - float(r.get("started") or now)) // 60))
        who = f"{r.get('kind')}/{r.get('engine') or '自己'}"
        lines.append(f"· #{r.get('id')} {who} 已 {mins} 分｜{(r.get('goal') or '')[:30]}")
    if not run:
        for r in led.recent(5):
            st = _STATUS_CN.get(str(r.get("status")), str(r.get("status")))
            tail = (r.get("digest") or r.get("error") or "")[:40]
            mins = max(0, int((now - float(r.get("started") or now)) // 60))
            lines.append(f"· #{r.get('id')} {st}（{mins} 分前）｜{(r.get('goal') or '')[:24]}｜{tail}")
    if getattr(led, "broken", ""):
        lines.append(f"（台账有点问题：{led.broken[:40]}）")
    await ctx.reply("\n".join(lines), event)


async def cmd_time(ctx, event, arg):
    await ctx.reply("服务器现在是 " + time.strftime("%Y-%m-%d %H:%M:%S"), event)


async def cmd_echo(ctx, event, arg):
    await ctx.reply(arg or "（想让 echo 说啥，就在它后面加上内容）", event)


async def cmd_model(ctx, event, arg):
    """看/切当前 QQBot 自身订阅/代理的模型、思考强度与备用通道。

    用法（仅控制当前机器人自身配置的 llm 订阅/代理，不跨实例）：
      /模型                       看当前主模型、思考强度与通道状态
      /模型 列表 | list           查看当前订阅/代理可用模型（带编号）+ 备用 CLI 列表
      /模型 <模型名|编号>         切换当前订阅/代理的主模型（仅主人）
      /模型 思考 <档位|on|off>    调整思考强度 low/medium/high/max/on/off（仅主人）
      /模型 api｜cli｜auto        切换主模型接口 / 本机 CLI 备用通道（仅主人）
      /模型 <备用profile名>       切换备用通道引擎（仅主人）
    """
    bot = getattr(ctx, "bot", None)
    if bot is None or not hasattr(bot, "llm_backend_state"):
        await ctx.reply("这个版本没有通道切换能力", event)
        return

    arg = (arg or "").strip()
    low = arg.lower()

    if low in ("list", "列表", "ls", "有哪些"):
        lines = []
        cur_model = str(((getattr(bot, "cfg", None) or {}).get("llm") or {}).get("model") or "")
        if hasattr(bot, "list_endpoint_models"):
            models, strict = await bot.list_endpoint_models()
            lines.append("当前订阅/代理可用模型（/模型 <编号或名字> 切换）：" if strict else "当前配置的主模型（该端点未提供 /models 列表）：")
            for idx, m in enumerate(models[:40], 1):
                mark = "▶" if m == cur_model else "·"
                lines.append(f"{mark} {idx}. {m}")
            if len(models) > 40:
                lines.append(f"… 共 {len(models)} 个模型（仅展示前 40 个）")
        else:
            lines.append(f"当前主模型：{cur_model or '（未配置）'}（请先重启机器人加载最新代码）")
        await ctx.reply("\n".join(lines), event)
        return

    if low in ("备用", "profiles", "fallback"):
        await ctx.reply(bot.describe_fallback_profiles(), event)
        return

    if arg:
        owner = _owner(_cfg(ctx), ctx)
        if owner and not is_owner_actor(ctx.cfg, event, owner):
            await ctx.reply("这条命令只有主人能用哦", event)
            return

        who = str(event.get("user_id") or "")
        # /模型 思考 <low|medium|high|max|on|off>
        parts = arg.split(maxsplit=1)
        if parts[0].lower() in ("思考", "思考强度", "think", "thinking"):
            sub_arg = parts[1].strip() if len(parts) > 1 else ""
            if hasattr(bot, "set_thinking_level"):
                await ctx.reply(bot.set_thinking_level(sub_arg, who), event)
            else:
                await ctx.reply("当前版本不支持通过 /模型 调整思考强度", event)
            return

        backend_words = set(getattr(bot, "_BACKEND_WORDS", ("api", "接口", "cli", "本地", "auto", "自动")))
        profs = bot.fallback_profiles() if hasattr(bot, "fallback_profiles") else {}
        if low in backend_words or low in {k.lower() for k in profs}:
            switch = getattr(bot, "set_llm_target", None)
            await ctx.reply(switch(arg) if switch else bot.set_llm_backend(low), event)
            return

        if hasattr(bot, "set_primary_model"):
            await ctx.reply(await bot.set_primary_model(arg, who), event)
            return

        switch = getattr(bot, "set_llm_target", None)
        await ctx.reply(switch(arg) if switch else bot.set_llm_backend(low), event)
        return

    st = bot.llm_backend_state()
    llm_cfg = ((getattr(bot, "cfg", None) or {}).get("llm") or {})
    cur_model = str(llm_cfg.get("model") or "（未配置）")
    think_off = bool(getattr(bot, "thinking_off", False))
    think_level = str(llm_cfg.get("thinking_level") or "high")
    think_desc = "关" if think_off else f"开（{think_level}）"

    if st["mode"] == "cli":
        where = "本机 CLI（%s / 模型 %s / 思考 %s）" % (
            st["engine"], st["model"], st["effort"])
    else:
        where = f"主模型接口（{cur_model}）"
    lines = [
        "现在用的是 " + where,
        f"思考强度：{think_desc}",
    ]
    prof = st.get("profile") or ""
    profs = st.get("profiles") or []
    if prof:
        lines.append("备用通道这一份：「%s」%s" % (
            prof, "（还有 " + "、".join(x for x in profs if x != prof) + " 可换）"
            if len(profs) > 1 else ""))
    if st["active"]:
        mins = int((time.time() - st["since"]) / 60) if st["since"] else 0
        lines.append("原因：%s，已经顶了 %d 分钟" % (st["reason"] or "自动切换", mins))
        lines.append("主模型下次回探：%d 分钟后" % (st["probe_in"] // 60))
    if st["override"]:
        lines.append("（通道是手动钉住的，重启后失效）")
    lines.append("用法：/模型 列表 ｜ /模型 <模型名或编号> ｜ /模型 思考 <low|medium|high|max|on|off> ｜ /模型 api｜cli｜auto")
    await ctx.reply("\n".join(lines), event)


# ---------------------------------------------------------------- 命令表
# 命令名 -> (处理函数, 说明)；别名多写一行指向同一个函数
ROUTES = {
    "/help": (cmd_help, "看这堆命令"),
    "/帮助": (cmd_help, "看这堆命令"),
    "/time": (cmd_time, "看服务器现在几点"),
    "/tasks": (cmd_tasks, "看手上在跑的活、最近干完的"),
    "/活": (cmd_tasks, "看手上在跑的活、最近干完的"),
    "/echo": (cmd_echo, "把它后面的话原样复述"),
    "/模型": (cmd_model, "看/切对话用的模型通道（api / cli / auto）"),
    "/model": (cmd_model, "看/切对话用的模型通道（api / cli / auto）"),
}


# ---------------------------------------------------------------- 分发

async def on_message(ctx, event):
    cfg = _cfg(ctx)
    if cfg.get("enable") is False:
        return None

    text = (event.get("raw_message") or "").strip()
    prefixes = cfg.get("prefixes") or ["/"]
    if not any(text.startswith(p) for p in prefixes):
        return None

    # 切出命令名和参数："/echo 你好" -> ("/echo", "你好")
    parts = text.split(maxsplit=1)
    name = parts[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    route = ROUTES.get(name)
    if route is None:
        return None            # 不是本插件的命令，交回内置逻辑

    if cfg.get("owner_only"):
        owner = _owner(cfg, ctx)
        if owner and not is_owner_actor(ctx.cfg, event, owner):
            await ctx.reply("这条命令只有我能用哦", event)
            return True

    fn = route[0]
    await fn(ctx, event, arg)
    return True

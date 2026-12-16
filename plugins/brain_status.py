"""插件：/大脑（/brain）与 /白名单 —— 看仿生大脑的激素、驱力、记忆，管理跨会话记忆白名单。只给主人用。

    /白名单 开          把当前群聊或私聊加入记忆白名单（不受私聊敏感隔离限制，能获取所有记忆）
    /白名单 关          把当前群聊或私聊移出记忆白名单（恢复默认：仅共享群聊记忆，隔离私聊敏感记忆）
    /白名单             查看当前会话白名单状态与全部已加白会话
    /大脑               激素水平（当前/基线）、驱力、记忆条数、白名单、最近记下的事
    /大脑 搜 小明考试    按「它会怎么想起」的方式检索（不计复习账）
    /大脑 忘 123        删掉一条记忆（连同它的突触）
    /大脑 睡            立刻睡一觉：巩固 + 遗忘 + 性格漂移
    /大脑 记 主人生日是3月5日   手动植入一条记忆（导入记忆用）
"""

import json
import re

from config import is_owner_actor

PLUGIN = {"name": "仿生大脑", "enable": True, "interval": 0}

TOOLS = [
    {
        "name": "recall_memory",
        "desc": (
            "主动检索你自己的仿生大脑记忆（跨群/跨私聊共享记忆 + 你自己执行过的动作记录）。"
            "当你触发了元记忆提示、记不太清某件旧事、或想换个关键词/人名/股票名再回想一遍时调用。"
            "kind 可选：all（全部，默认）、action（只查自己做过的动作与成交）、episodic（情景记忆）、semantic（长期认识）。"
        ),
        "brief": "主动检索自己的仿生记忆与近期执行过的动作",
        "args": {
            "query": "要回想的关键词、人名、事件或股票/合约名（必填）",
            "kind": "all|action|episodic|semantic（默认 all）",
            "limit": "返回条数（默认 6，最大 12）",
        },
        "required": ["query"],
        "sync": True,
        "timeout": 10,
    },
]


async def tool_recall_memory(ctx, args):
    brain = getattr(getattr(ctx, "bot", None), "brain", None)
    if brain is None or not getattr(brain, "enabled", False):
        return json.dumps({"ok": False, "error": "仿生大脑未启用"}, ensure_ascii=False)
    query = str((args or {}).get("query") or "").strip()
    if not query:
        return json.dumps({"ok": False, "error": "query 不能为空"}, ensure_ascii=False)
    kind = str((args or {}).get("kind") or "all").strip().lower()
    limit = max(1, min(12, int(float((args or {}).get("limit") or 6))))
    tools = getattr(ctx, "tools", None)
    session = str(getattr(tools, "current_session", "") or "")
    uid = str(getattr(tools, "current_uid", "") or "")
    items = await brain.recall(session, uid, query, limit=max(limit, 8))
    if kind in ("action", "episodic", "semantic", "self"):
        items = [it for it in items if it.get("kind") == kind]
    items = items[:limit]
    meta = dict(getattr(brain.memory, "last_meta", None) or {})
    return json.dumps(
        {
            "ok": True,
            "confidence": meta.get("confidence", "none"),
            "actions": [
                {"content": it["content"], "ago_days": it.get("ago_days", 0), "act": it.get("act", 0)}
                for it in items if it.get("kind") == "action"
            ],
            "memories": [
                {"kind": it.get("kind"), "content": it["content"], "ago_days": it.get("ago_days", 0), "act": it.get("act", 0)}
                for it in items if it.get("kind") != "action"
            ],
            "tot_hints": meta.get("tot_hints", []) if not items else [],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )

_CQ_RE = re.compile(r"\[CQ:[^\]]*\]")
_BRAIN_CMDS = ("/大脑", "/brain")
_WL_CMDS = ("/白名单", "/whitelist")


def _owner(ctx) -> str:
    bridge = (ctx.cfg.get("cli_bridge") or {}) if isinstance(ctx.cfg, dict) else {}
    return str(bridge.get("owner_qq") or "")


def _session_of(ctx, event: dict) -> str:
    if hasattr(ctx, "session_of"):
        try:
            return str(ctx.session_of(event))
        except Exception:
            pass
    if event.get("group_id") is not None:
        return f"g{event['group_id']}"
    return f"p{event.get('user_id')}"


def _norm_target(arg: str, default_sess: str) -> str:
    arg = (arg or "").strip()
    if not arg:
        return default_sess
    if arg.startswith(("g", "p")) and len(arg) > 1:
        return arg
    if arg.isdigit():
        return f"g{arg}" if default_sess.startswith("g") else f"p{arg}"
    return default_sess


def _bar(v: float) -> str:
    n = max(0, min(10, round(v * 10)))
    return "█" * n + "░" * (10 - n)


async def _handle_whitelist(ctx, event: dict, brain, rest: str) -> bool:
    cur_sess = _session_of(ctx, event)
    parts = rest.split()
    action = parts[0].lower() if parts else ""
    target_arg = parts[1] if len(parts) > 1 else ""
    target = _norm_target(target_arg, cur_sess)

    if action in ("开", "开启", "on", "1", "true", "+"):
        s = brain.set_whitelist(target, True)
        await ctx.reply(
            f"已开启记忆白名单（{s}）：该会话不受敏感隔离限制，可获取全部群聊与私聊记忆。",
            event,
        )
        return True
    if action in ("关", "关闭", "off", "0", "false", "-"):
        s = brain.set_whitelist(target, False)
        await ctx.reply(
            f"已关闭记忆白名单（{s}）：恢复默认规则（群聊记忆共享，私聊敏感记忆隔离）。",
            event,
        )
        return True

    on = brain.is_whitelisted(cur_sess)
    all_wl = brain.list_whitelist()
    await ctx.reply(
        f"当前会话（{cur_sess}）记忆白名单：{'已开启' if on else '未开启'}\n"
        f"已开启白名单的会话：{'、'.join(all_wl) if all_wl else '（无）'}\n"
        "用法：/白名单 开 ｜ /白名单 关",
        event,
    )
    return True


async def on_message(ctx, event):
    raw = _CQ_RE.sub(" ", str(event.get("raw_message") or "")).strip()
    raw = re.sub(r"^(?:大肥鱼|肥鱼|鲸鱼娘|哈基米猫娘|哈基米|哈基咪|猫娘|咪咪)[\s,，:：]*", "", raw).strip()

    wl_cmd = next((c for c in _WL_CMDS if raw.startswith(c)), "")
    brain_cmd = next((c for c in _BRAIN_CMDS if raw.startswith(c)), "")
    if not wl_cmd and not brain_cmd:
        return None

    owner = _owner(ctx)
    if owner and not is_owner_actor(ctx.cfg, event, owner):
        await ctx.reply("这个只有主人能设。" if wl_cmd else "这个只有主人能看。", event)
        return True
    brain = getattr(ctx.bot, "brain", None)
    if brain is None:
        await ctx.reply("仿生大脑没开（config.json 的 brain.enable）。", event)
        return True

    if wl_cmd:
        return await _handle_whitelist(ctx, event, brain, raw[len(wl_cmd):].strip())

    rest = raw[len(brain_cmd):].strip()
    if rest.startswith("白名单"):
        return await _handle_whitelist(ctx, event, brain, rest[len("白名单"):].strip())
    if rest.startswith("搜"):
        q = rest[1:].strip()
        qvec = await brain.embedder.embed(q) if (q and brain.embedder.available) else None
        items = brain.memory.recall(q, qvec=qvec, whitelisted=True, reinforce=False, limit=8) if q else []
        if not items:
            await ctx.reply("什么都没想起来。", event)
        else:
            await ctx.reply("\n".join(
                f"#{it['id']} [{it['act']:.2f}] {it['content']}（{it['ago_days']}天前，R={it['r']}）"
                for it in items), event)
        return True
    if rest.startswith("忘"):
        ids = [int(x) for x in re.findall(r"\d+", rest)]
        brain.store.delete_neurons(ids)
        if brain.memory._vecs is not None:
            for i in ids:
                brain.memory._vecs.pop(i, None)
        await ctx.reply(f"忘掉了 {len(ids)} 条。", event)
        return True
    if rest.startswith("睡"):
        rep = await brain.sleep()
        await ctx.reply("睡醒了：" + "，".join(f"{k}={v}" for k, v in rep.items()), event)
        return True
    if rest.startswith("记"):
        text = rest[1:].strip()
        if not text:
            await ctx.reply("记什么？", event)
            return True
        vec = await brain.embedder.embed(text) if brain.embedder.available else None
        nid, new = brain.memory.encode(text, who="", session=_session_of(ctx, event),
                                       kind="semantic", importance=7, vec=vec)
        await ctx.reply(f"{'记下了' if new else '本来就记得，加深了'} #{nid}", event)
        return True

    st = brain.stats()
    cur_sess = _session_of(ctx, event)
    lines = [f"情绪读出：valence {st['valence']:+.2f} / arousal {st['arousal']:.2f}"]
    for name, (lv, sp) in st["hormones"].items():
        lines.append(f"{name:<6} {_bar(lv)} {lv:.2f}（基线 {sp:.2f}）")
    d = st["drives"]
    lines.append(f"孤独 {d['loneliness']:.2f} · 无聊 {d['boredom']:.2f} · 好奇 {d['curiosity']:.2f}")
    if st.get("bonds"):
        lines.append("亲近依恋：" + " · ".join(f"{n}({v:.2f})" for n, v in st["bonds"]))
    lines.append(f"记忆 {st['neurons']} 条 · 神经隧道 {st['synapses']} 条 · embedding {'开' if st['embedding'] else '关'}")
    wl_list = st.get("whitelist") or []
    lines.append(
        f"记忆白名单（当前 {cur_sess} {'已开' if brain.is_whitelisted(cur_sess) else '未开'}）："
        + ("、".join(wl_list) if wl_list else "（无）")
    )
    for r in st["recent"]:
        flag = "❓" if r["open"] else ""
        lines.append(f"  #{r['id']} {flag}{r['content']}（稳定 {r['stability']} 天）")
    for lg in st["logs"][:1]:
        lines.append(f"上次睡眠：{lg['text']}")
    await ctx.reply("\n".join(lines), event)
    return True

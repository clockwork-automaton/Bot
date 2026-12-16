"""插件：QQ 机器人「发件箱」消费者 —— 让别的程序能借大肥鱼的通知你。

外部脚本（看门狗等）把通知写进发件箱目录，本插件每 15 秒扫一次，发出去、删掉。
热加载，改完不用重启；bot 掉线时通知会留在队列里，重连后自动补发。

发件箱文件格式（一条一个文件）::

    {"text": "正文", "ts": 1791..., "target": {"type": "private|group", "id": "123"}}
    {"send_file": "报表.csv", "text": "顺手带的附件", ...}   # 发文件（走 fileout 全套校验）

不写 target 就用 config.json 里 qq_notify.targets 的默认目标。

config.json::

    "qq_notify": {
      "enable": true,
      "outbox_dir": "~/.cache/qqbot-notify/outbox",
      "targets": [{"type": "private", "id": ""}],
      "max_per_tick": 5,
      "max_age_minutes": 120
    }

配套的生产端：`<notify-script>/qqnotify.py "文本" [--user UID] [--group GID]`
"""

import json
import os
import time
from pathlib import Path

import fileout  # noqa: E402

PLUGIN = {"name": "发件箱桥", "enable": True, "interval": 15}


def _cfg(ctx):
    return (ctx.cfg.get("qq_notify") or {}) if isinstance(ctx.cfg, dict) else {}


def _outbox(cfg) -> Path:
    d = cfg.get("outbox_dir") or "~/.cache/qqbot-notify/outbox"
    return Path(os.path.expanduser(d))


def _event_of(target: dict) -> dict | None:
    kind, tid = str(target.get("type", "private")), str(target.get("id", ""))
    if not tid.isdigit():
        return None
    if kind == "group":
        return {"message_type": "group", "group_id": int(tid)}
    return {"message_type": "private", "user_id": int(tid)}


async def _send_file_item(ctx, item, targets) -> bool:
    """把 out/ 里的一个文件发给目标。

    返回 True = 这条已了结（发成功，或失败但已经把原因贴到聊天里），队列文件可删；
    返回 False = 协议端没连上，留在队列里等重连补发。
    """
    bot = getattr(ctx, "bot", None)
    onebot = getattr(bot, "onebot", None)
    if onebot is None:
        ctx.log("发件箱：协议端没连上，发文件先欠着")
        return False
    name = str(item.get("send_file") or "").strip()
    text = str(item.get("text") or "").strip()
    for t in targets:
        event = _event_of(t)
        if event is None:
            continue
        limiter = getattr(bot, "limiter", None)
        if limiter is not None:
            try:
                await limiter.wait("outbox:file")
            except Exception:  # noqa: BLE001
                pass
        if text:
            try:
                if event.get("message_type") == "group":
                    await ctx.send_group(str(event["group_id"]), text)
                else:
                    await ctx.send_private(str(event["user_id"]), text)
            except Exception as exc:
                ctx.log("发件箱：文件说明文字没发出去：%s", exc)
        ok, why, path = await fileout.send(
            onebot, str(getattr(ctx, "self_id", "") or ""), event, name,
            ctx.cfg, session="outbox",
        )
        kind = t.get("type")
        tid = t.get("id")
        if ok:
            ctx.log("已发出文件 → %s %s（%s）", kind, tid, name)
            continue
        # 失败绝不静默：能读的贴前几行，读不了的直说。了结这条，别无限重试。
        ctx.log("发文件失败（%s %s）：%s", kind, tid, why)
        try:
            msg = fileout.fallback_text(path, why, ctx.cfg)
            if event.get("message_type") == "group":
                await ctx.send_group(str(event["group_id"]), msg)
            else:
                await ctx.send_private(str(event["user_id"]), msg)
        except Exception as exc:
            ctx.log("发件箱：兜底文字也没发出去：%s", exc)
    return True


async def on_interval(ctx):
    cfg = _cfg(ctx)
    if cfg.get("enable") is False:
        return
    box = _outbox(cfg)
    if not box.is_dir():
        return

    defaults = cfg.get("targets") or [{"type": "private", "id": str(ctx.cfg.get("owner_qq") or "")}]
    max_per_tick = int(cfg.get("max_per_tick", 5))
    max_age = float(cfg.get("max_age_minutes", 120)) * 60
    now = time.time()
    sent = 0

    for f in sorted(box.glob("*.json"))[:50]:
        try:
            item = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            f.unlink(missing_ok=True)          # 坏文件直接清掉，别卡住队列
            continue

        age = now - float(item.get("ts") or now)
        if age > max_age:
            ctx.log("发件箱：丢弃过期通知 %s（%.0f 分钟前）", f.name, age / 60)
            f.unlink(missing_ok=True)
            continue
        if sent >= max_per_tick:
            break

        text = str(item.get("text") or "").strip()
        file_name = str(item.get("send_file") or "").strip()
        if not text and not file_name:
            f.unlink(missing_ok=True)
            continue

        target = item.get("target")
        targets = [target] if target else defaults

        if file_name:
            done = await _send_file_item(ctx, item, targets)
        else:
            done = False
        if not done and text and not file_name:
            done = False
            for t in targets:
                try:
                    kind, tid = str(t.get("type", "private")), str(t.get("id", ""))
                    if not tid:
                        continue
                    if kind == "group":
                        await ctx.send_group(tid, text)
                    else:
                        await ctx.send_private(tid, text)
                    done = True
                    ctx.log("已发出通知 → %s %s", kind, tid)
                except Exception as exc:
                    ctx.log("发送通知失败（%s %s）：%s", t.get("type"), t.get("id"), exc)

        if done:
            sent += 1
            f.unlink(missing_ok=True)
        # 没了结（离线）就留着，下一轮（或重连后）再试


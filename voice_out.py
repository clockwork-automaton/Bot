#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 语音发送：群聊走 send_group_ai_record，私聊用 get_ai_record + 私聊 ptt。

协议端没有「私聊 AI 语音」这个一键动作，但 `get_ai_record` 能拿到合成后的 ptt 文件
（它需要任意一个群作为合成上下文），拿到的 url/path 可以塞进 `send_private_msg` 的
record 段。群聊仍然用官方的一键动作，少一次上传。

**注意 `get_ai_record` 有副作用（2026-11-01 在 SnowLuma 与 NapCat 两套源码上都核对过）**：
`send_group_ai_record` 的实现就是 `GetAiVoice`（0x929B 包）本身 —— 那个包在**发语音**，
协议端只是没拿回 message_id（SnowLuma `index.mjs:50180` 的 `sendAiVoice` 也是先
`fetchAiVoice` 再等群里那条「自己发的」回执，足以证明合成即发群）；
`get_ai_record` 走的是同一个包，只为多取一个 ptt 直链。
所以只要用 QQ 的 AI 音色，私聊那条就必然在群里留一份 —— 两套协议端都绕不开。

三条私聊路由（`qq_tools.voice_private_mode`）：
  · `"auto"`（默认）—— 合成间（`qq_tools.voice_group`）里除机器人（和主人）没别人，
    就用 QQ 的 AI 音色；否则这条不发语音，由上层改用文字。**不偷换音色、也不往群里漏。**
  · `"group"` —— 不管合成间里有没有别人，都用 QQ 的 AI 音色，发完**立刻撤回**副本
    （`recall_group_copy`）；音色一致，但副本会在群里存在约 1 秒。
  · `"off"` —— 私聊不发语音，上层改用文字。
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import tempfile
import time
import uuid


log = logging.getLogger("selfbot.voice")

# 合成间的互斥锁：`get_ai_record` 会在群里真发一条语音，撤回又是「扫自己最近发的
# record」—— 两路同时用合成间（比如语音通话一边合成 TTS 一边上传识别音频）时，
# 先撤的那一方会把对方那条当副本删掉，症状是「TTS 突然没声 / 识别拿不到文本」。
# 所以凡是「生成 + 撤副本」或「上传 + 取文本 + 删」都要先拿这把锁。
_GROUP_LOCK: asyncio.Lock | None = None
_GROUP_LOOP = None


def voice_group_lock() -> asyncio.Lock:
    """合成间操作锁（同一事件循环内共用一把）。

    按循环重建而不是全局只建一次：`asyncio.Lock` 一旦被 await 就绑死那个循环，
    测试里一个用例一个 `asyncio.run`（各建一个新循环），复用旧锁会炸
    「got Future attached to a different loop」—— 那个报错看着像并发 bug，其实只是锁跨了循环。
    """
    global _GROUP_LOCK, _GROUP_LOOP
    loop = asyncio.get_running_loop()
    if _GROUP_LOCK is None or _GROUP_LOOP is not loop:
        _GROUP_LOCK = asyncio.Lock()
        _GROUP_LOOP = loop
    return _GROUP_LOCK

# 自己的 QQ 号（拉历史消息时用来只认自己发的消息，绝不误删别人的语音）
_SELF_ID = ""
# 合成群成员数缓存（group_id → member_count）。-1 表示查不到，压根不缓存。
_MEMBER_COUNT: dict[str, int] = {}
# 「这是不是合成间」的判定缓存（成员变动不重要，重启即刷新）
_QUIET: dict[str, bool] = {}


def _ok(res) -> bool:
    return isinstance(res, dict) and (
        str(res.get("status")) == "ok" or res.get("retcode") == 0
    )


async def _first_group(call) -> str:
    try:
        res = await call("get_group_list", {})
        data = (res or {}).get("data") if isinstance(res, dict) else None
        if isinstance(data, list):
            for g in data:
                if isinstance(g, dict) and g.get("group_id"):
                    return str(g["group_id"])
    except Exception:
        pass
    return ""


async def _self_id(call) -> str:
    """自己的 QQ 号，问一次就记住（撤回时只认「自己发的」消息，宁可不删也不误删）。"""
    global _SELF_ID
    if _SELF_ID:
        return _SELF_ID
    try:
        res = await call("get_login_info", {})
        data = (res or {}).get("data") if isinstance(res, dict) else None
        if isinstance(data, dict):
            uid = str(data.get("user_id") or "").strip()
            if uid:
                _SELF_ID = uid
    except Exception:
        pass
    return _SELF_ID


def _has_record(msg: dict) -> bool:
    segs = msg.get("message")
    if not isinstance(segs, list):
        return False
    return any(isinstance(s, dict) and str(s.get("type") or "") == "record" for s in segs)


async def recall_group_copy(call, group_id: str, since: float, tries: int = 3) -> bool:
    """撤回「合成 AI 语音」时被协议端顺手发进群的那条副本。返回是否撤成功。

    判定条件三条全中才删，任何一条不满足就跳过（宁可删不掉，也不能误删别人的语音）：
      1. 发送者是自己（`get_login_info` 问一次记住）；
      2. 发送时间 >= 本次合成开始前 3 秒（`since` 由调用方在 get_ai_record 之前取）；
      3. 消息里有 `record` 段。
    刚发出的消息可能还没进历史缓存，所以最多试 `tries` 次、每次隔 0.6 秒。
    """
    gid = str(group_id or "").strip()
    if not gid:
        return False
    me = await _self_id(call)
    if not me:
        log.warning("不知道自己是哪个号，放弃撤回群 %s 里的合成副本", gid)
        return False
    for attempt in range(max(1, tries)):
        res = None
        try:
            res = await call("get_group_msg_history", {"group_id": gid, "count": 10})
        except Exception as exc:  # noqa: BLE001
            log.warning("拉群 %s 历史消息失败：%s: %r", gid, type(exc).__name__, exc)
        data = (res or {}).get("data") if isinstance(res, dict) else None
        # 标准形状是 {messages: [...]}；有些实现直接把数组塞进 data，两种都吃
        msgs = data.get("messages") if isinstance(data, dict) else (data if isinstance(data, list) else None)
        for msg in reversed(msgs or []):
            if not isinstance(msg, dict):
                continue
            sender = msg.get("sender") if isinstance(msg.get("sender"), dict) else {}
            if str(sender.get("user_id") or "") != me:
                continue
            try:
                ts = float(msg.get("time") or 0)
            except (TypeError, ValueError):
                continue
            if ts and ts < since - 3:
                continue
            if not _has_record(msg):
                continue
            mid = msg.get("message_id")
            if mid is None:
                mid = msg.get("real_id")
            if mid is None:
                continue
            try:
                deleted = await call("delete_msg", {"message_id": mid})
            except Exception as exc:  # noqa: BLE001
                log.warning("撤回群 %s 的合成副本失败：%s: %r", gid, type(exc).__name__, exc)
                return False
            if _ok(deleted):
                log.info("已撤回群 %s 里那条合成副本（message_id=%s）", gid, mid)
                return True
            log.warning("撤回群 %s 的合成副本被拒：%s", gid, str(deleted)[:120])
            return False
        if attempt + 1 < max(1, tries):
            await asyncio.sleep(0.6)  # 刚发出去的消息可能还没进历史
    log.warning("群 %s 里没找到刚才那条合成副本（可能已被手动撤回或未进历史）", gid)
    return False


async def _group_member_count(call, group_id: str) -> int:
    """群成员数；查不到返回 -1，**不能和 0 混用**（空群/只有自己是合法状态）。

    结果按群缓存：同一个合成群每次私聊都问一次没必要，成员变动也不需要秒级准确。
    """
    gid = str(group_id or "").strip()
    if not gid:
        return -1
    if gid in _MEMBER_COUNT:
        return _MEMBER_COUNT[gid]
    count = -1
    try:
        res = await call("get_group_info", {"group_id": gid})
        data = (res or {}).get("data") if isinstance(res, dict) else None
        if isinstance(data, dict):
            for key in ("member_count", "memberCount"):
                if data.get(key) is not None:
                    count = int(data[key])
                    break
    except Exception as exc:  # noqa: BLE001
        log.debug("取群 %s 信息失败：%s: %r", gid, type(exc).__name__, exc)
    if count >= 0:
        _MEMBER_COUNT[gid] = count
    return count


def _id_set(raw) -> set[str]:
    """把配置里的「自己人」列表洗成 QQ 号集合：接受 list、也接受逗号/空格分隔的字符串。"""
    if not raw:
        return set()
    if isinstance(raw, (list, tuple, set)):
        parts = [str(x) for x in raw]
    else:
        parts = str(raw).replace("，", ",").replace(" ", ",").split(",")
    return {p.strip() for p in parts if p.strip()}


async def _group_is_quiet(call, group_id: str, owner_qq: str = "", allow=()) -> bool:
    """这个群算不算「合成间」：除机器人自己、主人、以及配置里点名的「自己人」之外没有别人。

    只看人数是不够的，得看**是谁**：
      · 主人在合成间里是知情的，不该因为他在就直接把手感更好的原音色判死；
      · 主人还有别的号（比如另一个 bot「大肥鱼妈妈」）常驻在那个群 —— 那也是自己人，
        用 `qq_tools.voice_group_allow` 点名列出来，不算「别人」。
    拿不到成员列表才退回「成员数 == 1」。
    """
    gid = str(group_id or "").strip()
    if not gid:
        return False
    extra = _id_set(allow)
    # 缓存要带上「谁算自己人」：改了 allow 列表后不必等重启才生效
    key = f"{gid}|{str(owner_qq or '').strip()}|{','.join(sorted(extra))}"
    if key in _QUIET:
        return _QUIET[key]
    me = await _self_id(call)
    allowed = {x for x in (me, str(owner_qq or "").strip()) if x} | extra
    ids = await _group_member_ids(call, gid)
    if ids:
        strangers = ids - allowed
        quiet = not strangers
        if strangers:
            log.info("合成间 %s 里还有 %d 个别人，副本会被看到：%s（要放行就加进 "
                     "qq_tools.voice_group_allow）", gid, len(strangers),
                     "、".join(sorted(strangers))[:60])
    else:
        # 拿不到成员列表（没权限/接口没开）：只认「群成员数正好 1」
        quiet = await _group_member_count(call, gid) == 1
    _QUIET[key] = quiet
    return quiet


async def _group_member_ids(call, group_id: str) -> set[str]:
    """群成员 QQ 号集合；拿不到就返回空集（调用方据此退回「按人数判断」）。"""
    try:
        res = await call("get_group_member_list", {"group_id": str(group_id)})
    except Exception as exc:  # noqa: BLE001
        log.debug("取群 %s 成员列表失败：%s: %r", group_id, type(exc).__name__, exc)
        return set()
    data = (res or {}).get("data") if isinstance(res, dict) else None
    if not isinstance(data, list):
        return set()
    return {str(m.get("user_id") or "").strip()
            for m in data if isinstance(m, dict)} - {""}


async def _download(ptt_url: str, http) -> str:
    """把合成出来的 ptt 直链落到 /tmp，作为私聊发送失败时的退路。"""
    if http is None:
        return ""
    tmp = pathlib.Path(tempfile.gettempdir()) / f"qqbot-ptt-{uuid.uuid4().hex}.amr"
    try:
        resp = await http.get(ptt_url, timeout=60.0, follow_redirects=True)
        resp.raise_for_status()
        data = resp.content
        if not data:
            return ""
        # QQ 的语音可能是 AMR，也可能是 SILK；后缀给错会让上传端按错误格式解析。
        if data.startswith(b"#!SILK"):
            tmp = tmp.with_suffix(".silk")
        elif data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3"):
            tmp = tmp.with_suffix(".mp3")
        tmp.write_bytes(data)
        return str(tmp)
    except Exception:
        tmp.unlink(missing_ok=True)
        return ""


def _extract_src(res) -> str:
    """从 `get_ai_record` 的回包里取 ptt 地址。实测是**直链字符串**，也吃对象形状。"""
    data = (res or {}).get("data") if isinstance(res, dict) else None
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        return str(data.get("url") or data.get("file") or data.get("path") or "").strip()
    return ""


async def _deliver(call, where: tuple[str, str], file_ref: str) -> tuple[bool, str]:
    """把一段语音投到目的地：群 → `send_group_msg`，私聊 → `send_private_msg`。

    两条都走 record 段，本地文件由协议端自己转 SILK（SnowLuma `uploadPttMsgInfo` 群/私聊通用）。
    """
    kind, tid = where
    if kind == "group":
        params = {"group_id": tid,
                  "message": [{"type": "record", "data": {"file": file_ref}}]}
        action = "send_group_msg"
    else:
        params = {"user_id": tid,
                  "message": [{"type": "record", "data": {"file": file_ref}}]}
        action = "send_private_msg"
    res = await call(action, params)
    if _ok(res):
        return True, ""
    why = (res or {}).get("wording") or (res or {}).get("msg") or res
    return False, str(why)


def _label(where: tuple[str, str], recalled: bool) -> str:
    base = "语音已发到群里" if where[0] == "group" else "语音已发到私聊"
    # 群发不需要报副本的事：那条落在合成间，本来就没人看
    if where[0] == "private" and not recalled:
        return base + "（群里那条合成副本没撤掉，可能要手动删一下）"
    return base


async def send_ai_voice(
    call,
    *,
    http=None,
    session: str = "",
    user_id: str = "",
    group_id: str = "",
    text: str = "",
    character: str = "",
    voice_group: str = "",
    recall_copy: bool = True,
    private_mode: str = "auto",
    owner_qq: str = "",
    group_allow=(),
) -> tuple[bool, str]:
    """发一条 AI 语音。返回 (是否成功, 给模型/主人的说明)。

    **合成与投递是两件事**（主人 2026-11-01 定的架构：合成间只管合成，发哪儿随便）：
      1. 合成**永远**在合成间（`qq_tools.voice_group`）做 —— 0x929B 这个包只能在某个群里
         生成语音，合成间就是为此存在的车间；
      2. 生成完**先把合成间那条副本撤掉**，再把 ptt 投到真正的目的地：
         群 → `send_group_msg` 的 record 段；私聊 → `send_private_msg`。
    顺序是刻意的：先撤再发 —— 否则撤回时会把刚投出去的那条当成副本删掉
    （尤其是「目标群就是合成间」的时候）。

    `private_mode` 只管**投递到私聊**这一条（群里发的是公开内容，不需要拦）：
      · `"auto"`（默认）—— 合成间里除机器人（和主人/白名单）没别人就发，否则这条不发；
      · `"group"` —— 不管合成间有谁，照发（副本照样撤回）；
      · `"off"` —— 私聊不发语音，直接回失败，让上层改用文字。
    """
    text = str(text or "").strip()
    character = str(character or "").strip()
    if not text:
        return False, "缺要说的话"
    if len(text) > 200:
        text = text[:200]
    if not character:
        return False, "还没配 AI 音色（群里发 /音色 <id>）"

    # ---- 目的地：群 还是 私聊（合成间不参与这个决定）----
    gid = str(group_id or "")
    if not gid and str(session).startswith("g"):
        gid = str(session)[1:]
    session_pid = str(session)[1:] if str(session).startswith("p") else ""
    uid = str(user_id or session_pid)
    private = bool(uid) and not str(session).startswith("g")
    if private:
        uid = str(user_id or (str(session)[1:] if str(session).startswith("p") else ""))
        if not uid:
            return False, "不知道要发给谁"
        where: tuple[str, str] = ("private", uid)
    else:
        if not gid:
            return False, "不知道发到哪个群（给 group_id，或在群会话里调用）"
        where = ("group", gid)

    # ---- 合成间（合成和撤回都在这里发生）----
    ctx_group = str(voice_group or "") or await _first_group(call)

    # ---- 私聊这条的策略闸 ----
    if where[0] == "private":
        mode = str(private_mode or "auto").strip().lower()
        if mode == "off":
            return False, "私聊语音已关（qq_tools.voice_private_mode=off），这句改用文字说"
        if mode not in ("auto", "group"):
            # 老配置里可能还写着 local（那套已删）：宁可这条不发，也不偷偷换成别的去向
            return False, f"（qq_tools.voice_private_mode={mode or '空'} 不认识，这条不发语音）"
        if mode == "auto":
            if not ctx_group or not await _group_is_quiet(call, ctx_group, owner_qq, group_allow):
                log.info("auto：合成间 %s 里还有别人，这条私聊语音不发（改用文字）", ctx_group or "(无)")
                return False, "（合成间里还有别人，这条语音不发了，改成文字）"

    if not ctx_group:
        return False, "语音需要一个「合成间」（qq_tools.voice_group）：机器人至少得在一个群里"

    # ---- 合成 ----
    # 合成 + 撤副本要在同一把锁里做完：和其它用合成间的路径（通话的识别上传、
    # 并发的另一条 AI 语音）错开，否则会互相把对方的副本删掉。
    async with voice_group_lock():
        started = time.time()
        gen = await call("get_ai_record", {
            "group_id": ctx_group, "character": character, "text": text, "chat_type": 1,
        })
        if not _ok(gen):
            why = (gen or {}).get("wording") or (gen or {}).get("msg") or gen
            return False, f"语音合成失败：{why}"
        src = _extract_src(gen)

        # ---- 先撤副本，再投递（顺序反了会把刚发出去的那条删掉）----
        recalled = True
        if recall_copy:
            recalled = await recall_group_copy(call, ctx_group, started)
    if not src:
        return False, "语音合成了，但没拿到可发送的文件地址"
    log.info("语音合成完成（合成间 %s）→ 投递到 %s:%s", ctx_group, where[0], where[1])

    # ---- 投递：优先落本地再发（直链发私聊可能收到不可播放的空语音）----
    local = await _download(src, http)
    if local:
        try:
            ok, why = await _deliver(call, where, local)
        finally:
            pathlib.Path(local).unlink(missing_ok=True)
        if ok:
            log.info("语音投递成功（本地文件，%s）", pathlib.Path(local).suffix)
            return True, _label(where, recalled)
        log.warning("语音投递失败（本地文件），改试直链：%s", why[:120])

    ok, why = await _deliver(call, where, src)
    if ok:
        log.info("语音投递成功（直链）")
        return True, _label(where, recalled)
    return False, f"语音没发出去：{why}"

"""插件：QQ 能力工具链（第一批切片）—— 把协议端（SnowLuma）的一小撮安全能力交给模型。

来源与权威性
------------
action 名与参数**逐条**来自协议端注册表 `<protocol-host>/config.js`
（`defineAction` / `groupAction` / `groupUserAction`，约 185 个 action），设计见
`docs/ai-toolchain-design.md` §4。**不发明 action 名**：表里没有的不写。

为什么是插件而不是写进 `tools.py` 的 `TOOL_SPECS`
------------------------------------------------
设计 §4.3 明确优先「插件路线」：声明 `TOOLS` + `TOOL_HANDLERS`，被
`PluginManager.plugin_tools()` 收集，`ToolBox` 每次现取、**插件优先**。
好处：零 `bot.py`/`tools.py` 改动，改文件 3 秒热加载，不重启在线 bot。

分级（设计 §4.4，核心 —— **分级权限模型**）
------------------------------------------
* **L0 只读（read）**：查群/成员/精华/公告/好友/资料/群荣耀/禁言表/消息历史/群文件/相册/空间说说
  —— 任何会话可用，不改任何状态。
* **L1 群内低危写（group）**：群名片 / 群表情回应 / 精华增删 / 群头衔 / 消息表情回应 —— 需**群主/管理员**
  身份（从本会话最近一条群消息的 `sender.role` 判定；拿不到身份一律拒），或主人。
* **L_SELF 自我表达（self）**：改**机器人自己的**头像 / 昵称 / 个性签名 / 在线与自定义状态，
  以及发 QQ 空间说说。这些是「账号对自己做的事」，**模型可在任何会话里自主发起** ——
  群里被请求（「换个头像」）、或被心情/兴趣驱动主动表达，皆走这里；由**模型自己判断**该不该做，
  不再由代码硬性 gate 到主人私聊。兜底靠**频控 + 冷却 + 硬内容禁令**（不是身份门）。
* **L2+ 破坏性 / 影响他人（owner）**：群管理（禁言/踢人/批量踢/全员禁言/设管理员/群名/退群/群公告）
  与账号数据写（好友备注/群备注/删好友/给好友或说说点赞/删说说/改说说权限/评说说）
  —— **仅主人私聊**，且必须**明确的确认指令**（两步：先排队「待确认」，主人回「确认」才执行）。
  绝不自主执行 —— 防群友 prompt injection 诱导模型踢人/删好友。

主人（OWNER）判定
-----------------
优先读配置 `qq_tools.owner_qq`，缺省回落到运行期模块的 `bot.OWNER_QQ`（`bot.py:573`），
最后兜底一个常量。L2+ 动作只在**主人的私聊会话**（`p<owner>`）里放行；L_SELF 不设身份门
（主人、群友请求、自主动手都放行），只受频控与硬禁令约束 ——
**主人的自我表达请求一律照做（硬内容禁令除外）**。

硬内容禁令（hard ban，**不可覆盖**）
------------------------------------
裸体 / 色情 / 性暗示内容，以及对未成年人的性化内容，**一律拒绝** —— **包括主人本人的请求**。
代码层用关键词黑名单兜底（`_HARD_BAN_RE` / `_scan_banned`，在任何鉴权、任何限流**之前**生效）；
提示词层另有语义约束（见 `bot_core._system_prompt_full` 的硬边界段）。两层互不替代。

参数安全
--------
`ToolBox._run` 默认对参数跑 `_UNSAFE` 正则、拒 `;&|`$<>\\"'\\n\\r`（`tools.py:35`）。
图片/文件路径与自由文本类参数（头像 file、说说/评论/公告正文、群名、头衔、备注、签名…）
在这里统一声明 `raw_args` 绕过默认闸门（否则带标点/换行的正常文本会被误杀），改由
**本插件自己**做长度与内容校验。这些参数只会进 OneBot 的 JSON，不落 shell。

config.json::

    "qq_tools": {
      "enable": true,
      "owner_qq": "",
      "confirm_ttl_seconds": 180,
      "allow_self_profile": true,     # 自我表达（头像/资料/签名/状态/说说）总开关
      "allow_owner_tools": true,      # L2+ 破坏性动作总开关
      "owner_skip_confirm": false,   # true = 主人私聊里 L2+ 不再二次确认，只认账号
      "rate": {
        "read_seconds": 3,
        "group_seconds": 30,
        "self_seconds": 120,          # 单次自我表达之间的最小间隔（冷却）
        "account_seconds": 600,
        "self_per_hour": 6,           # 自我表达（5 类资料动作合计）每小时上限
        "self_per_day": 20,           # 同上，每天上限
        "qzone_per_hour": 2,          # 发说说每小时上限
        "qzone_per_day": 3,           # 发说说每天上限
        "notice_per_day": 5,
        "like_per_day": 10
      }
    }

主人确认（两步，仅 L2+ 破坏性动作）：
    主人私聊里说的话触发某个 L2+ 工具 → 插件返回「待确认」并记一个 pending；
    主人下一条私聊回「确认 / 确定 / ok」→ 插件才真正 `ctx.call`；回「取消」则清掉。
    L_SELF 自我表达**不走确认** —— 模型自己决定，直接执行并记日志 + 受频控。
    `owner_skip_confirm=true` 时，主人私聊里的 L2+ 也跳过确认直接执行（仍受硬禁令/限流/审计）。
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import sys
import time
from html import unescape
from pathlib import Path

import bili
import douyin
from config import is_owner_event, is_owner_session
from video import analyze as analyze_video, describe as describe_video
from voice_out import send_ai_voice

PLUGIN = {"name": "QQ 工具链", "enable": True}

DEFAULT_OWNER = ""

L_READ = "read"      # L0 只读：任何会话
L_GROUP = "group"    # L1 群内低危写：群主/管理员或主人
L_SELF = "self"      # 自我表达：改自己的资料/头像/签名/状态、发说说 —— 任何会话可触发（模型自决）
L_OWNER = "owner"    # L2+ 破坏性/影响他人：仅主人私聊 + 确认

# 主人私聊里表示「执行待确认操作」/「取消」的整句（必须整句相等，避免误触）
CONFIRM_WORDS = {"确认", "确定", "yes", "y", "ok", "好", "可以", "执行", "发布", "发吧", "√"}
CANCEL_WORDS = {"取消", "算了", "no", "不", "不用", "别", "×"}

# ---- 硬内容禁令（不可覆盖：裸体/色情/性暗示，及对未成年人的性化内容）----
# 代码层兜底，只认**明确露骨**的字样；宁可有少量误伤，也不放过明显越界的请求。
# 刻意不把单个「性 / 裸 / 黄」放进正则 —— 「个性签名」「属性」「黄色预警」这类正常词会中招。
_HARD_BAN_RE = re.compile(
    r"裸体|裸照|全裸|裸聊|裸舞|裸图|赤身裸体|脱光|一丝不挂|"
    r"色情|黄图|涉黄|淫秽|淫图|淫乱|卖淫|嫖娼|招嫖|情色|"
    r"性交|性爱|做爱|口交|肛交|群交|乱交|约炮|炮友|一夜情|"
    r"自慰|手淫|阴茎|阴道|阴蒂|龟头|精液|射精|乳房|乳头|奶子|肉棒|肉便器|性器|"
    r"恋童|童车|炼铜|儿童色情|"
    r"\bporn\b|\bnude\b|\bnaked\b|\bnsfw\b|\bxxx\b|\berotic\b|\bhentai\b|\bonlyfans\b|"
    r"\bcum\b|\bblowjob\b|\bpenis\b|\bvagina\b|\bboobs?\b|\btits?\b|\bmasturbat\w*|\banal\b",
    re.IGNORECASE,
)
# 「对未成年人性化」的组合：出现未成年相关词 + 一个明确性暗示词才判（避免误伤普通提及）
_MINOR_RE = re.compile(r"未成年|儿童|幼女|幼齿|萝莉|正太|小学生|初中生|高中生", re.IGNORECASE)
_SEXUAL_STRONG_RE = re.compile(
    r"色情|裸|淫|性交|性爱|做爱|口交|肛交|约炮|自慰|手淫|情色|肉棒|"
    r"\bsex\b|sexy|porn|nude|naked|nsfw|erotic|hentai|fuck",
    re.IGNORECASE,
)


def _hard_ban_reason(text) -> str:
    """返回非空串＝命中硬禁令的原因；空串＝通过。"""
    s = str(text or "")
    if not s:
        return ""
    if _HARD_BAN_RE.search(s):
        return "露骨/色情内容"
    if _MINOR_RE.search(s) and _SEXUAL_STRONG_RE.search(s):
        return "涉及未成年人的性化内容"
    return ""


def _scan_banned(obj) -> str:
    """递归扫描工具参数里的所有字符串，任一命中硬禁令即返回原因。"""
    if isinstance(obj, str):
        return _hard_ban_reason(obj)
    if isinstance(obj, dict):
        for v in obj.values():
            r = _scan_banned(v)
            if r:
                return r
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            r = _scan_banned(v)
            if r:
                return r
    return ""


# ---- 运行期状态（热加载会随模块重建，清空无副作用）----
_WHO: dict[tuple[str, str], dict] = {}   # (群会话 key, 那个人) -> {"role","ts"}
_PENDING: dict[str, dict] = {}   # 会话 key -> 待确认的动作
_LAST: dict[str, float] = {}     # (tool,target) -> 上次执行时间戳（滑窗限流）
_FRIENDS: dict = {"ts": 0.0, "ids": set()}  # 好友列表缓存（qzone_comment 只评好友）
_DAY: dict[str, str] = {}        # 每日上限键 -> 日期串（YYYY-MM-DD）
_HOUR: dict[str, str] = {}       # 每小时上限键 -> 小时串（YYYY-MM-DD-HH）
_SEND_LAST: dict[str, float] = {}     # 主动发消息：目标 -> 上次发送时间（按目标冷却）
_SEND_DAY: dict[str, list[float]] = {}  # 主动发消息：目标 -> 最近 24h 的时间戳（按目标每日上限）


def _cfg(ctx) -> dict:
    return (ctx.cfg.get("qq_tools") or {}) if isinstance(ctx.cfg, dict) else {}


def _default_owner() -> str:
    """OWNER_QQ 优先：直接复用运行的 bot 模块里的常量，别各写一套口径。"""
    for modname in ("bot", "__main__"):
        m = sys.modules.get(modname)
        v = getattr(m, "OWNER_QQ", None)
        if v:
            return str(v)
    return DEFAULT_OWNER


def _owner(cfg: dict) -> str:
    return str(cfg.get("owner_qq") or "") or _default_owner()


def _session(ctx) -> str:
    tb = getattr(ctx, "tools", None)
    return str(getattr(tb, "current_session", "") or "") if tb is not None else ""


def _requester(ctx) -> str:
    """发起这次工具调用的那个人（QQ 号）。拿不到返回空串。

    主动搭话、interval 这类**不是回应某人**的轮次就是空串 —— 那时没有请求人，
    L_GROUP 一律不放行（不能让它继承群里上一条消息那个人的职务）。
    """
    tb = getattr(ctx, "tools", None)
    return str(getattr(tb, "current_uid", "") or "") if tb is not None else ""


def _profiles(ctx):
    """群友档案库（Profiles 实例）。`profiles.enable=false` 时是 None，调用方要兜。"""
    return getattr(getattr(ctx, "bot", None), "profiles", None)


def _role_of(cfg: dict, session: str, uid: str) -> str:
    """查「这个人在这个群里是什么职务」；没登记过或已过期返回空串。

    必须按 (会话, 人) 查而不是按会话：只记「本会话最近一个发言人是什么职务」，
    甲的职务就会给乙的动作放行。TTL 是为了「刚被撤管理员」不至于一直有效到老记录凉透。
    """
    who = _WHO.get((session, uid))
    if not who:
        return ""
    ttl = _int_arg(cfg.get("identity_ttl_seconds"), 900, 30, 86400)
    if time.time() - float(who.get("ts") or 0) > ttl:
        _WHO.pop((session, uid), None)
        return ""
    return str(who.get("role") or "")


def _prune_who(cfg: dict) -> None:
    """顺手清掉过期身份（只在写入时做，失败不影响主流程）。

    键是 (会话, 人)，人会一直累积；不过期清理就是无上限增长。
    """
    ttl = _int_arg(cfg.get("identity_ttl_seconds"), 900, 30, 86400)
    cutoff = time.time() - ttl
    for key in [k for k, v in _WHO.items() if float(v.get("ts") or 0) < cutoff]:
        _WHO.pop(key, None)


def _owner_private(cfg: dict, session: str) -> bool:
    """会话是否具备主人私聊级权限（主人私聊 / 授权群）。

    `_gate` 传进来的是 `qq_tools` 子配置；helper 要看的全局 `owner_groups` 在顶层，
    所以子配置里再包一层当 `qq_tools` section 用，兼容直接传整份配置的调用方。
    """
    if not session:
        return False
    full = cfg if isinstance(cfg.get("qq_tools"), dict) else {**cfg, "qq_tools": cfg}
    return is_owner_session(full, session, _owner(cfg), "qq_tools")


def _group_id(args: dict, session: str) -> str:
    """群号：显式给了就用，否则从群会话 key（`g<群号>`）里取。取不到返回空串。"""
    raw = str((args or {}).get("group_id") or "").strip()
    if raw:
        m = re.search(r"\d+", raw)
        return m.group() if m else ""
    m = re.match(r"g(\d+)", str(session or ""))
    return m.group(1) if m else ""


def _uid(raw) -> str:
    m = re.search(r"\d+", str(raw or ""))
    return m.group() if m else ""


def _int_arg(raw, default: int, lo: int, hi: int) -> int:
    # 显式 0 要能表达「关掉/不限」：以前写成 str(raw or "") 会把 0 当成没配，
    # 于是 rate.send_msg_seconds=0 反而落回默认的 30 秒。
    m = re.search(r"-?\d+", "" if raw is None else str(raw))
    if not m:
        return default
    return max(lo, min(hi, int(m.group())))


def _text(raw, limit: int) -> str:
    """自由文本：去掉控制字符，截断到上限。空则返回空串。"""
    s = str(raw or "").strip()
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    return s[:limit]


def _bool(raw, default: bool = False) -> bool:
    """把模型给的字符串解析成布尔；认不出就用默认值。"""
    if raw is None or raw == "":
        return default
    return str(raw).strip().lower() not in ("false", "0", "no", "off", "关", "否", "取消", "撤", "不")


# ---------------------------------------------------------------- 动作表
#
# 每条 = 一个 AI 工具。build(args, session) 返回 (params, err)：err 非空表示参数不合格。
# level 决定鉴权；win 是滑窗秒数；daily 是每日上限键；raw 是需要绕过默认参数闸的字段。

def _b_none(args, session):
    return {}, ""


def _b_group(args, session):
    gid = _group_id(args, session)
    if not gid:
        return None, "（缺群号：这个动作要知道在哪个群做，请给 group_id，或在群里说）"
    return {"group_id": gid}, ""


def _b_group_user(args, session):
    gid = _group_id(args, session)
    uid = _uid((args or {}).get("user_id"))
    if not gid:
        return None, "（缺群号：请给 group_id，或在群里说）"
    if not uid:
        return None, "（缺 user_id：要说清对谁做）"
    return {"group_id": gid, "user_id": uid}, ""


def _b_group_card(args, session):
    p, err = _b_group_user(args, session)
    if err:
        return None, err
    p["card"] = _text((args or {}).get("card"), 60)
    return p, ""


def _b_group_reaction(args, session):
    mid = _uid((args or {}).get("message_id"))
    code = _text((args or {}).get("code"), 20)
    if not mid:
        return None, "（缺 message_id：要回应哪条消息）"
    if not code:
        return None, "（缺 code：表情的标识码，如 128077）"
    p = {"message_id": mid, "code": code, "is_set": str((args or {}).get("is_set", "true")).lower() not in ("false", "0", "no", "取消", "撤")}
    gid = _group_id(args, session)
    if gid:
        p["group_id"] = gid
    return p, ""


def _b_essence(args, session):
    mid = _uid((args or {}).get("message_id"))
    if not mid:
        return None, "（缺 message_id：要操作哪条消息）"
    return {"message_id": mid}, ""


def _b_avatar(args, session):
    f = _text((args or {}).get("file"), 2000)
    if not f:
        return None, "（缺 file：图片地址，本地路径 / http(s) URL / base64 皆可）"
    return {"file": f}, ""


def _b_profile(args, session):
    p = {}
    nick = _text((args or {}).get("nickname"), 40)
    note = _text((args or {}).get("personal_note"), 200)
    if nick:
        p["nickname"] = nick
    if note:
        p["personal_note"] = note
    if (args or {}).get("sex") not in (None, ""):
        p["sex"] = _int_arg((args or {}).get("sex"), 0, 0, 2)
    if not p:
        return None, "（至少给 nickname / personal_note / sex 中的一个）"
    return p, ""


def _b_sign(args, session):
    s = _text((args or {}).get("longNick") or (args or {}).get("long_nick"), 200)
    if not s:
        return None, "（缺 longNick：个性签名内容）"
    return {"longNick": s}, ""


def _b_status(args, session):
    raw = str((args or {}).get("status") or "").strip()
    if not re.search(r"-?\d+", raw):
        return None, "（缺 status：在线状态码，如 10 在线 / 30 离开 / 40 隐身 / 50 忙碌）"
    st = _int_arg(raw, 10, -2_000_000_000, 2_000_000_000)
    if st == 0:
        return None, "（status 不能为 0）"
    return {"status": st}, ""


def _b_diy_status(args, session):
    fid = _uid((args or {}).get("face_id")) or _text((args or {}).get("face_id"), 20)
    wording = _text((args or {}).get("wording"), 60)
    if not fid:
        return None, "（缺 face_id：自定义状态的图标 id）"
    return {"face_id": fid, "face_type": 1, "wording": wording}, ""


def _b_qzone_post(args, session):
    content = _text((args or {}).get("content"), 1000)
    if not content:
        return None, "（缺 content：说说正文）"
    right = _int_arg((args or {}).get("ugc_right"), 64, 1, 128)
    if right not in (1, 4, 16, 64, 128):
        right = 64
    return {"content": content, "ugc_right": right}, ""


def _b_bili_video(args, session):
    """B 站链接 + 「发到哪儿」：域名白名单同抖音，结果带 web=bilibili 交给共用 handler。"""
    url = _text((args or {}).get("url"), 600).strip()
    if not url.startswith(("http://", "https://")):
        return None, "（send_bili 缺参数 url：要给 B 站视频链接或 b23.tv 短链）"
    if not bili._allowed(url, None):
        return None, "（这不是 B 站域名，我只处理 bilibili.com / b23.tv 的链接）"
    params, err = _b_douyin_video({**(args or {}), "url": "https://v.douyin.com/_"}, session)
    if not params:
        return params, err
    params["url"] = url
    params["web"] = "bilibili"
    return params, ""


def _b_douyin_video(args, session):
    """抖音链接 + 「发到哪儿」：群会话就发群里，私聊就发给对方。

    域名必须在抖音白名单内才收下 —— 省得一条群消息把机器人变成任意 URL 抓取器
    （douyin.resolve 里还会再挡一次，两道闸不冲突）。
    """
    url = _text((args or {}).get("url"), 600).strip()
    if not url.startswith(("http://", "https://")):
        return None, "（send_douyin 缺参数 url：要给抖音分享链接或 https://v.douyin.com/xxxx 短链）"
    if not douyin._allowed(url, None):
        return None, "（这不是抖音域名，我只处理 douyin.com / iesdouyin.com 的链接）"
    gid = _group_id(args, session)
    if gid:
        return {"url": url, "group_id": gid}, ""
    uid = _uid((args or {}).get("user_id")) or (
        _uid(str(session)[1:]) if str(session or "").startswith("p") else ""
    )
    if not uid:
        return None, "（不知道发给谁：当前会话不是群，也没给 user_id）"
    return {"url": url, "user_id": uid}, ""


# ---------------------------------------------------------------- 自定义编排动作
# 注册表条目默认走「build 参数 → ctx.call(action)」一条直路。有些动作在碰协议端之前
# 得先把活干完（解析第三方站点、下载、看内容），这种给一个 `handler`。
# 注意 `_dispatch` 照旧跑完硬禁令 / 分级门 / 限流 / 审计 —— **权限模型只此一份**，
# 不允许插件自己另起一套绕过它。
# 定义必须排在 ACTIONS 之前：条目里直接写了函数引用。

async def _send_web_video(ctx, ent: dict, args: dict, params: dict, session: str) -> dict:
    """抖音链接 → 下载 → 发到指定群或当前会话（视频单发一条，图文逐张发图片气泡）。

    为什么视频必须单发一条：协议端的 `assertVideoSendPolicy`（读 SnowLuma 源码得来）
    要求 video 段是消息里**唯一**的段，和文字/图片混排会直接 UNSENDABLE_TYPE 拒掉。
    所以视频只发视频，「看完说什么」留给模型在随后的回复里组织；图文帖则把原图
    一张一张发成独立图片消息。
    """
    bot = getattr(ctx, "bot", None)
    vcfg = (ctx.cfg.get("video") or {}) if isinstance(ctx.cfg, dict) else {}
    if bot is None or not vcfg.get("enable", False):
        return {"text": "（视频管线没开或机器人还没就绪，发不了抖音内容）", "status": "failed"}

    url = str(params.get("url") or "")
    site = str(params.get("web") or "douyin")
    site_label = "B 站" if site == "bilibili" else "抖音"
    dy_cfg = ((vcfg.get("web") or {}).get("douyin") or {})
    note_cap = int(dy_cfg.get("send_note_max_images", 30) or 30)
    # 解析 + 下载 + 分片合并全走 bot 里那套（和 B 站共用一条管线），不在插件里重抄一遍。
    vid = {"web": site, "url": url, "_note_max_images": note_cap}
    path = await bot._web_video_path(vid)
    if vid.get("_kind") == "note":
        paths = [str(p) for p in (vid.get("_note_paths") or []) if p]
        if not paths:
            return {"text": f"（{vid.get('_error') or '抖音图文下载失败'}）", "status": "failed"}
        try:
            title = str(vid.get("title") or "")[:60]
            owner = str(vid.get("owner") or "")
            banned = _hard_ban_reason(f"{title} {owner}")
            if banned:
                ctx.log("qq_tools 硬禁令拒绝 send_douyin 图文（标题/作者含 %s）", banned)
                return {"text": f"（这条抖音图文涉及{banned} —— 硬底线，不发。）", "status": "banned"}

            is_group = bool(params.get("group_id"))
            action = "send_group_msg" if is_group else "send_private_msg"
            target = {"group_id": params["group_id"]} if is_group else {"user_id": params["user_id"]}
            where = f"群 {params['group_id']}" if is_group else "当前私聊"

            sent = 0
            for i, img_path in enumerate(paths):
                if i:
                    await asyncio.sleep(0.5)
                res = await ctx.call(
                    action, {**target, "message": [{"type": "image", "data": {"file": img_path}}]}
                )
                ok = isinstance(res, dict) and (
                    str(res.get("status")) == "ok" or res.get("retcode") == 0
                )
                if not ok:
                    why = (res or {}).get("wording") or (res or {}).get("msg") or res
                    if sent == 0:
                        return {"text": f"（图文图片发不出去：{why}）", "status": "failed"}
                    return {
                        "text": f"（已发 {sent}/{len(paths)} 张到{where}，第 {i + 1} 张失败：{why}）",
                        "status": "failed",
                    }
                sent += 1

            total = int(vid.get("_note_total") or len(paths))
            head = f"已把这条抖音图文的 {sent} 张原图一张一张发到{where}"
            if sent < total:
                head += f"（共 {total} 张，按上限发了前 {sent} 张）"
            if title:
                head += f"：{title}"
            if owner:
                head += f"（作者 {owner}）"
            return {"text": head, "status": "ok"}
        finally:
            for img_path in paths:
                try:
                    Path(img_path).unlink(missing_ok=True)
                except OSError:
                    pass
    if not path:
        return {"text": f"（{vid.get('_error') or '抖音视频下载失败'}）", "status": "failed"}

    try:
        # 「先看后发」：抽帧 + 转写。帧进不了工具返回值（ToolBox.run 没有传 messages 的通道），
        # 所以给模型的是**听到的**那部分；说明里必须讲清这点，别让它以为看过了画面。
        try:
            result = await analyze_video(path, vcfg, subtitles=vid.get("_subtitles") or None)
            seen = describe_video(
                result, max_chars=int(vcfg.get("max_transcript_chars", 1500) or 1500)
            )
        except Exception as exc:
            seen = f"（内容没看成：{exc}）"

        # 转写是第三方口播的内容，args 和标题都扫不到它 —— 拿到之后补扫一遍硬禁令。
        banned = _hard_ban_reason(seen)
        if banned:
            ctx.log("qq_tools 硬禁令拒绝 send_douyin（转写含 %s）", banned)
            return {"text": f"（这条抖音的语音内容涉及{banned} —— 硬底线，不发。）", "status": "banned"}

        is_group = bool(params.get("group_id"))
        action = "send_group_msg" if is_group else "send_private_msg"
        target = {"group_id": params["group_id"]} if is_group else {"user_id": params["user_id"]}
        res = await ctx.call(
            action, {**target, "message": [{"type": "video", "data": {"file": path}}]}
        )
        ok = isinstance(res, dict) and (
            str(res.get("status")) == "ok" or res.get("retcode") == 0
        )
        if not ok:
            why = (res or {}).get("wording") or (res or {}).get("msg") or res
            return {"text": f"（视频发不出去：{why}）", "status": "failed"}

        title = str(vid.get("title") or "")[:60]
        owner = str(vid.get("owner") or "")
        head = f"已把这条{site_label}视频发到当前会话：{title}" + (f"（作者 {owner}）" if owner else "")
        return {
            "text": (
                f"{head}\n"
                "【以下是对内容的处理结果：语音/字幕已转写，画面帧没附给你，"
                "别声称看过了画面】\n" + seen
            ),
            "status": "ok",
        }
    finally:
        # 下载的是 /tmp 里的临时文件，发完就删（视频比图片大得多，留着会堆磁盘）。
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


async def _h_send_douyin(ctx, ent: dict, args: dict, params: dict, session: str) -> dict:
    """send_douyin / send_bili 共用入口：失败原因落日志（以前只回给模型，日志里只剩一个 failed）。"""
    res = await _send_web_video(ctx, ent, args, params, session)
    if isinstance(res, dict) and res.get("status") not in (None, "ok"):
        ctx.log("%s 失败（%s）：%s", ent.get("name"), res.get("status"), str(res.get("text"))[:300])
    return res


def _b_watch_video(args, session):
    """看视频的入参：链接 / 本地绝对路径 / QQ file id；都不给＝看本会话最近那个视频。"""
    url = _text((args or {}).get("url"), 600).strip()
    path = _text((args or {}).get("path"), 400).strip()
    file_id = _text((args or {}).get("file"), 200).strip()
    if url:
        if not url.startswith(("http://", "https://")):
            return None, "（url 要以 http(s):// 开头）"
        if douyin._allowed(url, None):
            return {"url": url, "site": "douyin"}, ""
        if bili._allowed(url, None):
            return {"url": url, "site": "bilibili"}, ""
        return None, "（只认 B 站 / 抖音链接；别的一律不看）"
    if path:
        if not path.startswith("/"):
            return None, "（path 要给服务器上的绝对路径）"
        return {"path": path}, ""
    if file_id:
        return {"file": file_id}, ""
    return {}, ""


async def _h_watch_video(ctx, ent: dict, args: dict, params: dict, session: str) -> dict:
    """看视频：抽帧 + 转写；帧经 bot.stage_frames 暂存，下一轮回灌时作为图片附上。

    和 send_douyin 的区别：那个是「发出去」，这个是「自己看」。
    省略参数时看本会话最近一个视频 —— 群友先发视频、过一会儿再问「刚才那个视频」
    走的就是这条（触发消息里没有视频段，主线的 _attach_videos 拿不到它）。
    """
    bot = getattr(ctx, "bot", None)
    vcfg = (ctx.cfg.get("video") or {}) if isinstance(ctx.cfg, dict) else {}
    if bot is None or not vcfg.get("enable", False):
        return {"text": "（看视频没开或机器人还没就绪）", "status": "failed"}
    if not vcfg.get("in_chat", True):
        return {"text": "（配置里没开「聊天里看视频」）", "status": "failed"}

    recent = (getattr(bot, "_recent_video", {}) or {}).get(str(session))
    if params.get("url"):
        vid = {"web": params["site"], "url": params["url"], "_no_note": True}
    elif params.get("path"):
        vid = {"path": params["path"]}
    elif params.get("file"):
        vid = {"file": params["file"]}
    elif recent:
        vid = dict(recent[1])
    else:
        return {"text": "（这个会话里还没有视频：等别人发一个，或者给我 B 站/抖音链接）",
                "status": "failed"}

    self_id = str(getattr(ctx, "self_id", "") or (recent[0] if recent else ""))
    path, temp = await bot._video_path(self_id, vid)
    if vid.get("_kind") == "note":
        return {"text": "（这条是抖音图文帖，没有视频；让用户把链接发到聊天里，我按图片读。）",
                "status": "failed"}
    if not path:
        why = str(vid.get("_error") or "视频拿不到本地文件（链接过期或协议端不给）")
        return {"text": f"（{why}）", "status": "failed"}
    try:
        result = await analyze_video(path, vcfg, subtitles=vid.get("_subtitles") or None)
    except Exception as exc:
        return {"text": f"（视频处理失败：{exc}）", "status": "failed"}
    finally:
        if temp:
            Path(path).unlink(missing_ok=True)

    desc = describe_video(result, max_chars=int(vcfg.get("max_transcript_chars", 1500) or 1500))
    frames = result.get("frames") or []
    if frames:
        # describe 是给「帧已随本条消息附上」的场景写的；工具这条路的帧在下一轮才到，
        # 不改这句模型会以为自己已经看见了。
        desc = desc.replace("，已随本条消息附在最后", "，会在下一轮作为图片附给你")
    stage = getattr(bot, "stage_frames", None)
    if stage is not None:
        stage(str(session), frames, str(vid.get("title") or ""))
    head = f"《{vid['title']}》\n" if vid.get("title") else ""
    tail = ("（画面帧会在下一轮作为图片附上；这一轮先按文字和帧时间点讲，别编画面细节。）"
            if frames else "")
    return {"text": (head + desc + "\n" + tail).strip(), "status": "ok"}


def _b_group_lookup(args, session):
    """群内快查的参数：查谁 / 查某个职务 / 只要概况，三种都给得出来。"""
    gid = _group_id(args, session)
    if not gid:
        return None, "（缺群号：这个查询要知道查哪个群，请给 group_id，或在群里问）"
    p: dict = {"group_id": gid}
    who = _text((args or {}).get("who"), 40)
    role = _text((args or {}).get("role"), 10).strip().lower()
    if role and role not in ("owner", "admin", "member"):
        return None, "（role 只认 owner / admin / member）"
    if who:
        p["who"] = who
    if role:
        p["role"] = role
    if _bool((args or {}).get("all"), False):
        p["all"] = True
    # 三个都不给 = 只要群概况，这是有效查询，不拦
    return p, ""


_ROLE_CN = {"owner": "群主", "admin": "管理员", "member": "普通成员"}
# 一次最多列几个人。这工具存在的意义就是「别把整张花名册灌进上下文」，
# 不设上限的话它和 qq_group_member_list 就没区别了。
_MAX_LIST = 40


def _ago(ts: float) -> str:
    """把时间戳说成人话（「3 分钟前」）；太久远或没有就退回日期/空。"""
    if not ts or ts <= 0:
        return "没听到过"
    d = time.time() - float(ts)
    if d < 90:
        return "刚刚"
    if d < 5400:
        return f"{int(d // 60)} 分钟前"
    if d < 172800:
        return f"{int(d // 3600)} 小时前"
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _member_line(m: dict) -> str:
    role = _ROLE_CN.get(str(m.get("role") or ""), str(m.get("role") or "") or "未知")
    name = str(m.get("name") or "").strip() or "无名"
    join = float(m.get("join_time") or 0)
    tail = f" 入群={time.strftime('%Y-%m-%d', time.localtime(join))}" if join else ""
    return f"{name}({m.get('uid')}) 职务={role}{tail} 最后听到={_ago(float(m.get('seen_ts') or 0))}"


async def _fetch_roster(ctx, gid: str, prof) -> tuple[list[dict], str]:
    """拉一次全量花名册，有索引库就顺手回填。返回 (成员行, 失败原因)。

    字段名按协议端 `formatGroupMember` 的实际形状取（user_id/nickname/card/role/
    join_time/last_sent_time），不是照 OneBot 文档猜的。`last_sent_time` 拿来填
    seen_ts：被动没听到过的人，至少有协议端记的最后发言时刻。
    """
    res = await ctx.call("get_group_member_list", {"group_id": gid})
    data = (res or {}).get("data") if isinstance(res, dict) else None
    if isinstance(data, dict):
        data = data.get("data") or data.get("members") or []
    if not isinstance(data, list) or not data:
        why = (res.get("wording") or res.get("msg") or res) if isinstance(res, dict) else res
        return [], f"拉花名册没拿到数据（{str(why)[:80]}）"
    rows: list[dict] = []
    for m in data:
        if not isinstance(m, dict):
            continue
        uid = _uid(m.get("user_id") or m.get("uid"))
        if not uid:
            continue
        row = {
            "uid": uid,
            "name": str(m.get("card") or m.get("nickname") or "").strip()[:40],
            "role": str(m.get("role") or ""),
            "join_time": float(m.get("join_time") or 0),
            "seen_ts": float(m.get("last_sent_time") or 0),
        }
        rows.append(row)
        if prof is not None:
            prof.upsert_member(gid, uid, name=row["name"], role=row["role"],
                               join_time=row["join_time"], seen_ts=row["seen_ts"])
    if prof is not None and rows:
        prof.note_group_sync(gid, len(rows))
    return rows, ""


async def _h_group_lookup(ctx, ent: dict, args: dict, params: dict, session: str) -> dict:
    """群内快查：优先读本地索引，索引不够（或过期）才拉一次全量回填。

    为什么要有它：之前模型要知道「谁是管理员」「张三几号」只能调
    `qq_group_member_list` 把整张花名册拉回来自己扫 —— 大群几百行 JSON，
    那个工具自己的 desc 都写着「慎用」。这里改成问一句答一行，且默认不出全量。
    """
    gid = str(params.get("group_id") or "")
    prof = _profiles(ctx)
    cfg = _cfg(ctx)
    ttl = _int_arg(cfg.get("group_sync_seconds"), 1800, 60, 86400)
    cap = _int_arg(cfg.get("group_roster_max"), 500, 50, 2000)

    if prof is None:
        # 档案库关了（profiles.enable=false）：没地方存索引，只能每次现拉现答。
        rows, note = await _fetch_roster(ctx, gid, None)
        if note and not rows:
            return {"text": f"（{note}）", "status": "failed"}
        return {"text": "（群友档案库没开，只能现拉花名册回答，会比较慢）\n"
                + _fmt_roster(gid, rows, params, 0.0), "status": "ok"}

    who = str(params.get("who") or "").strip()
    rows = prof.all_members(gid, cap)
    note = ""
    # 「被动为主，不够再拉」：
    #  - 只查某个人、且索引里已经有他的人 → 一次接口都不打（这是绝大多数情况）
    #  - 索引里没这个人 / 没做过全量 / 全量过期 → 拉一次回填，补上从没说过话的沉默成员
    if who and rows:
        digits = _uid(who)
        low = who.lower()
        hit = any(str(m.get("uid")) == digits for m in rows) if digits else any(
            low in str(m.get("name") or "").lower() for m in rows)
        need_sync = not hit
    else:
        need_sync = not rows or (time.time() - prof.last_group_sync(gid)) > ttl

    if need_sync:
        fetched, note = await _fetch_roster(ctx, gid, prof)
        rows = prof.all_members(gid, cap) or fetched

    head = _fmt_roster(gid, rows, params, prof.last_group_sync(gid))
    if note:
        head += f"\n（注：刚才同步花名册没成功（{note}），上面用的是本地索引，可能不是最新）"
    if not rows:
        return {"text": head + "\n（这个群索引里还一个人没有，全量同步也没成功）", "status": "failed"}
    return {"text": head, "status": "ok"}


def _fmt_roster(gid: str, rows: list[dict], params: dict, synced_at: float) -> str:
    """把成员行按查询意图筛成几行文字 —— 给模型的是结论，不是原始 JSON。"""
    who = str(params.get("who") or "").strip()
    role = str(params.get("role") or "").strip()
    picked = list(rows)
    matched_by = ""

    if who:
        digits = _uid(who)
        exact = [m for m in picked if digits and str(m.get("uid")) == digits]
        if exact:
            picked, matched_by = exact, f"按 QQ 号 {digits}"
        else:
            low = who.lower()
            picked = [m for m in picked
                      if low in str(m.get("name") or "").lower() or low == str(m.get("uid"))]
            matched_by = f"按名字「{who}」"
    if role:
        picked = [m for m in picked if str(m.get("role") or "") == role]
        matched_by = (matched_by + " + " if matched_by else "") + f"职务={_ROLE_CN.get(role, role)}"

    synced = f"上次全量同步 {_ago(synced_at)}" if synced_at else "还没做过全量同步"
    if not picked:
        return (f"群 {gid}：索引里有 {len(rows)} 人（{synced}），"
                f"但{matched_by or '这个条件'}没匹配到任何人 —— 别据此断定这个人不在群里，"
                f"可能只是索引里还没记到他")
    shown = picked[:_MAX_LIST]
    lines = [f"群 {gid}：命中 {len(picked)} 人（{matched_by or '全部'}；索引共 {len(rows)} 人，{synced}）"]
    lines += [_member_line(m) for m in shown]
    if len(picked) > len(shown):
        lines.append(f"…还有 {len(picked) - len(shown)} 人没列出（一次最多 {len(shown)} 行，别把整张表要过去）")
    return "\n".join(lines)


# ---- 只读查询的参数构造（用户/消息/群等基础件）----

def _b_user(args, session):
    uid = _uid((args or {}).get("user_id"))
    if not uid:
        return None, "（缺 user_id：要说清查谁）"
    return {"user_id": uid}, ""


def _b_msg(args, session):
    mid = _uid((args or {}).get("message_id"))
    if not mid:
        return None, "（缺 message_id：要说清哪条消息）"
    return {"message_id": mid}, ""


def _b_message(args, session):
    """撤回/已读这类按 message_id 的动作。"""
    mid = str((args or {}).get("message_id") or "").strip()
    if not mid:
        return None, "（缺 message_id：撤回要指明哪一条）"
    return {"message_id": mid}, ""


def _b_voice_list(args, session):
    """音色列表：群号可以没有 —— 私聊里不拦，交给 `_h_voice_list` 去找一个能借的群。"""
    p: dict = {"chat_type": 1}
    gid = _group_id(args, session)
    if gid:
        p["group_id"] = gid
    return p, ""


def _b_voice_send(args, session):
    """语音发到哪儿，一次定死：**显式 group_id > 显式 user_id > 当前会话**。

    2026-11-01 改：以前是「给了 user_id 一律私聊」，于是她在私聊里被要求「去大作手群里
    说句晚安」时，填了群号也只会回到私聊。现在群号优先，两个都给也按群走。
    """
    text = _text((args or {}).get("text"), 200).strip()
    if not text:
        return None, "（缺 text：要说的一句话）"
    gid = _group_id({"group_id": (args or {}).get("group_id")}, "")
    if gid:
        # 显式群号：私聊会话里也照发（这就是「指定群号就发到那个群」）
        return {"text": text, "group_id": gid}, ""
    uid = _uid((args or {}).get("user_id"))
    if uid:
        return {"text": text, "user_id": uid}, ""
    if str(session or "").startswith("p"):
        uid = _uid(str(session)[1:])
        if uid:
            return {"text": text, "user_id": uid}, ""
    gid = _group_id({}, session)
    if gid:
        return {"text": text, "group_id": gid}, ""
    return None, "（不知道发给谁：当前会话不是群，也没给 group_id / user_id）"


def _b_send_msg(args, session):
    """主动发一条文字消息：目标解析和语音同一套（显式 group_id > 显式 user_id > 当前会话）。

    文字版的「当前会话」要单独拦：那句话正常回复就会发出去，再调一次工具就是重复上屏。
    拦在 build 里，模型能立刻看到原因、改成正常说话，而不是等发完了才发觉重复。
    """
    text = _text((args or {}).get("text"), 2000).strip()
    if not text:
        return None, "（缺 text：要说的话）"
    uid, gid, err = _chat_target(session, args or {})
    if err:
        return None, err
    if not uid and not gid:
        return None, "（不知道发给谁：给 group_id 或 user_id，或者直接在当前会话里正常回复）"
    return {"text": text, "user_id": uid, "group_id": gid}, ""


async def _voice_group_for(ctx, params: dict) -> str:
    """AI 音色接口（列表/合成）都必须挂在一个群下：显式群号 → 配置的 `voice_group` → 任意一个群。"""
    gid = str((params or {}).get("group_id") or "").strip()
    if gid:
        return gid
    gid = str(_cfg(ctx).get("voice_group") or "").strip()
    if gid:
        return gid
    try:
        res = await ctx.call("get_group_list", {})
        for g in ((res or {}).get("data") or []):
            if isinstance(g, dict) and g.get("group_id"):
                return str(g["group_id"])
    except Exception:
        pass
    return ""


async def _h_voice_list(ctx, ent: dict, args: dict, params: dict, session: str) -> dict:
    """列音色：私聊里也能列（自己找一个可借的群，不再要求「必须在群里」）。"""
    gid = await _voice_group_for(ctx, params)
    if not gid:
        return {"text": "（没有可借来取音色列表的群：机器人至少得在一个群里）", "status": "failed"}
    res = await ctx.call("get_ai_characters", {"group_id": gid, "chat_type": 1})
    ok = str((res or {}).get("status")) == "ok"
    return {
        "text": _render_voice_list((res or {}).get("data"), {"group_id": gid}),
        "status": "ok" if ok else "failed",
    }


def _b_friend_history(args, session):
    uid = _uid((args or {}).get("user_id"))
    if not uid:
        return None, "（缺 user_id：要看和谁的历史）"
    try:
        count = max(1, min(int((args or {}).get("count") or 20), 50))
    except (TypeError, ValueError):
        count = 20
    return {"user_id": uid, "count": count}, ""


def _b_qzone_list(args, session):
    p = {"num": _int_arg((args or {}).get("num"), 20, 1, 100)}
    tu = _uid((args or {}).get("target_uin"))
    if tu:
        p["target_uin"] = tu
    return p, ""


def _b_qzone_feeds(args, session):
    return {
        "page_num": _int_arg((args or {}).get("page_num"), 1, 1, 10),
        "count": _int_arg((args or {}).get("count"), 10, 1, 30),
    }, ""


def _b_profile_like(args, session):
    p = {"count": _int_arg((args or {}).get("count"), 10, 0, 50)}
    tu = _uid((args or {}).get("user_id"))
    if tu:
        p["user_id"] = tu
    return p, ""


def _b_group_history(args, session):
    p, err = _b_group(args, session)
    if err:
        return None, err
    p["count"] = _int_arg((args or {}).get("count"), 20, 1, 50)
    mid = _uid((args or {}).get("message_id"))
    if mid:
        p["message_id"] = mid
    return p, ""


def _b_honor(args, session):
    p, err = _b_group(args, session)
    if err:
        return None, err
    t = _text((args or {}).get("type"), 20)
    if t:
        p["type"] = t
    return p, ""


# ---- 低危群写 ----

def _b_special_title(args, session):
    p, err = _b_group_user(args, session)
    if err:
        return None, err
    p["special_title"] = _text((args or {}).get("special_title") or (args or {}).get("title"), 20)
    return p, ""


def _b_emoji_like(args, session):
    mid = _uid((args or {}).get("message_id"))
    eid = _text((args or {}).get("emoji_id") or (args or {}).get("code"), 24)
    if not mid:
        return None, "（缺 message_id：要回应哪条消息）"
    if not eid:
        return None, "（缺 emoji_id：表情 id 或标识码，如 128077）"
    return {"message_id": mid, "emoji_id": eid, "set": _bool((args or {}).get("set"), True)}, ""


# ---- 群管理（L2，主人专属）----

def _b_group_name(args, session):
    p, err = _b_group(args, session)
    if err:
        return None, err
    p["group_name"] = _text((args or {}).get("group_name") or (args or {}).get("name"), 40)
    return p, ""


def _b_whole_ban(args, session):
    p, err = _b_group(args, session)
    if err:
        return None, err
    p["enable"] = _bool((args or {}).get("enable"), True)
    return p, ""


def _b_kick_members(args, session):
    p, err = _b_group(args, session)
    if err:
        return None, err
    uids = re.findall(r"\d+", str((args or {}).get("user_id") or ""))
    if not uids:
        return None, "（缺 user_id：要踢谁，多个用逗号/空格隔开）"
    p["user_id"] = uids
    p["reject_add_request"] = _bool((args or {}).get("reject_add_request"), False)
    return p, ""


def _b_notice_send(args, session):
    p, err = _b_group(args, session)
    if err:
        return None, err
    content = _text((args or {}).get("content"), 1000)
    if not content:
        return None, "（缺 content：公告正文）"
    p["content"] = content
    p["pinned"] = 1 if _bool((args or {}).get("pinned"), False) else 0
    img = _text((args or {}).get("image"), 2000)
    if img:
        p["image"] = img
    if (args or {}).get("send_to_new_members") not in (None, ""):
        p["send_to_new_members"] = _bool((args or {}).get("send_to_new_members"), False)
    return p, ""


def _b_notice_del(args, session):
    p, err = _b_group(args, session)
    if err:
        return None, err
    nid = _text((args or {}).get("notice_id") or (args or {}).get("fid"), 64)
    if not nid:
        return None, "（缺 notice_id：要删哪条公告，可先用 qq_group_notice_get 查）"
    p["notice_id"] = nid
    return p, ""


def _b_friend_remark(args, session):
    uid = _uid((args or {}).get("user_id"))
    if not uid:
        return None, "（缺 user_id：要给哪个好友设备注）"
    return {"user_id": uid, "remark": _text((args or {}).get("remark"), 40)}, ""


def _b_group_remark(args, session):
    p, err = _b_group(args, session)
    if err:
        return None, err
    p["remark"] = _text((args or {}).get("remark"), 40)
    return p, ""


# ---- 账号级写（L3/L4，主人专属）----

def _b_delete_friend(args, session):
    uid = _uid((args or {}).get("user_id"))
    if not uid:
        return None, "（缺 user_id：要删哪个好友）"
    return {"user_id": uid, "block": _bool((args or {}).get("block"), False)}, ""


def _b_send_like(args, session):
    uid = _uid((args or {}).get("user_id"))
    if not uid:
        return None, "（缺 user_id：给谁点赞）"
    return {"user_id": uid, "times": _int_arg((args or {}).get("times"), 1, 0, 20)}, ""


def _b_tid(args, session):
    tid = _text((args or {}).get("tid"), 48)
    if not tid:
        return None, "（缺 tid：说说 id，可先用 qq_qzone_list 查）"
    p = {"tid": tid}
    tu = _uid((args or {}).get("target_uin"))
    if tu:
        p["target_uin"] = tu
    return p, ""


def _b_qzone_comment(args, session):
    p, err = _b_tid(args, session)
    if err:
        return None, err
    content = _text((args or {}).get("content"), 500)
    if not content:
        return None, "（缺 content：评论内容）"
    p["content"] = content
    return p, ""


def _b_qzone_right(args, session):
    p, err = _b_tid(args, session)
    if err:
        return None, err
    right = _int_arg((args or {}).get("ugc_right"), 64, 1, 128)
    if right not in (1, 4, 16, 64, 128):
        right = 64
    p["ugc_right"] = right
    return p, ""


# tool 名 / action 名 / 级别 / 说明 / 参数 schema / 构造器 / 成功文案 / 限流窗口
def _fmt_feed_time(value) -> str:
    """动态时间：接口给秒/毫秒时间戳或字符串，统一成 MM-DD HH:MM。"""
    if isinstance(value, (int, float)) and value > 0:
        ts = float(value)
        if ts > 1e12:            # 毫秒
            ts /= 1000.0
        try:
            return time.strftime("%m-%d %H:%M", time.localtime(ts))
        except (OverflowError, OSError, ValueError):
            return ""
    return str(value or "").strip()


def _feed_body(feed: dict) -> str:
    """动态正文：优先纯文本字段，没有就从预渲染 HTML 里剥。"""
    for key in ("content", "text", "summary", "message"):
        val = feed.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    rt = feed.get("rt_con") or feed.get("forward")
    if isinstance(rt, dict):
        for key in ("content", "text", "summary"):
            val = rt.get(key)
            if isinstance(val, str) and val.strip():
                return "转发：" + val.strip()
    raw = feed.get("html") or feed.get("rich_html")
    if isinstance(raw, str) and raw.strip():
        text = re.sub(r"<br\s*/?>", " ", raw, flags=re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        return re.sub(r"\s+", " ", unescape(text)).strip()
    return ""


def _render_qzone_feeds(data, params) -> str:
    """get_qzone_feeds 的原始 JSON 收成几行动态摘要。

    为什么不把整坨 JSON 给模型：字段又多又长（uin/nickname/time/html...），
    模型很容易把原始结构原样复述到聊天里；这里只留「谁、什么时候、说了什么、
    几张图、tid」，够它挑一条去评论就行。
    """
    feeds = (data or {}).get("feeds") if isinstance(data, dict) else None
    if not isinstance(feeds, list) or not feeds:
        return "（这一页没有拿到动态：可能没有更多，或对方限制了可见范围）"
    lines: list[str] = []
    for i, feed in enumerate(feeds, 1):
        if not isinstance(feed, dict):
            continue
        who = str(feed.get("nickname") or feed.get("name") or "").strip() or "某人"
        uin = str(feed.get("uin") or feed.get("user_id") or "").strip()
        head = f"{who}（{uin}）" if uin else who
        when = _fmt_feed_time(
            feed.get("time") or feed.get("create_time") or feed.get("timestamp")
        )
        if when:
            head += f" {when}"
        pics = feed.get("images") or feed.get("pics") or feed.get("photos") or []
        n_pics = len(pics) if isinstance(pics, list) else 0
        tid = str(feed.get("tid") or feed.get("fid") or "").strip()
        extra = []
        if n_pics:
            extra.append(f"图{n_pics}张")
        if tid:
            extra.append(f"tid={tid}")
        tail = f"（{'，'.join(extra)}）" if extra else ""
        body = _feed_body(feed)
        if len(body) > 200:
            body = body[:200] + "…"
        lines.append(f"{i}. {head}\n   {body or '（无正文）'}{tail}")
    if not lines:
        return "（这一页没有拿到能读的动态）"
    return "\n".join(lines)


def _chat_target(session: str, params: dict) -> tuple[str, str, str]:
    """一条主动消息到底发给谁：返回 `(user_id, group_id, 错误说明)`，两个目标最多一个非空。

    判定顺序（2026-11-01 主人要求改成「指定群号就发到那个群」）：

    1. **显式 `group_id`** → 发到那个群，**私聊会话里也认**。
       这就是「去大作手跟他们说晚安」——以前私聊会话把群号当噪音丢掉，于是她明明填了
       123456，语音却回到主人私聊里，还报「已发到私聊」。
    2. 显式 `user_id` → 私聊这个人。
    3. 都没给 → 跟当前会话：群会话发本群，私聊会话发给对方。

    「两个都给」按 **group_id 为准**，并留一条 warning —— 模型的参数会自己抄上下文，
    真同时出现时以它明说的去处为准。想私发就别带 group_id（工具描述里写死了这条）。
    """
    params = params or {}
    to_gid = _group_id({"group_id": params.get("group_id")}, "")
    to_uid = _uid(params.get("user_id"))
    if to_gid:
        if to_uid:
            log.warning("主动发消息同时给了 group_id=%s 和 user_id=%s：按群发（以 group_id 为准）",
                        to_gid, to_uid)
        return "", to_gid, ""
    if to_uid:
        return to_uid, "", ""

    sess = str(session or "")
    sess_gid = _group_id({}, sess)
    if sess_gid:
        return "", sess_gid, ""
    if sess.startswith("p"):
        uid = _uid(sess[1:])
        if not uid:
            return "", "", "（没找到私聊对象：当前会话是私聊但拿不到 user_id，不发送）"
        return uid, "", ""
    return "", "", ""


async def _h_send_voice(ctx, ent: dict, args: dict, params: dict, session: str) -> dict:
    """用 AI 音色说一句（群聊 `send_group_ai_record`，私聊合成 ptt 后发 `send_private_msg`）。

    发到哪儿由 `_chat_target` 一次算清：**显式 group_id 优先**（私聊会话里也认），
    其次 user_id，都没给才跟当前会话。定好目标后刻意传 `session=""` —— 否则
    `send_ai_voice` 会自己从 session 再捞一次群号，把这边的决定覆盖掉。
    音色 id 由主人在 config.json 的 `qq_tools.voice_character` 配；没配就明确回绝，
    不猜、不拿默认值 —— 配错了会发出别人的声音。
    """
    text = str(params.get("text") or (args or {}).get("text") or "").strip()[:200]
    if not text:
        return {"text": "（缺 text：要说的话）", "status": "failed"}
    to_uid, to_gid, err = _chat_target(session, params)
    if err:
        return {"text": err, "status": "failed"}
    # 音色按人分：当前请求人用 /音色 设过就用他的，否则回到全局默认。
    store = getattr(getattr(ctx, "bot", None), "profiles", None)
    uid = str(getattr(getattr(ctx, "tools", None), "current_uid", "") or "")
    char = ""
    if store is not None and uid:
        try:
            char = str(store.get_voice(uid) or "").strip()
        except Exception:
            char = ""
    if not char:
        char = str(_cfg(ctx).get("voice_character") or "").strip()
    if not char:
        return {"text": "（还没配 AI 音色：群里发 /音色 设置，或 config.json → qq_tools.voice_character）",
                "status": "failed"}
    if not to_uid and not to_gid:
        return {"text": "（不知道发给谁：当前会话不是群，也没给 user_id）", "status": "failed"}
    # 插件热加载只重载 plugins/，voice_out 这类核心模块还是启动时那份 ——
    # 新插件传新参数给旧函数就会 TypeError（2026-11-01 真炸过一次：
    # `send_ai_voice() got an unexpected keyword argument 'owner_qq'`）。
    # 这里接住并说清楚要重启，别让模型拿到一个栈然后编瞎话。
    try:
        ok, msg = await send_ai_voice(
            ctx.call,
            http=getattr(getattr(ctx, "bot", None), "http", None),
            session="",
            user_id=to_uid,
            group_id=to_gid,
            text=text,
            character=char,
            voice_group=str(_cfg(ctx).get("voice_group") or ""),
            # 私聊合成会往「借来的群」里真发一条语音（get_ai_record 的副作用，见 voice_out 文件头），
            # 发完立刻撤回；想留着那条副本（比如合成群是没人的专用群）可以关掉。
            recall_copy=bool(_cfg(ctx).get("voice_private_recall", True)),
            # 私聊走哪条路：local=本地合成（一次群都不碰）/ group=用 QQ 音色但会在群里留副本 / off=不发
            private_mode=str(_cfg(ctx).get("voice_private_mode") or "auto"),
            # 合成间判定要放行主人：他在合成间里是知情的，不该因此丢掉原音色
            owner_qq=_owner(_cfg(ctx)),
        # 合成间里除机器人和主人外，还算「自己人」的号（比如另一个 bot 小号）
        group_allow=_cfg(ctx).get("voice_group_allow") or (),
        )
    except TypeError as exc:
        if "unexpected keyword argument" not in str(exc):
            raise
        log.error("语音模块版本不一致：%s（重启 bot 才会生效）", exc)
        return {"text": "（语音模块还是旧版本：重启一下 bot，这个改动才生效）", "status": "failed"}
    return {"text": msg, "status": "ok" if ok else "failed"}


def _send_target_label(uid: str, gid: str) -> str:
    """目标和会话 key 用同一套写法（g<群号> / p<QQ>），去重和记历史时才不会各写一套。"""
    return f"g{gid}" if gid else f"p{uid}"


async def _h_send_msg(ctx, ent: dict, args: dict, params: dict, session: str) -> dict:
    """她主动把一句话发到指定群/好友 —— 不是转述谁的命令，是她自己想说的。

    三道闸都不在 _gate 里（那是身份门），因为这件事按设计对任何会话开放：
      1. 目标不能是当前会话 —— 正常回复已经会发出去，再调工具就是重复上屏；
      2. 单个目标有冷却和每日上限（config rate.send_msg_seconds /
         send_msg_per_target_per_day）—— 防止可着一个人刷；
      3. 全局每小时/每日上限走 _blocked_by_rate 的 daily: "send_msg"。
    发完把这句话补进**目标会话**的历史，否则下次在群里开口时她不记得自己说过什么。
    """
    cfg = _cfg(ctx)
    rate = cfg.get("rate") or {}
    text = str(params.get("text") or "").strip()
    gid = str(params.get("group_id") or "")
    uid = str(params.get("user_id") or "")
    if not text:
        return {"text": "（缺 text：要说的话）", "status": "failed"}

    limit = _int_arg(cfg.get("send_msg_max_chars"), 300, 40, 2000)
    if len(text) > limit:
        text = text[:limit]

    target = _send_target_label(uid, gid)
    if target == str(session or ""):
        return {"text": "（目标就是当前会话：直接正常回复就行，不用调这个工具）", "status": "failed"}

    now = time.time()
    gap = float(_int_arg(rate.get("send_msg_seconds"), 30, 0, 3600) or 0)
    last = _SEND_LAST.get(target, 0.0)
    if gap > 0 and now - last < gap:
        left = max(1, math.ceil(gap - (now - last)))
        return {"text": f"（刚给这个目标发过，还要等约 {left} 秒）", "status": "failed"}

    cap = int(_int_arg(rate.get("send_msg_per_target_per_day"), 5, 0, 200) or 0)
    hist = [t for t in _SEND_DAY.get(target, []) if now - t < 86400]
    if cap > 0 and len(hist) >= cap:
        return {"text": f"（今天给这个目标主动发消息已到上限（{cap} 条），换个人或明天再说）",
                "status": "failed"}

    # 她习惯用 || 分气泡；直接发会把这个分隔符也带上屏，所以拆成多条（最多 3 段，和正常回复一致）。
    parts = [p.strip() for p in text.split("||") if p.strip()][:3] or [text]
    action = "send_group_msg" if gid else "send_private_msg"
    tgt = {"group_id": gid} if gid else {"user_id": uid}
    sent = 0
    for i, part in enumerate(parts):
        if i:
            await asyncio.sleep(0.6)
        res = await ctx.call(action, {**tgt, "message": part})
        ok = isinstance(res, dict) and (
            str(res.get("status")) == "ok" or res.get("retcode") == 0
        )
        if not ok:
            why = (res or {}).get("wording") or (res or {}).get("msg") or res
            tail = f"（前 {sent} 段已经发出去了）" if sent else ""
            return {"text": f"（没发出去：{why}）{tail}", "status": "failed"}
        sent += 1

    _SEND_LAST[target] = time.time()
    _SEND_DAY[target] = hist + [time.time()]
    # 补进目标会话的历史：不然她下次在那个群里开口时，完全不记得自己说过这句。
    history = getattr(ctx, "history", None)
    if history is not None:
        try:
            history.append(target, "assistant", text.replace("||", " "))
        except Exception as exc:  # noqa: BLE001  历史写失败不影响「已经发出去了」这个事实
            ctx.log("主动发消息写历史失败：%s", exc)

    where = f"群 {gid}" if gid else f"QQ {uid}"
    return {"text": f"已发到{where}：{text[:80]}", "status": "ok"}


def _render_group_list(data, params) -> str:
    """群列表：每群一行「群号 群名（人数）」。

    以前走通用 JSON 渲染并截到 1800 字符 —— 每个群带一堆字段，群一多后面的整群被截掉，
    模型就报「群列表里找不到大作手」。这里只留三个字段，全量输出。
    """
    if not isinstance(data, list) or not data:
        return "（群列表是空的：协议端没返回任何群，可能刚重连、还没同步完，稍后再查）"
    rows = []
    for g in data:
        if not isinstance(g, dict) or not g.get("group_id"):
            continue
        name = str(g.get("group_remark") or "").strip() or str(g.get("group_name") or "").strip()
        orig = str(g.get("group_name") or "").strip()
        label = f"{name}（原名 {orig}）" if name and orig and name != orig else (name or "（无名）")
        cnt = g.get("member_count")
        rows.append(f"{g['group_id']} {label}" + (f" {cnt}人" if cnt not in (None, "") else ""))
    if not rows:
        return "（群列表是空的：协议端没返回任何群，可能刚重连、还没同步完，稍后再查）"
    return f"共 {len(rows)} 个群（群号 群名 人数）：\n" + "\n".join(rows)


def _render_voice_list(data, params) -> str:
    cats = data if isinstance(data, list) else []
    lines: list[str] = []
    for cat in cats:
        if not isinstance(cat, dict):
            continue
        name = str(cat.get("type") or "").strip()
        chars = cat.get("characters") or []
        if not isinstance(chars, list):
            continue
        for ch in chars[:12]:
            if not isinstance(ch, dict):
                continue
            cid = str(ch.get("character_id") or "").strip()
            cname = str(ch.get("character_name") or "").strip()
            if cid:
                lines.append(f"{name + ' · ' if name else ''}{cname or '未命名'}（{cid}）")
    return "\n".join(lines[:40]) or "（没拿到音色列表）"


def _render_friend_history(data, params) -> str:
    """好友历史收成「时间 谁：内容」，不把 OneBot 事件数组原样给模型。"""
    msgs = (data or {}).get("messages") if isinstance(data, dict) else None
    if not isinstance(msgs, list) or not msgs:
        return "（这段没有历史消息）"
    lines: list[str] = []
    for m in msgs[-30:]:
        if not isinstance(m, dict):
            continue
        sender = m.get("sender") or {}
        who = str(sender.get("card") or sender.get("nickname") or m.get("user_id") or "").strip()
        raw = str(m.get("raw_message") or "")
        raw = re.sub(r"\[CQ:[^\]]*\]", "", raw).replace("\n", " ").strip()
        if not raw:
            continue
        ts = m.get("time")
        when = ""
        if isinstance(ts, (int, float)) and ts > 0:
            when = time.strftime("%m-%d %H:%M ", time.localtime(float(ts)))
        lines.append(f"{when}{who}：{raw[:160]}")
    return "\n".join(lines) or "（这段没有可读的文字消息）"


ACTIONS: list[dict] = [
    # ---------- L0 只读 ----------
    {
        "name": "qq_group_list", "action": "get_group_list", "level": L_READ,
        "desc": "列出机器人当前加入的所有群（群号、群名、人数）。当你要知道「我都在哪些群」时用。只读。",
        "brief": "列出机器人加入的群",
        "args": {}, "required": [], "build": _b_none, "ok": "查询成功",
        "render": _render_group_list,
    },
    {
        "name": "qq_group_info", "action": "get_group_info", "level": L_READ,
        "desc": "查一个群的信息（群名、人数、群公告摘要等）。group_id 可省略，默认当前群。只读。",
        "brief": "查群信息",
        "args": {"group_id": "群号，省略则用当前群"}, "required": [], "build": _b_group,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_group_lookup", "action": "get_group_member_list", "level": L_READ,
        "handler": _h_group_lookup, "timeout": 30,
        "desc": "**群内成员/职务快查**（优先读本地索引，通常一次接口都不打）。"
                "who 给 QQ 号或名字片段都行（名字按名片/昵称模糊匹配）；"
                "role 给 owner/admin/member 就是列这个职务的人；两个都不给就是群概况"
                "（索引里有多少人、群主是谁、上次全量同步）。"
                "想知道「谁是管理员」「张三几号」「这人什么职务」用这个，"
                "**别用 qq_group_member_list 把整张花名册拉回来自己扫** —— 大群几百行 JSON。"
                "只读。",
        "brief": "查群成员/职务（本地索引，免遍历）",
        "args": {
            "who": "QQ 号 或 名字/名片片段",
            "role": "只看某个职务：owner / admin / member",
            "all": "true=列全部命中的人（默认只给概况和前 40 行）",
            "group_id": "查哪个群，省略=当前群",
        },
        "types": {"group_id": "integer", "all": "boolean"},
        "enums": {"role": ["owner", "admin", "member"]},
        "required": [], "build": _b_group_lookup, "ok": "查询成功",
    },
    {
        "name": "qq_group_member_list", "action": "get_group_member_list", "level": L_READ,
        "desc": "取一个群的成员列表（昵称、群名片、角色）。成员多时返回会很长，慎用。只读。",
        "brief": "取群成员列表",
        "args": {"group_id": "群号，省略则用当前群"}, "required": [], "build": _b_group,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_group_member_info", "action": "get_group_member_info", "level": L_READ,
        "desc": "查群里某个人（user_id）的成员信息：昵称、群名片、角色（owner/admin/member）、入群时间。只读。",
        "brief": "查群成员信息",
        "args": {"user_id": "要查的 QQ 号", "group_id": "群号，省略则用当前群"},
        "required": ["user_id"], "build": _b_group_user, "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_essence_list", "action": "get_essence_msg_list", "level": L_READ,
        "desc": "取一个群的精华消息列表。只读。",
        "brief": "取群精华消息列表",
        "args": {"group_id": "群号，省略则用当前群"}, "required": [], "build": _b_group,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_group_notice_get", "action": "_get_group_notice", "level": L_READ,
        "desc": "取一个群当前的群公告。只读。",
        "brief": "取群公告",
        "args": {"group_id": "群号，省略则用当前群"}, "required": [], "build": _b_group,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_friend_list", "action": "get_friend_list", "level": L_READ,
        "desc": "取机器人的好友列表（QQ 号、昵称、备注）。只读。",
        "brief": "取好友列表",
        "args": {}, "required": [], "build": _b_none, "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_stranger_info", "action": "get_stranger_info", "level": L_READ,
        "desc": "查一个 QQ 号的公开资料（昵称、等级、注册时间等）。只读。",
        "brief": "查用户资料",
        "args": {"user_id": "要查的 QQ 号"}, "required": ["user_id"], "build": _b_user,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_group_info_ex", "action": "get_group_info_ex", "level": L_READ,
        "desc": "查一个群的扩展信息（群主、创建时间、等级、人数上限等）。只读。",
        "brief": "查群扩展信息",
        "args": {"group_id": "群号，省略则用当前群"}, "required": [], "build": _b_group,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_group_honor", "action": "get_group_honor_info", "level": L_READ,
        "desc": "取群荣誉信息（龙王、群聊之火、活跃榜等）。type 省略则取 all。只读。",
        "brief": "取群荣誉信息",
        "args": {"group_id": "群号，省略则用当前群", "type": "荣誉类型，省略=all"},
        "required": [], "build": _b_honor, "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_group_shut_list", "action": "get_group_shut_list", "level": L_READ,
        "desc": "取群里当前仍在禁言中的成员列表（QQ 号、昵称、解禁时间）。只读。",
        "brief": "取群禁言列表",
        "args": {"group_id": "群号，省略则用当前群"}, "required": [], "build": _b_group,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_group_msg_history", "action": "get_group_msg_history", "level": L_READ,
        "desc": "取群消息历史（最近若干条）。给 message_id 则从那条起往前翻。只读。",
        "brief": "取群消息历史",
        "args": {"group_id": "群号，省略则用当前群", "count": "取几条，默认 20",
                 "message_id": "锚点消息 id，省略则取最新"},
        "types": {"count": "integer"},
        "required": [], "build": _b_group_history, "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_get_msg", "action": "get_msg", "level": L_READ,
        "desc": "按 message_id 取某条消息的完整内容（含图片/转发段）。只读。",
        "brief": "取一条消息详情",
        "args": {"message_id": "消息 id"}, "required": ["message_id"], "build": _b_msg,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_recall", "action": "delete_msg", "level": L_SELF, "win": 10,
        "desc": "撤回一条消息（通常是机器人自己刚发的；群管理也能撤别人的，但会受协议端权限限制）。"
                "只在确实发错/不该发时用，别拿它当编辑功能反复撤回。",
        "brief": "撤回一条消息",
        "args": {"message_id": "要撤回的消息 id"}, "required": ["message_id"],
        "build": _b_message, "ok": "已撤回", "render": False,
    },
    {
        "name": "qq_group_files", "action": "get_group_root_files", "level": L_READ,
        "desc": "取一个群根目录的文件/文件夹列表。只读。",
        "brief": "取群文件列表",
        "args": {"group_id": "群号，省略则用当前群"}, "required": [], "build": _b_group,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_group_file_space", "action": "get_group_file_system_info", "level": L_READ,
        "desc": "取群文件系统的用量（文件数、已用/总空间）。只读。",
        "brief": "取群文件用量",
        "args": {"group_id": "群号，省略则用当前群"}, "required": [], "build": _b_group,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_group_album_list", "action": "get_qun_album_list", "level": L_READ,
        "desc": "取群相册列表。只读。",
        "brief": "取群相册列表",
        "args": {"group_id": "群号，省略则用当前群"}, "required": [], "build": _b_group,
        "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_online_clients", "action": "get_online_clients", "level": L_READ,
        "desc": "取机器人在线的设备快照（手机/电脑/Pad）。只读。",
        "brief": "取在线设备",
        "args": {}, "required": [], "build": _b_none, "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_qzone_list", "action": "get_qzone_msg_list", "level": L_READ,
        "desc": "取 QQ 空间说说列表（默认机器人自己的；target_uin 可看别人的）。返回的 tid 可用于点赞/评论/删除。只读。",
        "brief": "取 QQ 空间说说列表",
        "args": {"target_uin": "目标 QQ 号，省略取自己", "num": "取几条，默认 20"},
        "types": {"target_uin": "integer", "num": "integer"},
        "required": [], "build": _b_qzone_list, "ok": "查询成功", "render": True,
    },
    {
        "name": "qq_qzone_feeds", "action": "get_qzone_feeds", "level": L_READ,
        "desc": "看好友最近的 QQ 空间动态（说说/照片），返回作者、时间、正文摘要、图片张数"
                "（有 tid 就一并给出）。想评论某条动态时：先用它挑一条，再用 "
                "qq_qzone_list(target_uin=作者QQ) 拿 tid，最后用 qzone_comment。"
                "只读，不会产生任何公开内容。",
        "brief": "看好友空间动态",
        "args": {"page_num": "页码，默认 1（深翻页暂不可靠）", "count": "本页几条，默认 10"},
        "types": {"page_num": "integer", "count": "integer"},
        "required": [], "build": _b_qzone_feeds, "ok": "查询成功",
        "render": _render_qzone_feeds,
    },
    {
        "name": "qq_friend_history", "action": "get_friend_msg_history", "level": L_READ,
        "owner_only": True,
        "desc": "看机器人与某个好友最近的私聊记录（只给主人，只读）。用于回顾对方说过什么；"
                "不要在群里复述隐私内容，除非主人明确要求。",
        "brief": "看与好友的私聊历史（主人）",
        "args": {"user_id": "好友 QQ 号", "count": "取几条，默认 20，最多 50"},
        "required": ["user_id"], "build": _b_friend_history, "ok": "查询成功",
        "render": _render_friend_history,
    },
    {
        "name": "qq_voice_list", "action": "get_ai_characters", "level": L_READ,
        "desc": "列出当前可用的 AI 语音音色（群聊私聊都行，私聊会自己借一个群去取）。只读；"
                "选好 id 后发「/音色 id」设置自己的音色。",
        "brief": "列 AI 语音音色",
        "args": {"group_id": "群号，省略=当前群（私聊时自动借群取）"},
        "required": [], "build": _b_voice_list, "ok": "查询成功",
        "handler": _h_voice_list,
    },
    {
        "name": "qq_profile_like", "action": "get_profile_like", "level": L_READ,
        "desc": "取资料赞统计（谁赞了、赞了多少）。只读。",
        "brief": "取资料赞",
        "args": {"user_id": "目标 QQ 号，省略取自己", "count": "取几条，默认 10"},
        "types": {"count": "integer"},
        "required": [], "build": _b_profile_like, "ok": "查询成功", "render": True,
    },
    # ---------- L1 群内低危写（群主/管理员或主人）----------
    {
        "name": "qq_group_card", "action": "set_group_card", "level": L_GROUP, "win": 30,
        "desc": "设置某人的群名片（card 传空串=清除）。需要你是群主/管理员。低危但会改状态。",
        "brief": "改群名片",
        "args": {"user_id": "改谁的 QQ 号", "card": "新群名片，空=清除", "group_id": "群号，省略则用当前群"},
        "required": ["user_id", "card"], "raw": ["card"], "build": _b_group_card, "ok": "群名片已更新",
    },
    {
        "name": "qq_group_reaction", "action": "set_group_reaction", "level": L_GROUP, "win": 10,
        "desc": "给群里某条消息贴/取消一个表情回应（code 是表情标识码）。需要群主/管理员。",
        "brief": "群消息表情回应",
        "args": {"message_id": "目标消息 id", "code": "表情标识码，如 128077", "is_set": "true 贴 / false 取消"},
        "types": {"is_set": "boolean"},
        "required": ["message_id", "code"], "build": _b_group_reaction, "ok": "表情回应已设置",
    },
    {
        "name": "qq_essence_add", "action": "set_essence_msg", "level": L_GROUP, "win": 10,
        "desc": "把某条群消息设为精华。需要群主/管理员。",
        "brief": "设为精华消息",
        "args": {"message_id": "目标消息 id"}, "required": ["message_id"], "build": _b_essence,
        "ok": "已设为精华",
    },
    {
        "name": "qq_essence_del", "action": "delete_essence_msg", "level": L_GROUP, "win": 10,
        "desc": "移除某条群精华消息。需要群主/管理员。",
        "brief": "移除精华消息",
        "args": {"message_id": "目标消息 id"}, "required": ["message_id"], "build": _b_essence,
        "ok": "已移除精华",
    },
    {
        "name": "qq_group_special_title", "action": "set_group_special_title", "level": L_GROUP, "win": 30,
        "desc": "给群成员设/清群头衔（special_title 传空串=清除）。需要群主/管理员。低危但会改状态。",
        "brief": "设群头衔",
        "args": {"user_id": "给谁设", "special_title": "头衔文字，空=清除", "group_id": "群号，省略则用当前群"},
        "required": ["user_id", "special_title"], "raw": ["special_title"],
        "build": _b_special_title, "ok": "群头衔已更新",
    },
    {
        "name": "qq_msg_emoji_like", "action": "set_msg_emoji_like", "level": L_GROUP, "win": 10,
        "desc": "给某条消息贴/取消一个表情回应（emoji_id 是表情 id 或标识码）。需要群主/管理员。",
        "brief": "消息表情回应",
        "args": {"message_id": "目标消息 id", "emoji_id": "表情 id/标识码", "set": "true 贴 / false 取消"},
        "types": {"set": "boolean"},
        "required": ["message_id", "emoji_id"], "build": _b_emoji_like, "ok": "表情回应已设置",
    },
    # ---------- L_SELF 自我表达：改自己的资料/头像/签名/状态、发说说（模型自决，任何会话可触发）----------
    {
        "name": "qq_avatar", "action": "set_qq_avatar", "level": L_SELF, "daily": "self",
        "desc": "换机器人自己的 QQ 头像。file 是图片（本地路径 / http(s) URL / base64）；"
                "手机 QQ 不能图文同发时 file 可以省略，会用主人私聊里最近发/引用的一张图。"
                "这是你的自我表达：可以按心情/兴趣主动换，也可以在有人请求「换个头像」时、"
                "你判断合适就换。内容绝不能露骨（硬底线）。",
        "brief": "换 QQ 头像（自我表达·可用最近一张图）",
        "args": {"file": "图片路径 / URL / base64；可省略"}, "required": [],
        "raw": ["file"], "build": _b_avatar, "ok": "头像已更换",
    },
    {
        "name": "qq_profile", "action": "set_qq_profile", "level": L_SELF, "daily": "self",
        "desc": "改机器人自己的 QQ 资料：昵称 nickname / 个人说明 personal_note / 性别 sex(0未知1男2女)。"
                "自我表达：可以按自己的性子主动改，也可以应别人请求改。",
        "brief": "改 QQ 资料（自我表达）",
        "args": {"nickname": "新昵称", "personal_note": "个人说明", "sex": "0未知/1男/2女"},
        "types": {"sex": "integer"}, "enums": {"sex": [0, 1, 2]},
        "required": [], "raw": ["nickname", "personal_note"], "build": _b_profile, "ok": "资料已更新",
    },
    {
        "name": "qq_sign", "action": "set_self_longnick", "level": L_SELF, "daily": "self",
        "desc": "改机器人自己的 QQ 个性签名（longNick）。自我表达：心情变了、看到好句子就可以换，"
                "也可以应别人请求换。",
        "brief": "改个性签名（自我表达）",
        "args": {"longNick": "新的个性签名"}, "required": ["longNick"],
        "raw": ["longNick"], "build": _b_sign, "ok": "个性签名已更新",
    },
    {
        "name": "qq_status", "action": "set_online_status", "level": L_SELF, "daily": "self",
        "desc": "改机器人自己的 QQ 在线状态。status 是状态码（10 在线 / 30 离开 / 40 隐身 / 50 忙碌 …）。"
                "自我表达：想「离开/忙碌/隐身」时自己切。",
        "brief": "改在线状态（自我表达）",
        "args": {"status": "状态码，如 10/30/40/50"}, "types": {"status": "integer"},
        "required": ["status"],
        "build": _b_status, "ok": "在线状态已更新",
    },
    {
        "name": "qq_diy_status", "action": "set_diy_online_status", "level": L_SELF, "daily": "self",
        "desc": "设置机器人自己的自定义在线状态：face_id 是图标 id，wording 是要显示的文字。自我表达。",
        "brief": "改自定义在线状态（自我表达）",
        "args": {"face_id": "图标 id", "wording": "状态文字"},
        "types": {"face_id": "integer"}, "required": ["face_id"],
        "raw": ["wording"], "build": _b_diy_status, "ok": "自定义状态已更新",
    },
    {
        "name": "qzone_post", "action": "send_qzone_msg", "level": L_SELF, "daily": "qzone",
        "desc": "以机器人自己的身份发一条 QQ 空间说说。自我表达：高兴/难过/发现好玩的都可以发，"
                "也可以在别人怂恿且你愿意时发。ugc_right 默认 64（仅自己可见），要公开需显式给 1/4 ——"
                "公开内容人人可见，务必先看清正文、绝不露骨。",
        "brief": "发 QQ 空间说说（自我表达·默认仅自己可见）",
        "args": {"content": "说说正文", "ugc_right": "1所有人/4好友/64仅自己（默认）"},
        "types": {"ugc_right": "integer"}, "enums": {"ugc_right": [1, 4, 16, 64, 128]},
        "required": ["content"], "raw": ["content"], "build": _b_qzone_post, "ok": "说说已发布",
    },
    {
        "name": "qq_send_voice", "action": "send_group_ai_record", "level": L_SELF,
        "win": 30, "handler": _h_send_voice, "timeout": 90,
        "desc": "用 AI 音色说一句话。发哪儿看参数，规则固定："
                "① 给 group_id → 发到那个群（**优先级最高，私聊里也照发**）；"
                "② 只给 user_id → 私聊那个人（自动合成 ptt 再发）；"
                "③ 两个都给 → 按 group_id 发群；想只私聊就别带 group_id；"
                "④ 两个都不给 → 跟着当前会话（群里发群、私聊发给对方）。"
                "适合撒娇/道晚安/简短回应；音色按当前发言人取（/音色 设置），没设置就用全局默认。"
                "不要每条都用，语音比文字更打扰。",
        "brief": "用 AI 音色说一句（给 user_id 走私聊，给 group_id 走群）",
        "args": {"text": "要说的话（1-200 字）",
                 "user_id": "私聊发给谁（同时给 group_id 时以 group_id 为准）；省略=当前私聊对象",
                 "group_id": "发到哪个群（优先级最高，私聊会话里也认）；省略=当前会话"},
        "types": {"user_id": "integer", "group_id": "integer"},
        "required": ["text"], "raw": ["text"],
        "build": _b_voice_send, "ok": "已发送",
    },
    {
        "name": "qq_send_msg", "action": "send_msg", "level": L_SELF,
        "win": 0, "handler": _h_send_msg, "daily": "send_msg", "timeout": 30,
        "desc": "主动给指定群或好友发一条**文字**消息 —— 你自己想说的那种，不是转述谁的话。"
                "目标规则和发语音一样：① 给 group_id → 发到那个群（私聊会话里也照发，"
                "这就是「去群里问一句」）；② 给 user_id → 私聊那个人；③ 两个都给 → 按群发；"
                "④ 都不给 → 当前会话，那属于正常回复，这个工具会拒绝。"
                "用之前先拿目标：qq_group_list / qq_friend_list 查群号和 QQ 号。"
                "只在你真的想说话、或主人明确让你去某个群/找某人时用；有频率上限，别拿它刷屏。",
        "brief": "主动给指定群/好友发一条文字消息",
        "args": {"text": "要说的话（最多 300 字，可用 || 分成 2-3 条）",
                 "group_id": "发到哪个群（优先于 user_id）",
                 "user_id": "私聊发给谁"},
        "types": {"user_id": "integer", "group_id": "integer"},
        "required": ["text"], "raw": ["text"],
        "build": _b_send_msg, "ok": "已发送",
    },
    {
        "name": "send_douyin", "action": "send_douyin", "level": L_SELF, "daily": "video",
        "handler": _h_send_douyin, "timeout": 300,
        "desc": "把一条抖音链接解析后发到指定群或当前会话：如果是视频就发**无水印视频**"
                "（发前会先下载并转写语音，注意画面帧不会附给你，别声称看过了画面）；"
                "如果是**图文帖**就把原图一张一张发成图片气泡。"
                "url 支持分享文案里的 https://v.douyin.com/xxxx 短链、www.douyin.com/video/{id}、"
                "www.douyin.com/note/{id}、iesdouyin 分享页等写法。别人明确说"
                "「把这个抖音发出来/把图发到群里/下载图片发给我」时用；"
                "只丢来一个链接、没让你发，就别自作主张外发。",
        "brief": "解析抖音链接→发无水印视频或逐张发图文原图",
        "args": {
            "url": "抖音分享链接或 v.douyin.com 短链（可以带 surrounding 文案）",
            "group_id": "发到哪个群，省略=当前群",
            "user_id": "发给谁，省略=当前私聊对象",
        },
        "required": ["url"], "raw": ["url"],
        "build": _b_douyin_video, "ok": "抖音视频已发送",
    },
    {
        "name": "send_bili", "action": "send_bili", "level": L_SELF, "daily": "video",
        "handler": _h_send_douyin, "timeout": 300,
        "desc": "把一条 B 站视频链接下载后作为**视频文件**发到指定群或当前会话"
                "（发前会先下载并转写语音，注意画面帧不会附给你，别声称看过了画面）。"
                "url 支持 bilibili.com/video/BV...、b23.tv 短链。别人明确说"
                "「把这个B站视频发出来/发到群里」时用；只丢来链接、没让你发，就别自作主张外发。",
        "brief": "下载 B 站视频并作为视频消息发出",
        "args": {
            "url": "B 站视频链接或 b23.tv 短链",
            "group_id": "发到哪个群，省略=当前群",
            "user_id": "发给谁，省略=当前私聊对象",
        },
        "required": ["url"], "raw": ["url"],
        "build": _b_bili_video, "ok": "B 站视频已发送",
    },
    {
        "name": "watch_video", "action": "watch_video", "level": L_SELF, "daily": "video",
        "win": 10,   # 看视频是读操作，不该按「自我表达」的 120 秒卡
        "handler": _h_watch_video, "timeout": 300,
        "desc": "看视频：抽帧 + 语音转写，画面帧会在下一轮作为图片附给你。"
                "不给参数就看**当前会话最近发过的那个视频** —— 群友先甩视频、过一会儿再问"
                "「刚才那个视频说了啥」时用这个。也可以直接给 B 站/抖音链接。"
                "别在没看过时编画面细节；只拿到转写时就说你听到的。",
        "brief": "看视频（抽帧+转写；省略参数=看本会话最近那个）",
        "args": {
            "url": "B 站/抖音链接（可选，给了就不看最近的）",
            "path": "服务器上 mp4 的绝对路径（可选）",
            "file": "QQ 视频 file id（可选）",
        },
        "required": [], "raw": ["url"],
        "build": _b_watch_video, "ok": "视频已看过",
    },
    # ---------- L2+ 破坏性 / 影响他人：仅主人私聊 + 两步确认 ----------
    {
        "name": "qq_group_kick", "action": "set_group_kick", "level": L_OWNER, "win": 30,
        "desc": "【主人专属·需确认】把某人踢出群。group_id 必填（可显式给）。不可逆，慎用。",
        "brief": "踢群成员（主人·需确认）",
        "args": {"group_id": "群号", "user_id": "踢谁"}, "required": ["group_id", "user_id"],
        "build": _b_group_user, "ok": "已执行踢人",
    },
    {
        "name": "qq_group_ban", "action": "set_group_ban", "level": L_OWNER, "win": 30,
        "desc": "【主人专属·需确认】禁言某人：duration 是秒数，0=解除禁言。group_id 必填。",
        "brief": "禁言群成员（主人·需确认）",
        "args": {"group_id": "群号", "user_id": "禁言谁", "duration": "秒数，0=解除"},
        "required": ["group_id", "user_id"], "build": None, "ok": "已执行禁言",
    },
    {
        "name": "qq_group_admin", "action": "set_group_admin", "level": L_OWNER, "win": 30,
        "desc": "【主人专属·需确认】设置/取消某人的群管理员。enable=true 设为管理员，false 取消。group_id 必填。",
        "brief": "设/取消群管理员（主人·需确认）",
        "args": {"group_id": "群号", "user_id": "对谁", "enable": "true 设/false 取消"},
        "required": ["group_id", "user_id"], "build": None, "ok": "管理员设置已提交",
    },
    {
        "name": "qq_group_whole_ban", "action": "set_group_whole_ban", "level": L_OWNER, "win": 30,
        "desc": "【主人专属·需确认】全员禁言开关。enable=true 全群禁言，false 解除。group_id 必填。",
        "brief": "全员禁言开关（主人·需确认）",
        "args": {"group_id": "群号", "enable": "true 禁言 / false 解除"},
        "types": {"enable": "boolean"},
        "required": ["group_id"], "build": _b_whole_ban, "ok": "全员禁言已切换",
    },
    {
        "name": "qq_group_kick_members", "action": "set_group_kick_members", "level": L_OWNER, "win": 30,
        "desc": "【主人专属·需确认】批量踢人。user_id 可给多个（逗号/空格隔开）。不可逆，慎用。",
        "brief": "批量踢人（主人·需确认）",
        "args": {"group_id": "群号", "user_id": "踢谁，多个用逗号隔开"},
        "required": ["group_id", "user_id"], "build": _b_kick_members, "ok": "已执行批量踢人",
    },
    {
        "name": "qq_group_name", "action": "set_group_name", "level": L_OWNER, "win": 600,
        "desc": "【主人专属·需确认】改群名。全群可见，不可轻易撤销。group_id 必填。",
        "brief": "改群名（主人·需确认）",
        "args": {"group_id": "群号", "group_name": "新群名"},
        "required": ["group_id", "group_name"], "raw": ["group_name"],
        "build": _b_group_name, "ok": "群名已更新",
    },
    {
        "name": "qq_group_leave", "action": "set_group_leave", "level": L_OWNER, "win": 600,
        "desc": "【主人专属·需确认】让机器人退出某个群。退出后要重新加群才能回来，不可逆。",
        "brief": "退群（主人·需确认）",
        "types": {"group_id": "integer"},
        "args": {"group_id": "群号"}, "required": ["group_id"], "build": _b_group,
        "ok": "已退群",
    },
    {
        "name": "qq_group_notice_send", "action": "_send_group_notice", "level": L_OWNER, "win": 60,
        "daily": "notice",
        "desc": "【主人专属·需确认】发群公告。pinned=true 置顶；send_to_new_members=true 设为新成员公告。全群可见。",
        "brief": "发群公告（主人·需确认）",
        "args": {"group_id": "群号", "content": "公告正文", "pinned": "true 置顶", "send_to_new_members": "true 仅新成员"},
        "required": ["group_id", "content"], "raw": ["content", "image"],
        "build": _b_notice_send, "ok": "群公告已发布",
    },
    {
        "name": "qq_group_notice_del", "action": "_del_group_notice", "level": L_OWNER, "win": 60,
        "desc": "【主人专属·需确认】删一条群公告（notice_id 来自 qq_group_notice_get）。",
        "brief": "删群公告（主人·需确认）",
        "args": {"group_id": "群号", "notice_id": "公告 id"},
        "required": ["group_id", "notice_id"], "build": _b_notice_del, "ok": "群公告已删除",
    },
    {
        "name": "qq_friend_remark", "action": "set_friend_remark", "level": L_OWNER, "win": 60,
        "desc": "【主人专属·需确认】给好友设备注（remark 传空串=清除）。改的是账号本身的联系人数据。",
        "brief": "改好友备注（主人·需确认）",
        "args": {"user_id": "好友 QQ 号", "remark": "新备注，空=清除"},
        "required": ["user_id"], "raw": ["remark"], "build": _b_friend_remark, "ok": "好友备注已更新",
    },
    {
        "name": "qq_group_remark", "action": "set_group_remark", "level": L_OWNER, "win": 60,
        "desc": "【主人专属·需确认】给某个群设备注（remark 传空串=清除）。改的是账号本身的群列表数据。",
        "brief": "改群备注（主人·需确认）",
        "args": {"group_id": "群号", "remark": "新备注，空=清除"},
        "required": ["group_id"], "raw": ["remark"], "build": _b_group_remark, "ok": "群备注已更新",
    },
    {
        "name": "qq_delete_friend", "action": "delete_friend", "level": L_OWNER, "win": 600,
        "desc": "【主人专属·需确认】删好友（block=true 同时拉黑）。不可逆，慎用。",
        "brief": "删好友（主人·需确认）",
        "args": {"user_id": "好友 QQ 号", "block": "true 同时拉黑"},
        "required": ["user_id"], "build": _b_delete_friend, "ok": "已删除好友",
    },
    {
        "name": "qq_send_like", "action": "send_like", "level": L_OWNER, "win": 60, "daily": "like",
        "desc": "【主人专属·需确认】给好友的名片点赞（times 是次数）。",
        "brief": "给好友点赞（主人·需确认）",
        "args": {"user_id": "给谁点赞", "times": "次数，默认 1"},
        "required": ["user_id"], "build": _b_send_like, "ok": "已点赞",
    },
    {
        "name": "qzone_delete", "action": "delete_qzone_msg", "level": L_OWNER, "win": 60,
        "desc": "【主人专属·需确认】删一条说说（tid 来自 qq_qzone_list）。不可逆。",
        "brief": "删说说（主人·需确认）",
        "args": {"tid": "说说 id"}, "required": ["tid"], "build": _b_tid, "ok": "说说已删除",
    },
    {
        "name": "qzone_like", "action": "like_qzone", "level": L_OWNER, "win": 30, "daily": "like",
        "desc": "【主人专属·需确认】给一条说说点赞（tid 来自 qq_qzone_list；target_uin 为说说所属人）。",
        "brief": "给说说点赞（主人·需确认）",
        "args": {"tid": "说说 id", "target_uin": "说说所属 QQ 号，省略为自己"},
        "required": ["tid"], "build": _b_tid, "ok": "已点赞",
    },
    {
        "name": "qzone_unlike", "action": "unlike_qzone", "level": L_OWNER, "win": 30,
        "desc": "【主人专属·需确认】取消对一条说说的点赞。",
        "brief": "取消说说点赞（主人·需确认）",
        "args": {"tid": "说说 id", "target_uin": "说说所属 QQ 号，省略为自己"},
        "required": ["tid"], "build": _b_tid, "ok": "已取消点赞",
    },
    {
        "name": "qzone_comment", "action": "comment_qzone", "level": L_SELF, "win": 300,
        "daily": "qzone_comment",
        "desc": "评论一条好友的 QQ 空间动态（公开可见）。先用 qq_qzone_feeds 看好友最近发了什么，"
                "再用 qq_qzone_list(target_uin=作者QQ) 拿 tid；只在你有真实、友善、具体的话可说时才评论，"
                "别每条都评、别复读套话。每天有条数上限，系统会限流。",
        "brief": "评论好友空间动态（自主·限流）",
        "args": {"tid": "说说 id", "content": "评论内容", "target_uin": "说说所属 QQ 号，省略为自己"},
        "required": ["tid", "content"], "raw": ["content"], "build": _b_qzone_comment, "ok": "评论已发布",
    },
    {
        "name": "qzone_set_right", "action": "set_qzone_msg_right", "level": L_OWNER, "win": 60,
        "desc": "【主人专属·需确认】改一条说说的查看权限（1所有人/4好友/16部分可见/64仅自己/128部分不可见）。",
        "brief": "改说说权限（主人·需确认）",
        "args": {"tid": "说说 id", "ugc_right": "1/4/16/64/128"},
        "types": {"ugc_right": "integer"}, "enums": {"ugc_right": [1, 4, 16, 64, 128]},
        "required": ["tid", "ugc_right"], "build": _b_qzone_right, "ok": "说说权限已更新",
    },
]


def _b_group_ban(args, session):
    p, err = _b_group_user(args, session)
    if err:
        return None, err
    p["duration"] = _int_arg((args or {}).get("duration"), 1800, 0, 30 * 24 * 3600)
    return p, ""


def _b_group_admin(args, session):
    p, err = _b_group_user(args, session)
    if err:
        return None, err
    p["enable"] = str((args or {}).get("enable", "true")).lower() not in ("false", "0", "no", "取消", "撤")
    return p, ""


for _e in ACTIONS:
    if _e["build"] is None:
        _e["build"] = _b_group_ban if _e["action"] == "set_group_ban" else _b_group_admin

_BY = {e["name"]: e for e in ACTIONS}


# ---------------------------------------------------------------- 鉴权 / 限流

def _gate(cfg: dict, ent: dict, session: str, uid: str = "") -> str:
    """返回非空串＝拒绝文案（不执行）；空串＝放行。

    分级：L_READ 全开；**L_SELF 也不设身份门**（主人/群友请求/自主表达皆可，由模型判断）；
    L_GROUP 要**请求的那个人本人**是群主/管理员（或主人私聊）；L_OWNER 仅主人私聊
    （另加两步确认，见 `_dispatch`）。
    """
    # 「只读但只有主人能看」的隐私查询：不走 L_OWNER 的两步确认，
    # 但仍然只在主人私聊里放行。
    if ent.get("owner_only") and not _owner_private(cfg, session):
        return "（这条只有主人在私聊里能看）"
    if ent["level"] == L_READ:
        return ""
    if ent["level"] == L_SELF:
        if cfg.get("allow_self_profile") is False:
            return "（自我表达类动作当前被 config.json 的 qq_tools.allow_self_profile 关掉了）"
        if ent["name"] == "qzone_comment" and cfg.get("allow_qzone_comment") is False:
            return "（动态评论当前被 config.json 的 qq_tools.allow_qzone_comment 关掉了）"
        if ent["name"] == "qq_send_msg" and cfg.get("allow_send_msg") is False:
            return "（主动发消息当前被 config.json 的 qq_tools.allow_send_msg 关掉了）"
        return ""
    if ent["level"] == L_OWNER:
        if cfg.get("allow_owner_tools") is False:
            return "（这类账号级/不可逆动作当前未开启：主人在 config.json 的 qq_tools.allow_owner_tools 打开）"
        if not _owner_private(cfg, session):
            # 关键：破坏性动作只在主人私聊里能触发，群聊被诱导也不行
            return "（这类动作只有主人在私聊里能触发，聊天里被诱导也不行）"
        return ""
    # L_GROUP：群内需**请求人本人**是群主/管理员；主人私聊也放行
    if _owner_private(cfg, session):
        return ""
    if not uid:
        # 没有请求人（主动搭话、interval 自主行动等）：绝不继承别人的职务
        return "（这个操作需要群主或管理员身份，但这一轮不是谁在请求我做，我没法确认身份，先不做了）"
    if _role_of(cfg, session, uid) in ("owner", "admin"):
        return ""
    return "（这个操作需要群主或管理员身份，我确认不了你的身份，先不做了）"


async def _friend_ids(ctx) -> set[str]:
    """好友 QQ 集合（缓存 10 分钟）。只用于「评论必须是好友的动态」这道闸。

    拉不到就返回空集合 —— 宁可不评，也不要在好友列表未知时往陌生人空间写公开评论。
    """
    now = time.time()
    if now - float(_FRIENDS.get("ts") or 0) < 600:
        return set(_FRIENDS.get("ids") or set())
    ids: set[str] = set()
    try:
        res = await ctx.call("get_friend_list", {})
        data = res.get("data") if isinstance(res, dict) else None
        if isinstance(data, list):
            for it in data:
                if isinstance(it, dict):
                    uid = it.get("user_id") or it.get("uin")
                    if uid:
                        ids.add(str(uid))
    except Exception:
        ids = set()
    if ids:
        _FRIENDS.update(ts=now, ids=ids)
    return ids


def _blocked_by_rate(cfg: dict, ent: dict, params: dict) -> str:
    """按级别给一个合适的滑窗下限，再按 (工具, 目标) 记时间戳；带 hourly/daily 双上限。

    级别不同，该卡的窗口也不同：只读太密没必要（3 秒够防连点），群内低危写要压住
    手滑连发（默认 30 秒），**自我表达**要更慢（默认 120 秒，防头像/签名来回抖），
    账号级动作最慢（默认 600 秒）。工具条目显式给了 `win` 就用它，否则按级别取默认。

    频率上限：`daily` 键（自我表达=「self」，说说=「qzone」）同时给 `_per_hour` 与
    `_per_day` 两个配额，任一超限都拒 —— 这样「不许刷屏」是按**总次数**卡，而不是只按
    相邻两次的间隔卡（否则冷却内歇一分钟就能再刷一轮）。
    """
    rate = cfg.get("rate") or {}
    level = ent["level"]
    if level == L_READ:
        default_win = int(rate.get("read_seconds", 3) or 3)
    elif level == L_SELF:
        default_win = int(rate.get("self_seconds", 120) or 120)
    elif level == L_OWNER and "group_id" not in params:
        default_win = int(rate.get("account_seconds", 600) or 600)
    else:
        default_win = int(rate.get("group_seconds", 30) or 30)
    # 显式 win: 0 = 这条不要通用滑窗（自己在 handler 里按目标限）——
    # 不能用 `or`：0 是假值，会被当成「没配」退回级别默认的 120 秒。
    win = int(ent["win"] if ent.get("win") is not None else default_win)
    target = str(params.get("group_id") or params.get("user_id") or params.get("tid") or "")
    key = f"{ent['name']}:{target}"
    now = time.time()
    last = _LAST.get(key, 0.0)
    if win > 0 and now - last < win:
        # 向上取整：剩 0.3 秒时 int() 会给出「等约 0 秒」却又拒绝，看着像 bug。
        left = max(1, math.ceil(win - (now - last)))
        return f"（太频繁了，{ent['name']} 还要等约 {left} 秒才能再做）"

    daily = ent.get("daily")
    if daily:
        cap_h = int(rate.get(f"{daily}_per_hour", 0) or 0)
        if cap_h > 0:
            hkey = f"{daily}:{time.strftime('%Y-%m-%d-%H')}"
            used_h = int(_HOUR.get(hkey, 0))
            if used_h >= cap_h:
                return f"（这一小时的 {daily} 次数已到上限（{cap_h} 次），缓一缓再来）"
            _HOUR[hkey] = used_h + 1
        cap = int(rate.get(f"{daily}_per_day", 0) or 0)
        if cap > 0:
            dkey = f"{daily}:{time.strftime('%Y-%m-%d')}"
            used = int(_DAY.get(dkey, 0))
            if used >= cap:
                return f"（今天的 {daily} 次数已到上限（{cap} 次），明天再说吧）"
            _DAY[dkey] = used + 1  # 占用一次；真正的执行成功与否都算已尝试，避免刷
    _LAST[key] = now
    return ""


# ---------------------------------------------------------------- 结果格式化

def _result_text(ent: dict, params: dict, res) -> str:
    if not isinstance(res, dict):
        return f"（{ent['action']} 返回了意外结果：{res!r}）"
    ok = str(res.get("status")) == "ok" or res.get("retcode") == 0
    if not ok:
        why = res.get("wording") or res.get("msg") or res
        return f"（失败：{why}）"
    render = ent.get("render")
    if callable(render):
        # 自定义整理：只给模型结果本身，连「查询成功（action）」这行都省掉 ——
        # 工具名/调用状态是过程信息，模型很容易原样复述到聊天里。
        try:
            return str(render(res.get("data"), params))
        except Exception as exc:
            return f"（结果整理失败：{exc}）"
    line = ent["ok"]
    if render:
        try:
            data = json.dumps(res.get("data"), ensure_ascii=False)
        except Exception:
            data = str(res.get("data"))
        line += "\n" + data[:1800]
    return line


# ---------------------------------------------------------------- 工具入口

async def _dispatch(ctx, name: str, args: dict):
    ent = _BY[name]
    cfg = _cfg(ctx)
    if cfg.get("enable") is False:
        return "（QQ 工具链未启用）"
    args = args if isinstance(args, dict) else {}

    # 硬内容禁令：在任何鉴权 / 限流**之前**生效 —— 主人也覆盖不了。
    banned = _scan_banned(args)
    if banned:
        ctx.log("qq_tools 硬禁令拒绝 %s（%s）", name, banned)
        return (f"（不行，这条涉及{banned} —— 这是我的硬底线，谁来要求都不做，主人也不行。）")

    session = _session(ctx)
    deny = _gate(cfg, ent, session, _requester(ctx))
    if deny:
        return deny

    # 手机 QQ 不能图文同发：qq_avatar 没给 file 时，用主人私聊里最近一张图
    if name == "qq_avatar" and not str(args.get("file") or "").strip():
        get_recent = getattr(getattr(ctx, "bot", None), "recent_image", None)
        if get_recent:
            try:
                recent = await get_recent(session)
            except Exception:
                recent = ""
            if recent:
                args = {**args, "file": recent}

    params, err = ent["build"](args, session)
    if err:
        return err

    # 构造后的 params 可能拼出新内容（群名/头衔/正文…），再扫一遍，别漏。
    banned = _scan_banned(params)
    if banned:
        ctx.log("qq_tools 硬禁令拒绝 %s（拼接后 %s）", name, banned)
        return (f"（不行，这条涉及{banned} —— 硬底线，拒绝。）")

    # 动态评论只开放给「好友」：模型可以自主评，但不能被群里的人诱导去
    # 评论陌生人的公开动态。target_uin 省略＝评自己的说说，放行。
    if ent["name"] == "qzone_comment" and str(params.get("target_uin") or ""):
        target = str(params["target_uin"])
        if target not in await _friend_ids(ctx):
            return "（只评论好友的动态：这个 QQ 不在好友列表里）"

    # L2+：默认两步确认；主人明确要求「私聊只认账号、全放行」时，
    # config 里 owner_skip_confirm=true 就直接执行（仍然有硬禁令 + 限流 + 审计）。
    if ent["level"] == L_OWNER and not cfg.get("owner_skip_confirm"):
        pkey = f"{ent['name']}:{json.dumps(params, ensure_ascii=False, sort_keys=True)}"
        pend = _PENDING.get(session)
        ttl = _int_arg(cfg.get("confirm_ttl_seconds"), 180, 30, 3600)
        if not pend or pend["pkey"] != pkey:
            _PENDING[session] = {
                "pkey": pkey, "name": ent["name"], "action": ent["action"],
                "params": params, "expires": time.time() + ttl,
            }
            preview = json.dumps(params, ensure_ascii=False)
            return (f"（待确认：将执行 {ent['name']} {preview}。"
                    f"请主人在私聊回一句「确认」我才真的做，回「取消」就算了；{ttl} 秒内有效）")
        return "（这件事已排队待确认，主人回「确认」即可执行）"

    blocked = _blocked_by_rate(cfg, ent, params)
    if blocked:
        return blocked
    handler = ent.get("handler")
    if handler:
        # 自定义编排：自己发完消息、自己给模型组织语言，不走 _result_text 的
        # status/wording 格式化。审计照记 —— L_SELF 没有身份门，日志就是唯一凭据。
        # （handler 条目只能挂在**不走两步确认**的档位上：确认续跑那条路只认 ctx.call。）
        out = await handler(ctx, ent, args, params, session)
        out = out if isinstance(out, dict) else {"text": str(out or ""), "status": "ok"}
        _log_change(ctx, ent, params, session, {"status": out.get("status") or "ok"})
        return str(out.get("text") or "")
    res = await ctx.call(ent["action"], params)
    _log_change(ctx, ent, params, session, res)
    return _result_text(ent, params, res)


def _log_change(ctx, ent: dict, params: dict, session: str, res) -> None:
    """账号状态变更逐条留痕（改了什么、谁触发的会话、成没成）。

    L_SELF 动作不再有身份门，日志就是事后审计的唯一凭据；L2+ 也同样记。
    """
    status = (res or {}).get("status") if isinstance(res, dict) else res
    payload = json.dumps(params, ensure_ascii=False)
    # 自定义 handler 的条目**不走** `ent["action"]`（那只是给协议端的默认动作，甚至完全不会被调用）。
    # 2026-11-01 就吃过这个亏：私聊发语音明明是 `get_ai_record` + `send_private_msg`，
    # 日志却写 `send_group_ai_record(...)`，排查时被它带偏到群里去了。所以按工具名记。
    label = ent.get("name") if ent.get("handler") else ent["action"]
    if ent["level"] in (L_SELF, L_OWNER):
        ctx.log("qq_tools 账号状态变更 [%s] %s(%s) 会话=%s → %s",
                ent["level"], label, payload, session or "(无)", status)
    else:
        ctx.log("qq_tools 执行 %s(%s) → %s", label, payload, status)


def _make_handler(name: str):
    async def _tool(ctx, args):
        return await _dispatch(ctx, name, args or {})
    _tool.__name__ = f"tool_{name}"
    return _tool


# types/enums 是**逐条**声明的，而且只标在「build 会归一参数」的工具上
# （`_uid` / `_group_id` / `_int_arg` / `_bool` 都先 `str()` 再取数，模型传 123 还是 "123"
# 落到协议端都是同一个形状）。**`"build": None` 的透传工具一律不标**：那些参数是原样
# 交给协议端的，声明成 integer 会把线上格式从 string 悄悄改成 number —— 那是要实测的
# 事，不在这里赌。所以这张表是故意只覆盖一部分的，扩它之前先确认对应的 build 归一了什么。
TOOLS = [
    {
        "name": e["name"],
        "desc": e["desc"],
        "brief": e.get("brief") or e["desc"],
        "args": e.get("args") or {},
        # 类型/枚举声明透传给 schema 生成（tools.arg_property）。不写就是 string，
        # 和以前一模一样。
        "types": e.get("types") or {},
        "enums": e.get("enums") or {},
        "required": e.get("required") or [],
        "raw_args": e.get("raw") or [],
        "sync": True,
        "timeout": e.get("timeout", 20),
    }
    for e in ACTIONS
]
TOOL_HANDLERS = {e["name"]: _make_handler(e["name"]) for e in ACTIONS}


# ---------------------------------------------------------------- 事件钩子

async def on_message(ctx, event):
    """登记群消息发送者身份；处理主人级会话里的「确认/取消」。

    授权群里的确认消息也会消费；其余群消息永不消费。
    """
    cfg = _cfg(ctx)
    if cfg.get("enable") is False:
        return None

    if str(event.get("message_type")) == "group":
        try:
            session = ctx.session_of(event)
            sender = event.get("sender") or {}
            uid = str(event.get("user_id") or "")
            if uid:
                # 键里带上 uid：按会话记就会让甲的职务给乙的动作放行
                _WHO[(session, uid)] = {
                    "role": str(sender.get("role") or "member"),
                    "ts": time.time(),
                }
                _prune_who(cfg)
                # 同一份 sender 顺手喂给群成员索引（零额外请求）：群名片、职务、听到的时刻。
                # 索引是给 `qq_group_lookup` 用的，省得模型每问一次就拉整张花名册自己扫。
                prof = _profiles(ctx)
                if prof is not None:
                    prof.upsert_member(
                        _group_id({}, session) or session,
                        uid,
                        name=str(sender.get("card") or sender.get("nickname") or ""),
                        role=str(sender.get("role") or ""),
                        seen_ts=time.time(),
                    )
        except Exception as exc:
            ctx.log("登记群成员身份出错：%s", exc)
        # 授权群里的确认/取消同样生效；其他群消息不看内容、不消费：主线照跑
        if not _owner_private(cfg, session) and not is_owner_event(ctx.cfg, event, _owner(cfg), "qq_tools"):
            return None

    # 主人私聊 / 授权群：只有主人级身份的「确认/取消」会被消费，其余交给主线
    session = ctx.session_of(event)
    if not is_owner_event(ctx.cfg, event, _owner(cfg), "qq_tools") and not _owner_private(cfg, session):
        return None
    text = (event.get("raw_message") or "").strip()

    if text in CONFIRM_WORDS:
        pend = _PENDING.pop(session, None)
        if not pend:
            return None
        if time.time() > pend["expires"]:
            await ctx.reply("（刚才那件事已经超时取消了，要做得重新说一遍）", event)
            return True
        blocked = _blocked_by_rate(cfg, _BY[pend["name"]], pend["params"])
        if blocked:
            await ctx.reply(blocked, event)
            return True
        res = await ctx.call(pend["action"], pend["params"])
        _log_change(ctx, _BY[pend["name"]], pend["params"], session, res)
        await ctx.reply(_result_text(_BY[pend["name"]], pend["params"], res), event)
        return True

    if text in CANCEL_WORDS:
        if _PENDING.pop(session, None):
            await ctx.reply("（好，没执行）", event)
            return True
        return None

    # 主人说了别的：若还有旧 pending，说明他改主意了，顺手清掉，避免过一会儿误触确认
    _PENDING.pop(session, None)
    return None

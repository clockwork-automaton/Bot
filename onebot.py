"""OneBot v11 协议端接入 + 消息解析 / 图片编解码纯函数。

从 bot.py 抽出的第三块（设计文档 §6.2 缝 4）。**纯搬迁，不改逻辑**：

  - `class OneBot`           反向 WebSocket 服务端（协议端连进来，双向收发）
  - 消息解析一族             `parse_message` 及各纯函数（引用/转发/占位符/触发词剥离）
  - 图片编解码一族           `detect_image_ext` / `encode_image` / `_shrink_to_fit` 等
  - `spawn` / `_report_task_error`  后台任务包装

`bot.py` 顶部再导出以上同名符号（测试与脚本 `from bot import ...` 依赖）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import mimetypes
import re
import uuid
from pathlib import Path
from typing import Any, Callable

import websockets
from websockets.asyncio.server import ServerConnection, serve

log = logging.getLogger("selfbot")


# ---------------------------------------------------------------- 消息解析

# 引用链最多递归展开几层（多重引用）：get_msg 是本地零成本接口，
# 但全展开会让上下文塞满一串「[引用 …← [引用 …]]」，两轮以后模型自己都绕晕。
MAX_QUOTE_DEPTH = 2
# 一条合并转发最多摊开几条记录、最多嵌几层。聊天记录转发动辄几十条，
# 全塞进 prompt 会把上下文挤掉，而"别人转给你看"的重点通常在前几条。
MAX_FORWARD_NODES = 12
MAX_FORWARD_DEPTH = 2
# 图片段在文本里留下的占位符。装配阶段会按出现顺序给它们编号（见 tag_image_placeholders），
# 「第 k 个占位符」与「images 列表第 k 项」必须严格对上，否则模型只能猜。
IMG_SEG = "[图片]"
# 占位符比带过来的图片多时的标记 —— 不是「图坏了」，是**这条消息里确实还有图，
# 但本轮没有附给它**（配额有限，或引用/转发里只带了前几张）。留着裸 [图片] 就是在骗它。
IMG_MISS = "[图片·未附]"
# 视频段同理：占位符与 videos 列表按出现顺序一一对应（tag_video_placeholders）。
VIDEO_SEG = "[视频]"
VIDEO_MISS = "[视频·未附]"
# 引用的是**机器人自己发过**的消息时，里面的媒体换成这个标记，并且**不并进本轮附件**。
# 并进去的现场是：群友引用大肥鱼发的表情包回她，她看到「本条附上一张图」，
# 就以为图是对方发的 —— 明明是她自己发的。
SELF_IMG_SEG = "[图片·你自己发的]"
SELF_VIDEO_SEG = "[视频·你自己发的]"
# 手机 B 站分享到 QQ 是「卡片」（json/xml 段），真正的视频地址藏在
# meta.detail_1.qqdocurl / jumpUrl 里，通常是 b23.tv 短链。
_VIDEO_SHARE_RE = re.compile(
    r"https?://(?:[\w-]+\.)*(?:bilibili\.com|b23\.tv|bili2233\.cn)/[^\s\"'<>\\]+", re.I
)
_CARD_TRAIL = " \t\r\n,.;:!?，。；：！？、）)]}》】"


def parse_card(raw: Any) -> tuple[str, list[str]]:
    """从 json/xml 卡片里抽「标题 + B 站视频链接」。

    实测手机 B 站 → QQ 的分享卡：
        {"app": "com.tencent.miniapp_01",
         "meta": {"detail_1": {"title": "哔哩哔哩", "desc": "<视频标题>",
                               "qqdocurl": "https://b23.tv/xxxx?..."}}}

    xml 卡片把链接放在 url 属性里，且 & 是 &amp;，要先反转义。
    只抽白名单里那两类视频地址（bilibili.com/video、b23.tv），
    卡片里的图标/preview 等图片链接一律不要。
    """
    text = str(raw or "").strip()
    if not text:
        return "", []

    title = ""
    obj = None
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except Exception:
            obj = None

    if isinstance(obj, dict):
        meta = obj.get("meta") or {}
        detail: dict = {}
        if isinstance(meta, dict):
            maybe = meta.get("detail_1")
            detail = maybe if isinstance(maybe, dict) else next(
                (v for v in meta.values() if isinstance(v, dict)), {}
            )
        if isinstance(detail, dict):
            title = str(detail.get("desc") or detail.get("title") or "")
        if not title:
            title = str(obj.get("prompt") or "")
        # json.dumps 把 https:\/\/ 还原成 https://，正则才认得出
        scan = json.dumps(obj, ensure_ascii=False)
    else:
        scan = html.unescape(text)
        m = re.search(r"<title>(.*?)</title>", scan, re.S | re.I) or re.search(
            r"<summary>(.*?)</summary>", scan, re.S | re.I
        )
        if m:
            title = re.sub(r"<[^>]+>", "", m.group(1))

    title = re.sub(r"^\[(?:QQ小程序|分享|哔哩哔哩|B站)\]\s*", "", title.strip(), flags=re.I)
    title = re.sub(r"\s+", " ", title).strip()[:100]
    if title in ("哔哩哔哩", "哔哩哔哩弹幕网"):
        title = ""

    urls: list[str] = []
    for url in _VIDEO_SHARE_RE.findall(scan):
        url = url.rstrip(_CARD_TRAIL)
        if url and url not in urls:
            urls.append(url)
    return title, urls[:3]


def parse_message(
    raw: Any,
    self_id: int,
    reply_ids: list[str] | None = None,
    forward_ids: list[str] | None = None,
    depth: int = 0,
    videos: list[dict] | None = None,
    mfaces: list[dict] | None = None,
    face_name: Callable[[Any], str | None] | None = None,
) -> tuple[str, bool, list[dict]]:
    """把 OneBot 的 message 段解析成纯文本，顺便判断有没有 @ 自己。

    返回 (文本, 是否被@, 图片列表)。图片/表情等非文本内容标记成占位符，
    让模型知道「对方发了张图但你看不见细节」，比直接丢掉好。
    图片列表保留 file/url，收藏表情要用 —— 光留个 [图片] 占位符事后是找不回原图的。

    `reply_ids` 传列表时，引用段（reply）的 message_id 会收进去，由调用方
    异步去协议端把被引用的原始消息拉回来（那里面的图片才有 file/url）——
    同步在这里拿不到，这正是「引用带图 AI 看不见」的根因。

    `videos` 也是输出参数：视频段（file/url）收进这个列表，文本里留下 `[视频]`
    占位符。它单独成一列而不是混进 images —— 视频要抽帧 + 转写，走的是另一条
    处理链，混在一起会让「图片配额」「表情收藏」这些按图写的逻辑全部变味。

    `forward_ids` 同一件事的第二半：**合并转发的聊天记录**（forward 段）在这里
    只是一个 `resId`，内容要拿它调 `get_forward_msg` 才换得回来（SnowLuma 实测
    就只给 `{id: resId}`，别的什么都没有）。以前这一段整个被丢掉，连占位符都不留，
    于是表现为「它明明收到了一张聊天记录，却像没看见」。
    ⚠ 单条转发（node 段）的内容是**内联**的，不需要 API，在这里就地摊开。
    """
    segments = raw if isinstance(raw, list) else _guess_segments(raw or "")
    texts: list[str] = []
    images: list[dict] = []
    at_me = False

    for seg in segments:
        seg_type = seg.get("type")
        data = seg.get("data") or {}
        if seg_type == "text":
            texts.append(data.get("text", ""))
        elif seg_type == "at":
            qq = str(data.get("qq", ""))
            if qq and qq == str(self_id):
                # @自己的那段直接丢掉，别塞进文本里。
                # 否则会出现 "@10001今天天气" 这种连在一起的字符串，后面怎么剥都剥不干净。
                at_me = True
                continue
            # @别人时保留成「@张三」，模型看得懂，不用看一串 QQ 号
            texts.append(f"@{data.get('name') or qq}")
        elif seg_type in ("image",):
            # 商城表情（超级表情）在协议端被转成 **带 emoji_id 的 image 段**（不是 mface）。
            # 它跟普通图有三个区别，所以必须在这里分流：
            #   1. 没有本地 file 可 stat，也不该丢给识图模型（发个表情不是让你分析画的）；
            #   2. url 是 gxh.vip 的 gif，下载下来当表情包收藏会污染「表情包」分类；
            #   3. emoji_id / package_id / key 三样齐了就能**原样再发一次**，这才是价值所在。
            eid = str(data.get("emoji_id") or "").strip()
            if eid:
                summary = str(data.get("summary") or "").strip()
                name = summary.strip("[]【】") or f"表情{eid[:8]}"
                texts.append(f"[超级表情:{name}]")
                if mfaces is not None:
                    mfaces.append({
                        "emoji_id": eid,
                        "emoji_package_id": data.get("emoji_package_id") or 0,
                        "key": data.get("key") or "",
                        "summary": summary,
                        "name": name,
                    })
                continue
            texts.append(IMG_SEG)
            # file 是这张图在 QQ 侧的唯一标识（同一张图反复发，file 里带的 md5 是一样的），
            # 靠它统计「群里经常发的」；url 是临时下载链接，可能过期，优先用 file 换本地路径。
            images.append(
                {"file": data.get("file") or "", "url": data.get("url") or "", "summary": data.get("summary") or ""}
            )
        elif seg_type == "face":
            # 光给 id（[表情14]）模型看不懂是什么情绪；能查到名字就说名字，查不到才退回编号。
            # 名字来自 data/qq_faces.json（协议端目录压出来的表），不是硬编码。
            fid = data.get("id", "")
            name = face_name(fid) if face_name else None
            texts.append(f"[表情:{name}]" if name else f"[表情:{fid}]")
        elif seg_type == "reply":
            texts.append("[回复某人]")
            if reply_ids is not None:
                rid = str(data.get("id") or data.get("seq") or "")
                if rid:
                    reply_ids.append(rid)
        elif seg_type == "forward":
            # 合并转发：这里只有一个 resId，内容要靠 get_forward_msg 换（见 _resolve_forwards）
            texts.append("[聊天记录]")
            if forward_ids is not None:
                fid = str(data.get("id") or data.get("res_id") or data.get("forward_id") or "")
                if fid:
                    forward_ids.append(fid)
        elif seg_type == "node":
            # 单条转发 / 转发记录里的嵌套节点：内容是内联的，就地摊开，不用调 API
            n_text, n_imgs = _flatten_node(
                data or seg, self_id, forward_ids, depth, videos, mfaces, face_name
            )
            if n_text:
                texts.append(n_text)
            images.extend(n_imgs)
        elif seg_type == "record":
            texts.append("[语音]")
        elif seg_type == "video":
            texts.append(VIDEO_SEG)
            # file/url 和图片一样是临时线索：file 是 QQ 侧标识，url 带时效。
            # 时长/尺寸等字段各家协议端给得不全，有就留着，后面 ffprobe 会补。
            if videos is not None:
                videos.append({
                    "file": data.get("file") or "",
                    "url": data.get("url") or "",
                    "path": data.get("path") or "",
                    "duration": data.get("duration") or "",
                })
        elif seg_type == "file":
            texts.append(f"[文件：{data.get('file_name') or data.get('name') or '未命名'}]")
        elif seg_type == "location":
            texts.append("[位置]")
        elif seg_type in ("json", "xml"):
            # 卡片的原始 payload 动辄几 KB，整段塞进 prompt 会把上下文挤干净。
            # 但只留一句"[卡片消息]"会把 B 站分享卡里的视频链接一起扔掉 ——
            # 手机 B 站转发到 QQ 就是这种卡（json: meta.detail_1.qqdocurl = b23.tv 短链）。
            # 所以只抽「标题 + 视频链接」，其余保持一句话。
            title, urls = parse_card(data.get("data") or "")
            shown = f"[卡片：{title}]" if title else "[卡片消息]"
            texts.append(shown + ((" " + " ".join(urls)) if urls else ""))
        else:
            # 协议端将来加的新段类型：留个痕迹，别像以前那样连占位符都不剩，
            # 表现为"它明明收到了一样东西，却像没看见"（转发段当年就是这么丢的）。
            texts.append(f"[{seg_type}]")

    text = re.sub(r"\s+", " ", "".join(texts)).strip()
    return text, at_me, images


def _body_or_empty(text: str, images: list[dict]) -> str:
    """一条还原出来的消息没有文字时该写什么。

    分两种：**有图**（写「只有图」，图会另外附给模型）与**什么都没有**（写「空消息」）。
    合成一句"（只有图）"的表现是模型对着一张不存在的图开始编，而那条记录里可能
    只是个表情或一次窗口抖动。
    """
    if text:
        return text
    return "（只有图）" if images else "（空消息）"


def _drop_extra_placeholders(
    text: str, keep: int, seg: str = IMG_SEG, miss: str = IMG_MISS
) -> str:
    """把第 keep+1 个之后的占位符改成「·未附」。

    存在的理由：引用与转发的还原都是**带不走全部媒体**的 —— `_resolve_quotes` 每条只
    `[:2]`、`_flatten_forward` 每个节点只 `[:1]`，而文本里的 `[图片]` 是一个不少全留下的。
    到了装配阶段我们要按顺序给占位符编号，这种「3 个坑、2 张图」的错位会让编号整体串位
    （第 3 个坑会领到下一段的图号）。所以在**产出方的现场**就把坑位标掉，编号才可信。

    `seg`/`miss` 让视频占位符复用同一套规则（默认参数保持原来的图片行为）。
    """
    if not text or seg not in text:
        return text
    parts: list[str] = []
    rest = text
    seen = 0
    while seg in rest:
        i = rest.index(seg)
        parts.append(rest[:i])
        rest = rest[i + len(seg):]
        seen += 1
        parts.append(seg if seen <= keep else miss)
    parts.append(rest)
    return "".join(parts)


def mark_self_media(text: str) -> str:
    """把「引用自己消息」里的媒体占位符改成「你自己发的」。

    这一步和 `_drop_extra_placeholders` 是同一类：媒体既然不并进本轮附件，
    文本里的坑就必须**当场**标掉，否则装配阶段会拿别的图的编号来填这些坑，
    整条消息的图片对号全部串位。区别只在于措辞 —— 这里不是「带不走」，
    而是「这张图本来就是你自己发的，不归当前发言人」。
    """
    return (
        text.replace(IMG_MISS, SELF_IMG_SEG).replace(IMG_SEG, SELF_IMG_SEG)
        .replace(VIDEO_MISS, SELF_VIDEO_SEG).replace(VIDEO_SEG, SELF_VIDEO_SEG)
    )


def tag_image_placeholders(text: str, images: list[dict]) -> str:
    """按出现顺序给文本里的 `[图片]` 编号，并给对应的图片 dict 打上同一个 `tag`。

    这是「图片对号入座」的唯一装配点：`parse_message` 一条消息会被调用好几遍
    （主线、引用、转发节点、嵌套节点），在产出方各自计数必然撞号；只有装配时
    文本与 images 列表都在手上，能一一对上。

    前提由 `_drop_extra_placeholders` 在各产出方守住：**剩下的每个 `[图片]` 坑
    都有对应的一张图**。图片先用完、坑还剩下时，多出来的坑标成 `[图片·未附]`
    （宁可说「这里有过一张图」，也不要让模型以为图在附件里）。
    """
    return _tag_placeholders(text, images, IMG_SEG, IMG_MISS, "图片")


def tag_video_placeholders(text: str, videos: list[dict]) -> str:
    """视频版的对号入座：`[视频]` → `[视频k]`，并给 videos[k-1] 打同一个 tag。

    和图片完全同构，理由见 tag_image_placeholders。两类占位符各自独立编号，
    因为模型只需要知道「第 k 个视频」是哪一段，不需要和图片共享序号。
    """
    return _tag_placeholders(text, videos, VIDEO_SEG, VIDEO_MISS, "视频")


def _tag_placeholders(
    text: str, items: list[dict], seg: str, miss: str, prefix: str
) -> str:
    """给文本里的占位符按出现顺序编号，并把编号写回 items 的 `tag` 字段。"""
    if not text or seg not in text:
        return text
    parts: list[str] = []
    rest = text
    n = 0
    while seg in rest:
        i = rest.index(seg)
        parts.append(rest[:i])
        rest = rest[i + len(seg):]
        if n < len(items):
            n += 1
            items[n - 1]["tag"] = f"{prefix}{n}"
            parts.append(f"[{prefix}{n}]")
        else:
            parts.append(miss)
    parts.append(rest)
    return "".join(parts)


def _flatten_node(
    node: dict,
    self_id: int,
    forward_ids: list[str] | None = None,
    depth: int = 0,
    videos: list[dict] | None = None,
    mfaces: list[dict] | None = None,
    face_name: Callable[[Any], str | None] | None = None,
) -> tuple[str, list[dict]]:
    """把一个 node 段（内联的转发节点）摊成「昵称：内容」+ 图片。

    两种写法都要吃下去（实测各协议端不一样）：
      - 节点段带 content：`{"type":"node","data":{"content": <段数组 或 JSON 字符串>, "nickname":...}}`
      - 直接把节点字段摊平在 data 里（没有 content）——那就只能报个名字
    嵌套 forward（转发里又套了一层转发）在这里换不来内容，交给 forward_ids 由调用方拉。

    `depth` 一路从 parse_message 传下来：转发套转发是**内联**的，不调 API 也会一路深挖，
    没有这层计数，MAX_FORWARD_DEPTH 就是死代码（而"节点自己嵌自己"这种坏数据会直接 recursion）。
    """
    data = (node.get("data") or {}) if node.get("type") == "node" else node
    content = data.get("content")
    who = str(data.get("nickname") or data.get("name") or data.get("user_id") or "").strip()
    if content is None:
        return (f"[{who}的转发]" if who else "[转发消息]"), []
    if depth >= MAX_FORWARD_DEPTH:
        return f"[{who}：…（转发嵌套太深）]", []
    sub_reply: list[str] = []
    # forward_ids 直接透传：嵌套的合并转发也是"这里换不来、要调用方去拉"的东西，
    # 收进同一个列表就行（parse_message 是就地 append，不用来回搬）
    text, _at, imgs = parse_message(
        content, self_id, sub_reply, forward_ids, depth + 1, videos,
        mfaces=mfaces, face_name=face_name,
    )
    if sub_reply:
        text = f"{text} [回复某人]" if text else "[回复某人]"
    body = _body_or_empty(text, imgs)
    return (f"{who}：{body}" if who else body), imgs


def sender_name(event: dict) -> str:
    """取出这条消息是谁发的，格式「昵称(QQ号)」。

    群名片优先 —— 群里大家互相看到的是名片，用 QQ 昵称对不上号。
    带上 QQ 号是因为昵称和名片都会改，只有号是稳定的，同名的人也靠它区分。
    """
    sender = event.get("sender") or {}
    uid = str(event.get("user_id") or sender.get("user_id") or "").strip()
    name = (sender.get("card") or "").strip() or (sender.get("nickname") or "").strip()
    if not name:
        return uid or "某人"
    return f"{name}({uid})" if uid else name


# 只给群主/管理员挂标签：`[成员]` 没有信息量，却让每一行历史都多占字数。
_ROLE_TAG = {"owner": "[群主]", "admin": "[管理员]"}


def sender_label(event: dict) -> str:
    """给**模型**看的「谁说的」：`[群主] 昵称(QQ号)`；角色不明就退回 sender_name。

    为什么不直接改 `sender_name`：它同时被日志和 profiles.record 用着，那些地方要的是
    干净、稳定的名字（角色会变，档案里挂个过期头衔比不挂更糟）。

    标签必须加在**名字前面**，`(QQ号)：` 这个子串保持原样。history 里有两处匹配器吃它：
    按 `%(<uid>)：%` 数某人说过几句、再用 `^[^：]{0,40}\\(\\d+\\)：` 剥前缀。标签要是插进
    括号和冒号之间，两处会**双双静默失效** —— 查不到人、历史带脏字，却一个字都不报错。
    """
    sender = event.get("sender") or {}
    tag = _ROLE_TAG.get(str(sender.get("role") or "").strip().lower(), "")
    name = sender_name(event)
    return f"{tag} {name}" if tag else name


def _guess_segments(text: str) -> list[dict]:
    """少数实现会把 message 直接给成字符串，兜底处理一下。

    两种字符串要分开：一种是**真的纯文本**（"今天天气不错"），另一种是
    **段数组被 JSON 化过的字符串**（node 段的 content 常是这种）。
    后者整段当文本喂给模型，看到的是一坨 `[{"type":"text"...` —— 所以先试一次
    JSON：解出来是 list 且每项有 type，就按段数组走；否则老老实实当文本。
    """
    stripped = text.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = None
        if isinstance(parsed, list) and all(isinstance(it, dict) and "type" in it for it in parsed):
            return parsed
    return [{"type": "text", "data": {"text": text}}]


def _image_candidates(img: dict) -> list[tuple[str, str]]:
    """一张图片段能拿来换成本地文件路径的线索，**按可信度排好序**。

    写成纯函数是因为这个顺序本身就是判据（错了就是"引用带图看不见"那个 bug），
    而它原来埋在一段 async 流程里，没法离线钉。

    顺序及理由：
      1. `local`   file 是个真的存在的本地绝对路径 —— 同机协议端最快的路，零网络零时效
      2. `file_id` file 是 QQ 侧的标识（md5.png / 一串 fileId）—— 只能拿去问 get_image，
                   它可能重签出链接、也可能给缓存路径，两种都在调用方处理
      3. `url`     段里自带的 http 链接 —— **引用还原回来的图常常只有这个**
                   （get_msg 返回前刚重签过），排在 get_image 之后是因为它对老消息更可靠，
                   但排在"放弃"之前，否则就等于把唯一能用的线索扔掉
    ⚠ 纯文件名（"abc.png"）**不是**本地路径，它是 file_id 的一种写法 —— 判错的表现是
    拿它去 `Path.is_file()` 永远不成立，然后一路走到放弃。
    """
    out: list[tuple[str, str]] = []
    fid = str(img.get("file") or "").strip()
    url = str(img.get("url") or "").strip()
    httpish = ("http://", "https://")
    if fid:
        if fid.startswith(httpish):
            out.append(("url", fid))
        elif Path(fid).is_absolute() and Path(fid).is_file():
            out.append(("local", fid))
        else:
            out.append(("file_id", fid))
    if url:
        out.append(("url", url) if url.startswith(httpish) else ("file_id", url))
    return out


def strip_trigger(text: str, nicknames: list[str], prefixes: list[str]) -> str:
    """剥掉开头「阿俊」这类称呼和指令前缀，留下用户真正想问的东西。

    注意：@ 的处理不在这里做，parse_message 阶段已经把 @自己 的段丢掉了，
    在这里再按文本剥 @ 很容易误伤（比如 "@10001今天天气" 会被整段吃掉）。
    """
    for nick in nicknames:
        text = re.sub(rf"^\s*@{re.escape(nick)}[\s,，:：]*", "", text)
        text = re.sub(rf"^\s*{re.escape(nick)}[\s,，:：]+", "", text)
    for p in prefixes:
        text = re.sub(rf"^\s*{re.escape(p)}\s*", "", text)
    return text.strip()


# emoji 的「粘合符」：这些码点必须跟前面的字符待在同一个簇里
#   ZWJ：👨‍👩‍👧 靠它把三个头像粘成一个
#   VS16/VS15：把 ❤ 变成 ❤️（彩色）/ ❤︎（线框）
#   keycap：1️⃣ 的组合符
_EMOJI_JOINERS = {"\u200d", "\ufe0f", "\ufe0e", "\u20e3"}


def _is_emoji_tail(ch: str) -> bool:
    """这个码点只能接在前一个字符后面，不能自己开头。"""
    return (
        ch in _EMOJI_JOINERS
        or "\U0001F3FB" <= ch <= "\U0001F3FF"      # 肤色修饰 👍🏽
        or "\U000E0020" <= ch <= "\U000E007F"      # 标签字符（旗帜的细分）
    )


def _cut_point(text: str, at: int) -> int:
    """把硬切点挪到 emoji 簇的边界上，宁可多吃几个码点也不切在中间。

    以前只切纯文本，切到第 400 个字符没人看得出来；现在允许用 emoji 了，切点就
    可能正好落在一个簇里面 —— `❤️`（U+2764+FE0F）从中间切开，后半截只剩一个
    孤立的变体选择符，下一条消息开头就是一串看不见的空白；👨‍👩‍👧 这种 ZWJ 组合
    更明显，直接变成两个不相干的人头像。QQ 不做合并，所以我们自己让开。
    """
    n = len(text)
    end = max(1, min(at, n))       # 至少留 1 个字符，否则会切出空片段、循环原地打转
    # 最多挪 16 个码点：再长的簇（几十个表情硬连）宁可切开，也不能让循环卡住
    for _ in range(16):
        if end >= n:
            break
        if not (_is_emoji_tail(text[end]) or text[end - 1] == "\u200d"):
            break
        end += 1
    return end


def split_text(text: str, size: int) -> list[str]:
    """按句读优先切分，实在太长再硬切，避免一条消息撑爆上限。"""
    if len(text) <= size:
        return [text]

    parts: list[str] = []
    buf = ""
    for piece in re.split(r"(?<=[。！？!?\n])", text):
        if len(buf) + len(piece) > size and buf:
            parts.append(buf)
            buf = piece
        else:
            buf += piece
        while len(buf) > size:
            cut = _cut_point(buf, size) or 1     # 防 0：否则下面的切片原地打转
            parts.append(buf[:cut])
            buf = buf[cut:]
    if buf:
        parts.append(buf)
    return parts or [text[:size]]


# 三种标记 + 它们的中文别名。别名不是锦上添花：模型「看到什么就容易照抄什么」——
# 它收到的是 `[表情:微笑]` / `[超级表情:流泪]`，回话时很可能照着这个格式写回来，
# 那只认英文标记的话，`[表情:微笑]` 就被当普通文字发出去，用户看到一串方块字。
_EMOJI_MARK = re.compile(r"\[(emoji|mface|face|超级表情|QQ表情|表情):([^\]]+)\]")
_MARK_KIND = {"emoji": "emoji", "face": "face", "表情": "face", "QQ表情": "face", "qq表情": "face",
              "mface": "mface", "超级表情": "mface"}


def _compile_at_regex(at_map: dict[str, str] | None) -> re.Pattern | None:
    """把 `@昵称 -> QQ号` 映射编译成正则；优先匹配更长的昵称，避免前一个前缀把后面截断。"""
    if not at_map:
        return None
    aliases = [re.escape(str(k)) for k in sorted(at_map, key=lambda s: len(str(s)), reverse=True) if str(k)]
    if not aliases:
        return re.compile(r"\[CQ:at,qq=(\d+)\]")
    return re.compile(r"\[CQ:at,qq=(\d+)\]|(?<![A-Za-z0-9_])@(" + "|".join(aliases) + r")")


def _append_text_with_at(
    segs: list[dict], chunk: str, at_rx: re.Pattern | None, at_map: dict[str, str] | None
) -> None:
    """把一段普通文本里的 `[CQ:at,qq=...]` / `@同行昵称` 拆成真正的 OneBot `at` 段。"""
    if not chunk:
        return
    if at_rx is None:
        if chunk.strip():
            segs.append({"type": "text", "data": {"text": chunk.strip()}})
        return
    pos = 0
    for m in at_rx.finditer(chunk):
        before = chunk[pos:m.start()]
        if before.strip():
            segs.append({"type": "text", "data": {"text": before.strip()}})
        pos = m.end()
        qq = m.group(1) or (at_map or {}).get(m.group(2) or "", "")
        if qq:
            segs.append({"type": "at", "data": {"qq": str(qq)}})
        else:
            segs.append({"type": "text", "data": {"text": m.group(0)}})
    tail = chunk[pos:]
    if tail.strip():
        segs.append({"type": "text", "data": {"text": tail.strip()}})


def build_segments(
    text: str, pick, face=None, mface=None, at_map: dict[str, str] | None = None
) -> list[dict]:
    """把模型回复里的标记翻成消息段，其余保持文本。

    - `[emoji:名字]` → image 段（我们收藏的表情包，本地文件）
    - `[face:名字]`  → face 段（QQ 小黄脸，例如 `[face:偷笑]` 或 `[face:20]`）
    - `[mface:名字]` → mface 段（超级表情，只能发「收到过的」那些）
    - `@同行昵称` / `[CQ:at,qq=...]`（传入 `at_map` 时）→ `at` 段

    还认中文别名 `[表情:…]`（= face）和 `[超级表情:…]`（= mface）：那是**入站**的写法，
    模型看到什么就容易照抄什么，不收这两个就会把标记原文发出去。

    认不出来的名字**整段丢掉**：把 `[face:不存在的表情]` 原文发出去就露馅了；
    face 段带非法 id 还会让协议端把整条消息退回来（文字跟着一起消失，这个坑踩过）。
    """
    at_rx = _compile_at_regex(at_map)
    segs: list[dict] = []
    pos = 0
    for m in _EMOJI_MARK.finditer(text):
        _append_text_with_at(segs, text[pos:m.start()], at_rx, at_map)
        pos = m.end()
        kind = _MARK_KIND.get(m.group(1).lower(), _MARK_KIND.get(m.group(1), "emoji"))
        token = m.group(2).strip()
        if kind == "emoji":
            path = pick(token)
            if path:
                segs.append({"type": "image", "data": {"file": path}})
            else:
                log.warning("模型用了库里没有的表情，已忽略：%s", token)
        elif kind == "face":
            fid = face(token) if face else None
            if fid is None:
                log.warning("模型用了不认识的 QQ 表情，已忽略：%s", token)
            else:
                segs.append({"type": "face", "data": {"id": str(fid)}})
        else:
            info = mface(token) if mface else None
            if info is None:
                # 超级表情只能发收到过的：没收到过就拿不到 emoji_id/key，协议端发不出去
                log.warning("模型想发没见过的超级表情，已忽略：%s", token)
            else:
                segs.append({"type": "mface", "data": {
                    "emoji_id": info["emoji_id"],
                    "emoji_package_id": str(info.get("emoji_package_id") or 0),
                    "key": info.get("key") or "",
                    "summary": info.get("summary") or token,
                }})
    _append_text_with_at(segs, text[pos:], at_rx, at_map)
    return segs


def _file_md5(path: str) -> str:
    """图片内容的 md5，用来判断是不是同一张图。"""
    try:
        return hashlib.md5(Path(path).read_bytes()).hexdigest()
    except OSError:
        return ""


_IMAGE_MAGIC: tuple[tuple[bytes, str, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", ".png", "image/png"),
    (b"GIF87a", ".gif", "image/gif"),
    (b"GIF89a", ".gif", "image/gif"),
    (b"\xff\xd8\xff", ".jpg", "image/jpeg"),
    (b"BM", ".bmp", "image/bmp"),
)

# 后缀名的规范写法（`.jpeg`/`.JPG` 一律归一）。
_CANON_EXT = {".jpeg": ".jpg", ".jpg": ".jpg", ".png": ".png",
              ".gif": ".gif", ".webp": ".webp", ".bmp": ".bmp"}


def _sniff_image(head: bytes) -> tuple[str, str]:
    """按魔术字节认图片真实格式，返回 (规范扩展名, MIME)；认不出返回 ("", "")。

    为什么不能信后缀：实测库里 6 张图后缀是假的 —— `.jpg` 里其实是 PNG，
    一张 GIF 被存成了 `.jpg`。后缀会被 QQ 和视觉模型当格式提示，错了轻则变味、
    重则对方打不开。所以一律以字节为准（`退市数据.jpg` 就是这么来的）。
    """
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp", "image/webp"
    for magic, ext, mime in _IMAGE_MAGIC:
        if head.startswith(magic):
            return ext, mime
    return "", ""


def detect_image_ext(path: str) -> str:
    """按文件内容给出规范扩展名（.png/.jpg/.gif/.webp/.bmp）。

    认不出内容就退回原后缀（也做归一），再拿不准给 `.png` —— 绝不丢文件。
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return ""
    ext, _mime = _sniff_image(head)
    if ext:
        return ext
    return _CANON_EXT.get(Path(path).suffix.lower(), ".png")


# 视觉模型自己也会缩图，边长超过这个数就是纯白烧字节
VISION_MAX_SIDE = 1568

# 动图喂给视觉模型只有一个可靠办法：**先展平**。接口拿到多帧 GIF/WebP 只解得出第一帧，
# 现场表现就是「动图她永远只描述开头那一秒」—— 而表情包的包袱恰恰在后面的帧上。
# 这里取首/中/末帧竖排拼成一张静图，一次调用就把动作过程看完。
ANIM_MAX_FRAMES = 3


def _is_animated(raw: bytes) -> bool:
    """这张图是不是多帧动图。没装 Pillow 或读不出来就按静图处理（不许因此看不见）。"""
    try:
        import io

        from PIL import Image
        with Image.open(io.BytesIO(raw)) as im:
            return bool(getattr(im, "is_animated", False)) and int(getattr(im, "n_frames", 1) or 1) > 1
    except Exception:
        return False


def _flatten_animated(im):
    """多帧 → 首/中/末帧竖排成一张；单帧原样返回。透明底要保住，否则糊成黑底变了味。"""
    from PIL import Image

    n = int(getattr(im, "n_frames", 1) or 1)
    if n <= 1:
        return im
    want = "RGBA" if (
        im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    ) else "RGB"
    idxs = sorted({0, n // 2, n - 1})[:ANIM_MAX_FRAMES]
    frames: list = []
    for i in idxs:
        try:
            im.seek(i)
        except (EOFError, OSError, ValueError):
            break
        frames.append(im.convert(want))
    if len(frames) < 2:
        return frames[0] if frames else im.convert(want)
    width = max(f.width for f in frames)
    gap = 6
    bg = (255, 255, 255, 0) if want == "RGBA" else (255, 255, 255)
    out = Image.new(want, (width, sum(f.height for f in frames) + gap * (len(frames) - 1)), bg)
    y = 0
    for f in frames:
        if f.width != width:
            f = f.resize((width, max(1, round(f.height * width / f.width))), Image.LANCZOS)
        out.paste(f, (0, y), f if want == "RGBA" else None)
        y += f.height + gap
    return out


def _shrink_to_fit(raw: bytes, name: str, max_bytes: int) -> tuple[bytes, str] | None:
    """把超限的图**压到装得下**，而不是直接放弃。

    为什么必须有它（实测）：群里发的都是 QQ 原图 —— 3.5MB / 2.3MB 的 PNG 截图。
    旧逻辑一句「超过 max_bytes 跳过识图」的净效果是**图越大越看不见**，
    而恰恰是"截图给你看"这种最需要读图。压完通常掉到 200KB 以内，比原图还省 token。

    动图也走这里：先 `_flatten_animated` 采样成静拼图，再按普通图缩放/压质量。

    Pillow 只在运行时那个解释器里有（测试用的 .venv 没装），所以**懒加载 + 拿不到就认怂**：
    import 都写在函数里，模块级 import 会让整套测试当场 ImportError。
    """
    try:
        import io

        from PIL import Image, ImageOps
    except ImportError:
        log.info("没装 Pillow，超限图片只能放弃识图（装上它就能读大图）")
        return None
    try:
        im = ImageOps.exif_transpose(_flatten_animated(Image.open(io.BytesIO(raw))))
        w, h = im.size
        side = max(w, h)
        if side > VISION_MAX_SIDE:
            k = VISION_MAX_SIDE / side
            im = im.resize((max(1, round(w * k)), max(1, round(h * k))), Image.LANCZOS)
        transparent = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
        # 带透明通道就留 PNG：转 JPEG 会把透明处糊成黑底，模型看到的就成了另一个东西
        fmt, mime = ("PNG", "image/png") if transparent else ("JPEG", "image/jpeg")
        out = im.convert("RGBA" if transparent else "RGB")
        for quality in (85, 72, 60, 48):
            if fmt == "PNG":
                # PNG 没有质量旋钮，只能靠继续缩边长
                buf = io.BytesIO()
                out.save(buf, format=fmt, optimize=True)
                if buf.tell() <= max_bytes:
                    return buf.getvalue(), mime
                out = out.resize((max(1, out.width * 2 // 3), max(1, out.height * 2 // 3)), Image.LANCZOS)
                continue
            buf = io.BytesIO()
            out.save(buf, format=fmt, quality=quality, optimize=True)
            if buf.tell() <= max_bytes:
                return buf.getvalue(), mime
        log.info("压到最小还是装不下（%s，%d 字节上限），这张只能放弃", name, max_bytes)
        return None
    except Exception as exc:
        log.warning("压缩图片失败（%s）：%s", name, exc)
        return None


def encode_image(path: str, max_bytes: int) -> str | None:
    """把本地图片编成 data URI 给模型看（超限先压，压不动才放弃）。

    base64 会膨胀三分之一，一张 5MB 的图塞进去就是几千 token，所以必须有上限；
    但"超限"不该等于"看不见" —— 见 `_shrink_to_fit`。
    """
    p = Path(path)
    try:
        if not p.is_file():
            return None
        size = p.stat().st_size
        raw = p.read_bytes()
    except OSError as exc:
        log.warning("读图片失败：%s", exc)
        return None
    _ext, sniffed = _sniff_image(raw[:16])
    mime = sniffed or mimetypes.guess_type(p.name)[0] or "image/png"
    # 动图**必须**走展平这条路，哪怕它没超限：原样发 image/gif，接口只解第一帧，
    # 她就永远只看到开头那一秒（"gif 动图表情看不了"的真身）。
    if size > max_bytes or _is_animated(raw):
        shrunk = _shrink_to_fit(raw, p.name, max_bytes)
        if shrunk is None:
            log.info("图片超过 %d 字节或是动图且压不动，跳过识图：%s（%d 字节）", max_bytes, path, size)
            return None
        raw, mime = shrunk
        log.info("图片已展平/压缩：%d → %d 字节（%s）", size, len(raw), mime)
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


async def encode_image_async(path: str, max_bytes: int) -> str | None:
    """`encode_image` 的线程池版本 —— 事件循环里**只准**用这个。

    为什么必须分两个函数：Pillow 解码 + LANCZOS 缩放 + PNG optimize 全是纯 CPU，
    一张 3.5MB 的 QQ 原图要跑 200–500ms。这期间事件循环不调度任何协程，
    别的群正在等的回复、正在跑的超时、WS 心跳全部一起停摆 ——
    症状是「只要有人发图，所有对话齐刷刷卡一下」，而且 log 里一条报错都没有。
    `asyncio.to_thread` 把它挪出循环，同步版本留给测试和脚本用。
    """
    return await asyncio.to_thread(encode_image, path, max_bytes)


_TASKS: set[asyncio.Task] = set()


def spawn(coro) -> asyncio.Task:
    """起后台任务，并保证异常能被看到、任务不会被提前回收。

    两个坑都踩过：
    1. 直接 create_task 的话，协程里抛出的异常会悄无声息地丢掉，排查时会以为
       「机器人没反应」，其实早就炸了。→ 挂 done_callback 打日志。
    2. 事件循环对 task 只持弱引用，官方文档明确要求调用方自己存一份，否则任务
       可能在 await 中途被 GC 掉，表现为「消息收到了但没任何反应、也没报错」。
       → 存进模块级集合，完成时自动移除。

    返回 task 本身：调用方需要做去重/并发记账时，可以拿它挂自己的 done_callback。
    """
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    task.add_done_callback(_report_task_error)
    return task


def _report_task_error(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        log.exception("后台任务异常", exc_info=exc)


class OneBot:
    """反向 WebSocket 服务端：协议端（SnowLuma）主动连进来，双向收发。"""

    def __init__(self, cfg: dict[str, Any], on_event):
        self._cfg = cfg
        self._on_event = on_event
        self._conns: dict[str, ServerConnection] = {}
        self._waiting: dict[str, asyncio.Future] = {}
        self._all_ids: list[str] = []
        # 协议端明确回「不支持」的动作：记下来，后续同类调用直接快速失败，
        # 不用每次都等一遍「没这个动作」。重连后清空，给协议端一次重新证明的机会。
        self._unsupported: dict[str, set[str]] = {}
        self.journal = None

    async def serve_forever(self) -> None:
        listen = self._cfg["listen"]
        host, port = listen.get("host", "0.0.0.0"), int(listen.get("port", 6700))
        async with serve(self._handler, host, port, max_size=2**22):
            log.info("反向 WS 已监听 ws://%s:%d%s  等协议端连过来", host, port, listen.get("path", "/"))
            await asyncio.Future()

    async def _handler(self, ws: ServerConnection) -> None:
        try:
            request_path = ws.request.path if ws.request else "/"
        except Exception:
            request_path = "/"
        want = self._cfg["listen"].get("path")
        if want and request_path.rstrip("/") != str(want).rstrip("/"):
            await ws.close(1008, "path mismatch")
            return

        try:
            headers = ws.request.headers if ws.request else {}
        except Exception:
            headers = {}
        token = self._cfg["listen"].get("access_token")
        if token and headers.get("authorization") not in (f"Bearer {token}", f"Token {token}", token):
            log.warning("鉴权失败，拒绝连接")
            await ws.close(1008, "unauthorized")
            return

        self_id = str(headers.get("x-self-id") or "")
        self._conns[self_id] = ws
        self._all_ids.append(self_id)
        # 重连后清空「不支持」缓存：协议端升级/换了实现，值得重新探一次
        if self._unsupported.pop(self_id, None):
            log.info("重连后清空不支持动作缓存：%s", self_id)
        log.info("OneBot 已连接 self_id=%s", self_id or "unknown")

        try:
            async for raw in ws:
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                echo = payload.get("echo")
                fut = self._waiting.pop(echo, None) if echo else None
                if fut and not fut.done():
                    fut.set_result(payload)
                    continue
                if "post_type" in payload:
                    # 事件里的 self_id 比握手头更可靠，用事件里的覆盖
                    real_id = str(payload.get("self_id", self_id))
                    spawn(self._on_event(real_id, payload))
        except websockets.ConnectionClosed:
            pass
        finally:
            self._conns.pop(self_id, None)
            log.warning("OneBot 断开 self_id=%s", self_id or "unknown")

    @property
    def self_ids(self) -> list[str]:
        """当前连着的机器人的 self_id（去重、保持连接顺序）。

        后台轮询（好友申请等）没有事件可拿 self_id，靠这个找当前账号。
        """
        out: list[str] = []
        for sid in self._all_ids:
            if sid not in out:
                out.append(sid)
        return out

    async def call(self, self_id: str, action: str, params: dict, timeout: float = 30) -> dict:
        ws = self._conns.get(self_id)
        if ws is None:
            result = {"status": "failed", "retcode": -1, "wording": f"账号 {self_id} 未连接"}
            self._note_failure(action, result, self_id)
            return result
        if action in self._unsupported.get(self_id, set()):
            result = {
                "status": "failed", "retcode": -2,
                "wording": f"{action} 不支持（已缓存；重连后会重试）",
            }
            self._note_failure(action, result, self_id)
            return result
        echo = str(uuid.uuid4())
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiting[echo] = fut
        await ws.send(json.dumps({"action": action, "params": params, "echo": echo}, ensure_ascii=False))
        try:
            result = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self._waiting.pop(echo, None)
            result = {"status": "failed", "retcode": -1, "wording": f"{action} 超时"}
            self._note_failure(action, result, self_id)
            return result
        self._note_failure(action, result, self_id)
        return result

    def _note_failure(self, action: str, result, self_id: str = "") -> None:
        """协议端动作失败时写小本子（不记 params，避免把聊天内容倒进去）。

        顺带把「明确不支持」的动作缓存起来：下次同类调用直接返回失败，
        不再干等协议端回一遍。重连时会清空缓存（见 _handler）。
        """
        if not isinstance(result, dict):
            return
        try:
            status = result.get("status")
            retcode = result.get("retcode")
            wording = str(result.get("wording") or result.get("message") or result)
            is_ok = str(status) == "ok" and retcode in (0, None)
            if not is_ok and self_id:
                lower = wording.lower()
                # 只认「这个 action 本身不存在」的文案。`message not found` 这类
                # 数据级失败（引用的消息太老/已撤回）不能拉黑整个 action ——
                # 否则一次引用失效会让 get_msg 在整条连接上全部不可用，
                # 之后所有引用都只剩 [回复某人] 占位符（见 _local_quote）。
                if any(
                    marker in lower
                    for marker in ("不支持", "未实现", "unknown action",
                                   "unsupported", "no such action")
                ):
                    self._unsupported.setdefault(self_id, set()).add(action)
        except Exception:
            status, retcode, wording, is_ok = "?", "?", "", False

        journal = getattr(self, "journal", None)
        if journal is None or is_ok:
            return
        try:
            journal.record(
                "onebot", intent=action,
                error=f"status={status} retcode={retcode}",
                detail=wording[:300],
            )
        except Exception:
            pass

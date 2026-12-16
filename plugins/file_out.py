"""插件：写文件 / 发文件（out/ 落地 + 两条发送路，都由大肥鱼自己调）。

用法（模型侧，不需要人敲命令）
------------------------------
**主路：写 → 标记（推荐）**

1. `write_out`：内容写进 `out/`，回一个文件名。
2. 在**回复正文最后单独一行**写：

       [[发文件]]                        # 不带名字 = 刚写的那份
       [[发文件: 20261029-223105-5f3a9c-报表.csv]]

   那一行不会发出去，文件当「群文件 / 私聊文件」发过来。
   好处是「说什么」和「发什么」在同一段回复里，顺序自然：先解释，再附件。

**辅路：`send_file`（文件已经在了，现在就要发）**

她直接调工具把 `out/` 里某个文件甩出去，不等正文。适合「刚才那份再发一次」
「文件是别的步骤写好的，我不想再编一段话」这种。

两条路最终都走 `fileout` 那一套校验（白名单 / 大小 / realpath 不出 out/），
区别只是**什么时候发**：标记在正文发完之后发，`send_file` 在调用那一刻发。
`send_file` 成功后会在结果里明说「别再写 [[发文件]]」——不然会重复发第二遍。

这个插件自己不碰协议端也不做判断：写、校验、上传、记账全在 fileout.py。
"""

from __future__ import annotations

import fileout

PLUGIN = {"name": "发文件", "enable": True, "interval": 3600}


TOOLS = [
    {
        "name": "write_out",
        "desc": (
            "把一段文字写成文件，落到本机 out/ 目录，准备发给对方（csv 表格、md 说明、"
            "代码、json 数据、txt 都行）。写好后你会在回复里用 [[发文件]] 标记把它发出去。"
            "别人说「整理成表格发我」「导出成 csv」「写个文件给我」「把那几条存下来」时用它。"
            "只支持 txt/md/csv/json/py/html/png/pdf 这几种后缀，单个文件不超过 25MB。"
        ),
        "brief": "把内容写成文件（out/），供 [[发文件]] 发出",
        "args": {
            "name": "文件名，必须带后缀（如 报表.csv、说明.md），别带目录",
            "content": "文件正文，原样写进去（CSV 记得带表头）",
        },
        "required": ["name", "content"],
        # content 是一整段文本，必然带换行和引号 —— 不能过默认的「不安全字符」闸门，
        # 那个闸门是给「要塞进 argv 的参数」准备的。这里整体声明为 raw_args，
        # 安全由 fileout.write_text 自己的白名单/大小/目录校验负责（它不碰 shell）。
        "raw_args": ["content"],
        "sync": True,
        "timeout": 20,
    },
    {
        "name": "send_file",
        "desc": (
            "把 out/ 里**已经写好**的文件立刻发给当前会话（群里进群文件区，私聊直接推给对方）。"
            "用在「文件已经在那儿了、现在就要发」的场合：刚才发过想再发一次、文件是别的步骤"
            "写的、或者你不想再编一段话。刚用 write_out 写完的，直接在回复末尾写 [[发文件]] 更省事。"
            "支持 txt/md/csv/json/py/html/png/pdf，单个不超过 25MB。"
        ),
        "brief": "把 out/ 里已写好的文件立刻发出去",
        "args": {
            "name": "要发的文件名（只要在 out/ 里就行，带不带 out/ 前缀都认）；留空 = 本会话最近写好的那份",
        },
        # 不是必填：留空就走「最近写好的那份」，省得模型抄那个长文件名。
        "required": [],
        # 上传 25MB 可能跑几分钟，别用默认 30 秒把它掐死（掐了文件其实已经发出去了，
        # 返回却是超时 —— 那种「发了还说自己没发」最难查）。
        "sync": False,
        "timeout": 200,
    },
]


def _session(ctx) -> str:
    return str(getattr(getattr(ctx, "tools", None), "current_session", "") or "")


def _uid(ctx) -> str:
    return str(getattr(getattr(ctx, "tools", None), "current_uid", "") or "")


def _gate_ready(ctx) -> bool:
    """主程序那边有没有装上「发文件」这道闸门（`SelfBot._send_files`）。

    插件是**热加载**的、主程序不是：只改了插件还没重启主程序时，模型会照着工具
    返回的话去写 `[[发文件]]`，而老主程序不认这个标记 —— 那一行会原样发到聊天里。
    所以这一层先问一句：没生效就不教它写标记。
    """
    return callable(getattr(getattr(ctx, "bot", None), "_send_files", None))


def _event_of(session: str, uid: str) -> dict | None:
    """把会话键（`g123` / `p456`）还原成「像一个事件」的 dict —— 上传接口要的就是这两个字段。

    工具这条路拿不到原始事件（`ToolBox.run` 只给 session/uid），所以这里反推。
    群号在 session 里、发言人 uid 由上下文变量另给；私聊的 user_id 就是 session 尾巴。
    """
    s = str(session or "")
    if len(s) < 2 or s[0] not in ("g", "p"):
        return None
    target = s[1:]
    if not target.isdigit():
        return None
    if s[0] == "g":
        return {"message_type": "group", "group_id": int(target), "user_id": uid}
    return {"message_type": "private", "user_id": int(target)}


async def tool_write_out(ctx, args):
    name = str((args or {}).get("name") or "").strip()
    content = (args or {}).get("content")
    if content is None or (isinstance(content, str) and not content.strip()):
        return "（没给内容，写不了空文件）"
    if not name:
        return "（要给个文件名，带后缀，比如 报表.csv）"
    fn, err = fileout.write_text(
        ctx.cfg, name, content, session=_session(ctx), uid=_uid(ctx)
    )
    if err:
        return f"（没写成：{err}）"
    size = 0
    try:
        size = (fileout.out_dir(ctx.cfg) / fn).stat().st_size
    except OSError:
        pass
    # 把「下一步怎么写标记」直接喂回去：模型最容易在这一步掉链子（写错名字、
    # 或者干脆忘了写标记，于是文件躺在硬盘上、群里什么都没收到）。
    if not _gate_ready(ctx):
        # 只改了插件、主程序还没重启：文件写好了但发不出去。
        return (
            f"已写好：{fn}（{size / 1024:.1f} KB），但发文件功能还没生效（程序需要重启一次）。"
            "**先别写任何标记**，如实跟对方说一句『文件好了，但我这边还发不出去，得重启一下』。"
        )
    return (
        f"已写好：{fn}（{size / 1024:.1f} KB），在 out/ 里。\n"
        f"要发出去，就在你这条回复的最后单独一行写：[[发文件]]"
        f"（想点名也行：[[发文件: {fn}]]）。那一行不会出现在聊天里。"
    )


async def tool_send_file(ctx, args):
    """直接调协议端把文件发出去（不走标记）。"""
    sess = _session(ctx)
    uid = _uid(ctx)
    event = _event_of(sess, uid)
    if event is None:
        return "（不知道这条消息该发到哪：会话是空的，发不了文件）"
    name = str((args or {}).get("name") or "").strip()
    if not name:
        recent = fileout.last_written(sess)
        if recent is None:
            return "（没有「刚写好的那份」可以发。给个文件名，或先用 write_out 写一份）"
        name = recent.name

    bot = getattr(ctx, "bot", None)
    onebot = getattr(bot, "onebot", None)
    if onebot is None:
        return "（协议端还没连上，发不了）"
    # 跟正文发送共用同一个限频器：同一会话的文件和消息挤在一起，别把账号打爆
    limiter = getattr(bot, "limiter", None)
    if limiter is not None:
        try:
            await limiter.wait(f"{sess}:file")
        except Exception:  # noqa: BLE001  限频出岔子不该拦住发送
            pass

    ok, why, path = await fileout.send(
        onebot, ctx.self_id, event, name, ctx.cfg, session=sess, uid=uid
    )
    if ok:
        label = path.name if path else name
        try:
            kb = f"{path.stat().st_size / 1024:.1f} KB" if path else "?"
        except OSError:
            kb = "?"
        # 明确掐掉「再写一遍标记」：模型很容易「工具发完、正文再来一个 [[发文件]]」→ 发两遍
        return (
            f"已发出去：{label}（{kb}）。"
            "回复里**别再写 [[发文件]]**（会重复发第二遍），用一句话告诉他东西到了就行。"
        )

    # 发不出去不能只在工具结果里说一句 —— 模型可能换个说法糊过去。
    # 这里直接把兜底（前 20 行 / 「发不出去」）发到聊天里，再把结果告诉模型。
    msg = fileout.fallback_text(path, why, ctx.cfg)
    posted = False
    try:
        await ctx.reply(msg, event)
        posted = True
    except Exception:  # noqa: BLE001
        pass
    tail = "这句我已经替你发过去了" if posted else "兜底那句也没发出去（连文字都发不出去）"
    return f"（没发出去：{why}。{tail}。别再说「发给你了」）"


async def on_interval(ctx):
    """每天清一次：out/ 里超过 3 天的文件删掉。

    磁盘不是无限的，聊天里说过要发的东西过几天也没人要了 —— 不清就会一直堆。
    清理只在 out/ 本层、只删文件，见 fileout.cleanup 的注释。
    """
    fileout.cleanup_if_due(ctx.cfg)

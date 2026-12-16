"""插件工具：`read_forward` —— 把一份合并转发的聊天记录**按页重读**。

为什么需要它：核心还原（`bot.py` 的 `_resolve_forwards`）为保护上下文只摊开前
`MAX_FORWARD_NODES=12` 条，剩下的只留一句「还有 N 条没展开」。模型要是真想看完
一份几十条的群聊记录，以前只能干看着 —— 这个工具就是给它的那只手。

不重复造解析：节点的摊平**直接复用 `ctx.bot._flatten_forward`**（核心那条路径用的
同一个函数）。另写一份"转发专用解析"的下场是协议端加一种新段类型时两份实现漂开，
`bot.py` 的注释里已经为图片段栽过一次。

resId 从哪来：本插件挂一个 `on_message`，**只登记 forward 段里的 id，不调任何接口**
（内容还原是主线的事，这里再拉一次就是白打一次 QQ 服务器）。工具用
`ctx.tools.current_session` 认出"现在这个会话最近转进来的那份"。

`get_forward_msg` 是 SnowLuma 的实时接口（它会打 QQ 服务器 `SsoRecvLongMsg`，
按 resId 有内存缓存），所以第二次拉同一份很便宜，但**不是零成本**：
一次调用只回一页，别在循环里刷。

已知边界：工具回的是**文字**。重拉出来的图不随本条附上（附图是主线一轮一次的事），
所以模型看到 `[图片]`/`[图片·未附]` 时，那是当时的现场标记，不是本工具给的图。

热加载：改这个文件不用重启；但插件里的内存索引会随重载清空（见 `shell_tool.py` 同款说明），
清空的后果只是"模型得重新转一份进来"，不影响正确性。
"""

from collections import defaultdict

PLUGIN = {"name": "转发记录重读", "enable": True}

# 每个会话记住最近几份的 resId（再多没意义：模型要看的总是刚甩进来的那份）
KEEP_PER_SESSION = 5
DEFAULT_LIMIT = 12
MAX_LIMIT = 12          # 与核心的 MAX_FORWARD_NODES 同量级，一次别喂太多
_MAX_ID_LEN = 200       # resId 实测是 64 字符的 base64 串，防模型编一长串垃圾进来

# session -> [resId, ...]（越靠后越新）
_recent: dict[str, list[str]] = defaultdict(list)

TOOLS = [
    {
        "name": "read_forward",
        "desc": (
            "重新读一份**合并转发的聊天记录**（群里转进来的那种「XX的聊天记录」），"
            "按页取。核心只会自动摊开前面十来条，要看后面的、或想按条数定位某一层的，用它。"
            "默认取本会话最近转进来的那一份；也可以显式给 id。返回纯文字，不含图片。"
        ),
        "brief": "按页重读转发聊天记录",
        "args": {
            "offset": "从第几条开始（从 0 数），默认 0",
            "limit": "这一页最多几条，默认 12，上限 12",
            "id": "转发的 resId（[聊天记录] 那串），可省 —— 省了就取本会话最近那份",
        },
        "required": [],
        "sync": True,
        "timeout": 25,
    },
]


def _forward_ids(event: dict) -> list[str]:
    """只从 message 段里挑出 forward 段的 id，不碰别的东西（一次接口都不调）。"""
    msg = event.get("message")
    if not isinstance(msg, list):
        return []
    out: list[str] = []
    for seg in msg:
        if not isinstance(seg, dict) or seg.get("type") != "forward":
            continue
        data = seg.get("data") or {}
        fid = str(data.get("id") or data.get("res_id") or data.get("forward_id") or "").strip()
        if fid and fid not in out:
            out.append(fid)
    return out


async def on_message(ctx, event):
    """登记这个会话刚转进来的 resId。**永远返回 None**：不看内容、不消费消息，主线照跑。"""
    try:
        ids = _forward_ids(event)
    except Exception as exc:  # 登记失败不该影响聊天
        ctx.log("转发 id 登记出错：%s", exc)
        return None
    if not ids:
        return None
    session = ctx.session_of(event)
    box = _recent[session]
    for fid in ids:
        if fid in box:
            box.remove(fid)
        box.append(fid)
    del box[:-KEEP_PER_SESSION]
    return None


async def tool_read_forward(ctx, args):
    raw_id = str((args or {}).get("id") or "").strip()
    session = ctx.tools.current_session if ctx.tools else ""

    if raw_id:
        fid = raw_id if len(raw_id) <= _MAX_ID_LEN else raw_id[:_MAX_ID_LEN]
    else:
        box = _recent.get(session or "", [])
        if not box:
            return (
                "（read_forward 现在不知道你要看哪份：这个会话里我还没记录到转发。"
                "要么把那份聊天记录再转一次进来，要么把 id 给我）"
            )
        fid = box[-1]  # 最近那份

    # 数字串按 message_id 走（SnowLuma 两个参数都收，见它源码的 get_forward_msg 注册处）
    params = {"message_id": fid} if fid.isdigit() else {"id": fid}
    res = await ctx.call("get_forward_msg", params)
    if res.get("status") != "ok":
        # 表现是"它拉不回来"，不能说成"我没这个功能" —— 前者模型会如实转述，后者会瞎编
        return f"（这份记录已经拉不回来了，QQ 侧的 resId 大概过期了：{res.get('wording') or res}）"

    data = res.get("data") or {}
    nodes = data.get("messages") or data.get("nodes") or []
    if not isinstance(nodes, list) or not nodes:
        return "（协议端回了一份空的：里面一条都没有）"

    def _num(key: str, default: int) -> int:
        try:
            return max(0, int(str((args or {}).get(key) or default)))
        except (TypeError, ValueError):
            return default

    offset = min(_num("offset", 0), max(0, len(nodes) - 1))
    limit = min(_num("limit", DEFAULT_LIMIT) or DEFAULT_LIMIT, MAX_LIMIT)

    # 分页**必须在 _flatten_forward 外面切**：它内部的条数上限是从下标 0 开始数的，
    # 把整份喂进去再截就等于每页都从头重播一遍。
    page = nodes[offset:offset + limit]
    text, _imgs = await ctx.bot._flatten_forward(page, str(ctx.self_id), 0)
    end = offset + len(page)
    tail = f"（要看后面的接着调：offset={end}）" if end < len(nodes) else "（到末尾了）"
    ctx.log("read_forward %s：%d-%d / 共 %d 条", session or "?", offset + 1, end, len(nodes))
    return f"第 {offset + 1}-{end} 条 / 共 {len(nodes)} 条 {tail}\n{text}"

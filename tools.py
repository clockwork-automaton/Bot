r"""本地量化工具调用：白名单 + 参数校验 + 超时 + 输出裁剪。

设计原则（别改，改了就是把家门钥匙交给模型）：
1. **只跑预设命令**。模型只能挑工具名和填参数，命令模板写死在代码里。
2. **走 exec 不走 shell**。参数作为独立 argv 元素传入，`create_subprocess_exec` 不带 shell=True，
   所以 `; rm -rf` 这类拼接在参数层面就不成立。
3. **参数过白名单正则**。出现 `; & | $ ` 反引号 引号 换行等一律拒绝，双保险。
4. **每个工具独立超时**。超时就如实告诉模型"工具没跑完"，别让它干等、也别让它瞎编结果。
5. **stdout 一律裁剪**。几千行日志既撑爆上下文，也会让模型抓不住重点。

工具清单改这里：`TOOL_SPECS`。
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any, Callable, Coroutine

import httpx

log = logging.getLogger("selfbot.tools")

# 正在执行工具的会话 key（`g<群号>` / `p<QQ号>`）。ToolBox.run 由 bot 传入，
# 插件工具靠它做权限判断（比如 shell 只允许主人私聊开过的会话调用）。
# 放 ContextVar 而不是实例属性：每个会话的回复跑在独立 task 里，天然隔离，不会串。
_CURRENT_SESSION: contextvars.ContextVar[str] = contextvars.ContextVar("qbot_tool_session", default="")

# 发起这次工具调用的**那个人**的 QQ 号。和 session 一样放 ContextVar：每轮独立 task，天然隔离。
# 只有会话不够 —— 群里「谁能改群名片」是问**某个具体的人**的职务，
# 记成「这个会话最近说过话的人是什么职务」，别人的身份就会顶到当前请求人头上。
_CURRENT_UID: contextvars.ContextVar[str] = contextvars.ContextVar("qbot_tool_uid", default="")

# 参数值里出现这些字符一律拒绝（默认规则）
_UNSAFE = re.compile(r"[;&|`$<>\\\"'\n\r]")
# 网页地址专用：URL 里 **& 是合法且常见的**（查询参数），不能照默认规则一刀切，
# 否则带参数的链接全被误杀。但仍要挡住 shell 元字符 —— 虽然走的是 exec（不经 shell），
# 这是纵深防御，不是唯一防线。
_URL_UNSAFE = re.compile(r"[;`$<>\\\"'\n\r]")
# 搜索词专用：比 URL 再松一档 —— 允许 `&` 与引号。
# `S&P 500`、`"茉菲特official"`（模型爱用引号做精确匹配）都是正常查询，
# 而 query 是以**参数列表**交给 scripts/websearch.py 的（不经 shell），
# 这两个字符在这里没有拼接语义。拿 _UNSAFE 一刀切的结果是 2026-10-23 日志里
# 18 次「工具参数含不安全字符，拒绝执行」—— 查询根本没发出去，模型只好说查不到。
# 真正要挡的是能拼命令的那几个：; ` $ < > \ 和换行。
_QUERY_UNSAFE = re.compile(r"[;`$<>\\\n\r]")
_CODE_RE = re.compile(r"^\d{6}$")
# 模型给代码时带市场前缀/后缀是常态（sh.600000、600000.SH、SZ000001），
# 严格判死会让用户看到「股票代码要是 6 位数字」这种本可避免的失败。剥离即可。
_CODE_CLEAN = re.compile(r"^(?:sh|sz|bj)[.:_-]?|\.(?:sh|sz|bj)$|^(?:sh|sz|bj)", re.I)


def normalize_code(raw: str) -> str:
    """把模型给的股票代码洗成 6 位数字。洗不出来就原样返回，交给上层报错。"""
    s = str(raw or "").strip().upper().replace(" ", "")
    s = _CODE_CLEAN.sub("", s)
    s = re.sub(r"\D", "", s)
    return s[:6] if len(s) >= 6 else s


# 参数别名：模型爱用同义词，接到就映射到规范参数名，别因为叫法不同就报「没给参数」
_ARG_ALIASES: dict[str, dict[str, str]] = {
    "quote": {"stock_code": "code", "symbol": "code", "ticker": "code", "股票代码": "code", "code": "code"},
    "kb_query": {"keywords": "query", "kw": "query", "q": "query", "关键词": "query"},
    "websearch": {"keywords": "query", "kw": "query", "q": "query", "搜索词": "query"},
    "webfetch": {"link": "url", "地址": "url", "网址": "url"},
    # bash 的 `command`：模型几乎一律按 Claude Code 的 Bash 工具习惯写 command，
    # 而我们的 spec 里叫 cmd。不归一化的后果很隐蔽 —— 参数名对不上就不在 raw_args 里，
    # 于是被 `_UNSAFE` 当普通参数扫，命令里但凡有 `|` `>` `"` 就报「参数含不安全字符」，
    # 模型看不出是名字错了，继续用 command 试，一直失败还以为是权限问题。
    # 2026-10-23 实测：执行代理四次任务、十几条命令**一条都没跑成**，27 秒后照样"收口完成"。
    "bash": {"command": "cmd", "script": "cmd", "cmdline": "cmd", "命令": "cmd"},
}


def normalize_args(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """把参数名归一化（别名 → 规范名），并丢掉空值。"""
    alias = _ARG_ALIASES.get(name) or {}
    out: dict[str, Any] = {}
    for k, v in (args or {}).items():
        key = alias.get(str(k).strip().lower(), str(k).strip())
        if v is None or (isinstance(v, str) and not v.strip()):
            continue
        out[key] = v
    return out


def _int(raw: Any, default: int, lo: int = 1, hi: int = 60) -> int:
    """把模型给的「数字」参数（可能是 '10' / '十条' / 省略）转成范围内的整数。"""
    try:
        n = int(re.search(r"-?\d+", str(raw) or "").group())
    except (AttributeError, ValueError):
        return default
    return max(lo, min(hi, n))

# 活排进后台时回给**模型**的那句工具回执。
# 它不是发给用户的话：以前各处各写一句第一人称的「好，我去弄。」「收到，在跑了」，
# 上层一旦直接把它当回复发出去，用户听到的就是程序在替大肥鱼说话
# （主人 2026-11-01 要求去掉）。派活当场那句要不要说、怎么说，由她自己决定。
QUEUED_NOTE = "（活已经排到后台了，跑完结果会回到你手上——现在要不要说、怎么说，你自己定，别复述这句）"

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "kb_query",
        "ro": True,
        # desc 一律写成**动作导向**：这是什么动作 + 什么时候你会想用它 + 它返回/改变什么。
        # 比抽象名词短语更能驱动模型在恰当的时刻主动调用（设计 §9.3-C）。
        "desc": (
            "检索本地量化知识库（130+ 篇项目文档：历史决策、踩坑记录、口径约定），返回最相关的几段原文与出处。"
            "当问题涉及项目内部已经定过的口径/决策、或有人提到『上次那个结论/那份记录』时，主动查它，别凭印象答。"
        ),
        "brief": "检索量化项目知识库（历史决策/踩坑/口径）",
        "args": {
            "query": "检索关键词，写文档里会出现的词，如『科创板 单位』，别写完整句子",
            "top": "返回几条，默认 3",
        },
        "types": {"top": "integer"},
        "required": ["query"],
        "sync": True,
        "timeout": 30,
    },
    {
        "name": "plan_update",
        "ro": True,
        "desc": (
            "多步任务的临时工作底稿：要先列个计划时用它 —— items 用换行或「、」分开列两三步以上"
            "（少于两步别用，一次调用也是成本）；每做完一步再调一次，把那一步的原文或序号填进 done。"
            "工具的回执会把你的清单标成 [x]/[ ]，收口时照着答，别把没做完的说成做完了。"
            "计划只在**本轮**有效（下一轮清零），它是给模型自己对着用的，不是给用户看的待办。"
        ),
        "brief": "立/更新本轮的多步计划（做完一步标一步）",
        "args": {
            "items": "步骤清单（首轮给；后续可留空，只标 done）",
            "done": "刚做完的那一步：写原文或写第几项（如 2）",
        },
        # 分步骤天生带换行和「；、」，默认参数闸（_UNSAFE）会当非法字符杀掉。
        # 这两个参数只写进内存里的一张清单，不进 shell、不进任何外部调用。
        "raw_args": ["items", "done"],
        "required": [],
        "sync": True,
        "timeout": 5,
    },
    {
        "name": "report",
        "ro": True,
        "desc": (
            "读最新一期选股报告（八维评分 watchlist，只读本地文件、秒回），返回最新的股票名单与评分要点。"
            "当有人问『这期选了哪些票/名单/评分榜』，或你要谈选股结果却缺名单时，主动读它。"
        ),
        "brief": "读最新一期选股报告",
        "args": {},
        "sync": True,
        "timeout": 15,
    },
    {
        "name": "quote",
        "ro": True,
        "desc": (
            "查个股或指数行情：支持 A股（实时报价＋日K/估值资金）、港股与美股（最新价＋前复权日K线）。"
            "当话题里出现具体个股、或你要对某只票下判断却缺数据时，主动查它，别凭记忆报数字。"
            "code 必填；不确定代码就先用 websearch 找代码。"
        ),
        "brief": "查 A股/港股/美股行情与日K",
        "args": {
            "code": "股票代码：A股填6位数字(如 300063)，港股填5位或.HK(如 00700 / 0700.HK)，美股填代码(如 AAPL / TSLA / BRK.B / ^IXIC)",
            "bars": "要几根日K，默认 10，最多 60",
        },
        # bars 是整数；**code 故意留 string**：002624 标成 integer 会被模型写成 2624，
        # 那就是另一只票了 —— 类型声明能约束的只有"该是数字的"，前导零属于语义，不能动。
        "types": {"bars": "integer"},
        "required": ["code"],
        "sync": True,
        "timeout": 15,
    },
    {
        "name": "websearch",
        "ro": True,
        "desc": (
            "联网搜索公网最新消息（新闻、公告、政策、传闻），返回带来源和日期的一条条结果。"
            "当问题涉及外部时效信息、而行情库和知识库都没有时，主动搜它；引用时把来源说出来。"
            "别拿它去查行情库已有的数字 —— 慢且不如库里准。"
        ),
        "brief": "联网搜公网最新消息",
        "args": {
            "query": "搜索关键词，写会被新闻用的词，如『完美世界 涨停』",
            "count": "返回几条，默认 6",
        },
        "types": {"count": "integer"},
        "required": ["query"],
        "sync": True,
        # 联网可能要 1~2 分钟：交给子代理后台跑，主对话先回执，别把整轮回复卡死
        "delegate": True,
        "timeout": 150,
    },
    {
        "name": "webfetch",
        "ro": True,
        "desc": (
            "打开一个网页读全文，返回网页正文文本（读不开或乱码会如实说明）。"
            "当群里有人甩了 http/https 链接、或你先 websearch 拿到链接想读正文时用它；"
            "先搜到链接，再挑最相关的一两条读。"
        ),
        "brief": "打开网页读全文",
        "args": {"url": "完整网址，http:// 或 https:// 开头"},
        "sync": True,
        # 读网页同样可能很慢，交给子代理后台跑
        "delegate": True,
        "timeout": 120,
    },
    {
        "name": "research",
        "ro": True,
        "desc": (
            "一整件「要同时查好几样」的活，整包交出去，只把结论拿回来：questions 一行一件，"
            "列 2~3 件**互相独立**的查证（行情/公告/知识库口径这类），它们并行去查，跑完合并成"
            "一条结论回到你手上 —— 查到的原文不进你这轮对话，你脑子不会被它们塞满。"
            "每一件都要写全主语（别写「它的 PE」，写「完美世界的 PE」），那边看不见你们正聊到什么；"
            "需要前情就填 background。"
            "只有一件事就别用（直接调 quote / websearch / kb_query 更快）；有先后依赖的也别用"
            "（要先知道 A 才能问 B，那得你自己一轮一轮问）。几十秒起步，调它的时候自己在正文里应一声。"
        ),
        "brief": "并行查 2~3 件独立的事，只拿结论回来（几十秒起步）",
        "args": {
            "questions": "一行一件，2~3 件互相独立的查证（每件写全主语）",
            "background": "可选：一两句前情，帮那边把主语和口径补全",
        },
        "raw_args": ["questions", "background"],
        "required": ["questions"],
        "sync": True,
        "timeout": 60,
    },
    {
        "name": "scan",
        "desc": (
            "跑一次全市场选股扫描（耗时几十秒到几分钟，会写产物）。"
            "当有人要『扫一遍全市场/给我一批候选票』时用它；活排进后台，**当场那句由你自己说**，"
            "扫完结果另外回到你手上。"
            "很慢，别为闲聊触发。"
        ),
        "brief": "跑全市场选股扫描（慢，异步）",
        "args": {},
        "sync": False,
        # 扫描动辄几分钟；子代理开着时也走后台，扫描完再整理结果
        "delegate": True,
        "timeout": 900,
    },
]


def required_args(spec: dict[str, Any]) -> list[str]:
    """这个工具哪些参数是必填的。

    没写 `required` 就默认**全部必填** —— 对 report/scan 这种无参数工具无所谓，
    对带参数的工具则是保守取法（宁可在调用前拦下，也别带着空参跑子进程拿一句含糊报错）。
    """
    if "required" in spec:
        return [str(x) for x in (spec.get("required") or [])]
    return list(spec.get("args") or {})

# 老式文本标记。原生 function calling 之后这条通道**已经不用了**，
# 但留着当兜底：万一换了个不支持 tools 的模型，或者模型自己手滑把工具名
# 写成了正文，还能认出来、别把 `[tool:quote code=002624]` 原文漏进群里。
TOOL_RE = re.compile(r"\[tool:(\w+)([^\]]*)\]")


# ---------------------------------------------------------------- 工具按需加载
#
# 实测：把这套 tools schema 传给接口，光 schema 本身就要 ~800 prompt token（7 个内置
# 工具；`./.venv/bin/python -c "import json;from tools import to_openai_tools;print(len(json.dumps(to_openai_tools(),ensure_ascii=False))//3)"`
# 可随时复测），而每次调用（首轮 + 每一轮回灌）都要重传一遍 —— 比 20 条对话历史还贵。
# 群里绝大多数消息是闲聊（「哈哈哈」「在吗」「妈妈」），根本不碰工具，
# 为此每轮白付这 800 token 纯属浪费。
#
# 所以改成**按需加载**：只有消息里出现「真的可能要查数据」的信号时才把
# tools 传给接口；否则一个都不传，模型纯聊天，省下全部 schema 开销。
#
# 两个防误伤的机制：
#  1. 命中任一关键词就带（宁可多带一次，也别让用户问行情时机器人哑火）；
#  2. **会话延续窗口**：某群/某人最近一次用过工具，接下来若干条消息仍继续带，
#     免得「查一下完美世界」→「那它基本面呢」这种追问时工具突然不见了。
_INTENT_PATTERNS = [
    # 行情 / K线 / 价格
    r"行情|股价|价位|价格|现价|收盘|开盘|涨|跌|涨停|跌停|停板|异动|量比|换手|成交",
    r"k线|K线|走势|趋势|技术面|均线|支撑|压力|缺口",
    # 估值 / 基本面
    r"估值|市盈|市净|PE|PB|市值|基本面|财务|业绩|财报|净利润|营收|亏损",
    # 选股 / 榜单 / 策略
    r"选股|选票|榜单|排行|排名|评分|八维|扫一遍|扫描|全市场|筛|自选|持仓|买点|卖点",
    r"主力|资金|净流|流入|流出|北向|龙虎榜|概念|题材|板块",
    # 模拟盘（simtrade，华泰/量化仓两个后端）：交易/账户类说法，命中才挂工具
    r"模拟盘|模拟仓|模拟交易|买入|卖出|下单|撤单|全撤|委托|挂单|余额",
    # 自己的账户口径：「你仓位怎么样」「账户还有多少钱」「今天赚了吗」「战绩」这类问法不带"模拟盘"三个字，
    # 漏了就只能干瞪眼说没这功能或瞎编空仓
    r"仓位|账户|净值|盈亏|浮盈|浮亏|空仓|满仓|清仓|建仓|加仓|减仓|调仓|可用资金|成本价|买了吗|卖了吗",
    r"赚|亏|收益|战绩|实盘|止盈|止损|买了什么|买了啥|持有什么|拿了什么|拿了啥",
    # 明确点名工具 / 知识库 / 搜索
    r"知识库|向量库|文档库|口径|踩坑|历史决策|检索",
    # 转发聊天记录（read_forward）：口径要窄。宽了（比如单收「记录」「展开」）
    # 每条闲聊都会挂上整套 schema，实测约 800 prompt token 白烧。
    r"聊天记录|转发记录|那份记录|上面那份|刚才那份|摊开|展开看看",
    r"搜一下|搜搜|搜索|查一下新闻|最新消息|公告|政策|传闻|利好|利空|消息面",
    # 网址：群友直接甩链接 = 让机器人去看这个网页，必须带 webfetch
    r"https?://",
    r"\bwww\.",
    r"(看|读|打开)(一下)?(这)?(个|篇)?(链接|网址|网页|文章)",
    # 个股代码：6 位数字
    r"(?<!\d)\d{6}(?!\d)",
    # 泛化的「查 / 分析某只票」
    r"分析一下|分析下|看看这只|这只票|个股|股票|标的|看一下|看下|查一下|查下|查查|帮我查|帮我看",
    # 要文件 / 要落地成文件（write_out + [[发文件]]）。命中才给完整 schema 和
    # 更大的 max_tokens —— 写文件是要模型把内容**吐出来**的，闲聊那 400 token
    # 的上限会让表格写到一半就断。
    r"文件|附件|导出|存成|写成|保存成|整理成|\.(?:csv|pdf|txt|md|py|json|html|png)\b",
]
_INTENT_RE = re.compile("|".join(_INTENT_PATTERNS), re.I)

# 闲聊里出现这些词**不算**要查数据，免得「涨姿势」这种被误判
_INTENT_DENY = re.compile(r"涨姿势|涨价了|跌份|涨停板敢死队呢$", re.I)


def wants_tools(text: str) -> bool:
    """这条消息值不值得把工具 schema 传给模型。

    宁可误报也别漏报 —— 漏了的话用户问行情，机器人只能干瞪眼说「我没这功能」，
    那种体验损失远大于一次 644 token 的浪费。
    """
    if not text:
        return False
    if _INTENT_DENY.search(text):
        return False
    return bool(_INTENT_RE.search(text))



def arg_property(spec: dict[str, Any], name: str, desc: str = "") -> dict[str, Any]:
    """一个参数的 JSON Schema。

    默认还是 `string`（和旧行为一致），工具条目里写了才升级：
      · `"types": {"count": "integer"}`        —— 声明真实类型
      · `"enums": {"role": ["owner", "admin"]}` —— 声明可选值

    为什么值仍然要在 build 里归一：类型只是**告诉模型该传什么**，模型传回 `"20"` 还是
    `20` 不由 schema 保证（各家端点对 coercion 的支持不一样）。`_int_arg/_bool/_uid`
    两种都吃，所以这里的声明写错、或模型没照做，最多是约束没生效，不会跑偏。

    类型名写错就退回 string：一个键拼错不该把整张工具表变成接口不收的 400。
    """
    types = spec.get("types") if isinstance(spec.get("types"), dict) else {}
    enums = spec.get("enums") if isinstance(spec.get("enums"), dict) else {}
    declared = str(types.get(name) or "").strip().lower()
    jtype = declared if declared in ("integer", "number", "boolean", "string") else "string"
    prop: dict[str, Any] = {"type": jtype}
    choices = enums.get(name)
    if isinstance(choices, (list, tuple)) and choices:
        coerced: list[Any] = []
        for c in choices:
            try:
                if jtype == "integer":
                    coerced.append(int(str(c).strip()))
                elif jtype == "number":
                    coerced.append(float(str(c).strip()))
                elif jtype == "boolean":
                    coerced.append(str(c).strip().lower() in ("true", "1", "yes", "是"))
                else:
                    coerced.append(str(c))
            except (TypeError, ValueError):
                continue
        # 一个都转不动 = 声明自相矛盾（enum 与 type 对不上）。宁可不给约束，
        # 也别给模型一个永远满足不了的 enum。
        if coerced:
            prop["enum"] = coerced
    if desc:
        prop["description"] = desc
    return prop


def to_openai_tools(specs: list[dict[str, Any]] | None = None, compact: bool = False) -> list[dict[str, Any]]:
    """把 TOOL_SPECS 翻成 OpenAI / 方舟的 function calling schema。

    参数解释写在 `properties.<name>.description` 里而不是塞进顶层 description ——
    方舟对 `additionalProperties` / 嵌套描述的支持时好时坏，写成最朴素的
    JSON Schema 兼容性最好，模型照样看得懂。类型/枚举同理只用 `type` + `enum` 两个键。

    `compact=True` 用于**回灌之后**的那一轮：此时工具已经调完了，模型该做的是
    拿结果收口说话，而不是再挑一遍工具。所以描述压到一行、也不列参数解释 ——
    tools schema 每轮都要重传，实测全套约 800 prompt token（精简版约 456），回灌轮用精简版能省掉大半。
    类型和 enum 留着：它们不占几个字，却正是精简轮也需要的约束。
    """
    out: list[dict[str, Any]] = []
    for t in specs or TOOL_SPECS:
        desc = (t.get("brief") or t["desc"]) if compact else t["desc"]
        args = t.get("args") or {}
        if compact:
            props = {k: arg_property(t, k) for k in args}
        else:
            props = {k: arg_property(t, k, str(v)) for k, v in args.items()}
        out.append(
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": desc,
                    "parameters": {
                        "type": "object",
                        "properties": props,
                        # required 按声明来，可选参数（如 quote 的 bars）不该逼模型必须填
                        "required": required_args(t),
                    },
                },
            }
        )
    return out


class ToolView:
    """工具盒的一个只读子集视图（子代理用）。

    子代理是另一个会调工具的模型，不能把账号操作、群管理等会改状态的动作也交给它。
    这里只暴露调用方点名的工具：schema 只列这些，run 也只接受这些。
    """

    def __init__(self, box: "ToolBox", names):
        self._box = box
        self._names = {str(x) for x in names}

    def _specs(self) -> dict[str, dict]:
        return {n: s for n, s in self._box.all_specs().items() if n in self._names}

    @property
    def specs(self) -> dict[str, dict]:
        return self._specs()

    def schemas(self, compact: bool = False) -> list[dict[str, Any]]:
        return to_openai_tools(list(self._specs().values()), compact=compact)

    def describe(self) -> str:
        names = "、".join(self._specs())
        return f"你可以使用这些查询工具：{names}。只查事实，不要改动任何账号状态。"

    def is_ro(self, name: str) -> bool:
        """视图内的并发判据，照抄主工具盒：**只认显式 `ro: True`**。

        子代理也要能并发，但判据必须和主循环一模一样 —— 不然「不认识的名字」在
        子代理那边被当读、在这边被当写，两边行为就分叉了。
        """
        return str(name) in self._names and self._box.is_ro(name)

    def is_allowed(self, name: str) -> bool:
        """白名单查询（不拼错误消息，热路径用得上）。"""
        return str(name) in self._names

    async def run(self, name: str, args: dict[str, str], session: str = "", uid: str = ""):
        if name not in self._names:
            # 措辞别带「子代理」：这句会回给执行代理的模型，它一转述用户就看见了内部结构
            return f"（没有 {name} 这个工具；可用的只有：{'、'.join(self._specs())}）", None
        return await self._box.run(name, args, session=session, uid=uid)


def parse_tool_args(rest: str, spec: dict[str, Any]) -> dict[str, str]:
    """解析标记里的参数。

    支持多组 `key=value`（`code=002624 n=10`），值里的空格和 `=` 都保留
    （`query=科创板 单位` 里的空格不能吃掉）。整串没有 `=` 时，
    就把它当作该工具的第一个参数（`[tool:quote 002624]`）。
    """
    rest = rest.strip()
    if not rest:
        return {}
    keys = list(spec.get("args") or {})
    if "=" not in rest:
        return {keys[0]: rest} if keys else {}
    # 按「ASCII 键名 + =」切分。用通用键名而不是只认已声明的，
    # 这样模型写别名（symbol= / stock_code= / n=）也能切开，交给 normalize_args 再归一。
    # 限定 ASCII 是为了别把中文值里的「单位=元」误当成新参数。
    parts = [p for p in re.split(r"\s+(?=[A-Za-z_]\w*\s*=)", rest) if p.strip()]
    out: dict[str, str] = {}
    for part in parts:
        m = re.match(r"([A-Za-z_]\w*)\s*=\s*(.*)$", part.strip(), re.S)
        if m and m.group(2).strip():
            out[m.group(1)] = m.group(2).strip()
    if not out and keys:
        out[keys[0]] = rest
    return out


# fan-out 一次最多几件事。再多就是主模型在"点菜单"而不是在查问题，
# 而且并发会撞账户级限流（限流是按整个号算的，一炸就是所有群一起哑）。
MAX_FANOUT = 3

# 单条结论里这几样说明它其实没查到东西（子代理的失败兜底都是这个形状）
_FAILED_HINTS = ("没查成", "没查到", "还没查完", "超时", "这回没")


def merge_research(pairs: list[tuple[str, str]]) -> str:
    """把 fan-out 的几份结论合成一条，并**如实标出哪几件没查成**。

    为什么不直接拼字符串了事：交付那一步要把这段交给主模型转述，如果失败的那件被
    混在成功里，她很可能顺口说成"三件都查了"。所以：

      · 每件按顺序编号，问题原样带着（她能对上号说话）；
      · 失败/空结论明写「没查成」，不让她误以为有结果；
      · 全都没查成 → 只回一句实话，别摆出三份"没查到"糊在一条消息里。
    """
    items = [(str(q or "").strip(), str(r or "").strip()) for q, r in (pairs or [])]
    items = [(q, r) for q, r in items if q]
    if not items:
        return "（没交出问题，一件都没查）"

    def failed(text: str) -> bool:
        return (not text) or any(h in text for h in _FAILED_HINTS)

    ok = [(q, r) for q, r in items if not failed(r)]
    if not ok:
        # 一件都没成：把原因原样带回去，让她跟人说实话
        why = items[0][1] or "（子代理没给任何结果）"
        return f"（这几件都没查成：{why}）"

    blocks: list[str] = []
    for i, (q, r) in enumerate(items, 1):
        body = r if not failed(r) else (r or "（没查成：没返回任何内容）")
        blocks.append(f"{i}. {q}\n{body}")
    if len(ok) < len(items):
        blocks.append(
            f"（注意：共 {len(items)} 件，只有 {len(ok)} 件查到了东西，"
            f"其余 {len(items) - len(ok)} 件没查成 —— 别说成都查过了。）"
        )
    return "\n\n".join(blocks)


def split_questions(raw: Any, limit: int = MAX_FANOUT) -> list[str]:
    """把模型写的「要查的几件事」切成问题清单。

    先按行/分号切（主流写法），只切出一条时才退一步按顿号逗号切 ——
    「查公告、纪要」这种被顿号腰斩就成了两个假问题。
    """
    text = str(raw if raw is not None else "")
    pieces = [p for p in re.split(r"[\n;；]+", text) if p.strip()]
    if len(pieces) <= 1:
        pieces = [p for p in re.split(r"[、，,]+", text) if p.strip()]
    out: list[str] = []
    for p in pieces:
        one = re.sub(r"\s+", " ", p).strip()[:120]
        if one and one not in out:
            out.append(one)
    return out[:limit]

def _plan_text(raw: Any) -> str:
    """步骤文字归一：压掉换行/多余空白。空的一律当没给。"""
    return re.sub(r"\s+", " ", str(raw if raw is not None else "")).strip()


def _plan_match(steps: list[str], done: set[int], raw: str) -> int | None:
    """把模型写的「做完了哪一步」对上清单：先认序号，再认整句，再认互相包含的子串。

    认不上返回 None，由调用方如实报错 —— 悄悄勾错一步，后面整段回答就建立在
    它以为自己查过、其实没查的数据上。已在清单里勾掉的不再重复匹配。
    """
    m = re.fullmatch(r"\s*(?:第\s*)?(\d{1,2})\s*(?:步|项|条)?\s*", raw)
    if m:
        i = int(m.group(1)) - 1
        return i if 0 <= i < len(steps) else None
    want = _plan_text(raw).lower()
    if not want:
        return None
    for i, s in enumerate(steps):
        if i not in done and _plan_text(s).lower() == want:
            return i
    for i, s in enumerate(steps):
        if i in done:
            continue
        got = _plan_text(s).lower()
        if want in got or got in want:
            return i
    return None


def _render_plan(plan: dict[str, Any]) -> str:
    """清单原样还给模型 —— 它下一轮就照着这个说话，别把没做完的说成做完了。"""
    steps, done = plan["steps"], plan["done"]
    left = sum(1 for i in range(len(steps)) if i not in done)
    head = (f"本轮计划（共 {len(steps)} 步，还剩 {left} 步没做完）：" if left
            else f"本轮计划（{len(steps)} 步全部做完）：")
    lines = [f"{'[x]' if i in done else '[ ]'} {i + 1}. {s}" for i, s in enumerate(steps)]
    return head + "\n" + "\n".join(lines)


class ToolBox:
    def __init__(self, cfg: dict[str, Any], http: httpx.AsyncClient, tool_provider=None):
        self.cfg = cfg
        self.http = http
        # 出错小本子（由 bot 注入）；为 None 时工具照常跑，只是不额外记账。
        self.journal = None
        # 后台子代理的来源（由 bot 注入）：`callable(name) -> SubAgent | None`。
        # 只有 `research` 这一个工具用它 —— 主模型把"一整件要查好几样"的活整包交出去，
        # 原文留在子代理那边，她上下文里只回来结论。没注入就如实说用不了。
        self.subagent_provider = None
        # 插件工具来源：一个有 plugin_tools() 方法的对象（通常是 PluginManager）。
        # 为 None 就只用内置工具。每次取工具时现问它，所以插件改完不用重启。
        self.tool_provider = tool_provider
        self.py = str(cfg.get("python") or "")
        self.cwd = Path(cfg.get("cwd") or ".")
        self.api = str(cfg.get("api_base") or "http://127.0.0.1:8011").rstrip("/")
        self.max_chars = int(cfg.get("max_output_chars", 1500))
        self.scan_timeout = int(cfg.get("scan_timeout", 900))
        # 联网通道：留空 = 免密钥 chain（websearch.py）；"codebuddy"/"qwen" =
        # 借本机登录好的 CLI（WebSearch/WebFetch，走各自的配额，不烧 ark key），
        # CLI 通道挂了（配额限流/超时/没装）会自动退回免密钥 chain 兜底
        self.web_provider = str((cfg.get("websearch") or {}).get("provider") or "")
        self.web_timeout = int((cfg.get("websearch") or {}).get("timeout", 150))
        self._base_specs: dict[str, dict] = {t["name"]: t for t in TOOL_SPECS}
        # 本轮的多步计划（会话 -> {"steps":[...], "done":set()}）：plan_update 工具写的，
        # 工具循环读它决定「还有几步没做完要不要提醒一次」。每轮开始由 bot 侧清零。
        self._plans: dict[str, dict[str, Any]] = {}

    # -------- 工具注册表（内置 + 插件热加载） --------

    def plugin_tools(self) -> dict[str, tuple[dict, Any]]:
        """插件提供的工具 {name: (spec, handler)}，每次现取 —— 插件改完立即生效。"""
        p = self.tool_provider
        if p is None or not hasattr(p, "plugin_tools"):
            return {}
        try:
            return p.plugin_tools() or {}
        except Exception as exc:
            log.warning("读取插件工具失败：%s", exc)
            return {}

    def is_ro(self, name: str) -> bool:
        """这个工具是不是**纯读**——只读才允许同一轮并发跑。

        为什么不在代码里按名字猜：写操作混进并发，两个动作抢同一个人的群名片/
        免打扰设置，结果是"看起来都成功了，实际互相覆盖"。要并发就显式标 `ro: True`，
        没标的一律当写操作，串行等着。
        """
        spec = self.all_specs().get(str(name)) or {}
        return spec.get("ro") is True

    def all_specs(self) -> dict[str, dict]:
        """全部工具说明：内置 + 插件（插件同名则覆盖内置，方便就地替换实现）。"""
        specs = dict(self._base_specs)
        for name, (spec, _fn) in self.plugin_tools().items():
            specs[name] = spec
        return specs

    @property
    def specs(self) -> dict[str, dict]:
        return self.all_specs()

    @property
    def current_session(self) -> str:
        """正在跑工具的会话 key（`g<群号>`/`p<QQ号>`），拿不到时是空串。"""
        return _CURRENT_SESSION.get()

    @property
    def current_uid(self) -> str:
        """发起这次调用的那个人（QQ 号）。主动搭话等**没有发言人**的轮次是空串。"""
        return _CURRENT_UID.get()

    # -------- 本轮的多步计划（plan_update 的存储） --------

    def plan_clear(self, session: str) -> None:
        """新一轮开始：上一轮的计划作废。

        只活一轮是故意的：跨轮留着，模型会把上一个问题的清单当成眼前这个任务的待办，
        答完还"还有两步没做完"。
        """
        self._plans.pop(str(session or ""), None)

    def plan_open(self, session: str) -> list[str]:
        """本轮还没做完的步骤（没计划就空列表）。工具循环用它决定要不要提醒一次。"""
        plan = self._plans.get(str(session or ""))
        if not plan:
            return []
        return [s for i, s in enumerate(plan["steps"]) if i not in plan["done"]]

    def plan_render(self, session: str) -> str:
        """给模型看的清单；没有计划返回空串（收口那句里就不会出现）。"""
        plan = self._plans.get(str(session or ""))
        if not plan:
            return ""
        return _render_plan(plan)

    def _plan_update(self, session: str, args: dict[str, Any]) -> str:
        """立计划 / 标完成。回执就是模型下一轮看见的那张清单。"""
        key = str(session or "")
        raw_items = str(args.get("items") if args.get("items") is not None else "")
        if raw_items.strip():
            # 先按换行/分号切（模型列清单的主流写法）；只切出一行时才退一步按顿号/逗号切。
            # 不能一上来就按、切：「查公告、纪要」会被腰斩成两步。
            pieces = [p for p in re.split(r"[\n;；]+", raw_items) if p.strip()]
            if len(pieces) <= 1:
                pieces = [p for p in re.split(r"[、，,]+", raw_items) if p.strip()]
            steps: list[str] = []
            for piece in pieces:
                one = _plan_text(piece)[:40].strip()
                if one and one not in steps:
                    steps.append(one)
            if not steps:
                return "（plan_update：items 没解析出步骤。用换行或「、」分开写，每步一句话。）"
            # 重立计划 = 从头开始：留着旧勾会出现「第一步还没做但第 5 步已勾」这种账
            self._plans[key] = {"steps": steps[:8], "done": set()}
        plan = self._plans.get(key)
        if plan is None:
            return ("（plan_update：本轮还没有计划。要么用 items 先立一个，要么这事本来一步就能答完，"
                    "那就别用这个工具。）")

        done_raw = str(args.get("done") if args.get("done") is not None else "").strip()
        if done_raw:
            hit = _plan_match(plan["steps"], plan["done"], done_raw)
            if hit is None:
                return (f"（plan_update：没匹配上「{done_raw[:40]}」。当前清单："
                        f"{'；'.join(f'{i + 1}.{s}' for i, s in enumerate(plan['steps']))}）")
            plan["done"].add(hit)
        return _render_plan(plan)

    # -------- 给模型看的工具说明 --------

    def schemas(self, compact: bool = False) -> list[dict[str, Any]]:
        """给 /chat/completions 的 tools 字段用。原生 function calling 靠它，不靠正文标记。

        compact=True 出精简版（回灌轮用），省 prompt token。

        `hidden: True` 的工具（native_exec 的 bash / read_file / write_file / edit_file /
        glob / grep）**不给主模型**：它们是执行子代理的活。主模型看得见 schema 就会自己去敲，
        那子代理就白拆了，聊天上下文也会被命令输出冲掉。子代理走 ToolView，不受这里过滤。
        """
        specs = [s for s in self.all_specs().values() if not s.get("hidden")]
        return to_openai_tools(specs, compact=compact)

    def view(self, names) -> ToolView:
        """只暴露指定工具的子集视图（子代理用）。

        `research` 永远进不了任何视图：它是「把活交出去」这个手势，只有主模型该有。
        子代理拿到它就会再往下派一层，变成 **鱼 → 子代理 → 子代理** ——
        延迟和额度按层翻，正是 README 里那条「不会出现三重代理」要挡的东西。
        """
        return ToolView(self, [n for n in (names or []) if str(n) != "research"])

    def delegated_tools(self) -> set[str]:
        """哪些工具该交给子代理后台跑。

        优先级：config 的 `subagent.delegate_tools`（由 bot 侧读取）> spec 里的
        `delegate: True`。这里只负责把 spec 标记收出来，实际配置覆盖在 bot_core。
        """
        return {n for n, s in self.all_specs().items() if s.get("delegate")}

    def describe(self) -> str:
        """塞进 system prompt 的工具说明（设计 §9.2 的 [L4] 工具使用策略）。

        原生 function calling 已经把工具清单交给接口了，这里不再教模型「写标记」，
        只交代**什么时候该主动调、取数优先级、什么时候刹车、红线**这套判断规则 ——
        这些接口传不过去。基调从「被动响应」改成「该主动就主动」（§9.3）。
        """
        lines = [
            "你可以调用本机的几个工具（行情、选股名单、项目知识库、联网搜索、网页阅读、并行查证、全市场扫描）："
            "下面的工具会被真的执行，结果回灌给你，你再据此回答。",
            "【该主动查，不等别人开口】你判断『自己查一下会更准、或让回答更具体』时就主动查，"
            "哪怕没人明确叫你查：有人随口聊到某只票/某条新闻，先把事实查准再说话；有人甩了链接就打开读正文。",
            "【取数优先级】①行情/估值/资金 → quote；②选股名单 → report；"
            "③项目内部的历史决策/口径 → kb_query；④以上都没有的外部新闻、公告、政策、传闻 → websearch；"
            "⑤网页正文 → webfetch。**别拿联网搜索去查行情库已有的数字** —— 慢且不如库里准，"
            "搜到的东西一律标明来源和日期。",
            "【一次能把话问清就问清】需要几个不相关的事实（比如同时要行情和新闻），"
            "**一轮里把几个工具一起要**，别一个一个来回；上一轮的结果不够、还差一块，"
            "就接着调下一轮（最多三轮）。但别为了凑数把同一件事拆成好几次调。"
            "真要两三件**按顺序**才能定（先查 A，再根据 A 去查 B），先用 plan_update 把步骤列出来，"
            "做完一步标一步 —— 收口时照着清单说，没做的那几步别写成做过了。",
            "【别乱查】纯情绪语气词（「哈哈哈」「在吗」）不该触发任何工具；拿不准就先说话，"
            "别连调三次同一个工具；**同一个工具同一组参数不要重复调**（要更多数据就换参数，"
            "比如 quote 加大 bars）；工具说缺参数或没这个工具，照它给的提示改正后再调一次，别硬凑。",
            "【慢工具会自动转后台】联网搜索、读网页、全市场扫描这类可能跑到分钟级的工具，"
            "系统不会替你客套：**派活那一句得你自己说**。调这类工具时，在同一条消息里写上"
            "你要去做什么（「我去翻下最近的公告」），那句就是用户当场听到的回复；你没写就是沉默，"
            "不会再有程序替你冒一句「在跑了」。真正的结果跑完会另外回到你手上，那时再由你讲给用户。"
            "调完这类工具不用等结果，也别为了等它反复调。",
            # 这条是 2026-10-23 加的分工口径：电脑上的活派给执行子代理，主模型不敲命令。
            # 不写进提示词只靠 schema 的话，模型看到「能执行」就会自己去跑，十几轮命令输出
            # 把聊天上下文冲掉，还会把半截状态当结论（「改好了」其实编译没过）。
            # 措辞上**一律说是"你自己的手"**：对外只有大肥鱼一个声音，不能让她说
            # 「我让子代理去做了」——那是内部结构，用户不该看见（Cynic 2026-10-23 要求）。
            "【电脑上的活，用 pc_task 动手】改代码/配置、跑测试或构建、查日志排错、批量改文件、"
            "整理目录这类要在电脑上动手的事，调 pc_task 去做 —— 那是**你自己的手**，"
            "不是别人在替你干。**你自己不要敲命令、也不要去改文件**，把事说清楚就行："
            "要做什么、在哪个项目/目录、怎么算做成了。做完你会拿到一份结果，"
            "再用自己的话说给用户。派活时别把命令抄过去（工具会自己想办法），说清目标就行；"
            "回来是「没做成」或「要你确认」，就照实转告，别替它圆。"
            "**大活另走直呼**：通读整个仓库、十几个文件的重构、要连续改+验证 —— 直接调 "
            "codebuddy / qoder / qoder_cn（它们各自就是完整的一手，别再套一层、也别先试一遍）。"
            "**回复里永远说成你自己做的**：不要提什么幕后、代劳、别的 AI、助手 ——"
            "也不要说「我派了个活儿给谁」。用户眼里只有你一个人在干。"
            "**pc_task 只有主人的私聊能用**：群里或别人让你动电脑，就说这个得私下说。",
            "【边界】分两档：①**你自己的**头像/昵称/签名/在线状态/空间说说属于自我表达，"
            "你可以按心情主动做，也可以应别人请求、自己判断着做（拿不定主意就先别做）；"
            "②踢人/禁言/改群名/群公告/删好友/改备注这类会影响到别人或不可逆的动作，"
            "**只有主人明确要求才能做，绝不主动做**。"
            "另外：改头像/发说说/写签名等内容**绝不能涉及裸体/色情/性暗示或对未成年人的性化内容**，"
            "这是硬底线，谁要求都不行。"
            "工具结果回来就照实说，**不许编造**工具没给的数字，查不到/报错也要如实讲。",
            "【只讲结果】工具结果是你的内部依据：回答里**只给结论/结果**，别复述工具名、"
            "调用次数、「查询成功」这类状态，也别把原始字段或 JSON 贴出来。",
        ]
        # 插件挂上来的额外工具（热加载，改了不用重启）：只点名，用法由接口的 schema 交代。
        # hidden 的（执行子代理专用的 bash/读写/grep）不点名 —— 主模型连名字都不该知道，
        # 否则它会试着写 [tool:bash ...] 之类的东西，白烧一轮。
        _all = self.all_specs()
        extra = sorted(n for n in set(self.plugin_tools()) - set(self._base_specs)
                       if not (_all.get(n) or {}).get("hidden"))
        if extra:
            lines.append("另外还挂着这些扩展工具：" + "、".join(extra) + "（按需调用，规则同上）。")
        return "\n".join(lines)

    # -------- 执行 --------

    async def run(self, name: str, args: dict[str, str], session: str = "", uid: str = "") -> tuple[str, Coroutine | None]:
        """返回 (立即回复文本, 后台协程)。后台协程不为 None 时，调用方负责 spawn 并在完成后回报。

        `session` 是发起这次调用的会话（`g<群号>`/`p<QQ号>`），`uid` 是发起它的**那个人**，
        两者都记进上下文变量，插件工具用 `ToolBox.current_session` / `current_uid` 读它们做权限判断。
        """
        token = _CURRENT_SESSION.set(str(session or ""))
        utoken = _CURRENT_UID.set(str(uid or ""))
        try:
            return await self._run(name, args)
        finally:
            _CURRENT_UID.reset(utoken)
            _CURRENT_SESSION.reset(token)

    async def _run(self, name: str, args: dict[str, str]) -> tuple[str, Coroutine | None]:
        plugins = self.plugin_tools()  # 现取：插件刚加/改的工具这里立刻能看到
        spec = self.all_specs().get(name)
        if spec is None:
            return "（没有这个工具，别瞎编工具名）", None

        # 模型给的 arguments 是 JSON，正常解析出来是 dict；万一是别的形状（列表/裸字符串），
        # 直接当没给参数处理，别让后续 .items() 崩掉整个循环。
        if not isinstance(args, dict):
            args = {}
        # 参数名归一化：模型爱换叫法（stock_code / symbol / ticker），接住别让它白调一次
        args = normalize_args(name, args)

        # 缺必填参数就在这里拦下来，附上该工具的正确用法。
        # 以前是带着空串一路跑到子进程，返回的是一句没头没尾的报错，
        # 模型看不懂也改不对，只能再瞎调一次 —— 浪费一轮 token 还查不到数。
        #
        # ⚠ 这一步必须排在「不安全字符」闸门**前面**（2026-10-23 改）：
        # 参数名写错时（比如 bash 传 command、而我们叫 cmd），那个 key 不在 raw_args 里，
        # 会被当成普通参数扫 `_UNSAFE`，命令里一有 `|` `>` `"` 就报「参数含不安全字符」——
        # 模型只会以为是权限问题，继续用同一个错名字重试，永远试不对。
        # 先报「缺 cmd；另外 command 不是我认的参数名」，它一次就能改对。
        # 先算出 raw_args：下面「缺参数」的提示要用它区分"参数名错了"和"少给了"。
        raw_args = set(str(x) for x in (spec.get("raw_args") or []))
        req = required_args(spec)
        # 「有没有给」按**原文**判，不按真假值判：`0` / `false` 都是给过了。
        # 参数声明了 integer/boolean 之后，`args.get(k) or ""` 会把 0 当成空，
        # 于是报「缺参数」—— 明明给了，模型看不出为什么失败。
        missing = [k for k in req if not str(args.get(k) if args.get(k) is not None else "").strip()]
        if missing:
            declared = set((spec.get("args") or {}))
            unknown = [k for k in args if k not in declared and k not in raw_args]
            hint = f"；另外 {'、'.join(unknown)} 不是我认的参数名" if unknown else ""
            usage = "，".join(f"{k}（{spec['args'][k]}）" for k in req)
            return f"（{name} 缺参数：{'、'.join(missing)}。正确用法：{usage}{hint}）", None

        # 参数校验：默认从严；webfetch 的 url 例外（& 在 URL 里合法，一刀切会误杀正常链接）。
        # spec 里声明 `raw_args` 的参数（如 shell 工具的 cmd）整体不过这个闸门 ——
        # 那些参数本来就是「一整条待执行的文本」，安全由工具自己把关（授权 + 红线 + 审计）。
        raw_args = set(str(x) for x in (spec.get("raw_args") or []))
        for k, v in args.items():
            if k in raw_args:
                continue
            if name == "websearch" and k == "query":
                pat = _QUERY_UNSAFE       # 搜索词：放宽 & 和引号，见 _QUERY_UNSAFE 注释
            elif name == "webfetch" and k == "url":
                pat = _URL_UNSAFE
            else:
                pat = _UNSAFE
            if pat.search(str(v)):
                log.warning("工具参数含不安全字符，拒绝执行：%s %s", name, args)
                return "（参数里有不合规的字符，已拒绝执行）", None

        # 插件工具优先：同名即可就地覆盖内置实现（不用重启改行为）
        if name in plugins:
            pspec, fn = plugins[name]
            return await self._run_plugin_tool(name, pspec, fn, args)

        if name == "plan_update":
            # 只写内存里的一张清单：不碰外部状态，所以标了 ro（同一轮可以并发调）
            return self._plan_update(self.current_session, args), None

        if name == "kb_query":
            return await self._kb_query(str(args.get("query", "")), _int(args.get("top"), 3)), None
        if name == "report":
            return self._report(), None
        if name == "quote":
            return await self._quote(str(args.get("code", "")), _int(args.get("bars"), 10)), None
        if name == "websearch":
            return await self._websearch(str(args.get("query", "")), _int(args.get("count"), 6)), None
        if name == "webfetch":
            return await self._webfetch(str(args.get("url") or "")), None
        if name == "research":
            return self._research_start(args)
        if name == "scan":
            return QUEUED_NOTE, self._scan()
        return "（工具没实现）", None

    async def _run_plugin_tool(self, name: str, spec: dict, fn, args: dict) -> tuple[str, Coroutine | None]:
        """执行插件提供的工具。handler 约定：`async def tool_xxx(ctx, args) -> str`。

        也可以返回 `(文本, 后台协程)` 来做异步工具，跟内置 scan 一样的玩法。
        """
        ctx = getattr(self.tool_provider, "ctx", None)
        timeout = float(spec.get("timeout", 30) or 30)
        try:
            res = await asyncio.wait_for(fn(ctx, args), timeout=timeout)
        except asyncio.TimeoutError:
            self._note(f"插件工具 {name}", f"超时 {timeout:g}s", str(args)[:200])
            return f"（工具 {name} 超时 {timeout:g}s）", None
        except Exception as exc:
            log.warning("插件工具 %s 执行出错：%s", name, exc)
            self._note(f"插件工具 {name}", f"{type(exc).__name__}: {exc}", str(args)[:200])
            return f"（工具 {name} 执行出错：{exc}）", None
        if isinstance(res, tuple):
            return res
        return self._clip(str(res if res is not None else "")), None

    def _note(self, intent: str, error: str, detail: str = "") -> None:
        """往小本子里记一笔工具失败；没注入 journal 就跳过。"""
        journal = getattr(self, "journal", None)
        if journal is None:
            return
        try:
            journal.record("tool", intent=intent, error=error, detail=detail)
        except Exception:
            pass

    # -------- 各工具 --------

    async def _kb_query(self, query: str, top: int = 3) -> str:
        if not query.strip():
            return "（没给关键词）"
        return await self._exec(
            [self.py, "scripts/research/kb_query.py", query, "-k", str(top)], timeout=30
        )

    def _report(self) -> str:
        reports = self.cwd / "reports"
        if not reports.exists():
            return f"（找不到报告目录：{reports}）"

        for day in sorted((p for p in reports.iterdir() if p.is_dir()), reverse=True)[:3]:
            files = sorted(day.glob("watchlist_*.json"), reverse=True)
            if not files:
                continue
            try:
                rows = json.loads(files[0].read_text(encoding="utf-8"))
            except Exception as exc:
                return f"（报告解析失败：{exc}）"
            if not isinstance(rows, list) or not rows:
                continue
            top = sorted(rows, key=lambda r: -(r.get("score") or 0))[:10]
            head = f"【{day.name} 选股 · {files[0].stem.split('_')[-1]}】共 {len(rows)} 只，评分前 {len(top)}："
            lines = [
                f"{r.get('code')} {r.get('name')} {r.get('board') or ''} "
                f"现价{r.get('price')} 触发{r.get('trigger')} 止损{r.get('stop')} "
                f"{r.get('verdict')} 评分{r.get('score')}"
                for r in top
            ]
            return "\n".join([head, *lines])
        return "（最近三天都没找到选股报告）"

    async def _quote(self, code: str, bars: int = 10) -> str:
        """查行情：A股走本地行情库+实时报价，港股/美股走东方财富/Yahoo Finance/腾讯财经。"""
        from scripts.hkus_quote import classify_stock_code, fetch_hkus_quote

        market, sym = classify_stock_code(code)
        if market in ("hk", "us"):
            return await fetch_hkus_quote(market, sym, bars)
        if market == "unknown":
            return f"（「{code}」不是有效的股票代码：A股请填 6 位数字如 300063，港股如 00700/0700.HK，美股如 AAPL）"

        code = normalize_code(code)
        if not code:
            return "（股票代码格式不对：A股填6位数字如 300063，港股如 00700/0700.HK，美股如 AAPL）"
        if not _CODE_RE.match(code):
            return f"（「{code}」不是有效的 A股/港股/美股代码，查不了，例如 300063、00700 或 AAPL）"

        # 实时报价和日K/估值是两条独立的数据通路（一个走网络、一个读本地库），并发去取，
        # 谁有算谁 —— 实时源挂了不该把日K那份结果也一起吞掉。
        realtime, direct = await asyncio.gather(
            self._quote_realtime(code),
            self._quote_direct(code, bars),
        )
        blocks = [b for b in (realtime, direct) if b]
        if blocks:
            return "\n\n".join(blocks)
        return await self._quote_http(code)

    async def _quote_realtime(self, code: str) -> str:
        """实时行情：复用 LiangHua 的 server/quote_sources（腾讯 qt.gtimg.cn）。

        和 _quote_direct 的 stockdb（日K + 滞后快照）互补 —— 这条给的是**盘中即时价**。
        源不可用（断网等）时返回空串，绝不阻断日K那份结果。
        """
        script = Path(__file__).parent / "scripts" / "rt.py"
        if not script.is_file():
            return ""
        out = await self._exec([self.py, str(script), code], timeout=15, max_chars=800)
        if not out or out.startswith("RT_ERR") or out.startswith("（"):
            log.info("实时行情取不到 %s：%s", code, out[:80])
            return ""
        return out

    async def _quote_direct(self, code: str, bars: int = 10) -> str:
        """直接读本地 stockdb。脚本在 bot 侧，不改量化仓库。"""
        script = Path(__file__).parent / "scripts" / "qi.py"
        if not script.is_file():
            return ""
        out = await self._exec(
            [self.py, str(script), code, "-n", str(max(1, min(int(bars or 10), 60)))],
            timeout=25,
            max_chars=2500,
        )
        # 「库里没这只票」是**明确答案**，不是失败 —— 直接返回，别再去问 HTTP，
        # 否则会把「没有这只票」糊成一句含糊的 401。
        # 只有真·基础设施挂了（解释器/扩展/目录不可用）才返回空去走兜底。
        if out.startswith("（") and "数据库里没有" not in out:
            log.info("直连行情取不到 %s：%s", code, out[:80])
            return ""
        elif "加载不了" in out or "读取失败" in out:
            log.info("直连行情不可用 %s：%s", code, out[:80])
            return ""
        return out

    async def _quote_http(self, code: str) -> str:
        """兜底：走 8011 接口。服务未登录时这条基本没戏，但留着无害。"""
        try:
            resp = await self.http.get(f"{self.api}/api/kline/{code}", timeout=15)
        except Exception as exc:
            return f"（行情库和 8011 服务都取不到数据：{exc}）"
        if resp.status_code == 401:
            return "（8011 接口要登录才给数据，行情库直连也没读到这只票，确认下代码对不对）"
        if resp.status_code != 200:
            return f"（接口返回 {resp.status_code}）"
        try:
            data = resp.json()
        except Exception:
            return self._clip(resp.text)
        # K线可能上千根，只留最近一段，其余交给模型自己判断够不够
        if isinstance(data, list) and len(data) > 20:
            data = data[-20:]
        elif isinstance(data, dict):
            for key, val in data.items():
                if isinstance(val, list) and len(val) > 20:
                    data[key] = val[-20:]
        return self._clip(json.dumps(data, ensure_ascii=False))

    async def _websearch(self, query: str, count: int = 6) -> str:
        """联网搜公网。provider=codebuddy/qwen 借本机 CLI，通道挂了自动退回免密钥 chain。"""
        script = Path(__file__).parent / "scripts" / "websearch.py"
        query = (query or "").strip()
        if len(query) < 2:
            return "（搜索关键词至少 2 个字）"
        # 关键词里有空格是正常的（「完美世界 涨停」），`&` 和引号也正常（`S&P 500`、
        # `"exact phrase"`），所以这里用 query 专用闸门；真正的安全靠 exec 的参数列表。
        if _QUERY_UNSAFE.search(query):
            return "（关键词里有不合规的字符，已拒绝执行）"
        n = max(1, min(int(count or 6), 20))
        if self.web_provider in ("codebuddy", "qwen"):
            return await self._web_cli(
                "search", query, ["-n", str(n)],
                [self.py, str(script), query, "-n", str(n)],
                chain_timeout=40, max_chars=2000, budget=150,
            )
        if not script.is_file():
            return "（联网搜索脚本不在位）"
        return await self._exec(
            [self.py, str(script), query, "-n", str(n)], timeout=40, max_chars=2000
        )

    async def _webfetch(self, url: str) -> str:
        """打开网页读正文。SSRF 防护在服务层（内网/本地地址会被拒）。"""
        script = Path(__file__).parent / "scripts" / "websearch.py"
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")):
            return "（网址要以 http:// 或 https:// 开头）"
        if _URL_UNSAFE.search(url):
            return "（网址里有不合规的字符，已拒绝执行）"
        if self.web_provider in ("codebuddy", "qwen"):
            return await self._web_cli(
                "fetch", url, [],
                [self.py, str(script), "--fetch", url],
                chain_timeout=30, max_chars=2500, budget=115,
            )
        if not script.is_file():
            return "（联网搜索脚本不在位）"
        return await self._exec([self.py, str(script), "--fetch", url], timeout=30, max_chars=2500)

    async def _web_cli(
        self, mode: str, arg: str, extra: list[str], chain_cmd: list[str],
        chain_timeout: int, max_chars: int, budget: int,
    ) -> str:
        """先借本机登录好的 CLI 出网，通道挂了再退回免密钥 chain。

        cbc_web.py 用退出码标失败（限流/超时/登录态/CLI 不在位），非 0 就兜底。
        CLI 那一跑的上限要压到 `budget - chain_timeout` 以下：顶穿了兜底结果会被
        `run()` 那层的工具超时整条吃掉，等于两头空 —— budget 就是各工具的 spec 超时。
        """
        cbc = Path(__file__).parent / "scripts" / "cbc_web.py"
        code, out = await self._exec_any(
            [sys.executable, str(cbc), "--provider", self.web_provider, mode, arg, *extra],
            timeout=max(20, min(self.web_timeout, budget - chain_timeout - 10)),
            max_chars=max_chars,
        )
        if code == 0:
            return out
        if not Path(chain_cmd[1]).is_file():  # chain_cmd[1] 是兜底脚本路径
            return out
        fallback = await self._exec(chain_cmd, timeout=chain_timeout, max_chars=max_chars)
        return f"{out}\n\n（联网主通道不可用，已改用免密钥搜索通道）\n{fallback}"

    def _research_start(self, args: dict) -> tuple[str, Coroutine | None]:
        """research：几件互相独立的事并行交出去，跑完合并成一条结论回来。

        返回 `(回执文本, 后台协程)` —— 和 `scan` 一个玩法：主对话不等结果，
        结果好了再由 `_report_background` 交给她说。这么设计的理由是主人的那条要求：
        「工作交给子代理，不然大肥鱼上下文很容易就满了」。她只留下一个结论，
        三份网页/公告原文不进她那轮 messages。
        """
        questions = split_questions(args.get("questions"))
        if not questions:
            return "（research 缺 questions：一行写一件要查的事，写 2~3 件互相独立的。）", None
        provider = self.subagent_provider
        agent = None
        if callable(provider):
            try:
                agent = provider(str(args.get("agent") or "").strip())
            except Exception as exc:  # noqa: BLE001  取不到助手≠查不到答案，两件事得分开说
                log.warning("research 取后台助手失败：%r", exc)
                agent = None
        if agent is None:
            return ("（这会儿没开出后台查询的口子，这几件我没去查 —— "
                    "照实告诉用户没查成，别凭印象编数字。）", None)
        context = str(args.get("background") or "").strip()[:600]
        return QUEUED_NOTE, self._research(agent, questions, context)

    async def _research(self, agent, questions: list[str], context: str) -> str:
        """等 fan-out 跑完并合并。并发上限由子代理自己的闸门管（别在这儿再开一个）。"""
        try:
            pairs = await agent.run_many(
                questions=questions, context=context,
                session=self.current_session, uid=self.current_uid,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("research 后台整体失败")
            return f"（这几件半路出错了：{type(exc).__name__}）"
        text = merge_research(pairs)
        log.info("research 交回 %d 件事（%d 字）", len(pairs), len(text))
        return text

    async def _scan(self) -> str:
        out = await self._exec([self.py, "scripts/screen/20cm_screener.py", "--scan"], timeout=self.scan_timeout)
        # 扫描日志几千行没意义，回报就给最新选股结果
        return f"扫描结束。\n\n{self._report()}\n\n（原始输出尾部：{out[-200:] or '空'}）"

    # -------- 底层 --------

    async def _exec(self, cmd: list[str], timeout: int, max_chars: int | None = None) -> str:
        if not self.py or not Path(self.py).exists():
            self._note("执行工具", "量化环境不存在", self.py or "未配置")
            return f"（量化环境不存在：{self.py or '未配置'}）"
        if not self.cwd.exists():
            self._note("执行工具", "量化项目目录不存在", str(self.cwd))
            return f"（量化项目目录不存在：{self.cwd}）"
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(self.cwd),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                ),
                timeout=15,  # 光是启动就不该超过 15s
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            self._note("执行工具", f"超时 {timeout}s", " ".join(cmd)[:300])
            return f"（工具超时 {timeout}s，没跑完）"
        except asyncio.CancelledError:
            # 子代理被整体取消（超时/重启）时别把子进程留在后台继续烧 CPU
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
            raise
        except Exception as exc:
            self._note("执行工具", f"{type(exc).__name__}: {exc}", " ".join(cmd)[:300])
            return f"（工具执行失败：{exc}）"
        text = out.decode("utf-8", "replace").strip()
        return self._clip(text, max_chars) or "（工具没有输出）"

    async def _exec_any(self, cmd: list[str], timeout: int, max_chars: int | None = None) -> tuple[int, str]:
        """不依赖量化环境的子进程执行（如 cbc_web.py 这种纯标准库脚本）。

        返回 `(退出码, 输出)`：调用方靠退出码判断这次算不算成功（0 = 成功）。
        """
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                ),
                timeout=15,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            self._note("执行工具", f"超时 {timeout}s", " ".join(cmd)[:300])
            return -1, f"（工具超时 {timeout}s，没跑完）"
        except asyncio.CancelledError:
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
            raise
        except Exception as exc:
            self._note("执行工具", f"{type(exc).__name__}: {exc}", " ".join(cmd)[:300])
            return -1, f"（工具执行失败：{exc}）"
        text = self._clip(out.decode("utf-8", "replace").strip(), max_chars)
        return (proc.returncode or 0), (text or "（工具没有输出）")

    def _clip(self, text: str, max_chars: int | None = None) -> str:
        limit = max_chars or self.max_chars
        if len(text) > limit:
            return text[:limit] + f"\n…（已截断，原文 {len(text)} 字）"
        return text

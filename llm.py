"""大模型调用与发送/调用节流。

从 bot.py 抽出的第五块（设计文档 §6.2 缝 5）。**纯搬迁，不改逻辑**：

  - 限频            `RateLimiter`（发送间隔/全局每分钟）、`LlmThrottle`（所有模型调用共用节流）、
                    `_retry_after`（读 Retry-After 头）
  - 模型标识        `_MODEL_BRANDS` / `model_display_name`
  - 文本清洗        `sanitize_messages`（tool_calls/tool 严格配对）、`clean_text`（抹掉 Markdown）
  - 工具结果兜底    `_clip_line` / `_tool_fallback`
  - 思考开关/调用   `THINK_LEVELS` / `add_thinking_knobs` / `ask_llm`

`SelfBot` 仍保留同名方法：`_ask_llm` 是薄转发，`_sanitize_messages` / `_clean_text`
直接就是这两个模块级函数（staticmethod 别名），因此
`tests/test_tool_loop.py`、`test_clean_text.py`、`test_proactive.py` 里
`SelfBot._clean_text` / `SelfBot._sanitize_messages` / `ns._ask_llm` 的用法不变。
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections import deque
from typing import Any

import httpx

# 正文里可能混着没解析的 special token（DSML 工具调用原文），清洗时统一剥掉
import dsml

log = logging.getLogger("selfbot")


# ---------------------------------------------------------------- 思考档位

# 可选的推理强度档位：low / medium / high / max（Gemini 反代支持 low/medium/high，
# DeepSeek-V4.1-Flash 官方认 low/high/max，medium 会落到 high）。见 add_thinking_knobs。
THINK_LEVELS = ("low", "medium", "high", "max")


# ---------------------------------------------------------------- 模型标识

# 常见品牌的正确写法（自动首字母大写拼不出这些）
_MODEL_BRANDS = {
    "deepseek": "DeepSeek",
    "gpt": "GPT",
    "claude": "Claude",
    "qwen": "Qwen",
    "gemini": "Gemini",
    "llama": "Llama",
    "glm": "GLM",
    "mistral": "Mistral",
    "doubao": "Doubao",
    "kimi": "Kimi",
    "yi": "Yi",
}


def model_display_name(cfg: dict[str, Any]) -> str:
    """把接口返回的模型 id 收拾成人能读的名字（deepseek-v4.1-flash → DeepSeek V4.1 Flash）。

    方舟/各家给的 id 五花八门，规则：
    1. 按 `- _ /` 切块；**点号只在「不夹在数字之间」时才算分隔符**
       （`v4.1`、`3.5` 要连在一起，`gpt.4o` 这种才拆）；块内不再拆，
       否则 `v4.1` 会碎成「V 4 1」这种没法看的东西；
    2. 每块若以字母开头就首字母大写（`flash` → `Flash`，`v4.1` → `V4.1`）；
    3. 品牌词查表修正（`deepseek` → `DeepSeek`，不是 `Deepseek`）。
    `llm.model_alias` 可以手动覆盖（想让它在别的端点上也这么自称时用）。
    """
    llm = cfg.get("llm") or {}
    alias = (llm.get("model_alias") or "").strip()
    if alias:
        return alias
    raw = str(llm.get("model") or "").strip()
    if not raw:
        return ""
    out: list[str] = []
    # 点号夹在两个数字之间时是「小数点」（v4.1 / 3.5），别的分隔符照拆；先保护起来
    raw = re.sub(r"(?<=\d)\.(?=\d)", "\x00", raw)
    for chunk in re.split(r"[-_./]+", raw):
        chunk = chunk.replace("\x00", ".")
        if not chunk:
            continue
        low = chunk.lower()
        if low in _MODEL_BRANDS:
            out.append(_MODEL_BRANDS[low])
        elif chunk[0].isalpha():
            out.append(chunk[0].upper() + chunk[1:])
        else:
            out.append(chunk)
    return " ".join(out)


# ---------------------------------------------------------------- 限频

class RateLimiter:
    """两条限制：同一会话的最小发言间隔（带随机抖动），以及全局每分钟上限。

    这两条是防风控的核心，别为了「响应快」把它们调掉。
    """

    def __init__(self, min_interval: float, max_extra: float, max_per_minute: int):
        self.min_interval = min_interval
        self.max_extra = max_extra
        self.max_per_minute = max_per_minute
        self._last: dict[str, float] = {}
        self._recent: deque[float] = deque()

    async def wait(self, session: str) -> None:
        now = time.monotonic()

        # 全局：每分钟最多 max_per_minute 条，超了就睡到有配额为止
        while len(self._recent) >= self.max_per_minute:
            elapsed = now - self._recent[0]
            if elapsed >= 60:
                self._recent.popleft()
                continue
            await asyncio.sleep(60 - elapsed + 0.1)
            now = time.monotonic()

        # 单会话：间隔随机，别让机器人表现得像定时器
        target = self.min_interval + random.uniform(0, self.max_extra)
        waited = now - self._last.get(session, -1e9)
        if waited < target:
            await asyncio.sleep(target - waited)

        now = time.monotonic()
        self._last[session] = now
        self._recent.append(now)


class LlmThrottle:
    """所有大模型调用共用的全局节流闸。

    为什么需要它：**账户级限流是按整个账号算的，不是按会话**。
    实测被 `AccountRateLimitExceeded` 挡住时，会连累所有群一起哑火 ——
    上一轮机器人反复翻车就是这个原因。而 `rate_limit.max_per_minute` 管的是
    「发消息」，管不住「调模型」：一轮工具循环能连调 3~4 次模型，
    几个群同时问就轻易打爆配额。

    做法是最朴素的「匀速放行」：两次调用之间至少隔 `min_gap` 秒，
    再加一点随机抖动（别让请求排成整齐的队列，那反而不像人）。
    宁可慢一点也别把账号打进限流黑名单 —— 被限流时一次都调不通。
    """

    def __init__(self, min_gap: float = 1.2, jitter: float = 0.6):
        self.min_gap = max(0.0, float(min_gap))
        self.jitter = max(0.0, float(jitter))
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait(self) -> None:
        async with self._lock:
            gap = self.min_gap + random.uniform(0, self.jitter)
            waited = time.monotonic() - self._last
            if waited < gap:
                await asyncio.sleep(gap - waited)
            self._last = time.monotonic()


def _retry_after(resp: httpx.Response) -> float | None:
    """读响应头里的 Retry-After（秒）。没有或读不懂就返回 None，交给调用方退避。"""
    raw = resp.headers.get("retry-after") or ""
    if not raw:
        return None
    try:
        return max(0.0, min(float(raw.strip()), 30.0))
    except ValueError:
        return None  # 也可能是 HTTP-date 格式，懒得解析，直接退避


# ---------------------------------------------------------------- 文本清洗

def _public(msg: dict) -> dict:
    """剥掉只在**进程内**有意义的私有键再发给接口。

    `_internal` 标的是"这句是编排自己塞的提示，不是那个人说的"（见
    `SelfBot._subagent_context`）。它绝不能进请求体：各家端点对 message 上的未知字段
    宽容度不一，撞上严格的就是一条 400，整轮白烧。
    """
    if "_internal" not in msg:
        return msg
    return {k: v for k, v in msg.items() if k != "_internal"}


def sanitize_messages(messages: list[dict]) -> list[dict]:
    """保证 tool_calls / tool 消息**严格配对**，否则接口会 400 拒掉整轮。

    OpenAI 系（含方舟）的硬约束：
      - assistant 若带 tool_calls，则紧随其后必须有每个 id 对应的 role="tool" 消息；
      - role="tool" 的消息必须能对上前面某条 assistant.tool_calls 的 id。
    工具循环里我们是成对 append 的，理应天然满足；但历史回放、异常打断都可能
    留下落单的半截消息，这里扫一遍把不配对的清掉，宁可少一条也别整轮报错。
    """
    out: list[dict] = []
    pending: set = set()   # 最近一条 assistant.tool_calls 里还没回执的 id
    for m in messages:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            pending = {tc.get("id") for tc in m["tool_calls"]}
            out.append(_public(m))
        elif role == "tool":
            # 一次 assistant 可以带多个 tool_calls，回执也会连续来多条；
            # 每收到一条就消耗一个 id，不能只看「上一条是不是 assistant」。
            tid = m.get("tool_call_id")
            if tid in pending:
                pending.discard(tid)
                out.append(_public(m))
            else:
                # 落单的 tool 消息：降级成普通用户消息，别丢上下文
                out.append({"role": "user", "content": m.get("content") or ""})
        else:
            pending = set()   # 非 tool 消息出现，回执窗口关闭
            out.append(_public(m))

    # 反向检查：assistant.tool_calls 的每个 id 是否都被回应了，没有就退成纯文本
    cleaned: list[dict] = []
    for i, m in enumerate(out):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            answered = {
                out[j].get("tool_call_id")
                for j in range(i + 1, len(out))
                if out[j].get("role") == "tool"
            }
            missing = [
                tc.get("id") for tc in m["tool_calls"] if tc.get("id") not in answered
            ]
            if missing:
                log.warning("assistant.tool_calls 有未回应的 id，降级为纯文本：%s", missing)
                keep = {k: v for k, v in m.items() if k != "tool_calls"}
                keep["content"] = m.get("content") or ""
                cleaned.append(keep)
                continue
        cleaned.append(m)
    return cleaned


def clean_text(content: str) -> str:
    """把 Markdown 抹干净，让回复像「人在 QQ 里打字」而不是「贴了份文档」。

    QQ 客户端**不渲染 Markdown**，模型要是输出 `**加粗**`、`### 标题`、表格、
    代码块，群里看到的就是一堆符号原文 —— 比不排版还难看。人设里写了「不用
    Markdown」，但模型（尤其拿到工具数据后想「整理一下」时）根本不总听话，
    所以这里必须兜住。

    策略不是「删符号」，而是**把结构改写成大白话**：
      - 清单/表格 → 用「、」串成一句话（`- 收盘9.96` `- 换手3.2%` → `收盘9.96、换手3.2%`）
      - 代码块/行内代码 → 去掉围栏和反引号，内容留着
      - 链接 → 留文字，丢了 URL（QQ 里点不着也没法选，留着是噪音）
    这样既没有符号，也不丢信息。
    """
    text = content or ""

    # 工具调用原文（DSML special token 或 <tool_call>/```tool_call/</assistant> 漏进正文）：
    # 先整块剥掉。工具循环能认出来的会执行掉，认不出来的也必须消失，防止群里看到原始标签。
    text = dsml.strip_dsml(text)
    text = dsml.strip_tool_call_tags(text)

    # 代码块：连围栏带语言标记一起去掉，里面的内容原样留着
    text = re.sub(r"```[^\n]*\n?(.*?)```", r"\1", text, flags=re.S)
    text = re.sub(r"~~~[^\n]*\n?(.*?)~~~", r"\1", text, flags=re.S)
    # 行内代码 `x`：留内容
    text = re.sub(r"`([^`\n]+)`", r"\1", text)

    # 表格 → 大白话。表头后面跟「：」，|----| 分隔行丢掉，其余每行单元格用「、」串。
    # 逐行处理而不是整段正则：一张消息里可能有好几张表，每张都该有自己的表头。
    table_lines: list[str] = []
    in_table = False
    for raw in text.split("\n"):
        if re.match(r"^\s*\|.*\|\s*$", raw):
            cells = [c.strip() for c in raw.strip().strip("|").split("|")]
            cells = [c for c in cells if c]
            if cells and all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                continue  # |---|---| 分隔行，丢掉
            if not in_table:
                table_lines.append("、".join(cells) + "：")
                in_table = True
            else:
                table_lines.append("、".join(cells))
            continue
        if in_table:
            table_lines.append("")  # 表格结束，空一行跟正文分开
            in_table = False
        table_lines.append(raw)
    text = "\n".join(table_lines)

    # 清单：`- 内容` / `* 内容` / `1. 内容` → 收成一句，用「、」连接
    lines = text.split("\n")
    out_lines: list[str] = []
    bullets: list[str] = []
    for raw in lines:
        m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$", raw)
        if m and m.group(1).strip():
            bullets.append(m.group(1).strip().rstrip("。；;，,"))
            continue
        if bullets:
            out_lines.append("、".join(bullets) + "。")
            bullets = []
        out_lines.append(raw)
    if bullets:
        out_lines.append("、".join(bullets) + "。")
    text = "\n".join(out_lines)

    # 标题：`### 行情` 保留文字（前面已有实现，这里合并处理）
    text = re.sub(r"^\s*#{1,6}\s*", "", text, flags=re.M)
    # 引用块：去掉行首的 >
    text = re.sub(r"^\s*>\s?", "", text, flags=re.M)
    # 分割线
    text = re.sub(r"^\s*(?:[-*_]\s*){3,}$", "", text, flags=re.M)

    # 加粗/斜体/删除线：留内容
    text = re.sub(r"\*\*\*(.+?)\*\*\*", r"\1", text, flags=re.S)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text, flags=re.S)
    text = re.sub(r"\*(.+?)\*", r"\1", text, flags=re.S)
    text = re.sub(r"___(.+?)___", r"\1", text, flags=re.S)
    text = re.sub(r"__(.+?)__", r"\1", text, flags=re.S)
    text = re.sub(r"(?<![A-Za-z0-9_])_(.+?)_(?![A-Za-z0-9_])", r"\1", text, flags=re.S)
    text = re.sub(r"~~(.+?)~~", r"\1", text, flags=re.S)

    # 链接 [文字](url) → 只留文字；图片 ![alt](url) → alt
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)

    # 内心备注：「（心里：要不要接话）」这类是模型"先想一句"的产物，人设允许它写，
    # 但发到群里就成了旁白。括号成对的整段删掉，没闭合的删到行尾。
    text = re.sub(r"[（(【\[]\s*(?:心里|内心|OS|os)\s*[:：][^）)】\]\n]*(?:[）)】\]]|$)", "", text)
    text = re.sub(r"^\s*(?:心里|内心)\s*[:：].*$", "", text, flags=re.M)

    # 连续空行压成一个，别在群里留一大片空白
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------- 八股句式

# 句首的连接词/总结词：删掉不影响意思，留着就是"AI 在写报告"
_LEAD_FILLER = re.compile(
    r"(?:^|(?<=[。！？!?；;]))[ \t　]*(?:首先|其次|再次|再者|最后|另外|此外|总之|综上(?:所述)?|总的来说|"
    r"总而言之|简而言之|简单来说|换句话说|值得一提的是|值得注意的是|需要(?:指出|说明)的是|"
    r"不难看出|众所周知|说白了|说到底)[ \t　]*[，,、：:][ \t　]*",
    re.M,
)

# 结尾套话：整句删（这些句子一个信息量都没有，只有客套）
_TAIL_BOILER = re.compile(
    r"[，,。！!；;]?[ \t　]*(?:"
    r"希望(?:这(?:个|些)?)?(?:对你|对你有)?(?:所)?(?:帮助|有用|启发)"
    r"|如果(?:你)?还有(?:什么)?(?:问题|疑问)[^。！？\n]{0,12}(?:随时|可以|尽管)[^。！？\n]{0,8}(?:问我|问|说|找我)"
    r"|有(?:任何)?(?:需要|问题)[^。！？\n]{0,8}(?:随时|再)(?:找我|问我|说|问)"
    r"|以上[。！!]?"
    r")[。！!]?[ \t　]*$"
)

# AI 口头禅：人类点名拉黑的三句。只在**整句就是它**的时候删 ——
# 「本鱼最喜欢的一句话是慢慢来」这种是正文，不能砍。
_CLICHES = {"这条我记下了", "这条我认", "本鱼最喜欢的一句话", "这条记下了"}


def _drop_cliches(text: str) -> str:
    parts = re.split(r"(?<=[。！？!?；;\n])", text or "")
    kept = [s for s in parts if s.strip().strip("。！!～~，,；; \t　") not in _CLICHES]
    out = "".join(kept).strip()
    # 开头用逗号接正文的那种（「这条我记下了，明天给你」）也把前半句去掉
    for cli in _CLICHES:
        if out.startswith(cli):
            tail = out[len(cli):]
            # 后面必须紧跟分隔符才算"独立的一句"；「…是慢慢来」是正文，不能砍
            if tail[:1] in "，,。！!～~ \t　":
                rest = tail.lstrip("，,。！!～~ \t　")
                if rest:
                    out = rest
            break
    # 删空了就把原句还回去：宁可说一句废话，也不发一条空消息
    return out or (text or "")


def strip_formulaic(text: str) -> str:
    """删掉八股句式：句首「首先/其次/总的来说」、结尾客套、以及被拉黑的口头禅。

    和 clean_text 的分工：那边管排版符号，这边管**腔调**。只删不换 —— 删掉的是
    纯连接词、纯客套、纯口头禅，句子本身一个字不动，所以不会改掉它想说的意思。

    为什么放代码里而不是只写进人设：模型拿到工具数据后特别爱"整理一下"，
    人设里写「别分点」它照样会写「首先，从资金面看」—— 这类残渣必须兜住。
    """
    text = text or ""
    if not text:
        return text
    lines = []
    for line in text.split("\n"):
        lines.append(_LEAD_FILLER.sub("", line))
    text = "\n".join(lines)
    text = _TAIL_BOILER.sub("", text)
    text = _drop_cliches(text)
    # 删完可能留下孤零零的标点或空行
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"^[ \t　]*[，,、：:][ \t　]*", "", text, flags=re.M)
    return text.strip()

# ---------------------------------------------------------------- 工具结果兜底

def _clip_line(line: str, cap: int = 60) -> str:
    """把一行裁到 cap 字以内，**尽量落在空白/顿号上**。

    为什么不能硬切：行情输出长这样「现价 12.53　涨跌 -3.47%（-0.45）　开12.86…」，
    从数字中间切一刀，模型（和人）会把 "12.5" 当成一个读数。找不到安全边界才硬切。
    """
    if len(line) <= cap:
        return line
    cut = line[:cap]
    for sep in ("　", " ", "，", "、", "；", "/"):
        i = cut.rfind(sep)
        if i >= cap // 2:
            return cut[:i].rstrip() + "…"
    return cut.rstrip() + "…"


def _summarize_json_note(raw_json: str) -> str:
    """从交易/账户类 JSON 工具结果中提取中文人话摘要，避免回灌失败时完全空白。"""
    import json

    try:
        obj = json.loads(raw_json)
    except Exception:
        return ""
    if not isinstance(obj, dict):
        return ""

    data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
    if obj.get("ok") is False:
        err = obj.get("message") or obj.get("error") or obj.get("reason")
        if isinstance(err, str) and err.strip():
            return _clip_line(err.strip(), 80)

    parts: list[str] = []
    # 资产/盈亏类字段（兼容 A 股模拟盘与合约模拟盘）
    for key, label in (
        ("totalAssets", "总资产"),
        ("totalEquity", "总权益"),
        ("availableBalance", "可用"),
        ("availableMargin", "可用保证金"),
    ):
        val = data.get(key)
        if isinstance(val, (int, float)):
            parts.append(f"{label} {val:,.2f}")

    pnl = data.get("totalPnl")
    if not isinstance(pnl, (int, float)):
        pnl = data.get("unrealizedPnl")
    if isinstance(pnl, (int, float)):
        pct = data.get("pnlPct") or data.get("returnPct")
        pct_s = f" ({pct:+.2f}%)" if isinstance(pct, (int, float)) else ""
        parts.append(f"盈亏 {pnl:+,.2f}{pct_s}")

    pos = data.get("positions")
    if isinstance(pos, list) and not parts:
        parts.append(f"当前持仓 {len(pos)} 笔")

    return "，".join(parts[:3])


def _tool_fallback(notes: list[str]) -> str:
    """模型没吐正文时的兜底：**只给结果，不给过程**。

    工具名、"查询成功（action）"、调了几次、原始 JSON 全是过程信息，用户不看这些。
    这里只把工具输出里能直接读的行拼回去，并且去重（同一工具重试多次会产生
    一模一样的副本）。一条可读结果都没有时，老实说没整理好，绝不倒数据。

    "数据别整段吞掉"的初衷没被牺牲：跑成功的工具结果在跑完当场就
    `remember_fact` 落进事实库了（见 _run_tools 里那一句），下一轮追问会随 facts
    digest 回到模型手上。
    """
    lines: list[str] = []
    used = 0
    for note in notes[:3]:
        _name, sep, rest = note.partition("】")
        if not sep:
            continue                      # 不是标准工具结果，别把未知文本整坨发出去
        # 整段 JSON（含缩进行）不直接原样搬出；仅对已知的资产/盈亏/错误信息提取中文摘要。
        stripped = rest.strip()
        if stripped.startswith(("{", "[")):
            summary = _summarize_json_note(stripped)
            if summary and summary not in lines:
                lines.append(summary)
                used += len(summary)
                if len(lines) >= 2:
                    break
            continue
        for line in rest.splitlines():
            line = _clip_line(re.sub(r"\s*【[^】]*】\s*", " ", line.strip()).strip())  # 去掉「【实时 …】」这类时间戳括号
            if not line:
                continue
            # JSON 载荷 / 状态行都不进兜底：那是给模型看的结构，不是人话。
            if line.startswith(("{", "[")) or line.startswith("查询成功"):
                continue
            if line in lines:
                continue
            # 只收整行、最多两行：从数字中间切断比少给一行更糟（"现价 12.5" 会被当成读数）
            if lines and used + len(line) > 90:
                break
            lines.append(line)
            used += len(line)
            if len(lines) >= 2:
                break
        if len(lines) >= 2:
            break
    body = "；".join(lines)
    if not body:
        return "（这次没整理好，没得出结果 —— 再问一次我直接说）"
    return body


# ---------------------------------------------------------------- 思考开关 / 调用

def add_thinking_knobs(
    body: dict, llm: dict, *, thinking_off: bool, thinking_style: str, force_off: bool = False
) -> None:
    """往请求体里塞「思考开关 + 思考强度」参数。

    `force_off=True` 用于**这一轮**强行关思考（不动调用方的全局开关）——
    回灌轮正文被思考吃光时重问一次就靠它，见 `_refeed_round`。

    方言按端点区分，端点不认就自动降级（见 ask_llm 的 400 兜底）：
      - 关思考（ark）：`thinking: {"type": "disabled"}` —— 实测有效（推理 token 归零）
      - 开思考（有 thinking_level 时）：`reasoning_effort: low|high|max`

    档位按 DeepSeek-V4.1-Flash 官方口径：只有 low / high / max，**默认 high**
    （medium、xhigh 都会落到 high）。官方还要求：关思考时**不要**同时发
    reasoning_effort，必须用 thinking.type=disabled —— 所以两条分支互斥。

    ⚠️ 实测：本机这个 coding 端点对 reasoning_effort 反应很弱（难题下 max 的
    思考 token 略多于 low，但波动很大）。**真正可靠的仍是开/关**，档位当"软旋钮"用。
    """
    style = thinking_style
    if force_off or thinking_off:
        if style in ("auto", "ark"):
            body["thinking"] = {"type": "disabled"}
        if style in ("auto", "openai"):
            body["reasoning_effort"] = llm.get("reasoning_effort", "minimal")
        return

    # 思考开着：可选地指定强度（不发就用模型默认，通常就是 high）
    level = str(llm.get("thinking_level") or "").strip().lower()
    if level in THINK_LEVELS:
        body["reasoning_effort"] = level


async def ask_llm(
    *,
    http: httpx.AsyncClient,
    llm: dict,
    throttle: LlmThrottle,
    tools,
    tools_on: bool,
    messages: list[dict],
    refeed: bool = False,
    use_tools: bool = True,
    compact: bool = False,
    lite: bool = False,
    no_think: bool = False,
    max_tokens: int | None = None,
    thinking_off: bool,
    thinking_style_holder: list[str],
) -> dict:
    """调大模型，返回**整条 message 对象**（含 tool_calls），不是光 content。

    原生 function calling 下，模型的意图藏在 message.tool_calls 里，
    只返回 content 就等于把「我想调工具」这个信号丢了 —— 所以这里必须整条交出去。

    `thinking_style_holder` 是一格可变容器（`[调用方的思考方言]`）：端点返 400 不认思考
    参数时**当场**把它改成 "none"（跟原地版本一致，哪怕后续重试抛错也已永久记住降级），
    调用方在 finally 里回写即可。

    `refeed=True` 表示这是「工具结果回灌之后」的那一轮：工具已经调完了，
    模型该做的是拿结果收口说话，所以 tools schema 用精简版（省 prompt token）。

    `use_tools=False` 用于**主动搭话 / 随机接话**：随口接一句不需要工具，
    连 schema 都不挂（冷场搭话连调都调不了，也就不该让它以为能查）。

    `compact=True`：正常回复但消息本身没提行情/个股时用精简版 schema
    （**仍然挂 schema**，只是省掉参数说明），只有明确意图的首轮才给完整版。

    ⚠️ 关于 max_tokens：**它同时算 reasoning 和正文**。实测这个模型的思考
    可以一路吃到 3000 token，所以 max_tokens 设小了会出现「思考没结束就被截断、
    正文一个字都没有」（finish_reason=length）—— 机器人只好回落到原始数据。
    真正管住思考的是 `thinking.type=disabled`（见 add_thinking_knobs），max_tokens 只是兜底上限。
    """
    # 路由：随口接话（主动搭话/随机接话）走便宜的小模型 —— 群流量大头是这类，
    # 差价通常 5~10 倍；没配 model_lite 就还是主模型。
    model = llm["model"]
    if lite and llm.get("model_lite"):
        model = llm["model_lite"]
    # max_tokens 分场景：闲聊轮 400 足够（防罗里吧嗦），行情/工具轮才给大预算。
    # 调用方显式传入 max_tokens 时以它为准（如基金经理要一次性输出长策略 JSON）。
    cap = max_tokens or (llm.get("max_tokens", 1200) if (use_tools and not lite)
                         else llm.get("max_tokens_chat", 400))
    body: dict[str, Any] = {
        "model": model,
        "messages": sanitize_messages(messages),
        "temperature": llm.get("temperature", 0.8),
        "max_tokens": cap,
    }
    if use_tools and tools_on and tools:
        # 两种形态：回灌轮收口（refeed）和「消息本身没提行情」的正常回复（compact）
        # 都用精简版，只有明确提到行情/个股的首轮才给完整 schema —— 但**都带 schema**，
        # 模型始终看得见工具、自己决定调不调。
        body["tools"] = tools.schemas(compact=refeed or compact)
        body["tool_choice"] = "auto"
    add_thinking_knobs(
        body, llm, thinking_off=thinking_off, thinking_style=thinking_style_holder[0], force_off=no_think
    )

    # 429/5xx 要退避重试：一次限流就把整轮回答丢掉太亏，
    # 尤其工具都已经跑完、数据都到手了，只差最后这一下。
    # 429 最多退到 5 次（账户级限流恢复得慢，退早了纯属浪费重试次数）。
    last_exc: Exception | None = None
    for attempt in range(5):
        # 全局节流：所有调用排队过闸，别把账户配额瞬间打爆。
        # 放在 try 外面 —— 节流本身失败（被取消）不该算进重试。
        await throttle.wait()
        try:
            resp = await http.post(
                f"{str(llm['base_url']).rstrip('/')}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {llm['api_key']}"},
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            # 超时不再连撞 5 轮（本地代理或上游已卡过一轮，最多补试 1 次即可）
            max_net_retries = 1 if isinstance(exc, httpx.TimeoutException) else 4
            if attempt < max_net_retries:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            raise
        # 400 且是我们塞的思考参数不被认：说明换了个不认这套方言的端点。
        # 剥掉它重试一次并永久记住，别让整个机器人因为一个可选优化而瘫痪。
        if resp.status_code == 400 and ({"thinking", "reasoning_effort"} & body.keys()):
            log.warning("端点不认思考参数（%s），改为不发，重试一次", resp.text[:120])
            body.pop("thinking", None)
            body.pop("reasoning_effort", None)
            thinking_style_holder[0] = "none"
            continue
        # 限流：优先听 Retry-After，其次指数退避（1.5/3/6/12s）。
        # 账户级限流恢复慢，退太急只会一直撞墙。
        if resp.status_code == 429 and attempt < 4:
            wait = _retry_after(resp) or min(1.5 * (2 ** attempt), 12.0)
            log.warning("大模型限流（%s），%.1fs 后重试（第 %d/4 次）", resp.status_code, wait, attempt + 1)
            await asyncio.sleep(wait)
            continue
        # 502/504 常见于上游或本地代理内部已重试失败，最多补试 1 次，避免雪崩阻塞会话锁
        max_5xx_retries = 1 if resp.status_code in (502, 504) else 4
        if resp.status_code in (500, 502, 503, 504) and attempt < max_5xx_retries:
            wait = 1.5 * (attempt + 1)
            log.warning("大模型返回 %s，%.1fs 后重试（第 %d 次）", resp.status_code, wait, attempt + 1)
            await asyncio.sleep(wait)
            continue
        resp.raise_for_status()
        payload = resp.json()
        message = payload["choices"][0]["message"]
        # usage 挂在返回的 message 上带出去：这是机器人唯一能看到自己烧了多少
        # token 的地方（以前这行直接丢掉 choices 以外的全部字段）。
        # 不会被回塞进 messages 发给接口（工具循环里的 assistant 消息都是重新拼的），
        # 所以多一个键不污染请求体。
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if isinstance(usage, dict) and usage:
            message["_usage"] = {
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "total_tokens": int(usage.get("total_tokens") or 0),
            }
        return message
    raise last_exc or RuntimeError("大模型调用失败")

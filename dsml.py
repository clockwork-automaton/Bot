r"""DSML 文本工具调用：认出来当调用执行 + 从可见正文里剥干净。

—— 为什么需要这个文件
模型正常情况下把工具调用放在 `message.tool_calls` 里，由服务端把 special token
解析掉。但它偶尔把**没解析的 special token 原文**写进 content：

    <｜｜DSML｜｜ calls>
    <｜｜DSML｜｜ invoke name="term_open">
    <｜｜DSML｜｜ parameter name="command" string="true">ls</｜｜DSML｜｜ parameter>
    </｜｜DSML｜｜ invoke>
    </｜｜DSML｜｜ calls>

2026-11-01 在主群实测到一次（history.db，ts=1793532222）：群里收到的是一整段
`｜｜DSML｜｜`，那条 `sed -n` 根本没执行。两个后果都得堵：
  1. `parse_dsml` —— 认出来，当工具调用执行掉（否则用户问的事等于没办）；
  2. `strip_dsml` —— 不管认没认出来，正文里都不许留着这堆标记。

—— 格式宽容度（都是被实际输出逼出来的，别收紧）
  · 竖线：全角 `｜` / 半角 `|`，一根或两根（实测是**两根全角**）；
  · 容器名：`calls` / `tool_calls` / `function_calls`，也可能干脆不写容器；
  · 标签和竖线之间可能有空格（实测就是 `<｜｜DSML｜｜ calls>` 这个形状）；
  · 参数值可能被 max_tokens 砍断，这时照能给的部分解析，别整块丢掉。

—— 安全边界（重要）
`parse_dsml` 的 `known` 是**白名单**：正文里出现的工具名必须在里面，否则丢掉并
记日志。理由是这段文本归根到底来自模型，而模型的上下文里混着群友说的话 ——
有人往群里贴一段 DSML，模型原样复述出去，不该等于替那个人按下执行键。
"""

from __future__ import annotations

import json
import logging
import re

log = logging.getLogger("selfbot.dsml")

# 竖线：全角一根/两根、半角一根/两根都认
_PIPE = r"[｜|]{1,2}"

# **只匹配标签本身**，不碰标签中间的内容：命令参数里出现 `<`、`>`、`&&`、换行都正常
# （`sed -n '1,5p'`、`2>&1`），想用一条正则把整块连内容一起吃掉，必然在这些字符上断掉。
_TAG_RE = re.compile(
    r"<\s*(?P<close>/?)\s*" + _PIPE + r"\s*DSML\s*" + _PIPE + r"\s*"
    r"(?P<name>[A-Za-z_][\w-]*)(?P<attrs>[^<>]*)>",
    re.I,
)
_ATTR_RE = re.compile(r"""([A-Za-z_][\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))""")
# 值末尾被砍断的半截标记（`...ls <｜｜DSML`）：留着会被当成命令的一部分
_TAIL_JUNK = re.compile(r"<\s*/?\s*" + _PIPE + r"\s*DSML.*\Z", re.I | re.S)
# 行内残留的标记提示（剥完标签还剩半截时定位用）
_MARK_HINT = re.compile(r"(?:<\s*/?\s*)?" + _PIPE + r"\s*DSML\s*" + _PIPE, re.I)

# 外层容器。`tools`/`tool` 不常见，但认了没坏处；`invoke`/`parameter` 不在此列。
_CONTAINERS = {"calls", "tool_calls", "function_calls", "tools", "tool"}


def has_dsml(text: str) -> bool:
    """文本里有没有 DSML 标记。热路径上先问这个再解析，省掉全量正则。"""
    return bool(text) and "DSML" in str(text).upper()


def parse_dsml(text: str, known: dict | None = None) -> list[dict]:
    """把正文里的 DSML 块解析成 `[{"name": ..., "args": {...}}]`。

    `known` 传工具白名单（bot 传 `tools.specs`，子代理传视图的 specs）；
    传 `None` 表示不校验（只在测试里这么用）。解析不出来的部分跳过，不抛异常 ——
    这段是模型的野生输出，任何格式都可能出现，不能让它把整轮回复炸掉。
    """
    if not has_dsml(text):
        return []
    text = str(text)
    tags = list(_TAG_RE.finditer(text))
    if not tags:
        return []

    calls: list[dict] = []
    for i, m in enumerate(tags):
        if m.group("close") or m.group("name").lower() != "invoke":
            continue
        attrs = _attrs(m.group("attrs"))
        name = (attrs.get("name") or "").strip()
        if not name:
            continue
        # 本层 `</invoke>`：找不到就是被截断了，取到文本结尾，能拿多少算多少
        end = len(text)
        for nxt in tags[i + 1:]:
            if nxt.group("close") and nxt.group("name").lower() == "invoke":
                end = nxt.start()
                break
        if known is not None and name not in known:
            log.warning("DSML 里的工具名不在白名单，忽略这次调用：%s", name[:40])
            continue
        calls.append({"name": name, "args": _parse_params(text[m.end():end])})
    return calls


def strip_dsml(text: str) -> str:
    """把 DSML 块（含被截断的残块）从正文里剥掉，其余文字原样保留。"""
    if not has_dsml(text):
        return text
    text = str(text)
    tags = list(_TAG_RE.finditer(text))

    # 1) 整块连内容一起切掉。按容器配对；容器没闭合就切到最后一个 `</invoke>`，
    #    连它都没有（整块被 max_tokens 砍在半路）才切到文末。
    cuts: list[tuple[int, int]] = []
    for i, m in enumerate(tags):
        if m.group("close") or m.group("name").lower() not in _CONTAINERS:
            continue
        end: int | None = None
        for nxt in tags[i + 1:]:
            if nxt.group("close") and nxt.group("name").lower() == m.group("name").lower():
                end = nxt.end()
                break
        if end is None:
            last = None
            for nxt in tags[i + 1:]:
                if nxt.group("close") and nxt.group("name").lower() == "invoke":
                    last = nxt.end()
            end = last if last is not None else len(text)
        cuts.append((m.start(), end))
    for start, end in reversed(cuts):
        text = text[:start] + text[end:]

    # 2) 容器外面残留的单个标签（模型只写了 invoke、没写容器）
    text = _TAG_RE.sub("", text)

    # 3) 还没清干净的残缺标记：整行前缀留着，标记之后全丢
    if has_dsml(text):
        kept: list[str] = []
        for line in text.split("\n"):
            hit = _MARK_HINT.search(line)
            if hit:
                line = line[:hit.start()].rstrip()
            kept.append(line)
        text = "\n".join(kept)

    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---------------------------------------------------------------- <tool_call> / ```tool_call 文本兜底


_TC_XML_OPEN_RE = re.compile(r"<\s*tool_call\b[^>]*>\s*(?:```(?:json)?\s*)?", re.IGNORECASE)
_TC_XML_CLOSE_RE = re.compile(r"(?:\s*```)?\s*</\s*tool_call\s*>", re.IGNORECASE)
_TC_FENCE_OPEN_RE = re.compile(r"```\s*tool_call\s*", re.IGNORECASE)
_TC_FENCE_CLOSE_RE = re.compile(r"\s*```")
_TC_TAIL_RE = re.compile(r"<\s*/?\s*tool_call\b.*\Z", re.IGNORECASE | re.DOTALL)
_ROLE_TAG_RE = re.compile(r"</?\s*(?:assistant|user)\s*>", re.IGNORECASE)


def has_tool_call_tags(text: str) -> bool:
    """文本里有没有 <tool_call> / ```tool_call / </assistant> 这类模型漏出的调用或包裹标记。"""
    if not text:
        return False
    low = str(text).lower()
    return "<tool_call" in low or "```tool_call" in low or "</assistant" in low or "<assistant>" in low


def _iter_tool_call_blocks(text: str):
    """按出现顺序扫描文本中的 <tool_call> 与 ```tool_call JSON 块，产出 (start, end, data_or_None)。"""
    decoder = json.JSONDecoder(strict=False)
    pos = 0
    patterns = (
        (_TC_XML_OPEN_RE, _TC_XML_CLOSE_RE),
        (_TC_FENCE_OPEN_RE, _TC_FENCE_CLOSE_RE),
    )
    while True:
        best_match = None
        best_close_re = None
        for open_re, close_re in patterns:
            cand = open_re.search(text, pos)
            if cand and (best_match is None or cand.start() < best_match.start()):
                best_match = cand
                best_close_re = close_re
        if best_match is None or best_close_re is None:
            break

        json_start = text.find("{", best_match.end())
        if json_start == -1 or text[best_match.end():json_start].strip():
            # 没有合法起始 `{` 时，若存在闭合标签仍切掉整块，避免残块漏进正文
            close_m = best_close_re.search(text, best_match.end())
            block_end = close_m.end() if close_m else len(text)
            yield best_match.start(), block_end, None
            pos = block_end
            continue

        try:
            data, json_end = decoder.raw_decode(text, json_start)
        except Exception:
            close_m = best_close_re.search(text, best_match.end())
            block_end = close_m.end() if close_m else len(text)
            yield best_match.start(), block_end, None
            pos = block_end
            continue

        close_m = best_close_re.match(text[json_end:])
        block_end = json_end + close_m.end() if close_m else json_end
        yield best_match.start(), block_end, data
        pos = block_end


def parse_tool_call_tags(text: str, known: dict | None = None) -> list[dict]:
    """把漏在正文里的 <tool_call> / ```tool_call JSON 块解析成 `[{"name": ..., "args": {...}}]`。

    `known` 为白名单（tools.specs），非 None 时不在白名单里的工具名会被忽略并记日志。
    """
    if not text:
        return []
    low = str(text).lower()
    if "<tool_call" not in low and "```tool_call" not in low:
        return []

    calls: list[dict] = []
    for _start, _end, data in _iter_tool_call_blocks(str(text)):
        if not isinstance(data, dict) or "name" not in data:
            continue
        name = str(data.get("name") or "").strip()
        if not name:
            continue
        if known is not None and name not in known:
            log.warning("tool_call 标记里的工具名不在白名单，忽略这次调用：%s", name[:40])
            continue
        raw_args = data["arguments"] if "arguments" in data else data.get("parameters", {})
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
                args = parsed if isinstance(parsed, dict) else {}
            except (ValueError, TypeError):
                args = {}
        elif isinstance(raw_args, dict):
            args = dict(raw_args)
        else:
            args = {}
        calls.append({"name": name, "args": args})
    return calls


def strip_tool_call_tags(text: str) -> str:
    """把正文里漏出的 <tool_call>...</tool_call> / ```tool_call...``` 及 </assistant> 等包裹标签剥干净。"""
    if not has_tool_call_tags(text):
        return text
    s = str(text)
    spans = [(start, end) for start, end, _data in _iter_tool_call_blocks(s)]
    for start, end in reversed(spans):
        s = s[:start] + s[end:]
    s = _TC_TAIL_RE.sub("", s)
    s = _ROLE_TAG_RE.sub("", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


# ---------------------------------------------------------------- 内部


def _attrs(raw: str) -> dict[str, str]:
    """标签属性 → dict。`name="x"` / `name='x'` / `name=x` 都认。"""
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(raw or ""):
        val = m.group(2)
        if val is None:
            val = m.group(3)
        if val is None:
            val = m.group(4)
        out[m.group(1).lower()] = val or ""
    return out


def _parse_params(body: str) -> dict:
    """`invoke` 里的若干 `parameter` → 参数字典。"""
    args: dict = {}
    tags = list(_TAG_RE.finditer(body))
    for i, m in enumerate(tags):
        if m.group("close") or m.group("name").lower() != "parameter":
            continue
        attrs = _attrs(m.group("attrs"))
        key = (attrs.get("name") or "").strip()
        if not key:
            continue
        end = len(body)
        for nxt in tags[i + 1:]:
            if nxt.group("close") and nxt.group("name").lower() == "parameter":
                end = nxt.start()
                break
        raw = _TAIL_JUNK.sub("", body[m.end():end])
        # `string="false"` 表示值是 JSON（数字/布尔/对象/数组）。解析失败就按原文当字符串：
        # 参数宁可多个引号，也别因为格式小瑕疵整个丢掉。
        if str(attrs.get("string", "true")).strip().lower() == "false":
            try:
                args[key] = json.loads(raw)
                continue
            except (ValueError, TypeError):
                pass
        args[key] = raw.strip()
    return args

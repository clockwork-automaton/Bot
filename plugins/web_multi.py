"""插件：把本机三个 agent CLI 的联网引擎串成「按优先级试、挂了换下一个」的通道，
覆盖内置的 `websearch` / `webfetch`。

**为什么写成插件**：插件工具同名会覆盖内置实现（ToolBox 先查插件再查内置），所以
丢进 `plugins/` 几秒后模型就在用新通道，调引擎顺序只用改 config.json —— **不用重启**。

**配置**（config.json 的 `tools.websearch`，注意配置是裸 `json.loads` 读的，不能写注释）::

    "websearch": {
      "engines": ["codebuddy", "qoder", "qoder-cn"],
      "timeout": 150
    }

`engines` = 按顺序试、谁先出结果用谁；`timeout` = 整条链的总预算（秒）。

**按主题分流**（搜索的默认排法，不用配置就生效）：

- **财经/个股类**问题 → 免密钥链（东财为主）打头，CLI 引擎补位。实测「完美世界 涨停」
  这条链给的是今天的涨停直击，CLI 引擎给的是 2~5 月的旧复盘 —— 当日行情消息它更灵。
- **非金融**问题 → CLI 引擎（qoder / qoder-cn / codebuddy）打头，免密钥链兜底。
  通用话题那条链覆盖不了几个站（百度/必应/360 都被它拉黑了），CLI 引擎搜得开。
- 想自己定顺序就在 `engines` 里把 `chain` 排进去（如 `["chain", "qoder"]`），
  一旦显式排了 `chain`，就完全照配置走，不再自动分流。

- `"engines": []` = 只要免密钥通道（东财+搜狗+DDG），不借任何 CLI；
- 没写 `engines` 就沿用内置的单引擎 `provider` 字段，两者都没写 = 三家全上；
- 三家配额互相独立：某家限流（2026-10-13 codebuddy 就是这样）自动换下一家。

各引擎怎么调 CLI、能不能读网页，只写在 `scripts/cbc_web.py` 的 `_ENGINES` 里；
这里只管排序和预算，避免出现第二份能力表。
"""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CBC = ROOT / "scripts" / "cbc_web.py"            # 借 CLI 的联网引擎（纯标准库，用 bot 自己的解释器跑）
CHAIN_SCRIPT = ROOT / "scripts" / "websearch.py"  # 免密钥兜底链（要用量化解释器）

PLUGIN = {"name": "多引擎联网", "enable": True}

DEFAULT_ENGINES = ("codebuddy", "qoder", "qoder-cn")
CHAIN = "chain"          # 免密钥兜底链在排队时的名字，也能写进 engines 里当正式一档
PER_ENGINE_MAX = 70      # 单个引擎最多占这么久：一家卡死不该拖垮整条链

# 财经/个股类查询的判据。这类问题**优先走免密钥链**：它的主力源是东财，给的是当日
# 快讯（实测「完美世界 涨停」它出今天的涨停直击，CLI 引擎出的是 2~5 月的旧复盘）。
# 反过来，非金融的问题免密钥链覆盖不了几个站（百度/必应/360 都被它拉黑了），
# 所以通用话题优先让 CLI 引擎（qoder / qoder-cn / codebuddy）来搜。
_FINANCIAL = re.compile(
    r"涨停|跌停|停牌|异动|收盘|开盘|行情|股价|大盘|指数|个股|股票|标的|板块|题材|概念|"
    r"龙虎榜|北向|主力|资金|净流|市值|市盈率|市净|估值|业绩|财报|净利|营收|"
    r"选股|扫描|持仓|自选|买点|卖点|K线|走势|基金|ETF|"
    r"股|(?<!\d)\d{6}(?!\d)",
    re.I,
)

# 参数值的安全边界，和内置工具同一套：走 exec 不经 shell，这层是第二道防线。
# 关键词里允许空格（「完美世界 涨停」很正常），URL 里允许 &（查询参数）。
_UNSAFE = re.compile(r"[;&|`$<>\\\"'\n\r]")
_URL_UNSAFE = re.compile(r"[;`$<>\\\"'\n\r]")


TOOLS = [
    {
        "name": "websearch",
        "desc": "联网搜索公网最新消息（新闻、公告、政策、传闻）。行情库和知识库都没有的东西才用它",
        "brief": "联网搜公网最新消息",
        "args": {
            "query": "搜索关键词，写会被新闻用的词，如『完美世界 涨停』",
            "count": "返回几条，默认 6",
        },
        "required": ["query"],
        "sync": True,
        "timeout": 160,
    },
    {
        "name": "webfetch",
        "desc": "打开一个网页读全文（先 websearch 搜到链接，再挑最相关的一两条读）",
        "brief": "打开网页读全文",
        "args": {"url": "完整网址，http:// 或 https:// 开头"},
        "required": ["url"],
        "sync": True,
        "timeout": 130,
    },
]


def _ws_cfg(ctx) -> dict:
    return (ctx.cfg.get("tools") or {}).get("websearch") or {}


def _engines(ws: dict) -> list[str]:
    """引擎优先级：`engines` 列表 > 内置的单引擎 `provider` > 三家全上。"""
    raw = ws.get("engines")
    if raw is None:
        raw = ws.get("provider")
    if raw is None:
        return list(DEFAULT_ENGINES)
    if isinstance(raw, str):
        raw = [x for x in re.split(r"[,，、\s]+", raw.strip()) if x]
    return [str(x).strip() for x in (raw or []) if str(x).strip()]


def _count(raw, default: int = 6, lo: int = 1, hi: int = 20) -> int:
    """模型给的「10 条」「十条」这类数字洗成范围内的整数。"""
    m = re.search(r"\d+", str(raw or ""))
    return max(lo, min(hi, int(m.group()) if m else default))


def _brief(text: str, limit: int = 90) -> str:
    """把一坨失败原因压成一行，并且去掉它自带的外层括号（免得报告里套括号）。"""
    s = " ".join(str(text or "").split())
    if s.startswith("（") and s.endswith("）"):
        s = s[1:-1]
    return s[:limit]


def _searchable(text: str) -> bool:
    """搜索结果里连一条链接都没有 = 这引擎压根没搜（跑偏、拒绝、答非所问都算）。

    引擎偶尔会抽风：把它自己系统提示里的例句当成搜索词回一段废话，退出码还是 0。
    光看退出码放不出去就太脆，这里按「格式约定必须有链接」把它卡住，换下一个引擎。
    """
    return "http" in str(text or "").lower()


def _plan(ws: dict, query: str) -> list[str]:
    """这一趟按什么顺序试。配置里把 chain 排进 engines 了就照配置来，否则按主题分流：
    财经类 → 免密钥链打头（东财当日快讯），非金融类 → CLI 引擎打头（覆盖广）。"""
    engines = _engines(ws)
    if CHAIN in engines:
        return engines
    return [CHAIN, *engines] if _FINANCIAL.search(query) else [*engines, CHAIN]


async def _run(ctx, mode: str, arg: str, extra: list[str], chain_cmd: list[str], steps: list[str], *,
               chain_timeout: int, max_chars: int, default_budget: int) -> str:
    """按 steps 挨个试，第一个真拿到结果的就算了事；整条链不许超过 total。"""
    tb = ctx.tools
    if tb is None:
        return "（工具环境未启用，联网通道跑不了子进程）"

    ws = _ws_cfg(ctx)
    total = _count(ws.get("timeout"), default_budget, 20, default_budget)
    loop = asyncio.get_running_loop()
    started = loop.time()
    reasons: list[str] = []
    last = ""

    for step in steps:
        left = total - (loop.time() - started)
        if left < 15:
            reasons.append(f"{step}：预算用完（已耗时 {int(loop.time() - started)}s）")
            break
        if step == CHAIN:
            out = await ctx.exec(chain_cmd, timeout=min(chain_timeout, int(left)), max_chars=max_chars)
            # websearch.py 的约定：成功以「【」开头（【联网搜索】/【网页正文】），失败以「（」开头
            ok, why = out.lstrip().startswith("【"), _brief(out)
        else:
            cmd = [sys.executable, str(CBC), "--provider", step, mode, arg, *extra]
            code, out = await tb._exec_any(cmd, timeout=min(PER_ENGINE_MAX, int(left)),
                                           max_chars=max_chars)
            if code == 0:
                # 引擎偶尔抽风：退出码 0、话说得头头是道，但一条链接都没有 —— 就是没真搜
                ok = mode != "search" or _searchable(out)
                why = "" if ok else "答非所问（结果里没有任何链接）"
            else:
                ok, why = False, _brief(out)
        if ok:
            return out
        reasons.append(f"{step}：{why}")
        last = out

    return "（联网各通道依次试过 " + "；".join(reasons) + "）\n" + (last or "（没有任何通道给出结果）")


async def tool_websearch(ctx, args):
    query = str(args.get("query") or "").strip()
    if len(query) < 2:
        return "（搜索关键词至少 2 个字）"
    if _UNSAFE.search(query):
        return "（关键词里有不合规的字符，已拒绝执行）"
    n = _count(args.get("count"))
    py = str((ctx.cfg.get("tools") or {}).get("python") or "")
    return await _run(
        ctx, "search", query, ["-n", str(n)],
        [py, str(CHAIN_SCRIPT), query, "-n", str(n)],
        _plan(_ws_cfg(ctx), query),
        chain_timeout=40, max_chars=2000, default_budget=150,
    )


async def tool_webfetch(ctx, args):
    url = str(args.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return "（网址要以 http:// 或 https:// 开头）"
    if _URL_UNSAFE.search(url):
        return "（网址里有不合规的字符，已拒绝执行）"
    py = str((ctx.cfg.get("tools") or {}).get("python") or "")
    # 读网页不按主题分流（URL 里没有主题），只按配置顺序试
    return await _run(
        ctx, "fetch", url, [],
        [py, str(CHAIN_SCRIPT), "--fetch", url],
        _plan(_ws_cfg(ctx), ""),
        chain_timeout=30, max_chars=2500, default_budget=120,
    )

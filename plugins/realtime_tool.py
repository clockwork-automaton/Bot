"""插件工具示例：给大肥鱼挂一个 `realtime` 工具（批量实时行情）。

演示「**工具也能像插件一样热加载**」：把这个文件放进 plugins/，几秒后模型就能调用
`realtime` 了；改它、删它都不用重启机器人。

工具协议（在插件模块里声明）：
    TOOLS = [ <OpenAI 工具 spec：name/desc/brief/args/required/timeout> ]
    async def tool_<name>(ctx, args) -> str        # 也可以返回 (文本, 后台协程)

同名工具会覆盖内置的（ToolBox 先查插件、再查内置），所以改内置工具实现也能热更新。
"""

from pathlib import Path

# bot 项目根 / scripts / rt.py（和内置 quote 用的是同一个实时脚本）
RT = Path(__file__).resolve().parent.parent / "scripts" / "rt.py"

TOOLS = [
    {
        "name": "realtime",
        "desc": "批量查多只股票的**实时行情**（腾讯实时源，盘中即时）。想同时看几只自选/持仓的现价与涨跌就用它",
        "brief": "批量实时行情",
        "args": {"codes": "6 位股票代码，逗号或空格分隔，最多 30 个，如 002624,300063"},
        "required": ["codes"],
        "sync": True,
        "timeout": 20,
    },
]


async def tool_realtime(ctx, args):
    raw = str(args.get("codes") or "").replace("，", ",").replace("、", ",")
    parts = [p.strip() for p in raw.replace(" ", ",").split(",") if p.strip()]
    codes = [p[-6:] for p in parts]
    codes = [c for c in codes if len(c) == 6 and c.isdigit()][:30]
    if not codes:
        return "（realtime 缺参数：codes 要给 6 位股票代码，逗号分隔，例如 002624,300063）"
    py = str((ctx.cfg.get("tools") or {}).get("python") or "")
    if not py:
        return "（量化解释器没配置，跑不了实时脚本）"
    return await ctx.exec([py, str(RT), *codes], timeout=15, max_chars=1500)

"""插件系统：`plugins/` 目录下的 .py 即插件，改完即生效，**不用重启**。

设计目标
--------
把「新功能」和主程序解耦：主程序只负责连接 QQ、分发事件、维护上下文；具体
玩法写进独立插件文件。管理器每隔几秒扫一次 `plugins/`，发现新增/修改/删除的
.py 就地重新加载，老插件出错也只影响它自己，不会拖垮主程序。

插件怎么写
----------
在 `plugins/` 下丢一个 .py，按需定义下面任意钩子（全部可选）：

    PLUGIN = {"name": "问候", "enable": True, "interval": 60}   # 元信息，可选

    async def on_message(ctx, event):
        '''每条用户消息都会调一次。
        返回 True 表示「这条我处理了」，内置逻辑不再管它；
        返回 None/False 则继续走内置流程。'''
        if (event.get("raw_message") or "").strip() == "ping":
            await ctx.reply("pong", event)
            return True

    async def on_notice(ctx, event):
        '''所有 notice 事件（好友/群变动、戳一戳等）。'''

    async def on_poke(ctx, event):
        '''戳一戳专属钩子（能和 on_notice 同时命中）。'''

    async def on_interval(ctx):
        '''按 PLUGIN["interval"] 秒定时调用（默认 60 秒）。'''

    def context_notes(ctx, session, event, question):
        '''给**这一轮**回复补一条背景（同步或异步都行），返回 list[str]。
        返回的文本只喂给模型，不会发到群里。没内容就返回空列表 —— 空列表才是常态，
        每返回一条就多花一条 system 的 token。'''
        return []

ctx 是 PluginContext，能力见下（发消息、调 OneBot、读写上下文、复用 AI 回复）。

热加载规则
----------
* 扫描间隔由 config.json 的 `plugins.watch_interval` 控制（默认 3 秒）。
* 改文件 -> 重新 exec 该模块（得到一个全新的模块对象，无残留状态）。
* 删文件 -> 卸载该插件。
* 加载抛异常 -> 记日志、保留上一次可用的版本，不影响其它插件。
* config.json 的 `plugins.disabled` 列表可禁用某些插件（改这个也不用重启）。

config.json：::

    "plugins": {
      "enable": true,
      "dir": "plugins",
      "disabled": [],
      "watch_interval": 3
    }
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import sys
import time
import traceback
from pathlib import Path

HOOK_TIMEOUT = 20.0   # 单个钩子最长执行时间，防止插件卡死拖住机器人


class PluginContext:
    """传给插件的运行时句柄。所有方法都是异步的（除纯读的 getter）。"""

    def __init__(self, manager: "PluginManager"):
        self._m = manager

    # ---- 只读句柄 ----
    @property
    def bot(self):
        return self._m.bot

    @property
    def cfg(self) -> dict:
        """当前 config.json（热更新后的最新版）。"""
        return self._m.bot.cfg

    @property
    def history(self):
        """上下文存储（History 实例）：.recent(session) / .append(...) / .clear(session)。"""
        return self._m.bot.history

    @property
    def self_id(self) -> str:
        """当前登录的机器人 QQ 号。"""
        return self._m.default_self_id()

    def log(self, msg, *args) -> None:
        self._m.logger.info("[插件] " + str(msg), *args)

    @property
    def tools(self):
        """内置工具盒（ToolBox）；未启用时为 None。插件工具靠它复用子进程环境。"""
        return getattr(self._m.bot, "tools", None)

    async def exec(self, cmd, timeout: int = 30, max_chars: int | None = None) -> str:
        """用配置里的量化解释器/工作目录跑一个子进程，返回裁剪后的文本。

        插件工具要取数据、跑脚本时用它，省得各自处理 subprocess/超时/裁剪。
        """
        tb = self.tools
        if tb is None:
            return "（工具环境未启用，跑不了子进程）"
        return await tb._exec([str(c) for c in cmd], timeout=timeout, max_chars=max_chars)

    # ---- 工具 ----
    @staticmethod
    def session_of(event: dict) -> str:
        """事件属于哪个会话：群 `g<群号>`、私聊 `p<QQ号>`。"""
        if event.get("group_id") is not None:
            return f"g{event['group_id']}"
        return f"p{event.get('user_id')}"

    async def call(self, action: str, params: dict, self_id: str | None = None) -> dict:
        """直接调 OneBot 接口（send_group_msg / get_group_member_info / group_poke ...）。"""
        return await self.bot.onebot.call(self_id or self.self_id, action, params or {})

    async def reply(self, text: str, event: dict, self_id: str | None = None) -> None:
        """把 text 回复到 event 所在会话（自动群聊/私聊、走内置限频与表情处理）。"""
        sid = self_id or str(event.get("self_id") or self.self_id)
        await self.bot._reply(sid, event, text)

    async def send_group(self, group_id, text: str, self_id: str | None = None) -> None:
        await self.call("send_group_msg",
                        {"group_id": group_id, "message": text}, self_id)

    async def send_private(self, user_id, text: str, self_id: str | None = None) -> None:
        await self.call("send_private_msg",
                        {"user_id": user_id, "message": text}, self_id)

    async def respond(self, question: str, event: dict, *, speaker: str = "",
                      images: list | None = None, use_tools: bool = False) -> None:
        """把一段话当作用户提问，走一遍完整的大模型回复流程（结果自动发出）。"""
        sid = str(event.get("self_id") or self.self_id)
        await self.bot._respond(sid, event, self.session_of(event), question,
                                images or [], speaker, use_tools=use_tools, lite=False)


class _LoadedPlugin:
    def __init__(self, key: str, path: Path, module, meta: dict):
        self.key = key                 # config.disabled 里用它（= 文件名去掉 .py）
        self.name = str(meta.get("name") or key)   # 展示名
        self.path = path
        self.module = module
        self.meta = meta
        self.mtime = 0.0
        self.enabled = True
        self.error = ""

    def hook(self, name: str):
        fn = getattr(self.module, name, None)
        return fn if callable(fn) else None


class PluginManager:
    def __init__(self, bot, logger, base_dir: Path, cfg: dict | None = None):
        self.bot = bot
        self.logger = logger
        self.base_dir = Path(base_dir)
        self.ctx = PluginContext(self)
        self.plugins: dict[str, _LoadedPlugin] = {}
        self.disabled: set[str] = set()
        self.watch_interval = 3.0
        self.dir: Path | None = None
        self._interval_last: dict[str, float] = {}
        self._configure(cfg if cfg is not None else (bot.cfg.get("plugins") or {}))
        self.reload_changed(force=True)

    # ---- 配置 ----
    def _configure(self, cfg: dict) -> None:
        d = cfg.get("dir") or "plugins"
        p = Path(d)
        self.dir = p if p.is_absolute() else (self.base_dir / p)
        self.watch_interval = max(1.0, float(cfg.get("watch_interval", 3) or 3))
        self.disabled = {str(x) for x in (cfg.get("disabled") or [])}

    def configure(self, cfg: dict) -> None:
        """config.json 热更新时调用：更新目录/禁用表。"""
        self._configure(cfg)
        for lp in self.plugins.values():
            lp.enabled = self._is_enabled(lp)

    def _is_enabled(self, lp: _LoadedPlugin) -> bool:
        if lp.key in self.disabled or lp.name in self.disabled:
            return False
        return lp.meta.get("enable", True) is not False

    def set_enabled(self, ident: str, enabled: bool) -> bool:
        """运行时启用/禁用插件，并写回 config.json（重启后保持）。"""
        target = None
        for lp in self.plugins.values():
            if ident in (lp.key, lp.name):
                target = lp
                break
        if target is None:
            return False
        if enabled:
            self.disabled.discard(target.key)
            self.disabled.discard(target.name)
        else:
            self.disabled.add(target.key)
        target.enabled = self._is_enabled(target)
        persist = getattr(self.bot, "_persist_config", None)
        if callable(persist):
            persist("plugins", "disabled", sorted(self.disabled))
        return True

    def default_self_id(self) -> str:
        pick = getattr(self.bot, "default_qq_self_id", None)
        if callable(pick):
            sid = str(pick() or "")
            if sid:
                return sid
        cfg = getattr(self.bot, "cfg", None) or {}
        wechat_ids = {
            str(item)
            for item in (cfg.get("wechat_self_ids") or ["7013382698507546609"])
        }
        conns = getattr(self.bot.onebot, "_conns", None) or {}
        ids = list(conns)
        qq_ids = [str(sid) for sid in ids if str(sid) not in wechat_ids]
        if qq_ids:
            return qq_ids[-1]
        if ids:
            return str(ids[-1])
        allids = getattr(self.bot.onebot, "_all_ids", None) or []
        qq_all = [str(sid) for sid in allids if str(sid) not in wechat_ids]
        if qq_all:
            return qq_all[-1]
        return str(allids[-1]) if allids else ""

    # ---- 加载 / 热重载 ----
    def reload_changed(self, force: bool = False) -> int:
        """扫描插件目录，重新加载新增/改动/删除的插件。返回当前插件数。"""
        if self.dir is None or not self.dir.is_dir():
            return len(self.plugins)
        try:
            files = sorted(self.dir.glob("*.py"))
        except OSError:
            return len(self.plugins)

        seen: set[str] = set()
        for path in files:
            if path.name.startswith("_"):
                continue
            key = path.stem
            seen.add(key)
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            cur = self.plugins.get(key)
            if cur is not None and not force and abs(cur.mtime - mtime) < 1e-6:
                continue
            self._load_one(key, path, mtime)

        for key in list(self.plugins):
            if key not in seen:
                name = self.plugins[key].name
                self.plugins.pop(key, None)
                self._interval_last.pop(key, None)
                self.logger.info("[插件] 已卸载 %s（文件已删除）", name)
        return len(self.plugins)

    def _load_one(self, key: str, path: Path, mtime: float) -> None:
        modname = f"qbot_plugin_{key}"
        try:
            spec = importlib.util.spec_from_file_location(modname, path)
            if spec is None or spec.loader is None:
                raise ImportError("无法为插件创建加载器")
            module = importlib.util.module_from_spec(spec)
            sys.modules[modname] = module       # 先注册，插件里再 import 自己才找得到
            spec.loader.exec_module(module)
        except Exception as exc:
            self.logger.error("[插件] %s 加载失败，保留旧版本：%s", key, exc)
            self.logger.debug("%s", traceback.format_exc(limit=5))
            if key in self.plugins:
                self.plugins[key].error = f"加载失败：{exc}"
            return

        meta = getattr(module, "PLUGIN", {}) or {}
        if not isinstance(meta, dict):
            meta = {}
        lp = _LoadedPlugin(key, path, module, meta)
        lp.mtime = mtime
        lp.enabled = self._is_enabled(lp)
        self.plugins[key] = lp
        self.logger.info("[插件] 已加载 %s%s",
                         lp.name, "" if lp.enabled else "（已禁用）")

    # ---- 事件分发 ----
    async def dispatch(self, kind: str, self_id: str, event: dict) -> bool:
        """把事件发给所有插件。返回 True 表示被某个插件「消费」了。"""
        if not self.plugins:
            return False
        is_poke = (event.get("notice_type") == "poke"
                   or event.get("sub_type") == "poke")
        for lp in list(self.plugins.values()):
            if not lp.enabled:
                continue
            fns = []
            if kind == "message":
                f = lp.hook("on_message")
                if f:
                    fns.append(f)
            elif kind == "notice":
                f = lp.hook("on_notice")
                if f:
                    fns.append(f)
                if is_poke:
                    f = lp.hook("on_poke")
                    if f:
                        fns.append(f)
            for fn in fns:
                try:
                    res = await asyncio.wait_for(fn(self.ctx, event), timeout=HOOK_TIMEOUT)
                except asyncio.TimeoutError:
                    self._note_error(lp, f"{fn.__name__} 超时")
                    continue
                except Exception as exc:
                    self._note_error(lp, f"{fn.__name__}: {exc}",
                                     traceback.format_exc(limit=4))
                    continue
                if res is True:
                    return True
        return False

    async def tick_interval(self) -> None:
        """按各插件 PLUGIN['interval'] 秒调用 on_interval。"""
        now = time.time()
        for lp in list(self.plugins.values()):
            if not lp.enabled:
                continue
            fn = lp.hook("on_interval")
            if not fn:
                continue
            every = float(lp.meta.get("interval", 60) or 60)
            if now - self._interval_last.get(lp.key, 0.0) < every:
                continue
            self._interval_last[lp.key] = now
            try:
                await asyncio.wait_for(fn(self.ctx), timeout=HOOK_TIMEOUT)
            except Exception as exc:
                self._note_error(lp, f"on_interval: {exc}", traceback.format_exc(limit=4))

    # ---- 插件提供的工具 ----
    def plugin_tools(self) -> dict:
        """收集启用插件声明的工具，返回 {name: (spec, handler)}。

        插件里这样写::

            TOOLS = [{
                "name": "realtime",
                "desc": "批量查多只股票的实时行情",
                "args": {"codes": "6 位代码，逗号分隔", "top": "返回几条"},
                "types": {"top": "integer"},        # 可选：参数真实类型
                "enums": {"codes": ["A", "B"]},     # 可选：可选值清单
                "required": ["codes"],
                "sync": True,
                "timeout": 20,
            }]

            async def tool_realtime(ctx, args):
                return await ctx.exec([...])

        约定 handler 名是 `tool_<name>`，也可以用 `TOOL_HANDLERS = {"realtime": fn}`。
        同名会覆盖内置工具（ToolBox 先查插件、再查内置），所以改工具实现也能热加载。

        `types` / `enums` 不写就全是 string（和以前一样）。只标在**你的实现会把参数
        归一成那个形状**的工具上：schema 只决定模型传什么，传回来的值最终由你的代码
        处理；参数原样转发给下游的工具若标了类型，等于偷偷把下游收到的数据格式从
        string 换成 number。
        """
        out: dict[str, tuple[dict, object]] = {}
        for lp in list(self.plugins.values()):
            if not lp.enabled:
                continue
            specs = getattr(lp.module, "TOOLS", None) or []
            if isinstance(specs, dict):
                specs = [dict(v, name=(v or {}).get("name") or k) for k, v in specs.items()]
            handlers = getattr(lp.module, "TOOL_HANDLERS", None) or {}
            for spec in specs:
                if not isinstance(spec, dict) or not spec.get("name"):
                    continue
                name = str(spec["name"])
                fn = getattr(lp.module, f"tool_{name}", None) or handlers.get(name)
                if not callable(fn):
                    self.logger.error("[插件] 工具 %s 缺少 tool_%s(ctx, args) 实现，跳过", name, name)
                    continue
                out[name] = (spec, fn)
        return out

    def _note_error(self, lp: _LoadedPlugin, msg: str, tb: str = "") -> None:
        lp.error = msg
        self.logger.error("[插件] %s 执行出错：%s", lp.name, msg)
        if tb:
            self.logger.debug("%s", tb)

    # ---- 插件提供的每轮背景 ----
    async def context_notes(self, session: str, event: dict, question: str) -> list:
        """收集启用插件给**这一轮**补的背景，返回 list[str]（按插件顺序）。

        插件这样写（同步 / 异步都行）::

            def context_notes(ctx, session, event, question):
                note = 查一下(question)
                return [note] if note else []

        为什么要有这个钩子：工具的短板是「模型不知道自己不知道」—— 它不会去查一个
        它以为自己认识的词。这种预查只能排在模型前面做。返回空列表是常态，
        调用方据此决定要不要多插一条 system（插了就是真金白银的 token）。

        **异常在这里吞掉**：插件查挂了最多这一轮少一条背景，不许拖垮整条回复 ——
        梗可以不认，话必须回。
        """
        out: list[str] = []
        if not self.plugins:
            return out
        for lp in list(self.plugins.values()):
            if not lp.enabled:
                continue
            fn = lp.hook("context_notes")
            if not fn:
                continue
            try:
                got = fn(self.ctx, session, event, question)
                if inspect.isawaitable(got):
                    got = await got
                for item in got or []:
                    text = str(item or "").strip()
                    if text:
                        out.append(text)
            except Exception as exc:  # noqa: BLE001
                self._note_error(lp, f"context_notes: {exc}", traceback.format_exc(limit=4))
        return out

    # ---- 展示 ----
    def describe(self) -> str:
        if not self.plugins:
            return ""
        lines = []
        for lp in sorted(self.plugins.values(), key=lambda p: p.key):
            hooks = [h for h in ("on_message", "on_notice", "on_poke", "on_interval",
                                 "context_notes")
                     if lp.hook(h)]
            state = "启用" if lp.enabled else "禁用"
            line = f"{lp.name}（{lp.key}）[{state}] {lp.path.name}: {', '.join(hooks) or '无钩子'}"
            if lp.error:
                line += f"  ⚠ {lp.error}"
            lines.append(line)
        return "\n".join(lines)

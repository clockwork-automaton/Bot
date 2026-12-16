"""额度打光之后的备用大脑：拿本机 CLI（codebuddy / qoder）当模型接着聊。

为什么需要：主通道偶尔会在月中撞上 402（额度用尽）。这时候整条机器人是**哑**的 ——
所有回复都走 _ask_llm，这一处抛错，全群就没人应声。而本机这几家 CLI 各有各的
登录态和额度（~/.codebuddy、~/.qoder、~/.qoder-cn），把它们顶上来至少还能说话。

和 scripts/cli_agent.py 的分工（别混）：
  - cli_agent.py：**干活通道** —— 读文件、改代码、跑命令，权限 acceptEdits；
  - 本模块：**聊天通道** —— 关掉全部工具（--tools ""），只要一段能发进 QQ 的正文。

三个必须加的开关，少一个就不对：
  1. --tools "" + --max-turns 1：聊天不该让 CLI 去翻仓库。它一读文件就会把这一轮
     拖到几十秒，还可能把项目内容带进群里。
  2. --system-prompt <人设>：不覆盖的话它按「编程助手」的口吻答，人设全丢，
     开口就是「好的，我来帮你分析一下」。
  3. cwd 指到一个空目录：codebuddy / qoder 会读工作目录下的 CODEBUDDY.md、AGENTS.md
     当项目上下文，拿项目根目录跑聊天等于每轮白塞几千 token，还答得像个工程师。

配额识别：CLI 被限流时**退出码照样可能是 0**（cli_agent.py 那边踩过），只能按文本认。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
import tempfile
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("selfbot")


class CliChatError(RuntimeError):
    """这条备用通道没跑通。kind 给上层记账/决定措辞用：

    missing（本机没装）/ timeout / quota（CLI 自己也被限流）/ empty / failed
    """

    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind


# 每个引擎的**聊天**调用方式。和 cli_agent.py 的差异全在 flags 上：
# 那边是 acceptEdits（要改文件），这边一律关工具 + 单轮。
_ENGINES: dict[str, dict[str, Any]] = {
    "codebuddy": {
        "label": "CodeBuddy",
        # lowmem 包装器优先：本机内存紧，裸调容易被 OOM kill
        "exes": ("codebuddy-lowmem", "codebuddy", "cbc"),
        "flags": [
            "-p", "--output-format", "text",
            "--permission-mode", "plan",     # plan：只读，连误触都没有
            "--tools", "",                   # 一个内置工具都不给
            "--max-turns", "1",
            "--no-session-persistence",      # 每轮独立，别把群聊存进它自己的会话库
            "--strict-mcp-config",           # 不加载 MCP：聊天用不上，启动还快
        ],
    },
    "qoder": {
        "label": "Qoder",
        "exes": ("qodercli",),
        "flags": [
            "-p", "--output-format", "text",
            "--permission-mode", "auto",
            "--tools", "",
            "--no-session-persistence",
        ],
    },
    "qoder-cn": {
        "label": "QoderCN",
        "exes": ("qoderclicn", "/opt/apps/QwenWorkCN/resources/bin/qoderclicn"),
        "flags": [
            "-p", "--output-format", "text",
            "--permission-mode", "auto",
            "--tools", "",
            "--no-session-persistence",
        ],
    },
}

# 思考强度：三家的说法不一样 —— codebuddy 只有 --effort（minimal…max），
# qoder 除了 --reasoning-effort 还有 --thinking auto/adaptive/enabled/disabled。
# 这里统一成 off/minimal/low/medium/high/xhigh/max 一套词，再按引擎翻译：
#   - codebuddy 没有「完全关思考」的开关，off 只能退到最省的 minimal；
#   - qoder 的档位只敢给 low/medium/high（没写全的取值传错就是整条通道失败），
#     minimal→low、xhigh/max→high，off 走 --thinking disabled。
# 空字符串 = 一个参数都不传，用 CLI 自己的默认值（最稳，也是默认行为）。
_EFFORT_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

_EFFORT: dict[str, dict[str, Any]] = {
    "codebuddy": {
        "flag": "--effort",
        "allowed": {"minimal", "low", "medium", "high", "xhigh", "max"},
        "map": {},
        "off": ["--effort", "minimal"],
    },
    "qoder": {
        "flag": "--reasoning-effort",
        "allowed": {"low", "medium", "high"},
        "map": {"minimal": "low", "xhigh": "high", "max": "high"},
        "off": ["--thinking", "disabled"],
    },
    "qoder-cn": {
        "flag": "--reasoning-effort",
        "allowed": {"low", "medium", "high"},
        "map": {"minimal": "low", "xhigh": "high", "max": "high"},
        "off": ["--thinking", "disabled"],
    },
}


def effort_flags(engine: str, level: str) -> list[str]:
    """把统一的档位翻成该引擎认的参数。不认识的档位就当没填，别拖垮整条通道。"""
    level = (level or "").strip().lower()
    if not level:
        return []
    if level not in _EFFORT_LEVELS:
        log.warning("llm_fallback.effort 填的是 %r，不认识，按默认处理", level)
        return []
    spec = _EFFORT.get(engine)
    if not spec:
        return []
    if level == "off":
        return list(spec["off"])
    value = (spec.get("map") or {}).get(level, level)
    if value not in spec["allowed"]:
        value = "high" if level in ("xhigh", "max") else level
    return [spec["flag"], value]


# 额度/限流文本。只用于认 CLI 自己有没有被打光 —— 认不出来就会把
# 「你今天额度用完了」当成一句正常回复发进群里。
_QUOTA_TEXT = re.compile(
    r"402|429|频率限制|使用量已超|用量已超|额度(?:已)?(?:用尽|用完|不足|超出)"
    r"|rate.?limit|quota",
    re.I,
)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
# CLI 的进度噪音（转轮、思考提示）：这些不是聊天内容
_NOISE = re.compile(
    r"^\s*(?:[✻✶✳✢·∙◦●○◇◆*]\s*)?"
    r"(?:Thinking|Working|Running|Loading|Preparing|Compacting|Searching|Reading|Editing"
    r"|Wrote|Ran|Took|Done in|Elapsed)\b.*$",
    re.I,
)
# 报错尾巴上常挂一长串 request id，对人和模型都没用，连带标签一起切掉
_REQ_ID = re.compile(
    r"\s*(?:\b(?:error|request)\s*[_-]?\s*id\b\s*[:：]?)?\s*\(?\s*[0-9a-f]{16,}.*$", re.I
)

# 备用通道一次只跑一个：CLI 是 node 进程，一个就上百 MB，几个并发直接把机器拖死
# （lowmem 包装器就是为这个加的）。聊天慢一点可以忍，卡死不行。
#
# 闸门按事件循环重建：asyncio 的锁会记住第一次用它的 loop，之后换个 loop 再进
# 就直接抛「bound to a different event loop」。测试里遍地 asyncio.run（一次一个
# 新 loop），机器人重连时也可能换 loop，所以按 loop 归位，别留这个坑。
_GATE: asyncio.Semaphore | None = None
_GATE_LOOP: asyncio.AbstractEventLoop | None = None


def _gate() -> asyncio.Semaphore:
    global _GATE, _GATE_LOOP
    loop = asyncio.get_running_loop()
    if _GATE is None or _GATE_LOOP is not loop:
        _GATE, _GATE_LOOP = asyncio.Semaphore(1), loop
    return _GATE


def pick_exe(cands: tuple[str, ...]) -> str:
    """第一个可用的可执行文件；带 / 的当路径看，其余从 PATH 找。"""
    for name in cands:
        path = name if "/" in name else shutil.which(name)
        if path and os.access(path, os.X_OK):
            return path
    return ""


def available(engine: str) -> bool:
    spec = _ENGINES.get(engine)
    return bool(spec and pick_exe(spec["exes"]))


def quota_hit(exc: BaseException) -> str:
    """这次失败是不是「额度/限流」？是就返回一句人话，不是返回空串。

    只看 402/429 两种状态码 + 响应体里的额度字样。**别把 5xx 也算进来**：
    服务端抖动换通道只会把 CLI 的额度也无谓烧掉，重试主模型更划算。
    """
    resp = getattr(exc, "response", None)
    code = 0
    if resp is not None:
        try:
            code = int(getattr(resp, "status_code", 0) or 0)
        except (TypeError, ValueError):
            code = 0
    if code == 402:
        return "额度用尽（HTTP 402）"
    if code == 429:
        return "被限流（HTTP 429）"
    if resp is not None and 400 <= code < 500:
        try:
            body = (resp.text or "")[:400]
        except Exception:      # 响应体读不出来不该反过来炸掉判断
            body = ""
        if body and _QUOTA_TEXT.search(body):
            return f"额度/限流（HTTP {code}）"
    return ""


# 只给子进程「普通终端」那样的环境：把 CodeBuddy 自己的会话级变量剔掉。
#
# 2026-10-25 踩过的坑：bot 从 CodeBuddy 的 shell 里被拉起，继承了
# CODEBUDDY_INTERNET_ENVIRONMENT=internal 和一堆 BAGGAGE/代理地址；之后再起
# codebuddy 子进程，它以为自己是那个会话的一部分，去连 copilot.tencent.com 的
# 内网网关 —— 用户重新登录后那边不认新 token，直接 401，而同一个 CLI 在普通
# 终端里跑得好好的。登录态在磁盘/keyring 里，这些变量只是会话元数据，
# 丢掉就等于「干净终端启动」。
_DROP_ENV_PREFIX = ("CODEBUDDY_",)
_DROP_ENV = {"BAGGAGE"}


def _child_env() -> dict[str, str]:
    return {
        k: v for k, v in os.environ.items()
        if k not in _DROP_ENV and not k.startswith(_DROP_ENV_PREFIX)
    }


def _workdir() -> str:
    """给 CLI 一个**空**工作目录：别让它把项目里的说明文件当上下文读进来。"""
    for base in (Path.home() / ".cache", Path(tempfile.gettempdir())):
        try:
            path = base / "qqbot-cli-chat"
            path.mkdir(parents=True, exist_ok=True)
            return str(path)
        except OSError:
            continue
    return tempfile.gettempdir()


def _text_of(msg: dict) -> str:
    """取一条消息的文字部分。多模态 parts 里的图片/音频用占位符顶替 —— 聊天
    里「［图片］」比整段 base64 有用得多，而且 CLI 也看不了我们这种内联格式。"""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            parts.append(str(part.get("text") or ""))
        elif kind == "image_url":
            parts.append("［图片］")
        elif kind == "input_audio":
            parts.append("［语音］")
    return " ".join(p for p in parts if p)


_CHAT_RULE = (
    "你现在在 QQ 里跟人聊天，不是在这台机器上干活。"
    "只输出「你要发到 QQ 里的那一条正文」：不要开场白、不要复述任务、"
    "不要 Markdown、不要代码块、不要分点。"
    "不要提 CLI、终端、文件、模型、切换、备用通道这些幕后的事，也不要自称助手。"
    "语气、称呼、说话习惯完全按上面的人设来；短，像人在手机上打字。"
    "不知道就说不知道，别编数据。"
)


def render(
    messages: list[dict],
    *,
    tools_hint: str = "",
    max_chars: int = 12000,
    tool_chars: int = 240,
) -> tuple[str, str]:
    """把 OpenAI 风格的消息列表摊成 (系统提示, 单条 prompt)。

    系统消息（人设、群友档案、事实摘要）全部并进 system prompt：它们是「背景」，
    不是「谁说了什么」。剩下的按 对方/你/工具结果 顺序铺成聊天记录。

    工具结果要**截断**：一次行情查询动辄上千字，整段塞进去既能顶爆上下文，
    又会让 CLI 开始分析数据而不是回话。
    """
    system_parts: list[str] = []
    turns: list[str] = []
    for msg in messages:
        role = msg.get("role")
        text = _text_of(msg)
        if not text.strip():
            continue
        if role == "system":
            system_parts.append(text.strip())
        elif role == "tool":
            clipped = text.strip()
            if len(clipped) > tool_chars:
                clipped = clipped[:tool_chars] + "…"
            turns.append("【工具结果】" + clipped)
        elif role == "assistant":
            turns.append("【你】" + text.strip())
        else:
            turns.append("【对方】" + text.strip())

    system = "\n\n".join(system_parts)
    rules = _CHAT_RULE
    if tools_hint:
        # 工具走老式文本标记：CLI 是被 --tools "" 关掉的，没法原生 function calling，
        # 而 bot 那边 _extract_tool_calls 仍然认 [tool:xxx]（见 bot_core 的注释）。
        rules += (
            "\n需要实时数据时可以查工具，" + tools_hint +
            "要用就**只输出一行** [tool:工具名 参数=值]，别自己编数字；"
            "工具结果会接着发给你，拿到了再用正常的话回。"
        )
    system = (system + "\n\n" + rules).strip()

    body = "\n".join(turns) if turns else "（还没有聊天记录）"
    prompt = "下面是刚才的聊天记录：\n\n" + body + "\n\n现在轮到你回话，直接给出发进 QQ 的那一条正文。"
    if len(prompt) > max_chars:
        # 超长时砍中间、留头尾：人设/最近几轮在尾部，最早的寒暄留在头部也够
        head = prompt[: int(max_chars * 0.4)]
        tail = prompt[-int(max_chars * 0.55):]
        prompt = head + "\n…（中间省略 " + str(len(prompt) - len(head) - len(tail)) + " 字）…\n" + tail
    return system, prompt


def clean(text: str, limit: int = 1200) -> str:
    """去 ANSI / 进度噪音 / request id，压空行，再按「头 70% + 尾 25%」截断。"""
    lines: list[str] = []
    for line in _ANSI.sub("", text or "").splitlines():
        if _NOISE.match(line):
            continue
        lines.append(_REQ_ID.sub("", line).rstrip())
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if len(body) <= limit:
        return body
    head = body[: int(limit * 0.7)]
    tail = body[-int(limit * 0.25):]
    return head + "\n…（中间省略 " + str(len(body) - len(head) - len(tail)) + " 字）…\n" + tail


def _kill(proc: asyncio.subprocess.Process) -> None:
    """整棵进程树一起收：CLI 是 node 脚本，会 fork 一堆子进程，只杀父等于没杀。"""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def chat(
    messages: list[dict],
    *,
    engine: str = "codebuddy",
    model: str = "",
    timeout: float = 180,
    max_chars: int = 1200,
    tools_hint: str = "",
    effort: str = "",
) -> str:
    """把对话交给 CLI，要一段能直接发进 QQ 的正文回来。

    失败一律抛 CliChatError（带 kind），上层照实记账 —— 这里绝不返回
    「（备用通道也挂了）」这种占位文本，那会被当成机器人说的话发出去。
    """
    spec = _ENGINES.get(engine)
    if spec is None:
        raise CliChatError("missing", "没有 " + engine + " 这个引擎，可选：" + "、".join(_ENGINES))
    exe = pick_exe(spec["exes"])
    if not exe:
        raise CliChatError("missing", "本机没有 " + spec["label"] + " CLI，这条备用通道用不了")

    system, prompt = render(messages, tools_hint=tools_hint)
    cmd = [exe, *spec["flags"]]
    if model:
        cmd += ["--model", model]
    cmd += effort_flags(engine, effort)
    cmd += ["--system-prompt", system, prompt]

    started = time.time()
    async with _gate():
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=_workdir(),
                stdin=asyncio.subprocess.DEVNULL,   # 非交互：等 stdin 会一直挂到超时
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,             # 独立进程组，超时好整棵树收掉
                env=_child_env(),                   # 登录态/keyring/D-Bus 都在环境里，但会话变量要剔掉
            )
        except OSError as exc:
            raise CliChatError("failed", "启动 " + spec["label"] + " 失败：" + str(exc)) from exc
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            _kill(proc)
            raise CliChatError(
                "timeout", spec["label"] + " 跑了 " + str(int(timeout)) + "s 还没回话，已经掐了"
            ) from None
        except asyncio.CancelledError:
            _kill(proc)
            raise

    raw = (out_b or b"").decode("utf-8", "replace")
    err = (err_b or b"").decode("utf-8", "replace")
    merged = raw + ("\n" + err if err.strip() else "")

    # 先认限流：CLI 被打光时可能**照样退出 0**，正文还像模像样地说「额度用完」
    if _QUOTA_TEXT.search(merged):
        raise CliChatError("quota", spec["label"] + " 这会儿也被限流/额度用完了")
    body = clean(raw, max_chars)
    if not body:
        detail = clean(err, 200) or ("退出码 " + str(proc.returncode))
        raise CliChatError("empty", spec["label"] + " 没给出内容（" + detail + "）")
    log.info("备用通道 %s 回话了：%.0fs / %d 字", spec["label"], time.time() - started, len(body))
    return body

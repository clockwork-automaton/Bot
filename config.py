"""启动配置：`.env` 加载、config.json 读取与热更新 mtime、人格文件加载。

从 bot.py 抽出的第一块（设计文档 §6.2 缝 1）。**纯搬迁，不改逻辑**：
`load_config` / `_load_dotenv` / `_config_mtime` / `load_persona` / `read_persona_raw`
以及路径常量 `BASE_DIR` / `CONFIG_PATH` 原样搬来，`bot.py` 顶部再导出同名符号。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger("selfbot")

BASE_DIR = Path(__file__).parent
CONFIG_PATH = BASE_DIR / (os.getenv("BOT_CONFIG", "config.json"))


def _load_dotenv() -> None:
    """加载同目录 .env 里的 KEY=VALUE（不覆盖已有环境变量）。

    这样无论 `./run.sh`（先 source .env）还是直接 `python bot.py` 都能读到 key，
    config.json 里就不用再写明文密钥。
    """
    env_file = BASE_DIR / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if k and k not in os.environ:
            os.environ[k] = v


def _config_mtime() -> float:
    """config.json 的修改时间，用来判断要不要热更新。"""
    try:
        return CONFIG_PATH.stat().st_mtime
    except OSError:
        return 0.0


def load_config() -> dict[str, Any]:
    _load_dotenv()
    if not CONFIG_PATH.exists():
        sys.exit(f"找不到配置文件 {CONFIG_PATH}，请先 cp config.example.json config.json")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    # API Key 优先从环境变量取，免得写进文件被误传
    env_key = os.getenv("LLM_API_KEY")
    if env_key:
        cfg.setdefault("llm", {})["api_key"] = env_key
    if not cfg.get("llm", {}).get("api_key"):
        sys.exit("请在 config.json 的 llm.api_key 或环境变量 LLM_API_KEY 里填入大模型密钥")
    return cfg


def _prompt_text(fp: Path) -> str:
    """读一份提示词文件的正文：剥掉 `>` 开头的备注行。

    那些行是写给**人**看的（用途说明、挂载位置、怎么改），发给模型只会污染提示词。
    人格和世界背景共用这一份剥法 —— 两处各写一遍，迟早一处漏剥、一处多剥。
    """
    text = fp.read_text(encoding="utf-8").strip()
    kept = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(kept).strip()


def load_persona(cfg: dict[str, Any]) -> str:
    """人格提示词：可以内联写在 config.json，也可以外置到 personas/*.md。

    长提示词塞进 JSON 里会挤成一坨没法读也没法改，所以支持把文件摘录出来。
    persona.file 优先级高于 persona.system_prompt。
    """
    persona = cfg.get("persona") or {}
    inline = (persona.get("system_prompt") or "").strip()
    path = persona.get("file")

    if not path:
        if not inline:
            sys.exit("persona.system_prompt 和 persona.file 至少要填一个")
        return inline

    fp = Path(path)
    if not fp.is_absolute():
        fp = BASE_DIR / fp
    if not fp.exists():
        sys.exit(f"找不到人格文件：{fp}")
    # 允许在人格文件开头写备忘说明（> 开头的行），这些不能发给模型，会污染提示词
    text = _prompt_text(fp)
    if not text:
        sys.exit(f"人格文件是空的（或只剩 > 备注行）：{fp}")
    log.info("已载入人格文件 %s（%d 字）", fp.name, len(text))
    return text


def load_world(cfg: dict[str, Any]) -> str:
    """世界背景（虚构声明）：**独立于人格文件**，几个人设共用同一份。

    为什么不塞进每份 personas/*.md：
    ① 四个人设要的是同一套世界观，抄四份必然漂移（改一处漏三处）；
    ② 它挂在 L1 人设之后、且人格自适应切换时**不被替换** —— 换的是性格，不是世界。

    两种失败分得开：`persona.world_file` 显式写了但文件不在 = 配置错，直接退出
    （否则表现为"世界观悄悄没了"，谁也不知道为什么模型开始把虚构当真）；
    没配就走默认路径，默认文件不在只 warning —— 那是可选层，缺了不该让 bot 起不来。
    """
    persona = cfg.get("persona") or {}
    explicit = persona.get("world_file")
    fp = Path(explicit or "personas/world.md")
    if not fp.is_absolute():
        fp = BASE_DIR / fp
    if not fp.exists():
        if explicit:
            sys.exit(f"找不到世界背景文件：{fp}")
        log.warning("没有世界背景文件 %s —— 这一轮起模型不会被告知「世界是虚构的」", fp)
        return ""
    text = _prompt_text(fp)
    if not text:
        log.warning("世界背景文件是空的（只剩备注行）：%s", fp)
        return ""
    log.info("已载入世界背景 %s（%d 字）", fp.name, len(text))
    return text



def read_persona_raw(cfg: dict[str, Any]) -> str:
    """读人格文件**原文**（含 `>` 备注行）。

    触发词可以写在人格文件里（`> trigger-words: 白饭, 摸鱼`），而这行是备注行、
    会被 load_persona 剥掉 —— 所以判断触发词时要单独读一遍原文。
    内联人格（persona.system_prompt）没地方写备注，返回空串即可。
    """
    persona = cfg.get("persona") or {}
    path = persona.get("file")
    if not path:
        return ""
    fp = Path(path)
    if not fp.is_absolute():
        fp = BASE_DIR / fp
    if not fp.exists():
        return ""
    try:
        return fp.read_text(encoding="utf-8")
    except OSError:
        return ""


def owner_groups(cfg: dict[str, Any] | None, section: str = "") -> set[str]:
    """返回等同主人私聊权限的授权群号集合（全局 owner_groups ∪ 插件 section.allowed_groups）。"""
    if not isinstance(cfg, dict):
        return set()
    groups: set[str] = set()
    sec = cfg.get(section) if section and isinstance(cfg.get(section), dict) else None
    for raw in (cfg.get("owner_groups"), sec.get("allowed_groups") if sec else None):
        if isinstance(raw, (list, tuple, set)):
            groups.update(str(g).strip() for g in raw if str(g).strip())
    return groups


def is_owner_session(
    cfg: dict[str, Any] | None,
    session: str,
    owner: str = "",
    section: str = "",
) -> bool:
    """判断会话 key（p<QQ> / g<群号>）是否具备主人私聊级权限。"""
    sess = str(session or "").strip()
    if not sess:
        return False
    own = str(owner or "").strip()
    if own and sess == f"p{own}":
        return True
    return sess in {f"g{g}" for g in owner_groups(cfg, section)}


def is_owner_event(
    cfg: dict[str, Any] | None,
    event: dict[str, Any] | None,
    owner: str = "",
    section: str = "",
) -> bool:
    """判断 OneBot 消息事件是否具备主人私聊级权限（主人私聊 或 授权群内任意成员）。"""
    ev = event or {}
    mtype = str(ev.get("message_type") or "")
    own = str(owner or "").strip()
    if mtype == "group" or ev.get("group_id") is not None:
        return str(ev.get("group_id") or "").strip() in owner_groups(cfg, section)
    if mtype == "private" or not mtype:
        return bool(own and str(ev.get("user_id") or "") == own)
    return False


def is_owner_actor(
    cfg: dict[str, Any] | None,
    event: dict[str, Any] | None,
    owner: str = "",
    section: str = "",
) -> bool:
    """判断消息发起人是否为主人（任意会话）或来自授权群（owner_groups）。"""
    own = str(owner or "").strip()
    if own and str((event or {}).get("user_id") or "") == own:
        return True
    return is_owner_event(cfg, event, own, section)

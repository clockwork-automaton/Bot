"""
自己实现的 QQ 账号「AI 接管」程序。

分工：
  协议端  —— 只负责登录 QQ，把收发到的消息按 OneBot v11 协议吐出来（可以理解为 QQ 网卡）。
             现用 SnowLuma，早期是 NapCat，两者走同一个反向 WS 接入，本文件无感。
  本文件  —— **入口 + 兼容再导出层**：读配置、起 SelfBot、跑反向 WS 常驻。

用法：
  1. 先把协议端跑起来并扫码登录你的小号
  2. cp config.example.json config.json，填好 llm.api_key 和 persona
  3. pip install -r requirements.txt && python bot.py
  4. 协议端控制台 -> 网络配置 -> 新建「WebSocket 客户端」-> ws://<本机IP>:<listen.port><listen.path>
     看到日志「OneBot 已连接」即打通

⚠️ 非官方协议实现不在 QQ 平台支持范围内，有风控封号风险，请用不重要的小号，别用主号。

---- 模块分工（设计文档 §6 的模块缝，bot.py 已退化为薄入口） ----
  config.py     启动配置（.env / config.json / 人格文件加载）
  history.py    会话上下文存储（history.db）
  onebot.py     OneBot 协议端 + 消息解析 + 图片编解码
  emoji.py      表情库（EmojiStore）与识图分类器
  llm.py        大模型调用、文本清洗、发送/调用节流
  subagent.py   慢查询子代理（后台工具循环，跑完把结果交回主对话）
  bot_core.py   SelfBot 主逻辑

下面把各模块的公开与半公开符号**再导出**：测试与脚本历来 `from bot import X` /
`import bot as B`（如 tests/test_emoji.py、scripts/migrate_emoji.py），必须继续可用。
"""

from __future__ import annotations

import asyncio
import datetime  # noqa: F401  re-export：tests/test_proactive.py 经 `bot.datetime` 打桩静默时段
import logging
import os
import random  # noqa: F401  re-export：tests/test_proactive.py 经 `bot.random` 打桩随机插话

from config import (
    BASE_DIR,
    CONFIG_PATH,
    _config_mtime,
    _load_dotenv,
    load_config,
    load_persona,
    read_persona_raw,
)
from history import History
from onebot import (
    IMG_MISS,
    IMG_SEG,
    MAX_FORWARD_DEPTH,
    MAX_FORWARD_NODES,
    MAX_QUOTE_DEPTH,
    SELF_IMG_SEG,
    SELF_VIDEO_SEG,
    VIDEO_MISS,
    VIDEO_SEG,
    VISION_MAX_SIDE,
    OneBot,
    _CANON_EXT,
    _IMAGE_MAGIC,
    _body_or_empty,
    _drop_extra_placeholders,
    _file_md5,
    _flatten_node,
    _guess_segments,
    _image_candidates,
    _report_task_error,
    _shrink_to_fit,
    _sniff_image,
    _is_animated,
    build_segments,
    detect_image_ext,
    encode_image,
    mark_self_media,
    parse_message,
    sender_name,
    sender_label,
    spawn,
    split_text,
    strip_trigger,
    tag_image_placeholders,
    tag_video_placeholders,
)
from emoji import (
    DEFAULT_CATEGORY_FOLDERS,
    EMOJI_CATEGORIES,
    EMOJI_OTHER,
    VISION_CLASSIFY_PROMPT,
    EmojiStore,
    classify_image,
    clean_emoji_name,
    parse_vision_classification,
)
from llm import (
    THINK_LEVELS,
    LlmThrottle,
    RateLimiter,
    _MODEL_BRANDS,
    _clip_line,
    _retry_after,
    _tool_fallback,
    add_thinking_knobs,
    ask_llm,
    clean_text,
    model_display_name,
    sanitize_messages,
)
from tools import TOOL_RE, ToolBox, parse_tool_args, wants_tools
from triggers import TriggerMatcher, parse_persona_triggers
from profiles import Profiles
from persona_router import (
    DEFAULT_SIGNALS,
    PersonaRouter,
    load_persona_specs,
    resolve_group_persona,
    resolve_persona,
)
from plugin_loader import PluginManager
from bot_core import OWNER_QQ, SelfBot, VideoTooBig, _ratio_rungs, parse_friend_judgment

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s  %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("selfbot")


def main() -> None:
    cfg = load_config()
    bot = SelfBot(cfg)
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        log.info("已退出")


if __name__ == "__main__":
    main()

"""表情库（EmojiStore）与识图分类器（图类型判定 + 命名）。

从 bot.py 抽出的第四块（设计文档 §6.2 缝 3）。**纯搬迁，不改逻辑**：

  - `class EmojiStore`                图片落 emojis/ 目录 + SQLite 元数据
  - `EMOJI_CATEGORIES` / `EMOJI_OTHER` 可发三分类；「其他」永不发、永不检索
  - `VISION_CLASSIFY_PROMPT`          分类器提示词（含美图硬边界）
  - `parse_vision_classification` / `classify_image` / `clean_emoji_name`
                                      一眼判定类型并命名，线上与迁移脚本同源

分类目录与隔离目录（「其他」口径，见设计文档 §3.2 / §8.2）
-----------------------------------------------------------
`emojis/` 下按分类落子目录：`表情包/`、`梗图/`、`美图/`（后者首次收藏美图时由
`EmojiStore.add` 惰性创建）。另有一个**隔离目录** `emojis/<other_dir>/`（默认
`_非表情包`），只用于一次性迁移脚本 `scripts/migrate_emoji.py` 存放被判「其他」的存量图。

运行期口径是**直接丢弃、绝不落盘**：分类器判「其他」（含一切裸体/露骨/性暗示内容，
以及对未成年人的性化画面）时，`SelfBot._collect_one` 直接 `return` —— 不入库、
不落 emojis/、不同步 QQ。迁移脚本对存量图**不删文件**，才需要隔离目录暂存。
两条路径都不给「其他」任何检索入口：`pick` / `names` / `names_by_category` 一律经
`_collectible_clause()` 过滤。

`bot.py` 顶部再导出以上同名符号（`tests/test_emoji.py` / `test_vision.py` 与
`scripts/migrate_emoji.py` 都 `from bot import ...`，必须继续可用）。
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import shutil
import sqlite3
import time
from pathlib import Path

import httpx

from config import BASE_DIR
from onebot import detect_image_ext, encode_image_async

log = logging.getLogger("selfbot")


# ---------------------------------------------------------------- 表情库


class EmojiStore:
    """表情库：图片落在 emojis/ 目录，元数据和「这张图出现过几次」记在 SQLite。

    为什么本地还要留一份：QQ 侧的自定义表情列表（fetch_custom_face）只返回一串 URL，
    换号、被清理、缓存过期就全没了。本地存一份最稳，也不依赖网络。

    **库里存的是「相对项目根」的路径**（`emojis/表情包/xxx.jpg`），不是绝对路径 ——
    绝对路径在项目搬家那天会集体失效，而失效的表现很坑：协议端 stat 不到文件就把
    **整条消息**退回来，用户端一条都收不到，日志里只有一行 ENOENT（真实发生过：
    2026-10-22 项目从 <old-project-dir> 挪到
    <project-dir>，28 条老表情全指空，95 次回复凭空消失）。
    `_repair_paths()` 会在启动时把老库的绝对路径就地迁回来。
    """

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS emojis (
        name      TEXT PRIMARY KEY,
        path      TEXT NOT NULL,
        image_key TEXT NOT NULL,
        source    TEXT NOT NULL,
        ts        REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS emoji_seen (
        image_key TEXT NOT NULL,
        session   TEXT NOT NULL,
        count     INTEGER NOT NULL DEFAULT 0,
        ts        REAL NOT NULL,
        PRIMARY KEY (image_key, session)
    );
    """

    def __init__(self, db_path: str, dir_name: str, category_folders: dict | None = None):
        self._db_path = BASE_DIR / db_path
        self._dir = BASE_DIR / dir_name
        self._dir.mkdir(parents=True, exist_ok=True)
        # 分类 -> 子目录名。没配就按默认（表情包/梗图），迁移脚本也用同一份映射。
        self._folders = dict(DEFAULT_CATEGORY_FOLDERS)
        if category_folders:
            self._folders.update({str(k): str(v) for k, v in category_folders.items()})
        conn = sqlite3.connect(self._db_path)
        try:
            conn.executescript(self._SCHEMA)
            # 老库就地升级：缺哪列补哪列（沿用 md5 的同款惰性 ALTER 写法）。
            for col in ("md5 TEXT", "category TEXT"):
                try:
                    conn.execute(f"ALTER TABLE emojis ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            conn.commit()
        finally:
            conn.close()
        self._repair_paths()

    # -------- 路径：库里一律相对项目根，用的时候才拼绝对 --------

    @staticmethod
    def _abs(rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else BASE_DIR / p

    @staticmethod
    def _store(path: Path) -> str:
        """落库用的写法：能在项目里就存相对路径，在项目外（如 /tmp）才存绝对。"""
        try:
            return str(path.relative_to(BASE_DIR))
        except ValueError:
            return str(path)

    def _rel_of(self, path: str) -> str | None:
        """把库里的一条 path 归成「相对项目根」；文件确实不存在就返回 None。

        三种情况分开处理：
        - 相对路径：拼上 BASE_DIR 看文件在不在。
        - 绝对路径且文件在：能归成相对就归（顺手把老库的绝对路径洗掉）。
        - 绝对路径但文件不在：**取 `emojis/` 之后那截在当前目录里找** —— 这是搬家的自愈，
          同名同分类的文件就是那张图，不用人工重收藏。
        """
        p = Path(path)
        if not p.is_absolute():
            return path if (BASE_DIR / p).exists() else None
        if p.exists():
            return self._store(p)
        marker = f"{self._dir.name}/"
        if marker in path:
            cand = self._dir / path.split(marker, 1)[1]
            if cand.exists():
                return self._store(cand)
        return None

    def _repair_paths(self) -> None:
        """启动时校正全库路径：绝对路径 → 相对路径，搬过家的按 `emojis/` 尾段自愈。

        只在有改动时 commit（空跑不写库）。找不到文件的**不改也不删** ——
        留给 pick() 判空并留一行日志，别在启动时替人决定"这张图没了"。
        """
        conn = sqlite3.connect(self._db_path)
        fixed = missing = 0
        try:
            rows = conn.execute("SELECT name, path FROM emojis").fetchall()
            for name, path in rows:
                rel = self._rel_of(str(path))
                if rel is None:
                    missing += 1
                    continue
                if rel != path:
                    conn.execute("UPDATE emojis SET path=? WHERE name=?", (rel, name))
                    fixed += 1
            if fixed:
                conn.commit()
        finally:
            conn.close()
        if fixed or missing:
            log.info("表情库路径校正：改写 %d 条、找不到文件 %d 条", fixed, missing)


    def folder_for(self, category: str) -> str:
        """分类对应的落盘子目录名；未知分类归到表情包那一档。"""
        return self._folders.get(category, self._folders.get("表情包", "表情包"))

    def mark_seen(self, image_key: str, session: str) -> int:
        """记一次「这张图在这个会话里又出现了」，返回累计次数。"""
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                """INSERT INTO emoji_seen(image_key, session, count, ts) VALUES (?,?,1,?)
                   ON CONFLICT(image_key, session) DO UPDATE SET count = count + 1, ts = excluded.ts""",
                (image_key, session, time.time()),
            )
            conn.commit()
            row = conn.execute(
                "SELECT count FROM emoji_seen WHERE image_key=? AND session=?", (image_key, session)
            ).fetchone()
        finally:
            conn.close()
        return int(row[0]) if row else 1

    def has(self, image_key: str) -> bool:
        conn = sqlite3.connect(self._db_path)
        try:
            return conn.execute("SELECT 1 FROM emojis WHERE image_key=?", (image_key,)).fetchone() is not None
        finally:
            conn.close()

    def has_md5(self, md5: str) -> bool:
        if not md5:
            return False
        conn = sqlite3.connect(self._db_path)
        try:
            r = conn.execute("SELECT 1 FROM emojis WHERE md5=?", (md5,)).fetchone()
            return r is not None
        finally:
            conn.close()

    def add(self, name: str, src_path: str, image_key: str, source: str,
            md5: str = "", category: str = "表情包") -> str:
        """把图片复制进表情库并登记。名字撞了自动加序号，别覆盖前人收藏的。

        文件落到 `emojis/<分类>/` 子目录；扩展名按**真实图片格式**给（不信任源后缀，
        否则就会出现把 GIF 存成 `.jpg` 那种发不出去的情况）。
        """
        ext = detect_image_ext(src_path) or Path(src_path).suffix or ".png"
        sub = self._dir / self.folder_for(category)
        sub.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path)
        try:
            final, n = name, 2
            while conn.execute("SELECT 1 FROM emojis WHERE name=?", (final,)).fetchone():
                final = f"{name}{n}"
                n += 1
            dest = sub / (re.sub(r"[^\w-]", "_", final) + ext)
            shutil.copyfile(src_path, dest)
            conn.execute(
                "INSERT INTO emojis(name, path, image_key, source, ts, md5, category) VALUES (?,?,?,?,?,?,?)",
                (final, self._store(dest), image_key, source, time.time(), md5 or "", category or "表情包"),
            )
            conn.commit()
        finally:
            conn.close()
        return final

    @staticmethod
    def _collectible_clause() -> tuple[str, tuple[str, ...]]:
        """可发分类的 SQL 条件 + 参数。老行（category 为空）按「表情包」算。

        「其他」**不在**可发集合里 —— 它装着被拒的文档/截图，也可能装着被判露骨的图，
        两条检索路径（pick / names）都靠这个条件把「其他」挡在门外。
        """
        ph = ",".join("?" for _ in EMOJI_CATEGORIES)
        return f"(category IS NULL OR category='' OR category IN ({ph}))", tuple(EMOJI_CATEGORIES)

    def pick(self, name: str) -> str | None:
        """按名字找表情，返回**可直接发给协议端的绝对路径**；拿不到就 None。

        找不到就退一步做包含匹配 —— 模型不会每次都把名字写全。
        **只认可发的三类**：「其他」即便名字意外泄漏，也取不到路径，发不出去。

        文件不在时返回 None（而不是把死路径返回出去）：协议端 stat 失败会把整条消息
        连文字一起退回，用户端就表现为"它说回复了但我没收到"。少一张图远好过丢一句话。
        """
        where, args = self._collectible_clause()
        conn = sqlite3.connect(self._db_path)
        try:
            row = conn.execute(
                f"SELECT path FROM emojis WHERE {where} AND name=?", (*args, name)
            ).fetchone()
            if row is None:
                row = conn.execute(
                    f"SELECT path FROM emojis WHERE {where} AND name LIKE ?", (*args, f"%{name}%")
                ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        rel = self._rel_of(str(row[0]))
        if rel is None:
            # 不静默：图确实被删了/搬走了，这一条要能查得到，否则又变成"发不出去但没人知道"
            log.warning("表情「%s」的文件不在了（%s），这次不发这张", name, row[0])
            return None
        return str(self._abs(rel))

    def names(self, limit: int = 40) -> list[str]:
        """可发分类的名字（新到旧）。「其他」不算 —— 免得泄进主动搭话的提示词里。"""
        where, args = self._collectible_clause()
        conn = sqlite3.connect(self._db_path)
        try:
            rows = conn.execute(
                f"SELECT name FROM emojis WHERE {where} ORDER BY ts DESC LIMIT ?", (*args, limit)
            ).fetchall()
        finally:
            conn.close()
        return [r[0] for r in rows]

    def names_by_category(self, limit: int = 60) -> dict[str, list[str]]:
        """按分类分组返回名字，给 system prompt 用（模型据此回应「来个梗图」）。

        只收「表情包 / 梗图 / 美图」三类 —— `其他` 是不该发的东西，压根不告诉模型。
        老库 category 为空的行按「表情包」算（迁移前的存量）。
        """
        where, args = self._collectible_clause()
        conn = sqlite3.connect(self._db_path)
        try:
            rows = conn.execute(
                f"SELECT name, category FROM emojis WHERE {where} ORDER BY ts DESC LIMIT ?",
                (*args, limit),
            ).fetchall()
        finally:
            conn.close()
        grouped: dict[str, list[str]] = {}
        for name, cat in rows:
            key = cat if cat in EMOJI_CATEGORIES else "表情包"
            grouped.setdefault(key, []).append(name)
        return grouped

    def collected_today(self) -> int:
        """今天已收藏几个 —— 用来限频。add_custom_face 走的是腾讯非官方接口，别猛调。"""
        midnight = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        conn = sqlite3.connect(self._db_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM emojis WHERE ts>=?", (midnight,)).fetchone()[0])
        finally:
            conn.close()


def clean_emoji_name(raw: str) -> str:
    """把模型口是心非的回答收拾成一个干净的名字。

    实测它会回「命名：摸鱼。」『"摸鱼"』这类带包装的版本，直接拿去当库里的 key
    会让模型下次写 [emoji:命名：摸鱼。] 然后对不上，所以必须扒干净。
    """
    s = (raw or "").strip()
    if not s:
        return ""
    s = s.splitlines()[0]
    s = re.sub(r"^(命名|名字|表情名|名称|name)\s*[:：]?\s*", "", s, flags=re.I)
    s = s.strip("\"'「」『』《》<>()（）【】[].。、,，!！?？ \t")
    s = re.sub(r"[^\w]", "", s)  # 只留中英文数字，表情符号当不了名字
    return s[:12]


# ---------------------------------------------------------------- 表情分类（识图）

# 值得收藏的三类；其余一律归 "其他"（不收藏）。**没有 R18/色图这一档** ——
# 任何露骨内容都归 "其他" 被拒，绝不入库、绝不检索。
EMOJI_CATEGORIES = ("表情包", "梗图", "美图")
EMOJI_OTHER = "其他"
# 分类 -> 子目录名。可被 config 的 emoji.category_folders 覆盖。
DEFAULT_CATEGORY_FOLDERS = {"表情包": "表情包", "梗图": "梗图", "美图": "美图"}

# 分类器提示词。**关键**：只按整体观感判断，绝不因为「配字多 / 是真人照片 / 是动图」
# 就否掉 —— 实测这些恰恰是表情包的常见形态（退市数据是动图、梁文锋喂饭是真人照片，
# 两张都是合格的表情包）。旧提示词只让模型起名、从不判定它是不是表情，于是文档截图、
# 新闻截图、头像全被起了个像模像样的名字收进库，这是「收了一堆不是表情的东西」的根。
#
# 「美图」的硬边界：只收**非露骨**的图（cosplay / 写真 / 美女·人物美图）。裸体、
# 色情/性暗示、或涉及未成年人的性化画面一律判 "其他" 拒收 —— 拿不准就判 "其他"。
VISION_CLASSIFY_PROMPT = (
    "你是图片分类器。看图，只做一件事：判断这张图属于下面哪一类。\n\n"
    "【从整体观感判断】不要拿下面这些当排除理由 —— 它们都不是否定的依据：\n"
    "- 图上配字很多（表情包经常一大段字）；\n"
    "- 是真人照片（表情包常常就是某个人的截图配字）；\n"
    "- 是多帧动图 / GIF；\n"
    "- 尺寸大或小。\n\n"
    "四个类别，选一个：\n"
    '- "表情包"：反应类表情 / 情绪套图（含动图）—— 用来表达态度、情绪、吐槽的图。\n'
    '- "梗图"：meme / 网络梗图 —— 靠一个梗、一张图抖机灵的图。\n'
    '- "美图"：**非露骨**的好看人像图 —— cosplay、写真、美女 / 人物美图这类，'
    "当「好看的图」收藏、而**不是**当反应表情用的照片。只收穿着正常、非露骨的。\n"
    '- "其他"：上面三类都不是的，包括：长文字/文档截图、新闻截图、聊天/对话记录截图、'
    "头像、普通的信息类照片（拍个东西给你看的那种）。\n\n"
    "【美图的硬边界 —— 必须遵守】只要图里出现裸体、露骨的色情/性暗示内容，"
    "或对未成年人的性化画面，**一律判 \"其他\"**，绝不算美图。拿不准、犹豫的，判 \"其他\"。\n\n"
    "输出要求：\n"
    '1. 若 category 是 "其他"，name 必须是空字符串 ""。\n'
    '2. 若 category 是 "表情包"、"梗图" 或 "美图"，name 给 2-8 个字的中文名字，描述'
    "**画面里实际有什么**（谁、在干什么、什么表情/什么打扮），让人不看图也能想出画面"
    "（例如：鲸鱼娘趴地生气、猫猫端枪、梁文锋端菜、红发少女举剑）。图里出现具体人物就用"
    "具体称呼（认识的名人直呼其名，比如梁文锋），别写「一个男的」。图上印的字只有跟画面"
    "内容一致时才适合当名字（配字「换这个」「哈哈哈」这种不能用）。禁止纯情绪词"
    "（如：无语、开心）。\n"
    '3. 只输出一行 JSON，不要解释、不要代码块，例如：\n'
    '{"category":"表情包","name":"猫猫端枪"}'
)


def parse_vision_classification(content: str) -> tuple[str, str]:
    """把分类器返回的文本解析成 (category, name)。

    模型可能把 JSON 包在 ```json 代码块里，也可能先念叨两句再给 JSON，
    所以先直接试解析，失败就用正则把 category / name 两个字段抠出来。
    category 只认「表情包 / 梗图 / 美图 / 其他」；认不出就返回 ("", "")，
    上层按「AI 没确认、不收」处理。
    """
    raw = (content or "").strip()
    if not raw:
        return "", ""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.S).strip()
    cat = name = ""
    for candidate in (cleaned, raw):
        try:
            obj = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            cat = str(obj.get("category") or "").strip()
            name = str(obj.get("name") or "").strip()
            break
    if not cat:
        m = re.search(r'"category"\s*:\s*"([^"]*)"', cleaned)
        cat = m.group(1).strip() if m else ""
    if not name:
        m = re.search(r'"name"\s*:\s*"([^"]*)"', cleaned)
        name = m.group(1).strip() if m else ""

    # 轻量归一：模型偶尔写「表情」「梗」「美图/写真」这类简称，别因此丢图。
    if cat in EMOJI_CATEGORIES or cat == EMOJI_OTHER:
        pass
    elif "表情" in cat:
        cat = "表情包"
    elif "梗" in cat:
        cat = "梗图"
    elif any(k in cat.lower() for k in ("美图", "美女", "写真", "cos", "人像", "美照")):
        cat = "美图"
    elif "其他" in cat or "其它" in cat:
        cat = EMOJI_OTHER
    else:
        return "", ""

    if cat == EMOJI_OTHER:
        return EMOJI_OTHER, ""
    name = clean_emoji_name(name)
    return cat, name


async def classify_image(http, llm: dict, vision_cfg: dict, path: str) -> tuple[str, str]:
    """看一眼图，返回 (category, name)。拿不到结果返回 ("", "")，调用方据此不保存。

    抽成模块级函数是为了让迁移脚本能直接复用同一套提示词与解析 —— 脚本和线上
    走完全一样的判定，不会出现「线上收、迁移又挪走」的分裂。
    """
    uri = await encode_image_async(path, int(vision_cfg.get("max_bytes", 1_500_000)))
    if not uri:
        return "", ""

    base_url = str(llm.get("base_url", ""))
    # 分类是「看一眼就下结论」的活，**必须关思考**：开着思考时这个模型会把
    # max_tokens 全烧在推理里（实测 finish_reason=length、content 为空），
    # 结果就是「明明是表情包却因为没吐出答案而不入库」。
    # 方言按端点区分，和 SelfBot._add_thinking_knobs 保持一致。
    ark = "volces.com" in base_url or "ark" in base_url
    off_knobs = {"thinking": {"type": "disabled"}} if ark else {"reasoning_effort": "minimal"}

    async def _post(extra: dict) -> str:
        body = {
            "model": llm["model"],
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": VISION_CLASSIFY_PROMPT},
                    {"type": "image_url", "image_url": {"url": uri}},
                ],
            }],
            "temperature": 0.2,
            "max_tokens": int(vision_cfg.get("max_tokens", 900)),
            **extra,
        }
        resp = await http.post(
            f"{base_url.rstrip('/')}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {llm['api_key']}"},
        )
        resp.raise_for_status()
        return (resp.json()["choices"][0]["message"].get("content") or "").strip()

    try:
        try:
            content = await _post(off_knobs)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 400:
                raise
            # 端点不认这个方言（400）就退回不带开关再问一次，别整张图丢掉
            log.info("分类端点不认关思考参数（400），去掉后重试")
            content = await _post({})
    except Exception as exc:
        log.warning("图片分类失败（调用异常），这张不入库：%s", exc)
        return "", ""
    cat, name = parse_vision_classification(content)
    if not cat:
        log.warning("分类器没给出可用类别（原文 %r），这张不入库", content[:120])
    return cat, name

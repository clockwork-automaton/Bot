"""会话上下文存储（history.db）：最近若干轮对话 + 滚动摘要 + 事实库 + 按需回忆。

几层东西，各管一件事（2026-10-23 重写检索部分，原因见 `recall` 的 docstring；
2026-10-28 给 turns 加了 importance/last_access：召回按相关度×时近×重要度排序，
命中过的记一笔复习账，重要事实在 30 天清理时另有豁免）：

1. `turns`：原文。窗口内（最近 `max_turns*2` 条）每轮都背；窗口外的留着给检索，
   按「每会话 800 条 / 30 天」清理。
2. `summaries`：窗口外压成的摘要，规则式、零 token。
3. `msg_index`：**每条消息的 id → 内容**。引用被撤回/协议端不认 `get_msg` 时，
   靠它在本地把「他引用的那句话」找回来，而不是让模型对着一个 id 瞎猜。
4. `facts`：工具查到的数据，按需取。
"""

from __future__ import annotations

import re
import sqlite3
import time

from config import BASE_DIR

_SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    session TEXT NOT NULL,
    role    TEXT NOT NULL,
    content TEXT NOT NULL,
    ts      REAL NOT NULL,
    importance  REAL NOT NULL DEFAULT 1,
    last_access REAL NOT NULL DEFAULT 0,
    privacy     TEXT NOT NULL DEFAULT 'public'
);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session, ts);
CREATE TABLE IF NOT EXISTS summaries (
    session TEXT PRIMARY KEY,
    summary TEXT NOT NULL,
    ts      REAL NOT NULL,
    last_ts REAL NOT NULL DEFAULT 0,
    privacy TEXT NOT NULL DEFAULT 'public'
);
CREATE TABLE IF NOT EXISTS facts (
    session TEXT NOT NULL,
    key     TEXT NOT NULL,
    value   TEXT NOT NULL,
    ts      REAL NOT NULL,
    privacy TEXT NOT NULL DEFAULT 'public',
    PRIMARY KEY (session, key)
);
CREATE INDEX IF NOT EXISTS idx_facts_session ON facts(session, ts);
CREATE TABLE IF NOT EXISTS msg_index (
    msg_id  TEXT PRIMARY KEY,
    session TEXT NOT NULL,
    role    TEXT NOT NULL,
    content TEXT NOT NULL,
    ts      REAL NOT NULL,
    privacy TEXT NOT NULL DEFAULT 'public'
);
CREATE INDEX IF NOT EXISTS idx_msg_ts ON msg_index(ts);
"""

# 回忆时不参与打分的词：中文 2-gram 里这些几乎每句都有，命中它们等于没命中
_STOP_BIGRAMS = {
    "我们", "你们", "他们", "这个", "那个", "什么", "怎么", "为什", "可以", "就是",
    "没有", "不是", "还是", "这么", "那么", "一个", "一下", "真的", "知道", "觉得",
    "现在", "刚才", "然后", "但是", "所以", "因为", "如果", "已经", "还是", "这样",
}
_STOP_WORDS = {"the", "and", "for", "you", "are", "was", "this", "that", "with", "have"}

# 重要度：规则打分，零 token。数字/承诺/文件/持仓这类「说错了就是错」的信息加权，
# 闲聊保持 1。它只影响召回排序和清理豁免，不改聊天内容。
_IMPORTANCE_CAP = 10.0
_IMPORTANT_THRESHOLD = 8.0   # 达到这个分数的旧消息，清理时最多再保护 100 条
_IMPORTANT_KEEP = 100
_NUM_RE = re.compile(r"[0-9０-９]|[一二三四五六七八九十百千万两]+[点时号年月日]")
_COMMIT_RE = re.compile(r"说好|答应|记得|提醒|叫我|喊我|明天|后天|下周|几点|起床|生日|名字")
_FILE_RE = re.compile(r"[A-Za-z0-9_./-]+\.(?:py|js|ts|json|md|sh|db|log|ya?ml)|/[\w./-]{3,}")
_TRADE_RE = re.compile(r"持仓|仓位|买入|卖出|加仓|减仓|成本|止损|止盈|盈亏|模拟盘")

# 隐私分级：public < acquaintance < owner_private。max_privacy 是「最多能看到哪一级」，
# owner_private 仅限主人私聊/授权群，公共群和陌生人只能看到 public。
_PRIVACY_RANK = {"public": 0, "acquaintance": 1, "owner_private": 2}
_PRIVACY_LEVELS = ("public", "acquaintance", "owner_private")


def _privacy_of(value: str | None) -> str:
    """把任意输入规整到三档之一；未知值一律按最严的 public 处理。"""
    return str(value or "public") if value in _PRIVACY_RANK else "public"


def _privacy_clause(max_privacy: str) -> tuple[str, tuple]:
    """生成 SQL 的隐私过滤片段：`public` / `acquaintance` 硬过滤，owner_private 全放行。

    空串（不过滤）只留给内部调用；对外 max_privacy 默认 owner_private，
    所以「忘了传」也不会把主人的私密记忆漏给Public群。
    """
    level = _privacy_of(max_privacy)
    if level == "public":
        return " AND privacy = 'public'", ()
    if level == "acquaintance":
        return " AND privacy IN ('public', 'acquaintance')", ()
    return "", ()


def importance_of(text: str) -> float:
    """一条消息值不值得长期记住：1（闲聊）~ 10（关键事实）。"""
    t = str(text or "")
    score = 1.0
    if _NUM_RE.search(t):
        score += 3
    if _COMMIT_RE.search(t):
        score += 2
    if _FILE_RE.search(t):
        score += 2
    if _TRADE_RE.search(t):
        score += 2
    return min(_IMPORTANCE_CAP, score)


def _freshness(ts: float, now: float, tau_days: float) -> float:
    """0.5^(天数/tau)：默认 7 天半衰。"""
    tau = max(0.5, float(tau_days or 7.0))
    return 0.5 ** (max(0.0, now - float(ts)) / (tau * 86400.0))


def keywords(text: str, limit: int = 8) -> list[str]:
    """把一句话切成「能拿去搜旧消息」的关键词。

    中文没有空格，正经做法是分词器；这里不引依赖，用**连续汉字的 2-gram**：
    「上周那个配置改了吗」→ 上周/周那/那个/个配/配置/置改/改了/了吗。
    2-gram 会有噪音（「周那」这种），但检索是在**自己会话的几百条消息**里跑，
    噪音只会让多几条不相关的浮上来，再由打分排序压回去 —— 比引入分词器划算。

    英文/数字按整词（`snowluma`、`600000` 这类必须整词才算命中）。
    """
    out: list[str] = []
    for tok in re.findall(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]+", text or ""):
        if re.match(r"[A-Za-z0-9_]", tok):
            low = tok.lower()
            if low not in _STOP_WORDS:
                out.append(low)
            continue
        if len(tok) == 1:
            continue
        for i in range(len(tok) - 1):
            bg = tok[i:i + 2]
            if bg not in _STOP_BIGRAMS:
                out.append(bg)
    seen: set[str] = set()
    uniq = [k for k in out if not (k in seen or seen.add(k))]
    return uniq[:limit]



class History:
    """按会话保存最近若干轮对话，SQLite 持久化，重启不丢。"""

    def __init__(self, db_path: str, max_turns: int, cfg: dict | None = None):
        cfg = cfg or {}
        self.max_turns = max_turns
        # 这三个原来写死在代码里，调一次要改源码 + 重启。现在放进 context 段可配，
        # 但注意 History 只在启动时构造一次（热更新不重建它），改完仍要重启才生效。
        self.summary_max_chars = int(cfg.get("summary_max_chars", 600) or 600)
        # 存进历史的 assistant 回答截断：下一轮模型要背的是「聊过什么」，
        # 不是上一轮的逐字稿。用户看到的是全文，截断只影响上下文体积。
        # 200 字对"上次那个方案"这种指代偏紧，抬到 300；再长就该靠 recall 检索而不是
        # 靠在窗口里逐字背着。
        self.assistant_max_chars = int(cfg.get("assistant_max_chars", 300) or 300)
        # 摘要里每条留多少字：80 字经常把「改的是哪个文件/哪个数」这种关键信息削掉，
        # 摘要就变成了"聊过但不知道聊了啥"，等于白占 token。
        self.summary_line_chars = int(cfg.get("summary_line_chars", 120) or 120)
        # 事实库过期时间：行情数据过了一天就没参考价值，留着只会撑大 digest
        self.fact_ttl = float(cfg.get("fact_ttl", 86400.0) or 86400.0)
        self._db_path = BASE_DIR / db_path
        self._init_db()

    def _init_db(self) -> None:
        conn = sqlite3.connect(self._db_path)
        try:
            conn.executescript(_SCHEMA)
            # 老库就地升级：summaries.last_ts 是 2026-10-23 加的水位列
            # （摘要改成增量拼接，见 _summarize）。缺了就补，不重建表。
            try:
                conn.execute("ALTER TABLE summaries ADD COLUMN last_ts REAL NOT NULL DEFAULT 0")
                # 老行（ts>0 但 last_ts=0）是旧逻辑写的，内容已经涵盖到当时的窗口边缘；
                # 把水位补成 ts，免得升级后第一轮把整个历史再拼一遍（摘要会重复）。
                conn.execute("UPDATE summaries SET last_ts = ts WHERE last_ts = 0 AND ts > 0")
            except sqlite3.OperationalError:
                pass
            # turns 的两列（2026-10-28 加）：老库就地补列并按规则回填重要度；
            # 新库建表时就带了，ALTER 会失败、不会重复回填。
            added = False
            for ddl in (
                "ALTER TABLE turns ADD COLUMN importance REAL NOT NULL DEFAULT 1",
                "ALTER TABLE turns ADD COLUMN last_access REAL NOT NULL DEFAULT 0",
            ):
                try:
                    conn.execute(ddl)
                    added = True
                except sqlite3.OperationalError:
                    pass
            if added:
                rows = conn.execute("SELECT rowid, content FROM turns").fetchall()
                conn.executemany(
                    "UPDATE turns SET importance = ? WHERE rowid = ?",
                    [(importance_of(c), rid) for rid, c in rows],
                )
            # 三档隐私（统一记忆用）：消息表 + 摘要/记忆表惰性补列；老库已有列时 ALTER 会
            # 抛 duplicate column，捕获后跳过。DEFAULT 'public' 让所有老行自动变成公开，
            # 老调用方不传 privacy 也保持原样。
            for table in ("turns", "summaries", "facts", "msg_index"):
                try:
                    conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN privacy TEXT NOT NULL DEFAULT 'public'"
                    )
                except sqlite3.OperationalError:
                    pass
            conn.commit()
        finally:
            conn.close()

    def recent(self, session: str) -> list[dict[str, str]]:
        """窗口内的原文 + 窗口外压成的摘要（若有）。

        摘要以一条独立 system 消息放在最前：模型能知道「之前聊过什么」，
        但原文已经压掉了，不用每轮都为几个月前的闲聊付 token。
        """
        out: list[dict[str, str]] = []
        conn = sqlite3.connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT summary FROM summaries WHERE session = ?", (session,)
            ).fetchone()
            if row and row[0]:
                out.append({"role": "system", "content": f"（更早对话的摘要，供参考：{row[0]}）"})
            rows = conn.execute(
                "SELECT role, content FROM turns WHERE session = ? ORDER BY ts DESC, rowid DESC LIMIT ?",
                (session, self.max_turns * 2),
            ).fetchall()
        finally:
            conn.close()
        # 注意：历史消息**不要**拼时间戳前缀。实测模型会把 [HH:MM] 当成聊天风格模仿，
        # 回复开头输出一串垃圾时间戳，还把方括号占位符当成「看不懂的框框」，
        # 表现得像「看不到引用内容」。时间感知由 system prompt 里的当前时间负责。
        out += [{"role": r, "content": c} for r, c in reversed(rows)]
        return out

    def recall(self, session: str, query: str, *, skip_recent: int = 16,
               limit: int = 4, max_chars: int = 140,
               tau_days: float = 7.0, now: float | None = None,
               include_private: bool = False,
               max_privacy: str = "owner_private") -> list[dict[str, str]]:
        """按当前这句话，从**窗口外的旧消息**里捞几条相关的回来。

        为什么需要：`recent()` 只给最近 N 条，用户说「那个配置」「刚才说的那个」时，
        指的东西可能在三小时前 —— 窗口里没有，模型只剩当前这一句可看，于是答偏
        （用户看到的就是"它没懂我在说什么"）。全量塞进来又会膨胀，所以折中是**按需检索**：
        拿这句话的关键词给旧消息打分，只把最相关的几条附上。

        检索范围：私聊只搜自己；群聊搜**整个群**（`g<群号>:%`）——
        群里别人说过的话也是上下文，只搜自己那一串等于把上下文砍掉一半。

        `skip_recent` 排除窗口内已有的条数（bot 传 `max_turns*2`），
        免得同一句话既在 recent 里又在 recall 里，白占两遍 token。

        打分 = 0.45×命中率 + 0.3×时近性 + 0.25×重要度：

        - 时近性用 `0.5^(天数/tau_days)`（默认 7 天半衰），同命中数时旧消息不再只靠
          「谁更短」排前面 —— 三个月前的短句会自然地让位给昨天的长一点的话。
        - 重要度是写入时按规则算的（数字/承诺/文件/持仓，1~10）：它让「说好八点二十
          叫她」这类旧事实，不会因为后面一句新闲聊就被挤出召回。
        - 相关性仍占近一半：一个旧但命中两个词的答案，不该被一句新的闲聊顶掉。
        - 衰减只影响排序，不影响保留；删除仍走 append() 的容量/时间清理（重要度
          ≥8 的旧消息每会话另留 100 条豁免）。
        - 被召回的条目记一笔「复习账」：`last_access=now`、`importance+0.1`（封顶
          10），下次更容易想起来。除了这笔账，检索仍是只读。

        隐私：`max_privacy` 是硬过滤，直接拼进 SQL 的 WHERE（不是召回后再筛），
        所以 `owner_private` 的原文永远不会出现在 `public` / `acquaintance` 的召回结果里。
        `include_private` 只管「跨不跨私聊会话」，是范围而非密级；两者独立生效。
        """
        words = keywords(query)
        if not words:
            return []
        # 群会话形如 g123456（也是 g123456:10001 这种老键），检索时放宽到整群；
        # 私聊用一个永不匹配的模式。**还要带上 `~listen`**：没人点它时群里说的话存在
        # 那个独立键里（见 bot_core._listen_key），不带就等于"群里刚发生的事"检索不到 ——
        # 而那恰恰是「他说的那个」最常指的东西。
        base = session.split(":", 1)[0]
        if session.startswith("g"):
            where = "(session = ? OR session LIKE ?"
            args: list = [session, f"{base}:%"]
            if "~" not in session:
                where += " OR session = ?"
                args.append(f"{base}~listen")
            where += ")"
        else:
            where, args = "(session = ? OR session LIKE ?)", [session, "\x00"]
        p_clause, p_args = _privacy_clause(max_privacy)
        conn = sqlite3.connect(self._db_path)
        try:
            local_rows = conn.execute(
                f"SELECT rowid, role, content, ts, importance, 1 FROM turns WHERE {where}{p_clause}"
                " ORDER BY ts DESC, rowid DESC LIMIT ? OFFSET ?",
                (*args, *p_args, 300, max(0, int(skip_recent))),
            ).fetchall()
            # 跨会话原文补充：群聊默认全共享（session LIKE 'g%'），只有白名单会话才额外跨进私聊（p%）
            cross_where = f"NOT {where}" if include_private else f"session LIKE 'g%' AND NOT {where}"
            cross_rows = conn.execute(
                f"SELECT rowid, role, content, ts, importance, 0 FROM turns WHERE {cross_where}{p_clause}"
                " ORDER BY ts DESC, rowid DESC LIMIT ?",
                (*args, *p_args, 200),
            ).fetchall()
            rows = local_rows + cross_rows
        finally:
            conn.close()
        if not rows:
            return []

        now = time.time() if now is None else float(now)
        min_cross_hits = min(2, len(words))
        scored: list[tuple[float, int, int, int, str, str]] = []
        for rid, role, content, ts, imp, is_local in rows:
            low = str(content).lower()
            hits = sum(1 for w in words if w in low)
            if not hits or (not is_local and hits < min_cross_hits):
                continue
            text = str(content)
            rel = hits / len(words)                       # 命中率：0~1
            score = (0.45 * rel
                     + 0.30 * _freshness(ts, now, tau_days)
                     + 0.25 * min(1.0, float(imp) / _IMPORTANCE_CAP)
                     + (0.04 if is_local else 0.0))
            scored.append((score, hits, -len(text), int(rid), role, text))
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2]))

        out: list[dict[str, str]] = []
        chosen: list[int] = []
        budget = max_chars * max(1, int(limit))
        used = 0
        for _score, _hits, _neg, rid, role, content in scored:
            if len(out) >= limit:
                break
            snippet = content.strip()
            if len(snippet) > max_chars:
                snippet = snippet[:max_chars] + "…"
            if used + len(snippet) > budget:
                break
            out.append({"role": role, "content": snippet})
            chosen.append(rid)
            used += len(snippet)
        self._rehearse(chosen, now)
        return out

    def recall_user_memories(self, uid: str, query: str, *, limit: int = 6,
                             max_chars: int = 120, max_privacy: str = "owner_private",
                             now: float | None = None) -> list[dict[str, str]]:
        """跨会话召回**这个人自己说过的话**（统一记忆的「关于他我记得什么」）。

        和 `recall()` 的区别：`recall` 按会话搜（群聊会捞到别人说的话），这里只认
        `role='user'` 且属于该 uid 的条目 —— 私聊看 `p{uid}`，群聊看带「昵称(uid)：」
        前缀的发言。和 `person_context()` 的区别：后者还要拼别人围绕同一话题的话，
        这里只取本人的原始记忆条目，供调用方自行组装。

        `max_privacy` 同样是 SQL 层硬过滤：public / acquaintance 会话绝不会看到
        owner_private 的记忆。
        """
        uid_digits = re.sub(r"\D", "", str(uid or ""))
        if not uid_digits:
            return []
        words = keywords(query)
        if not words:
            return []
        p_clause, p_args = _privacy_clause(max_privacy)
        like = f"%({uid_digits})：%"
        conn = sqlite3.connect(self._db_path)
        try:
            rows = conn.execute(
                f"""SELECT rowid, content, ts, importance FROM turns
                    WHERE (session = ? OR content LIKE ?){p_clause}
                    ORDER BY ts DESC, rowid DESC LIMIT ?""",
                (f"p{uid_digits}", like, *p_args, 400),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return []

        now = time.time() if now is None else float(now)
        scored: list[tuple[float, int, int, str, str]] = []
        for rid, content, ts, imp in rows:
            text = str(content)
            low = text.lower()
            hits = sum(1 for w in words if w in low)
            if not hits:
                continue
            rel = hits / len(words)
            score = (0.45 * rel
                     + 0.30 * _freshness(float(ts), now, 7.0)
                     + 0.25 * min(1.0, float(imp) / _IMPORTANCE_CAP))
            scored.append((score, hits, -len(text), str(rid), text))
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2]))

        out: list[dict[str, str]] = []
        budget = max_chars * max(1, int(limit))
        used = 0
        chosen: list[int] = []
        for _score, _hits, _neg, rid, content in scored:
            if len(out) >= limit:
                break
            snippet = re.sub(r"^[^：]{0,40}\(\d+\)：", "", content.strip()).strip()
            if len(snippet) > max_chars:
                snippet = snippet[:max_chars] + "…"
            if used + len(snippet) > budget:
                break
            out.append({"role": "user", "content": snippet})
            chosen.append(int(rid))
            used += len(snippet)
        self._rehearse(chosen, now)
        return out

    def person_context(self, session: str, uid: str, query: str, *, skip_recent: int = 16,
                       limit: int = 6, max_chars: int = 120,
                       tau_days: float = 7.0, now: float | None = None,
                       include_private: bool = True,
                       max_privacy: str = "owner_private") -> list[str]:
        """**这个人**说过的话 + 跟这句话相关的上下文，给「回一个人之前先看看他」用。

        和 recall() 的区别：recall 只按关键词搜整个会话，搜出来可能是别人说的、
        也可能跟他没关系。这里要的是「**他**是怎么聊这个话题的」：
        他自己以前说过什么（跨私聊/群聊）、群里别人聊到同一话题时说了什么。

        排序：**本人的发言相关度加倍**（他说过的话比路人旁证更有用），本人即使没命中
        关键词也保留一条兜底（低分排后面），这样第一次见面也知道他平时怎么说话。
        和 recall() 同一套公式：`0.45×相关 + 0.3×时近 + 0.25×重要度`，命中的条目
        同样记「复习账」（last_access / importance+0.1）。

        返回已经带好标签的短句，调用方直接拼进 system 即可。
        """
        uid = re.sub(r"\D", "", str(uid or ""))
        if not uid:
            return []
        base = session.split(":", 1)[0]
        if session.startswith("g"):
            where = "(session = ? OR session LIKE ?"
            args: list = [session, f"{base}:%"]
            if "~" not in session:
                where += " OR session = ?"
                args.append(f"{base}~listen")
        else:
            where = "(session = ?"
            args = [session]
        # 他在所有群里说过的话默认共享；私聊（p{uid}）只在私聊自身或白名单群（include_private=True）才跨入
        where += " OR (session LIKE 'g%' AND content LIKE ?)"
        args.append(f"%({uid})：%")
        if include_private:
            where += " OR session = ?"
            args.append(f"p{uid}")
        where += ")"
        p_clause, p_args = _privacy_clause(max_privacy)

        conn = sqlite3.connect(self._db_path)
        try:
            rows = conn.execute(
                f"SELECT rowid, session, role, content, ts, importance FROM turns WHERE {where}{p_clause}"
                " ORDER BY ts DESC, rowid DESC LIMIT ? OFFSET ?",
                (*args, *p_args, 400, max(0, int(skip_recent))),
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return []

        # 没有关键词就没有「话题」可言，别把他的旧闲聊当成相关上下文灌进去 ——
        # 最近窗口里本来就有他刚说的话，这里只在「聊到同一件事」时才有价值。
        words = keywords(query)
        if not words:
            return []
        now = time.time() if now is None else float(now)
        own_pat = re.compile(rf"^[^：]{{0,40}}\({uid}\)：")
        scored: list[tuple[float, int, int, int, str, str, bool]] = []
        seen: set[str] = set()
        for rid, sess, role, content, ts, imp in rows:
            text = str(content).strip()
            if not text or text in seen:
                continue
            seen.add(text)
            is_own = bool(own_pat.match(text)) or (
                str(sess) == f"p{uid}" and role == "user"
            )
            low = text.lower()
            hits = sum(1 for w in words if w in low)
            rel = hits / len(words)
            if is_own:
                # 本人命中加倍（允许略微超过 1，保证同相关时本人在前），
                # 且没命中关键词也留一条兜底（低分排在后面）
                rel = min(1.25, rel * 2.0 + 0.15)
            elif not hits:
                continue
            score = (0.45 * rel
                     + 0.30 * _freshness(ts, now, tau_days)
                     + 0.25 * min(1.0, float(imp) / _IMPORTANCE_CAP))
            scored.append((score, hits, -len(text), int(rid), text, sess, is_own))
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2]))

        out: list[str] = []
        chosen: list[int] = []
        budget = max_chars * max(1, int(limit))
        used = 0
        for _score, _hits, _neg, rid, text, _sess, is_own in scored:
            if len(out) >= limit:
                break
            if is_own:
                body = own_pat.sub("", text).strip()
                line = "他之前说过：" + body
            else:
                line = text  # 群里别人的话保留「昵称(QQ)：」前缀，模型才分得清谁说的
            if len(line) > max_chars:
                line = line[:max_chars] + "…"
            if used + len(line) > budget:
                break
            out.append(line)
            chosen.append(rid)
            used += len(line)
        self._rehearse(chosen, now)
        return out

    def _rehearse(self, rowids: list[int], now: float) -> None:
        """记「复习账」：被召回一次，下次就更容易再被想起来。

        只动 last_access 和 importance（+0.1，封顶 10），不改原文、不改 ts。
        写失败不该影响这一轮回复 —— 复习是锦上添花。
        """
        if not rowids:
            return
        conn = sqlite3.connect(self._db_path)
        try:
            conn.executemany(
                "UPDATE turns SET last_access = ?, importance = MIN(?, importance + 0.1)"
                " WHERE rowid = ?",
                [(now, _IMPORTANCE_CAP, int(r)) for r in rowids],
            )
            conn.commit()
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    def remember_msg(self, session: str, msg_id: str, role: str, content: str) -> None:
        """记一条「消息 id → 内容」，给引用还原兜底。

        为什么单独存：协议端对不少消息回 `get_msg 不支持`（一天几十条），
        别人一引用，模型就只看到一个 message_id —— 等于没看见被引用的那句话，
        然后开始瞎猜（"你引用的那条我这边显示不出来"）。
        本地留一份，按 id 直接取原文。

        只留 7 天（按 ts 清）：这是缓存不是档案，且 msg_id 全局唯一，不用限定会话。
        """
        mid = str(msg_id or "").strip()
        if not mid:
            return
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute(
                "INSERT INTO msg_index(msg_id, session, role, content, ts) VALUES (?,?,?,?,?)"
                " ON CONFLICT(msg_id) DO UPDATE SET content = excluded.content, ts = excluded.ts",
                (mid, session, role, str(content)[:1000], time.time()),
            )
            conn.execute("DELETE FROM msg_index WHERE ts < ?", (time.time() - 7 * 86400,))
            conn.commit()
        finally:
            conn.close()

    def find_msg(self, msg_id: str) -> str:
        """按消息 id 找原文（跨会话查）；找不到返回空串。"""
        mid = str(msg_id or "").strip()
        if not mid:
            return ""
        conn = sqlite3.connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT content FROM msg_index WHERE msg_id = ?", (mid,)
            ).fetchone()
        finally:
            conn.close()
        return str(row[0]) if row else ""

    def tail(self, session: str, since: float, limit: int = 12) -> list[str]:
        """`since` 之后最新的几条**内容**（正序返回）。旁听摘要专用。

        为什么不复用 `recent()`：它按条数取窗口，不看时间，也不带 role 之外的信息 ——
        旁听要的恰好是「刚才那阵子说过什么」，把几小时前的水话也端上来既没参考价值
        又要模型为它付 token。图片不在这里（history 只存文本，附图是本轮的事）。
        """
        conn = sqlite3.connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT content FROM turns WHERE session = ? AND ts >= ?"
                " ORDER BY ts DESC, rowid DESC LIMIT ?",
                (session, since, limit),
            ).fetchall()
        finally:
            conn.close()
        return [r[0] for r in reversed(rows)]

    def user_activity(self, uid: str, limit: int = 8) -> tuple[int, int, list[str]]:
        """某个 QQ 的历史互动：私聊条数、群聊条数、最近几条原文。

        好友申请审核用。群聊记录存在 `g<群号>` 里，发言人前缀是
        「昵称(QQ号)：」，所以按这个模式数；私聊直接看 `p<QQ号>` 会话。
        只读，不写库；uid 只取数字，避免把用户输入拼进 SQL 模式里。
        """
        uid = re.sub(r"\D", "", str(uid or ""))
        if not uid:
            return 0, 0, []
        like = f"%({uid})：%"
        conn = sqlite3.connect(self._db_path)
        try:
            priv = int(conn.execute(
                "SELECT COUNT(*) FROM turns WHERE session = ?", (f"p{uid}",)
            ).fetchone()[0])
            grp = int(conn.execute(
                "SELECT COUNT(*) FROM turns WHERE content LIKE ?", (like,)
            ).fetchone()[0])
            rows = conn.execute(
                "SELECT content FROM turns WHERE session = ? OR content LIKE ?"
                " ORDER BY ts DESC, rowid DESC LIMIT ?",
                (f"p{uid}", like, max(1, int(limit))),
            ).fetchall()
        finally:
            conn.close()
        # 去掉「昵称(QQ)：」前缀，只留正文；模型要的是他说了什么
        recent = [re.sub(r"^[^：]{0,40}\(\d+\)：", "", str(r[0])).strip()[:120] for r in rows]
        return priv, grp, recent

    def turns_since(self, rowid: int, limit: int = 200,
                    prefix: str = "") -> list[tuple[int, str, str]]:
        """按 rowid 增量取对话（语气语料收割用）：返回 [(rowid, role, content)]。

        prefix 用来限定会话类型（"g%" 只要群聊）：私聊里的话不该被当成群里的语料。
        """
        conn = sqlite3.connect(self._db_path)
        try:
            if prefix:
                rows = conn.execute(
                    "SELECT rowid, role, content FROM turns WHERE rowid > ? AND session LIKE ?"
                    " ORDER BY rowid LIMIT ?",
                    (int(rowid), prefix, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT rowid, role, content FROM turns WHERE rowid > ? ORDER BY rowid LIMIT ?",
                    (int(rowid), max(1, int(limit))),
                ).fetchall()
        finally:
            conn.close()
        return [(int(r[0]), str(r[1]), str(r[2])) for r in rows]

    def last_assistant(self, session: str) -> str:
        """本会话最后一条自己的回复（语料反馈用：这句话后来有没有被人接住）。"""
        conn = sqlite3.connect(self._db_path)
        try:
            row = conn.execute(
                "SELECT content FROM turns WHERE session = ? AND role = 'assistant' "
                "ORDER BY rowid DESC LIMIT 1", (session,)
            ).fetchone()
        finally:
            conn.close()
        return str(row[0]) if row else ""

    def last_turn_ts(self, session: str, role: str = "") -> float:
        """最近一条对话的时间戳（`role` 为空表示不分角色）；没有返回 0。

        主动私聊排期用：私聊会话不在内存里的群活跃表 `_sessions`，
        「他刚说过话没有」只能回库查。
        """
        conn = sqlite3.connect(self._db_path)
        try:
            if role:
                row = conn.execute(
                    "SELECT ts FROM turns WHERE session = ? AND role = ?"
                    " ORDER BY ts DESC, rowid DESC LIMIT 1", (session, role),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT ts FROM turns WHERE session = ?"
                    " ORDER BY ts DESC, rowid DESC LIMIT 1", (session,),
                ).fetchone()
        finally:
            conn.close()
        return float(row[0]) if row else 0.0

    def append(self, session: str, role: str, content: str, speaker: str = "",
               privacy: str = "public") -> int:
        """记一轮对话，返回这一行的 rowid。speaker 非空就在内容前面挂上发言人。

        `privacy` 是三档密级（public / acquaintance / owner_private），默认 public
        兼容所有现有调用；写进 turns.privacy 供 recall 的 max_privacy 硬过滤。

        为什么要 rowid：识图描述是**回复发出之后**才回填的，那时得精确知道"就是这一轮"。
        按内容匹配会撞上历史里长得一样的句子（同一个 [图片1] 占位符在旧轮次里到处都是），
        改错了等于把她见过的图安到别人说过的话上。

        必须存进去而不是只在本次请求里临时加：群聊的上下文是全群共享的，
        模型要能分清「这句话是张三说的」「那句是李四说的」，
        光有当前发言人还不够 —— 往前翻几轮就全混了。

        **窗口外的原文留在库里，不删。**（2026-10-23 改）
        以前是"超出窗口就压进摘要再 DELETE"，结果库里永远只剩最近十几条 ——
        用户说「那个配置」时根本无处可查，只能靠 600 字摘要瞎猜。
        现在是「库里存全、上下文只取需要的」：`recent()` 取最近几轮，
        `recall()` 按当前这句话捞相关的旧消息，两边都不在的才真的不看。
        代价是表会长，所以下面按「每会话最多 800 条 / 30 天」清理。

        摘要仍然生成：它是**窗口外的概览**，让模型知道"之前聊过什么"，
        但不再承担"唯一的记忆"这个职责。
        """
        if speaker and role == "user":
            content = f"{speaker}：{content}"
        elif role == "assistant" and len(content) > self.assistant_max_chars:
            content = content[: self.assistant_max_chars] + "…（下略）"
        conn = sqlite3.connect(self._db_path)
        try:
            cur = conn.execute(
                """INSERT INTO turns(session, role, content, ts, importance, privacy)
                   VALUES (?,?,?,?,?,?)""",
                (session, role, content, time.time(), importance_of(content),
                 _privacy_of(privacy)),
            )
            rid = int(cur.lastrowid or 0)
            self._summarize(conn, session)
            # 清理：30 天前、且超出每会话 800 条的才删。留得比窗口宽得多 ——
            # recall 能捞到的范围就是这里决定的，删太狠等于把记忆剪掉。
            # 例外：重要度 ≥8 的旧消息（承诺/文件/持仓/带数字的关键句）每会话最多再留
            # 100 条 —— 免得「说好八点二十叫她」这种事实被时间清掉。
            conn.execute(
                """DELETE FROM turns WHERE session = ? AND ts < ? AND rowid NOT IN (
                       SELECT rowid FROM (
                           SELECT rowid FROM turns WHERE session = ?
                           ORDER BY ts DESC, rowid DESC LIMIT ?
                       )
                       UNION
                       SELECT rowid FROM (
                           SELECT rowid FROM turns WHERE session = ? AND importance >= ?
                           ORDER BY importance DESC, ts DESC LIMIT ?
                       )
                   )""",
                (session, time.time() - 30 * 86400, session, 800,
                 session, _IMPORTANT_THRESHOLD, _IMPORTANT_KEEP),
            )
            conn.commit()
        finally:
            conn.close()
        return rid

    def annotate_turn(self, rowid: int, pairs: list[tuple[str, str]]) -> str:
        """把某一轮内容里的占位符按 `pairs` 逐个换掉（每对只换第一处），返回改后的内容。

        给识图描述回填用：`(("[图片1]", "[图片1：猫趴在键盘上]"))` 这种。
        rowid 不存在（被清理掉了）就返回空串，调用方据此什么都不做。
        """
        if not rowid or not pairs:
            return ""
        conn = sqlite3.connect(self._db_path)
        try:
            row = conn.execute("SELECT content FROM turns WHERE rowid = ?", (int(rowid),)).fetchone()
            if not row:
                return ""
            content = str(row[0])
            for old, new in pairs:
                if old and new and old in content:
                    content = content.replace(old, new, 1)
            conn.execute(
                "UPDATE turns SET content = ?, importance = ? WHERE rowid = ?",
                (content, importance_of(content), int(rowid)),
            )
            conn.commit()
            return content
        finally:
            conn.close()

    def _summarize(self, conn: sqlite3.Connection, session: str) -> None:
        """把**刚滑出窗口**的那几条增量拼进摘要（不重拼、不重复）。

        水位记在 `summaries.last_ts`：每轮只看 ts 比它大的滑出条目。
        以前每轮都把窗口外全部重拼一遍 —— 现在原文不删了，那样会变成
        O(全部历史) 的无用功，而且新旧摘要会叠在一起重复计数。
        """
        row = conn.execute(
            "SELECT summary, last_ts FROM summaries WHERE session = ?", (session,)
        ).fetchone()
        old_summary = str(row[0]) if row and row[0] else ""
        last_ts = float(row[1] or 0.0) if row else 0.0

        excess = conn.execute(
            """SELECT role, content, ts FROM turns WHERE session = ? ORDER BY ts DESC, rowid DESC
               LIMIT -1 OFFSET ?""",
            (session, self.max_turns * 2),
        ).fetchall()
        fresh = [r for r in excess if float(r[2]) > last_ts]
        if not fresh:
            return
        parts = [old_summary] if old_summary else []
        # fresh 是倒序（新→旧），拼进摘要要正序（旧→新），否则读起来时间倒流
        for r, c, _ts in reversed(fresh):
            parts.append(f"{'问' if r == 'user' else '答'}：{c[:self.summary_line_chars]}")
        summary = "\n".join(p for p in parts if p)
        if len(summary) > self.summary_max_chars:
            summary = "…（更早的略）" + summary[-self.summary_max_chars:]
        conn.execute(
            """INSERT INTO summaries(session, summary, ts, last_ts) VALUES (?,?,?,?)
               ON CONFLICT(session) DO UPDATE SET summary = excluded.summary,
                   ts = excluded.ts, last_ts = excluded.last_ts""",
            (session, summary, time.time(), max(float(r[2]) for r in fresh)),
        )

    # -------- 事实库（工具查到的数据落这里，需要时按需取） --------

    def remember_fact(self, session: str, key: str, value: str) -> None:
        """把一条关键事实按 (会话, 键) 落库，同键覆盖。

        工具查回来的行情/名单数据不该只活在本轮回复里 —— 用户过一小时追问
        「刚才那只票呢」，没落库就得重新查一次 API、多烧一轮工具 token。
        """
        key = key[:160]
        value = value[:400]
        conn = sqlite3.connect(self._db_path)
        try:
            # 顺手清一遍过期事实：行情数据过了一天就没了参考价值
            conn.execute("DELETE FROM facts WHERE ts < ?", (time.time() - self.fact_ttl,))
            conn.execute(
                """INSERT INTO facts(session, key, value, ts) VALUES (?,?,?,?)
                   ON CONFLICT(session, key) DO UPDATE SET value = excluded.value, ts = excluded.ts""",
                (session, key, value, time.time()),
            )
            conn.commit()
        finally:
            conn.close()

    def recall_facts(self, session: str, limit: int = 8) -> list[tuple[str, str]]:
        """取该会话最近的事实（过期的不要），最新的优先。"""
        conn = sqlite3.connect(self._db_path)
        try:
            rows = conn.execute(
                "SELECT key, value FROM facts WHERE session = ? AND ts >= ? ORDER BY ts DESC LIMIT ?",
                (session, time.time() - self.fact_ttl, limit),
            ).fetchall()
        finally:
            conn.close()
        return [(k, v) for k, v in rows]

    def clear(self, session: str) -> None:
        conn = sqlite3.connect(self._db_path)
        try:
            for table in ("turns", "summaries", "facts"):
                conn.execute(f"DELETE FROM {table} WHERE session = ?", (session,))
            conn.commit()
        finally:
            conn.close()

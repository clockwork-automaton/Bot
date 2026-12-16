#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""index.py — 跨会话统一记忆索引：BM25/IDF 倒排 + 人物/实体图谱 + 稠密向量矩阵 + 增量同步。

为什么不能每次 `SELECT * FROM neurons` 扫全表 + 按 session 切隔离墙：
1. **记忆属于「大脑」，不属于「房间」**：人在私聊、A 群、B 群听到的事，在脑子里是同一张网。
   按 session 隔离会让机器人在群里像失忆一样忘记私聊和隔壁群刚聊过的事。
2. **高频词噪音**：2-gram 命中率把「今天/大肥/什么」和「槐花粉/未来电器/Gemini」当成同权重，
   记忆一多就会被高频泛词淹没。倒排索引直接算每个词的 IDF（逆文档频率），罕见专名权重远高于泛词，
   而且只遍历命中词的倒排链，复杂度从 O(N×|Q|) 降到 O(命中数)。
3. **按人找事（实体对齐）**：提到「梅朵」「哈基咪」或跟某人说话时，就算当前这句没复述旧关键词，
   也能顺着 `人名 → uid → 人物记忆集` 把他跨群/跨私聊的画像与近期动态激活。
4. **O(1) 增量同步**：靠 `BrainStore.pop_dirty()` 只重索引新增/修改/删除的胞体，向量矩阵按需拼装。
"""

from __future__ import annotations

import math
import re
from typing import Any

from .embed import cosine, cosine_many, unpack

try:
    from history import keywords as _hist_keywords
except Exception:  # pragma: no cover
    _hist_keywords = None


# 高频中文疑问/虚词 2-gram：几乎每句话都有，进倒排索引只会制造噪音。
# history.keywords 自带一份短表，这里补齐并统一在 index 层过滤。
_BRAIN_STOP_BIGRAMS = {
    "了吗", "吗呢", "什么", "怎么", "是不是", "有没有", "可以", "这个", "那个",
    "一下", "一个", "没有", "不是", "自己", "我们", "你们", "他们", "的话", "时候",
    "觉得", "知道", "应该", "已经", "其实", "还是", "就是", "然后", "因为", "所以",
    "但是", "如果", "刚才", "刚刚", "今天", "昨天", "明天", "最近", "现在", "一点",
    "这里", "那里",
}
_TRADE_SUFFIX_RE = re.compile(r"^(.{2,})(usdt|usdc|busd|perp)$", re.I)


def tokenize(text: str, limit: int = 24) -> list[str]:
    """切出检索 token（英文/数字整词 + 中文 2-gram），过滤虚词并给币对后缀补词干。"""
    if _hist_keywords is not None:
        try:
            base = _hist_keywords(text, limit=max(limit * 2, 48))
        except Exception:
            base = []
    else:
        base = []
    if not base:
        base = []
        for tok in re.findall(r"[A-Za-z0-9_]{2,}|[\u4e00-\u9fff]+", text or ""):
            if re.match(r"[A-Za-z0-9_]", tok):
                base.append(tok.lower())
            else:
                base.extend(tok[i:i + 2] for i in range(len(tok) - 1))
    out: list[str] = []
    for tok in base:
        if tok in _BRAIN_STOP_BIGRAMS:
            continue
        out.append(tok)
        m = _TRADE_SUFFIX_RE.match(tok)
        if m:
            stem = m.group(1).lower()
            if len(stem) >= 2:
                out.append(stem)
    seen: set[str] = set()
    return [k for k in out if not (k in seen or seen.add(k))][:limit]


class MemoryIndex:
    """内存多路索引：倒排词表 + 人物桶 + 向量缓存，随 store 脏标记增量刷新。"""

    def __init__(self, store, max_neurons: int = 20000):
        self.store = store
        self.max_neurons = int(max_neurons or 20000)
        self.neurons: dict[int, dict] = {}
        self.vecs: dict[int, list[float]] = {}
        self.inv: dict[str, set[int]] = {}
        self.by_who: dict[str, set[int]] = {}
        self.by_kind: dict[str, set[int]] = {}
        self.tokens_of: dict[int, set[str]] = {}

    def invalidate(self) -> None:
        self.store._touch(None)

    def sync(self) -> None:
        full, dirty = self.store.pop_dirty()
        if full:
            self._rebuild()
            return
        if not dirty:
            return
        rows = self.store.neurons_by_ids(dirty, with_vec=True)
        found = {int(r["id"]) for r in rows}
        for nid in dirty - found:
            self._remove(nid)
        for r in rows:
            self._upsert(r)

    def _rebuild(self) -> None:
        self.neurons.clear()
        self.vecs.clear()
        self.inv.clear()
        self.by_who.clear()
        self.by_kind.clear()
        self.tokens_of.clear()
        for r in self.store.neurons("", (), limit=self.max_neurons, with_vec=True):
            self._upsert(r)

    def _remove(self, nid: int) -> None:
        old = self.neurons.pop(nid, None)
        self.vecs.pop(nid, None)
        for tok in self.tokens_of.pop(nid, ()):
            bucket = self.inv.get(tok)
            if bucket:
                bucket.discard(nid)
                if not bucket:
                    self.inv.pop(tok, None)
        if old:
            who = str(old.get("who") or "")
            if who and who in self.by_who:
                self.by_who[who].discard(nid)
            kind = str(old.get("kind") or "")
            if kind and kind in self.by_kind:
                self.by_kind[kind].discard(nid)

    def _upsert(self, row: dict) -> None:
        nid = int(row["id"])
        if nid in self.neurons:
            self._remove(nid)
        blob = row.get("vec")
        vec = unpack(blob) if isinstance(blob, (bytes, bytearray, memoryview)) else (
            blob if isinstance(blob, list) else None
        )
        clean = {k: v for k, v in row.items() if k != "vec"}
        self.neurons[nid] = clean
        if vec:
            self.vecs[nid] = vec
        raw_keys = str(clean.get("keys") or "").split()
        toks = set(raw_keys) | set(tokenize(str(clean.get("content") or ""), limit=32))
        self.tokens_of[nid] = toks
        for tok in toks:
            self.inv.setdefault(tok, set()).add(nid)
        who = str(clean.get("who") or "")
        if who:
            self.by_who.setdefault(who, set()).add(nid)
        kind = str(clean.get("kind") or "")
        if kind:
            self.by_kind.setdefault(kind, set()).add(nid)

    # ---- 第一路：IDF 加权倒排检索 ----

    def idf(self, tok: str) -> float:
        n_docs = max(1, len(self.neurons))
        df = len(self.inv.get(tok, ()))
        if df <= 0:
            return 0.0
        # 标准 BM25 IDF，保底 0.15
        return max(0.15, math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5)))

    def lexical_scores(self, query: str) -> dict[int, float]:
        """按倒排链只给命中词的胞体算 IDF 加权相关度（归一化到 0~1）。"""
        qtoks = tokenize(query, limit=14)
        if not qtoks or not self.neurons:
            return {}
        weights = {t: self.idf(t) for t in qtoks}
        # 哪怕某个词库里完全没有，也算进分母，防止只命中一个泛词就拿到 1.0 满分
        avg_w = (sum(w for w in weights.values() if w > 0) / max(1, sum(1 for w in weights.values() if w > 0))) or 1.0
        total_w = sum(w if w > 0 else avg_w * 0.7 for w in weights.values()) or 1.0
        acc: dict[int, float] = {}
        hits_count: dict[int, int] = {}
        for t, w in weights.items():
            if w <= 0:
                continue
            for nid in self.inv.get(t, ()):
                acc[nid] = acc.get(nid, 0.0) + w
                hits_count[nid] = hits_count.get(nid, 0) + 1
        out: dict[int, float] = {}
        for nid, raw in acc.items():
            # 归一化 IDF 命中率 + 多词共现小奖励
            score = raw / total_w
            if hits_count[nid] >= 2:
                score = min(1.0, score * 1.12)
            out[nid] = min(1.0, score)
        return out

    # ---- 第二路：稠密向量语义检索 ----

    def vector_scores(self, qvec: list[float] | None, floor: float = 0.35) -> dict[int, float]:
        if not qvec or not self.vecs:
            return {}
        ids = list(self.vecs.keys())
        mat = [self.vecs[i] for i in ids]
        cos = cosine_many(qvec, mat)
        span = max(0.05, 1.0 - floor)
        out: dict[int, float] = {}
        for nid, c in zip(ids, cos):
            if c > floor:
                out[nid] = min(1.0, (c - floor) / span)
        return out

    # ---- 第三路：人物与实体识别 ----

    def detect_people(self, query: str, current_uid: str = "",
                      names_map: dict[str, str] | None = None,
                      owner_qq: str = "") -> set[str]:
        """从话里认出提到了谁（名字 → QQ 号），连同当前发言人一起作为人物检索种子。"""
        q = (query or "").strip()
        q_low = q.lower()
        found: set[str] = set()
        if current_uid and current_uid != "self":
            found.add(str(current_uid))
        if owner_qq and re.search(r"主人|爸爸|老爸|创造者|作者|cynic", q_low):
            found.add(str(owner_qq))
        for uid, name in (names_map or {}).items():
            name = (name or "").strip()
            if len(name) >= 2 and name.lower() in q_low:
                found.add(str(uid))
                continue
            # 常见长昵称的前缀简称（如「梅朵肘击大地中」→「梅朵」，「一本万利喵」→「一本万利」）
            if len(name) >= 4 and name[:2].lower() in q_low:
                found.add(str(uid))
        return found

    def similarity(self, a: int, b: int) -> float:
        """两个胞体之间的内容相似度（0~1），供 MMR 多样性去重用。"""
        va, vb = self.vecs.get(a), self.vecs.get(b)
        if va and vb and len(va) == len(vb):
            return max(0.0, cosine(va, vb))
        ta, tb = self.tokens_of.get(a), self.tokens_of.get(b)
        if not ta or not tb:
            return 0.0
        return len(ta & tb) / max(1, min(len(ta), len(tb)))

    # ---- 第五路：HippoRAG 风格实体图谱 + 个性化 PageRank（PPR）多跳联想 ----

    def ppr_associate(
        self,
        seed_scores: dict[int, float],
        *,
        allowed_fn,
        alpha: float = 0.50,
        steps: int = 4,
        max_entity_df: int = 16,
    ) -> dict[int, float]:
        """在「无向突触 + 有向时序/因果边 + 罕见共享实体桥」三层图上运行个性化 PageRank。

        相比简单两跳最大值扩散：
        1. 每个节点出度归一化，数学上杜绝超级枢纽节点霸榜串线；
        2. 通过共享罕见实体（如 智谱 <-> MiniMax / 标的代码 / 专名）自动实现零显式突触的多跳桥接；
        3. 保留 TCM 前向不对称性（next/causal 前向 1.15x、contradict 1.25x、反向 0.72x）。
        """
        if not seed_scores or not self.neurons:
            return {}
        total_seed = sum(v for v in seed_scores.values() if v > 0)
        if total_seed <= 0:
            return {}
        max_seed = max(seed_scores.values())
        personal = {nid: v / total_seed for nid, v in seed_scores.items() if v > 0}
        ranks = dict(personal)

        # 局部邻接缓存（按需构建，避免每次遍历全图）
        adj_cache: dict[int, list[tuple[int, float]]] = {}
        n_docs = max(1, len(self.neurons))
        df_cap = min(max_entity_df, max(4, int(n_docs * 0.12)))

        def _neighbors(u: int) -> list[tuple[int, float]]:
            cached = adj_cache.get(u)
            if cached is not None:
                return cached
            acc: dict[int, float] = {}
            # 1) 无向 Hebbian 突触
            for nb, w, _last in self.store.neighbors(u, limit=8):
                nb_n = self.neurons.get(nb)
                if nb_n and allowed_fn(nb_n):
                    acc[nb] = acc.get(nb, 0.0) + float(w)
            # 2) 有向关系边（TCM 前向不对称 + 预测误差修正）
            for dst, rel, w, _last in self.store.out_edges(u, limit=6):
                nb_n = self.neurons.get(dst)
                if nb_n and allowed_fn(nb_n):
                    mult = 1.25 if rel == "contradict" else 1.15
                    acc[dst] = acc.get(dst, 0.0) + float(w) * mult
            for src, _rel, w, _last in self.store.in_edges(u, limit=4):
                nb_n = self.neurons.get(src)
                if nb_n and allowed_fn(nb_n):
                    acc[src] = acc.get(src, 0.0) + float(w) * 0.72
            # 3) 罕见共享实体二分图桥接（HippoRAG：胞体 -> 罕见实体 -> 关联胞体）
            toks = self.tokens_of.get(u) or set()
            rare_toks = [
                (t, len(self.inv.get(t, ())))
                for t in toks
                if 2 <= len(self.inv.get(t, ())) <= df_cap
            ]
            rare_toks.sort(key=lambda x: x[1])
            for t, df in rare_toks[:5]:
                bridge_w = 0.28 * self.idf(t) / max(2.0, float(df))
                for nb in self.inv.get(t, ()):
                    if nb == u:
                        continue
                    nb_n = self.neurons.get(nb)
                    if nb_n and allowed_fn(nb_n):
                        acc[nb] = acc.get(nb, 0.0) + bridge_w
            total_w = sum(acc.values())
            if total_w > 0:
                normed = sorted(((v, w / total_w) for v, w in acc.items()), key=lambda x: -x[1])[:12]
            else:
                normed = []
            adj_cache[u] = normed
            return normed

        for _ in range(max(1, int(steps))):
            nxt: dict[int, float] = {k: alpha * v for k, v in personal.items()}
            # 只从概率质量足够高的活跃节点向外扩散，控制复杂度在 O(活跃数)
            active = sorted(ranks.items(), key=lambda x: -x[1])[:32]
            for u, mass in active:
                if mass < 1e-4:
                    continue
                nbs = _neighbors(u)
                if not nbs:
                    nxt[u] = nxt.get(u, 0.0) + (1.0 - alpha) * mass
                    continue
                share = (1.0 - alpha) * mass
                for v, prob in nbs:
                    nxt[v] = nxt.get(v, 0.0) + share * prob
            ranks = nxt

        # 把平稳分布缩放到与种子激活量级一致，供 recall 直接融合
        peak = max(ranks.values()) if ranks else 1.0
        scale = max_seed / max(1e-6, peak)
        return {nid: val * scale for nid, val in ranks.items() if nid not in seed_scores and val * scale >= 0.05}

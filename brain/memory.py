#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memory.py — 记忆网络：胞体（一条只存一个信息）+ 神经隧道（突触）+ 跨会话统一检索。

和 history.recall 的区别：history 存的是**聊天原文**；这里存的是**提炼过的记忆**
（「小明下周三考试」「主人不吃香菜」「被阿杰骂了，挺委屈」），并且：

- **跨群/跨私聊全局共享**：记忆属于同一个大脑，不属于单个会话。在 A 群、B 群、私聊学到的事
  全部进入同一张记忆网（只有显式标了 `secret=1` 的私密事才不在群里对旁人提起）。
- **四路召回 + 扩散激活**（见 `index.py`）：
  1. BM25/IDF 倒排词表（罕见专名权重远高于高频泛词，不扫全表）
  2. 稠密向量语义余弦（零共同字词也能按意思召回）
  3. 人物/实体图谱（认出话里提到的昵称/主人 → 激活该人跨会话画像与近期动态；当前说话人的未结事项与近期跨会话记忆自带连续性种子）
  4. 三层前额叶工作记忆（当前会话 + 当前说话人跨会话 + 全局最近焦点）
  种子激活后沿突触扩散两跳（联想），最后经 MMR 多样性重排选出信息量最大的 Top-K。
- **带情绪标记**（杏仁核）、**会遗忘**（艾宾浩斯）、**越想越牢**（间隔重复 + 再巩固）、**Hebbian 共激活建突触**。
"""

from __future__ import annotations

import math
import re
import time
from typing import Any

from .embed import cosine_many, pack
from .index import MemoryIndex, tokenize

DAY = 86400.0

_SECRET_RE = re.compile(r"别告诉|别往外说|别在群里说|保密|秘密|私下说|偷偷告诉")
_SELF_ACTION_QUERY_RE = re.compile(
    r"卖飞|买了|卖了|开仓|平仓|止盈|止损|清仓|减仓|加仓|成交|下单|仓位|空仓|持仓|干了什么|做了什么|干啥了|做啥了|刚才做|今天做|操作|动过|跑了|执行"
)
_FACT_QUERY_RE = re.compile(
    r"记得|忘了吗|忘了没|上次|之前|昨天|前天|那天|买过|卖过|卖飞|平仓|止盈|止损|"
    r"干了什么|做了什么|干啥了|做啥了|谁说的|多少钱|几股|多少仓|哪天|什么时候"
)


def keywords(text: str, limit: int = 12) -> list[str]:
    return tokenize(text, limit=limit)


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def canon_session(session: str) -> str:
    """规范化会话键：g123:456 / g123~listen → g123，p123 → p123。"""
    return str(session or "").split(":", 1)[0].split("~", 1)[0].strip()


def can_access(n: dict, viewer_session: str, whitelisted: bool = False) -> bool:
    """跨会话记忆访问矩阵：
    1. 白名单会话（设置了白名单的私聊或私人群）：不受限制，能获取所有记忆。
    2. 群聊产生的记忆（secret=0 且非 p 开头）：默认全局共享，任何群聊和私聊都能读取。
    3. 私聊进来的记忆（默认 secret=1 敏感隔离）：
       - 在未开白名单的群聊里：一律隔离，不可读取（哪怕说话人是本人也不在公共群外泄）。
       - 在未开白名单的私聊里：只能读自己这个私聊（nsess == viewer）的记忆，不跨其他人的私聊。
    """
    if whitelisted:
        return True
    nsess = canon_session(n.get("session") or "")
    is_sensitive = int(n.get("secret") or 0) == 1 or nsess.startswith("p")
    if not is_sensitive:
        return True
    viewer = canon_session(viewer_session)
    if viewer.startswith("p") and nsess == viewer:
        return True
    return False


class MemoryNet:
    def __init__(self, store, cfg: dict[str, Any] | None = None):
        self.store = store
        cfg = dict(cfg or {})
        self.limit = int(cfg.get("recall_limit", 5) or 5)
        self.min_act = float(cfg.get("min_activation", 0.22))
        self.spread = float(cfg.get("spread_decay", 0.6))
        self.hops = int(cfg.get("spread_hops", 2))
        self.cos_floor = float(cfg.get("cos_floor", 0.35))
        self.dedup_cos = float(cfg.get("dedup_cos", 0.93))
        self.dedup_jaccard = float(cfg.get("dedup_jaccard", 0.75))
        self.max_neurons = int(cfg.get("max_neurons", 20000) or 20000)
        self.mood_congruence = float(cfg.get("mood_congruence", 0.08))
        self.forget_r = float(cfg.get("forget_below", 0.03))
        self.syn_half_days = float(cfg.get("synapse_half_life_days", 14))
        self.reinforce_cooldown = float(cfg.get("reinforce_cooldown_sec", 3600))
        self.mmr_lambda = float(cfg.get("mmr_lambda", 0.72))
        self.index = MemoryIndex(store, self.max_neurons)
        self.last_meta: dict[str, Any] = {}

    @property
    def _vecs(self) -> dict[int, list[float]]:
        self.index.sync()
        return self.index.vecs

    @_vecs.setter
    def _vecs(self, val: dict[int, list[float]] | None) -> None:
        if val is None:
            self.index.invalidate()

    # ---- 基础 ----

    @staticmethod
    def retrievability(n: dict, now: float) -> float:
        days = max(0.0, now - float(n["last_fire"])) / DAY
        base_r = math.exp(-days / max(0.1, float(n["stability"])))
        # 72 小时内的自身动作是高可信的自传体事实，始终保持较高可及度；超过 3 天回归正常衰减。
        if n.get("kind") == "action" and days <= 3.0:
            return max(base_r, 0.85 * math.exp(-days / 14.0))
        return base_r

    # ---- 编码 ----

    def find_duplicate(self, content: str, who: str, vec: list[float] | None,
                       kind: str = "") -> dict | None:
        """已经记过差不多的事了吗（跨所有群和私聊去重）？是 → 返回那条去再巩固。

        kind='action' 时只认完全相同（或向量几乎重合）的动作：不同时间/不同价格的交易
        不能合并，否则「建仓 → 提止损 → 止盈平仓」会被压成一条。
        """
        self.index.sync()
        if kind == "action" and who:
            cand_ids = list(self.index.by_kind.get("action", set()) & self.index.by_who.get(str(who), set()))
        elif who:
            cand_ids = list(self.index.by_who.get(str(who), ()))
        else:
            cand_ids = list(self.index.neurons.keys())
        if not cand_ids:
            return None
        rows = [self.index.neurons[i] for i in cand_ids if i in self.index.neurons]
        if not rows:
            return None
        if vec:
            sims = cosine_many(vec, [self.index.vecs.get(int(r["id"])) for r in rows])
            best = max(range(len(rows)), key=lambda i: sims[i])
            threshold = 0.985 if kind == "action" else self.dedup_cos
            if sims[best] >= threshold:
                return rows[best]
        norm = lambda s: re.sub(r"\s+", "", (s or "").strip())
        if kind == "action":
            for r in rows:
                if norm(r.get("content")) == norm(content):
                    return r
            return None
        keys = set(keywords(content, 16))
        if not keys:
            return None
        for r in rows:
            other = self.index.tokens_of.get(int(r["id"])) or set((r.get("keys") or "").split())
            if not other:
                continue
            inter = len(keys & other)
            smaller = min(len(keys), len(other))
            if inter / len(keys | other) >= self.dedup_jaccard or (smaller >= 4 and inter / smaller >= 0.85):
                return r
        return None

    def encode(self, content: str, *, who: str = "", session: str = "", kind: str = "episodic",
               importance: float = 3.0, valence: float = 0.0, arousal: float = 0.0,
               open_: bool = False, secret: bool = False,
               vec: list[float] | None = None, gain: float = 1.0,
               now: float | None = None,
               extra_keys: list[str] | None = None) -> tuple[int, bool]:
        """写一条记忆。返回 (id, 是不是新的)。重复的不新建，而是跨会话再巩固旧的那条。"""
        now = time.time() if now is None else float(now)
        content = (content or "").strip()[:200]
        if not content:
            return 0, False
        importance = _clamp(float(importance), 1.0, 10.0)
        valence = _clamp(float(valence), -1.0, 1.0)
        arousal = _clamp(float(arousal), 0.0, 1.0)
        nsess = canon_session(session)
        # 私聊（p...）进来的默认直接标成敏感隔离（secret=1）；群聊默认共享（secret=0，除非显式要求保密）。
        # 动作记录（kind='action'）是自传体事实，未显式保密且非私聊一律全局共享，否则别人问起自己的操作时召回不到。
        if kind == "action" and not secret:
            is_secret = bool(nsess.startswith("p") or _SECRET_RE.search(content))
        else:
            is_secret = bool(secret or nsess.startswith("p") or _SECRET_RE.search(content))
        extra = {str(k).lower() for k in (extra_keys or []) if str(k).strip()}
        merged_keys = list(dict.fromkeys(list(keywords(content, 16)) + sorted(extra)))
        dup = self.find_duplicate(content, who, vec, kind=kind)
        if dup:
            nid = int(dup["id"])
            new_content = content if len(content) > len(dup["content"]) else dup["content"]
            dup_sess = canon_session(dup.get("session") or "")
            # 原本在群里公开过的事仍然公开；原本只在私聊的事如果这次在群里公开说了且没要求保密，则转为公开共享
            if (dup_sess.startswith("g") or nsess.startswith("g")) and not secret and not _SECRET_RE.search(new_content):
                merged_secret = 0
                merged_sess = nsess if nsess.startswith("g") else dup.get("session", session)
            else:
                merged_secret = 1 if is_secret else int(dup.get("secret") or 0)
                merged_sess = dup.get("session") or session
            self.store.update_neuron(
                nid,
                session=str(merged_sess or ""),
                last_fire=now,
                fires=int(dup["fires"]) + 1,
                strength=min(1.0, float(dup["strength"]) + 0.1 * gain),
                stability=min(3650.0, float(dup["stability"]) * (1.3 + 0.2 * gain)),
                importance=max(float(dup["importance"]), importance),
                content=new_content,
                keys=" ".join(dict.fromkeys(list(keywords(new_content, 16)) + sorted(extra))),
                open=1 if open_ else int(dup["open"]),
                secret=merged_secret,
            )
            return nid, False
        # 初始稳定度（天）：重要的、激动的、专注时记的，忘得慢（闪光灯记忆）
        stability = (1.0 + 0.5 * importance + 3.0 * abs(valence) + 2.0 * arousal) * gain
        if kind == "action":
            stability = max(stability, 7.0)
        nid = self.store.add_neuron(
            content=content, kind=kind, who=str(who or ""), session=str(session or ""),
            created=now, last_fire=now, fires=0,
            strength=_clamp(0.3 + 0.2 * gain, 0.1, 1.0),
            stability=_clamp(stability, 0.5, 365.0),
            valence=valence, arousal=arousal, importance=importance,
            open=1 if open_ else 0, secret=1 if is_secret else 0,
            keys=" ".join(merged_keys), vec=pack(vec),
        )
        return nid, True

    def link(self, ids: list[int], amount: float = 0.15, now: float | None = None) -> None:
        """一起激活 → 两两加强（Hebbian）。最多 8 个，免得 n² 爆炸。"""
        ids = [int(i) for i in dict.fromkeys(ids) if i][:8]
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                self.store.strengthen(a, b, amount, now)

    def link_temporal(self, prev_id: int, curr_id: int, *, gap_sec: float = 0.0,
                      same_topic: bool = True, now: float | None = None) -> float:
        """时间上下文模型（TCM）+ 事件分割：同一事件窗口内建立有向时序边 prev -> curr。
        超过 45 分钟且非同主题则视为事件边界，不强行连边。"""
        if not prev_id or not curr_id or int(prev_id) == int(curr_id):
            return 0.0
        gap = max(0.0, float(gap_sec))
        if gap > 2700.0 and not same_topic:
            return 0.0
        if gap > 7 * DAY:
            return 0.0
        w = max(0.20, min(0.55, 0.45 * math.exp(-gap / 3600.0))) if gap <= 2700.0 else 0.30
        return self.store.add_edge(int(prev_id), int(curr_id), rel="next", amount=w, now=now)

    def link_self_action(self, nid: int, content: str, entity: str = "",
                         amount: float = 0.22, now: float | None = None) -> None:
        """把一条自身动作与近期 self 胞体里共享实体/关键词的串成突触 + 有向时序链（建仓 → 提止损 → 止盈）。"""
        if not nid:
            return
        self.index.sync()
        target = self.index.tokens_of.get(int(nid)) or set(keywords(content, 16))
        if entity:
            target |= set(keywords(entity, 8))
        now = time.time() if now is None else float(now)
        rows = self.store.neurons(
            "who = 'self' AND id != ? AND created >= ?",
            (int(nid), now - 3 * DAY), limit=20, order="created DESC", with_vec=False,
        )
        linked = 0
        for r in rows:
            other = self.index.tokens_of.get(int(r["id"])) or set((r.get("keys") or "").split())
            shared = (target & other) - {"usdt", "usdc", "busd", "perp"}
            if not shared:
                continue
            rid = int(r["id"])
            self.store.strengthen(int(nid), rid, amount, now)
            # 时间顺序建有向 next 边：旧事件 -> 新事件
            r_ts = float(r.get("created") or 0.0)
            if r_ts <= now:
                self.link_temporal(rid, int(nid), gap_sec=now - r_ts, same_topic=True, now=now)
            else:
                self.link_temporal(int(nid), rid, gap_sec=r_ts - now, same_topic=True, now=now)
            linked += 1
            if linked >= 4:
                break

    def link_person(self, nid: int, who: str, amount: float = 0.08, now: float | None = None) -> None:
        """同一个人的最近几条记忆（不分群聊/私聊）之间搭一条突触：想起他，就会顺带想起他的事。"""
        if not who:
            return
        if who == "self":
            n = self.store.get_neuron(int(nid))
            if n:
                self.link_self_action(int(nid), str(n.get("content") or ""), amount=amount, now=now)
            return
        rows = self.store.neurons("who = ? AND id != ?", (who, int(nid)), limit=4, with_vec=False)
        for r in rows:
            self.store.strengthen(nid, int(r["id"]), amount, now)

    # ---- 检索 ----

    def recent_for_people(self, uids: list[str], *, session: str = "",
                          whitelisted: bool = False, limit: int = 12) -> list[dict]:
        """取本轮参与者（含 self）当前会话可见的最近几条记忆，供提炼时做矛盾覆写（supersedes）比对。"""
        targets = [str(u) for u in dict.fromkeys(uids) if u]
        if "self" not in targets:
            targets.append("self")
        if not targets:
            return []
        placeholders = ",".join("?" * len(targets))
        rows = self.store.neurons(
            f"kind IN ('episodic', 'self') AND who IN ({placeholders})",
            tuple(targets), limit=max(limit * 2, 16), order="last_fire DESC", with_vec=False,
        )
        out = [r for r in rows if can_access(r, session, whitelisted)]
        return out[:limit]

    def supersede(self, ids: list[int], replaced_by: int | None = None,
                  now: float | None = None) -> int:
        """旧状态被新事实覆写：把关联突触迁到新胞体上，再删除过时胞体。"""
        rep = int(replaced_by) if replaced_by else None
        victims = [int(i) for i in dict.fromkeys(ids) if i and int(i) != rep]
        if not victims:
            return 0
        now = time.time() if now is None else float(now)
        valid: list[int] = []
        for vid in victims:
            if self.store.get_neuron(vid) is None:
                continue
            valid.append(vid)
            if rep is not None:
                for nb, w, _last in self.store.neighbors(vid, limit=12):
                    if nb != rep and nb not in victims:
                        self.store.strengthen(rep, nb, w * 0.6, now)
        if not valid:
            return 0
        self.store.delete_neurons(valid)
        return len(valid)

    def recall(self, query: str, *, who: str = "", session: str = "", qvec: list[float] | None = None,
               mood: float = 0.0, gain: float = 1.0, bond: float = 0.0,
               primed: dict[int, float] | None = None,
               names_map: dict[str, str] | None = None, owner_qq: str = "",
               whitelisted: bool = False,
               limit: int | None = None, now: float | None = None,
               reinforce: bool = True) -> list[dict]:
        """四路种子（IDF 倒排 + 向量 + 人物/实体图谱 + 三层工作记忆）+ 两跳扩散激活 + MMR 多样性重排。"""
        now = time.time() if now is None else float(now)
        limit = int(limit or self.limit)
        self.index.sync()
        by_id = self.index.neurons
        if not by_id:
            wants_self = bool(_SELF_ACTION_QUERY_RE.search(query or ""))
            self.last_meta = {
                "confidence": "none",
                "max_act": 0.0,
                "direct_hits": 0,
                "wants_self_action": wants_self,
                "needs_memory": bool(wants_self or _FACT_QUERY_RE.search(query or "")),
                "tot_hints": [],
            }
            return []

        kw_map = self.index.lexical_scores(query)
        vec_map = self.index.vector_scores(qvec, self.cos_floor)
        primed = primed or {}
        who = str(who or "")
        wants_self_action = bool(_SELF_ACTION_QUERY_RE.search(query or ""))

        # 认出话里提到的人（含昵称/主人别名 → uid）
        people = self.index.detect_people(query, current_uid=who, names_map=names_map, owner_qq=owner_qq)
        mentioned_others = people - ({who} if who else set())

        # 只收集至少在某一路有信号的候选胞体，避免全表白算
        candidate_ids: set[int] = set(kw_map) | set(vec_map) | set(primed)
        if wants_self_action:
            candidate_ids |= self.index.by_kind.get("action", set())
        for p_uid in people:
            candidate_ids |= self.index.by_who.get(p_uid, set())

        act: dict[int, float] = {}
        direct_hit: set[int] = set()
        for nid in candidate_ids:
            n = by_id.get(nid)
            if not n:
                continue
            if not can_access(n, session, whitelisted):
                continue

            kw = kw_map.get(nid, 0.0)
            vsim = vec_map.get(nid, 0.0)
            # 词面与向量互补融合：两边都命中时有共现加成
            sim = max(kw, vsim) + 0.12 * min(kw, vsim)
            p = primed.get(nid, 0.0)
            n_who = str(n.get("who") or "")
            r = self.retrievability(n, now)
            imp_norm = float(n.get("importance") or 3.0) / 10.0

            # 人物/实体图谱激活：话里点名问起某个人（「梅朵最近咋样」「哈基咪呢」），
            # 直接激活那个人跨会话的语义画像与近期记忆，哪怕句里没复述旧话题词
            entity_seed = 0.0
            if n_who and n_who in mentioned_others:
                if n.get("kind") == "semantic":
                    entity_seed = 0.34 * (0.6 + 0.4 * r) + 0.08 * imp_norm
                elif n.get("open"):
                    entity_seed = 0.32 * (0.6 + 0.4 * r)
                else:
                    entity_seed = 0.26 * r + 0.06 * imp_norm

            if sim <= 0.0 and p <= 0.0 and entity_seed <= 0.0:
                continue
            if sim > 0.0 or entity_seed >= 0.24:
                direct_hit.add(nid)
            if wants_self_action and n.get("kind") == "action":
                direct_hit.add(nid)  # self 动作查询时动作胞体拿满直接命中席位

            a = max(sim, entity_seed) * (0.55 + 0.45 * r) * (0.7 + 0.3 * float(n["strength"]))
            if entity_seed > 0:
                a += 0.06
            # 自身动作是自传体事实：问「你是做了什么/卖飞了吗」时优先于提问者自己的旧话
            if n.get("kind") == "action" and sim > 0:
                a += 0.18 if wants_self_action else 0.10
                age_hours = max(0.0, now - float(n["created"])) / 3600.0
                if age_hours <= 72.0:
                    a += 0.12 * math.exp(-age_hours / 36.0)
            if n_who == "self" and sim > 0 and wants_self_action:
                a += 0.12
            if sim > 0 and who and n_who == who:
                speaker_bonus = 0.12 + min(0.08, max(0.0, float(bond)) * 0.15)
                if wants_self_action and n_who != "self":
                    speaker_bonus *= 0.5  # 防止提问者旧话压死机器人自己的行为记录
                a += speaker_bonus
            elif p > 0 and who and n_who == who:
                a += 0.05  # 工作记忆里正聊着的本人话题跨会话延续
            # 语义记忆（长期认识）比零散情景更概括，轻微加分
            if n.get("kind") == "semantic" and (sim > 0 or entity_seed > 0):
                a += 0.05
            if mood and n["valence"]:
                a += self.mood_congruence * mood * float(n["valence"])
            a += p
            if a > 0:
                act[nid] = a * gain

        # 种子：取前 10 个，沿突触 + 有向时序边 + 实体图谱做个性化 PageRank 多跳联想
        seeds = sorted(act.items(), key=lambda x: -x[1])[:10]
        frontier = dict(seeds)
        for _ in range(max(0, self.hops)):
            nxt: dict[int, float] = {}
            for nid, a in frontier.items():
                if a * self.spread < self.min_act * 0.5:
                    continue
                for nb, w, _last in self.store.neighbors(nid, limit=8):
                    nb_n = by_id.get(nb)
                    if not nb_n:
                        continue
                    if not can_access(nb_n, session, whitelisted):
                        continue
                    gain_nb = a * w * self.spread
                    nb_who = str(nb_n.get("who") or "")
                    if who and nb_who not in ("", "self", who) and nb_who not in mentioned_others and nb_n.get("kind") == "episodic":
                        gain_nb *= 0.72  # 跨人无关情景联想温和打折，防枢纽串人但允许共同事件联想
                    if gain_nb > nxt.get(nb, 0.0):
                        nxt[nb] = gain_nb
                # 有向时序/因果边扩散（TCM 前向不对称：前因 → 后果 1.15x，后果 → 前因 0.72x）
                for dst, rel, w, _last in self.store.out_edges(nid, limit=6):
                    nb_n = by_id.get(dst)
                    if not nb_n or not can_access(nb_n, session, whitelisted):
                        continue
                    mult = 1.25 if rel == "contradict" else 1.15
                    gain_nb = a * w * self.spread * mult
                    if gain_nb > nxt.get(dst, 0.0):
                        nxt[dst] = gain_nb
                for src, rel, w, _last in self.store.in_edges(nid, limit=4):
                    nb_n = by_id.get(src)
                    if not nb_n or not can_access(nb_n, session, whitelisted):
                        continue
                    mult = 0.72
                    gain_nb = a * w * self.spread * mult
                    if gain_nb > nxt.get(src, 0.0):
                        nxt[src] = gain_nb
            for nb, g in nxt.items():
                g *= 0.5 + 0.5 * self.retrievability(by_id[nb], now)
                act[nb] = max(act.get(nb, 0.0), g) if nb not in frontier else act[nb] + g * 0.3
            frontier = nxt

        # HippoRAG 风格实体二分图 + PPR 多跳补充：发现无显式突触但经由罕见实体/多跳可达的关联记忆
        if seeds:
            ppr_map = self.index.ppr_associate(
                dict(seeds),
                allowed_fn=lambda n: can_access(n, session, whitelisted),
                alpha=0.50,
                steps=4,
            )
            for nb, p_score in ppr_map.items():
                nb_n = by_id.get(nb)
                if not nb_n:
                    continue
                g = p_score * (0.5 + 0.5 * self.retrievability(nb_n, now))
                nb_who = str(nb_n.get("who") or "")
                if who and nb_who not in ("", "self", who) and nb_who not in mentioned_others and nb_n.get("kind") == "episodic":
                    g *= 0.72
                if g > act.get(nb, 0.0):
                    act[nb] = g

        pool = [(nid, a) for nid, a in act.items() if a >= self.min_act]
        pool.sort(key=lambda x: -x[1])

        # MMR（最大边缘相关）多样性选择 + 纯联想槽位上限：既抓最相关，又不让同义重复记忆霸占全部槽位
        picked: list[tuple[int, float]] = []
        assoc_cap = min(2, max(1, limit // 2))
        assoc_used = 0
        candidates = pool[: max(limit * 4, 16)]
        # 为自我动作预留槽位：普通查询保底 1 条，问自己干过什么时保底 2 条，别被闲聊挤出 Top-K。
        action_quota = min(limit, 2 if wants_self_action else 1)
        action_picked = 0
        for aid, aa in list(candidates):
            if action_picked >= action_quota:
                break
            if by_id[aid].get("kind") == "action" and aid in direct_hit:
                candidates.remove((aid, aa))
                picked.append((aid, aa))
                action_picked += 1
        while candidates and len(picked) < limit:
            best_idx = -1
            best_mmr = -1e9
            for idx, (nid, a) in enumerate(candidates):
                if nid not in direct_hit and assoc_used >= assoc_cap:
                    # 只有直接命中已经全选完、槽位还没满时才放开纯联想上限
                    if any(cid in direct_hit for cid, _ in candidates):
                        continue
                red = max((self.index.similarity(nid, pid) for pid, _ in picked), default=0.0)
                # 高度同义（>=0.65）强力压制，普通相关按 (1 - mmr_lambda) 惩罚冗余
                penalty = (1.0 - self.mmr_lambda) * red + (0.35 * red if red >= 0.65 else 0.0)
                score = a - penalty
                if score > best_mmr:
                    best_mmr = score
                    best_idx = idx
            if best_idx < 0:
                break
            nid, a = candidates.pop(best_idx)
            if nid not in direct_hit:
                assoc_used += 1
            picked.append((nid, a))

        out: list[dict] = []
        for nid, a in picked:
            n = by_id[nid]
            out.append({
                "id": nid, "content": n["content"], "who": n["who"], "kind": n["kind"],
                "session": n.get("session", ""),
                "act": round(a, 3), "valence": n["valence"], "open": n["open"],
                "ago_days": round((now - float(n["created"])) / DAY, 1),
                "r": round(self.retrievability(n, now), 3),
            })
        if reinforce and out:
            self.reinforce([o["id"] for o in out[:3]], now)

        # 元记忆监控（Metamemory）：评估本次检索置信度 + 舌尖效应（亚阈值模糊线索）
        max_act = float(out[0]["act"]) if out else 0.0
        direct_cnt = sum(1 for o in out if o["id"] in direct_hit)
        if not out:
            conf = "none"
        elif max_act >= 0.50 and direct_cnt >= 1:
            conf = "high"
        elif max_act >= 0.32 and direct_cnt >= 1:
            conf = "medium"
        else:
            conf = "low"
        tot_hints: list[dict] = []
        if not out and act:
            sub = [
                (nid, a) for nid, a in act.items()
                if 0.13 <= a < self.min_act and nid in by_id
            ]
            sub.sort(key=lambda x: -x[1])
            for nid, a in sub[:2]:
                n = by_id[nid]
                tot_hints.append({
                    "id": nid, "content": n["content"], "kind": n["kind"],
                    "act": round(a, 3),
                    "ago_days": round((now - float(n["created"])) / DAY, 1),
                })
        self.last_meta = {
            "confidence": conf,
            "max_act": round(max_act, 3),
            "direct_hits": direct_cnt,
            "wants_self_action": wants_self_action,
            "needs_memory": bool(wants_self_action or _FACT_QUERY_RE.search(query or "")),
            "tot_hints": tot_hints,
        }
        return out

    def reinforce(self, ids: list[int], now: float | None = None) -> None:
        """被想起 = 再巩固：遵守间隔重复冷却，短时间反复命中不再指数膨胀 stability。"""
        now = time.time() if now is None else float(now)
        grown: list[int] = []
        for nid in ids:
            n = self.store.get_neuron(nid)
            if not n:
                continue
            elapsed = max(0.0, now - float(n["last_fire"]))
            r = self.retrievability(n, now)
            if elapsed < self.reinforce_cooldown and r >= 0.94:
                continue
            max_stab = 730.0 if float(n["importance"]) >= 8.0 else 365.0
            self.store.update_neuron(
                nid,
                last_fire=now,
                fires=int(n["fires"]) + 1,
                stability=min(max_stab, float(n["stability"]) * (1.0 + 0.65 * (1.0 - r))),
                strength=min(1.0, float(n["strength"]) + 0.03),
            )
            grown.append(nid)
        if len(grown) >= 2:
            self.link(grown[:4], 0.025, now)

    # ---- 好奇心的原料：没下文的事 ----

    def open_loops(self, now: float | None = None, min_age_hours: float = 6.0,
                   max_age_days: float = 14.0, limit: int = 5) -> list[dict]:
        now = time.time() if now is None else float(now)
        if max_age_days > 0:
            return self.store.neurons(
                "open = 1 AND created <= ? AND last_fire >= ?",
                (now - min_age_hours * 3600.0, now - max_age_days * DAY),
                limit=limit, order="importance DESC, created DESC", with_vec=False,
            )
        return self.store.neurons(
            "open = 1 AND created <= ?", (now - min_age_hours * 3600.0,),
            limit=limit, order="importance DESC, created DESC", with_vec=False,
        )

    def close_loop(self, nid: int) -> None:
        self.store.update_neuron(int(nid), open=0)

    # ---- 遗忘（睡眠时调用） ----

    def forget(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        loops_closed = self.store.close_stale_loops(now - 14.0 * DAY, max_importance=7.5)
        rows = self.store.neurons("", (), limit=self.max_neurons * 2, with_vec=False,
                                  order="last_fire ASC")
        doomed: list[int] = []
        for n in rows:
            if self.retrievability(n, now) >= self.forget_r:
                continue
            # 豁免：重要的、刻骨铭心的、反复想起过的
            if float(n["importance"]) >= 7 or abs(float(n["valence"])) >= 0.6 or int(n["fires"]) >= 4:
                continue
            doomed.append(int(n["id"]))
        # 容量上限：超了就从「最不可能想起」的开始删
        alive = len(rows) - len(doomed)
        if alive > self.max_neurons:
            rest = sorted((n for n in rows if int(n["id"]) not in set(doomed)),
                          key=lambda n: self.retrievability(n, now) * float(n["importance"]))
            doomed.extend(int(n["id"]) for n in rest[: alive - self.max_neurons])
        self.store.delete_neurons(doomed)

        # 突触衰减：久不共激活就变弱，弱到一定程度断开
        dropped: list[tuple[int, int]] = []
        decayed = 0
        for a, b, w, last in self.store.synapses():
            k = 0.5 ** (max(0.0, now - last) / (self.syn_half_days * DAY))
            nw = w * k
            if nw < 0.05:
                dropped.append((a, b))
            elif nw < w - 1e-4:
                self.store.set_synapse(a, b, nw, now)
                decayed += 1
        self.store.drop_synapses(dropped)
        return {
            "forgot": len(doomed),
            "loops_closed": loops_closed,
            "synapses_dropped": len(dropped),
            "synapses_decayed": decayed,
        }

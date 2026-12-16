#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""core.py — Brain：把内分泌、记忆网络、驱力、海马体编码、跨会话短时流、睡眠串成一个器官。

bot_core 只和这一个对象打交道：

    brain.perceive(uid, text, session)              # 收到一条冲着它来的消息
    note = await brain.recall_note(session, uid, q) # 回复前：想起了什么（跨群/跨私聊注入 prompt）
    brain.observe_turn(session, uid, name, q, a)    # 回复后：写全局短时流 + 海马体缓冲
    brain.drive_note()                              # 主动开口时：此刻内心想什么
    brain.readout()                                 # (valence, arousal)，emotion.py 读它
    spawn(brain.run())                              # 后台：定时冲刷缓冲 + 夜里睡觉

所有和模型/网络有关的调用都可能失败：失败就降级（规则提炼 / 关键词检索），**绝不影响聊天**。
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import math
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import encode as enc
from .drives import Drives
from .embed import Embedder, pack
from .endocrine import CN, HORMONES, Endocrine
from .index import tokenize
from .memory import MemoryNet, _SECRET_RE, can_access, canon_session
from .store import BrainStore

log = logging.getLogger("selfbot.brain")

AskFn = Callable[[list[dict]], Awaitable[str]]

_QUESTION_RE = re.compile(r"[?？]|吗$|呢$|什么|怎么|为什么|哪|几")
_WARM_RE = re.compile(r"抱抱|贴贴|想你|陪我|晚安|早安|爱你|难过|委屈|心情不好|好累")
_CROSS_REF_RE = re.compile(r"刚才|刚刚|群里|隔壁群|私聊|那边|前面说|之前说|聊什么|聊啥")


class Brain:
    def __init__(self, cfg: dict[str, Any] | None = None, *, llm_cfg: dict | None = None,
                 http=None, ask: AskFn | None = None, base_dir: str | Path | None = None,
                 owner_qq: str = "", self_name: str = "你",
                 resolve_name: Callable[[str], str] | None = None):
        self.cfg = dict(cfg or {})
        self.enabled = bool(self.cfg.get("enable", False))
        raw = Path(str(self.cfg.get("db_path") or "brain.db")).expanduser()
        if not raw.is_absolute() and base_dir:
            raw = Path(base_dir) / raw
        self.store = BrainStore(str(raw))
        self.endo = Endocrine(self.store, self.cfg)
        mcfg = dict(self.cfg.get("memory") or {})
        self.memory = MemoryNet(self.store, mcfg)
        self.drives = Drives(self.store, self.endo, self.memory, self.cfg.get("drives") or {})
        self.embedder = Embedder(self.cfg.get("embedding") or {}, llm_cfg, http)
        self.ask = ask
        self.resolve_name = resolve_name
        self.owner_qq = str(owner_qq or "")
        self.self_name = str(self.cfg.get("self_name") or self_name or "你")
        self.batch_turns = int(mcfg.get("batch_turns", 4) or 4)
        self.flush_sec = float(mcfg.get("flush_sec", 300) or 300)
        self.prime_min = float(mcfg.get("working_memory_min", 15) or 15)
        self.user_prime_min = float(mcfg.get("user_working_memory_min", 45) or 45)
        scfg = dict(self.cfg.get("sleep") or {})
        self.sleep_hours = (int(scfg.get("hour_start", 3)), int(scfg.get("hour_end", 6)))
        self.sleep_consolidate = bool(scfg.get("consolidate", True))
        self.sleep_drift = float(scfg.get("drift_rate", 0.01))
        self._buf: dict[str, list[dict]] = {}
        self._flushing: set[str] = set()
        # 三层前额叶工作记忆：当前会话 + 说话人跨会话焦点 + 大脑全局最近焦点
        self._wm: dict[str, tuple[dict[int, float], float]] = {}
        self._wm_user: dict[str, tuple[dict[int, float], float]] = {}
        self._wm_global: tuple[dict[int, float], float] = ({}, 0.0)
        self._names: dict[str, str] = self.store.names()
        self._whitelist: set[str] = {
            canon_session(x) for x in (self.cfg.get("whitelist") or []) if canon_session(x)
        }
        for k, val, _ts in self.store.kv_prefix("wl:"):
            s = canon_session(k[3:])
            if not s:
                continue
            if val > 0:
                self._whitelist.add(s)
            else:
                self._whitelist.discard(s)
        self._tasks: set[asyncio.Task] = set()
        self._sync_hooks: list[list[Any]] = []
        self._last_encoded: dict[str, tuple[int, float]] = {}
        if self.enabled and self.store.count()[0] > 0 and not self.store.kv_get("schema:heal_v2"):
            try:
                self.heal_legacy_state()
            except Exception as exc:  # noqa: BLE001
                log.debug("brain 自愈迁移失败：%s", exc)

    def _remember_name(self, uid: str, name: str, now: float | None = None) -> None:
        uid = str(uid or "").strip()
        name = str(name or "").strip()
        if not uid or not name or name == uid or uid == "self":
            return
        if self._names.get(uid) == name:
            return
        self._names[uid] = name
        try:
            self.store.set_name(uid, name, now)
        except Exception:
            pass

    def _display_who(self, who: str) -> str:
        who = str(who or "").strip()
        if not who:
            return ""
        if who == "self":
            return self.self_name
        if who in self._names:
            return self._names[who]
        cached = self.store.get_name(who)
        if cached:
            self._names[who] = cached
            return cached
        if self.resolve_name is not None:
            try:
                resolved = str(self.resolve_name(who) or "").strip()
            except Exception:
                resolved = ""
            if resolved and resolved != who:
                self._remember_name(who, resolved)
                return resolved
        return who

    def _flush_other_sessions_for(self, uid: str, current_session: str, now: float) -> None:
        """同一个人换了聊天窗口（如刚在群里说完又来私聊）：把旧窗口没来得及提炼的缓冲立刻提炼。"""
        if not uid:
            return
        for sess, buf in list(self._buf.items()):
            if sess != current_session and buf and any(t.get("uid") == uid for t in buf):
                self._spawn(self.flush(sess, now))

    # ------------------------------------------------------------------ 白名单

    def is_whitelisted(self, session: str) -> bool:
        """该会话是否在记忆白名单中（白名单私聊或白名单私人群不受敏感隔离限制，能获取所有记忆）。"""
        s = canon_session(session)
        return bool(s and s in self._whitelist)

    def set_whitelist(self, session: str, enabled: bool, now: float | None = None) -> str:
        """开启或关闭某个会话（g群号 / pQQ号）的记忆白名单，持久化到 brain.db。"""
        s = canon_session(session)
        if not s:
            return ""
        if enabled:
            self._whitelist.add(s)
        else:
            self._whitelist.discard(s)
        self.store.kv_set(f"wl:{s}", 1.0 if enabled else 0.0, now)
        return s

    def list_whitelist(self) -> list[str]:
        return sorted(self._whitelist)

    # ------------------------------------------------------------------ 感知

    def perceive(self, uid: str, text: str, session: str = "", *, mentioned: bool = False,
                 now: float | None = None) -> None:
        """有人冲着它说话了：有人理 → 孤独回落；被问 → 注意力上来；被 @ → 警觉。"""
        if not self.enabled:
            return
        try:
            now_f = time.time() if now is None else float(now)
            uid = str(uid or "")
            self._flush_other_sessions_for(uid, str(session or ""), now_f)
            self.drives.social(now_f)
            self.endo.stimulate("chat", uid, now=now_f)
            if mentioned:
                self.endo.stimulate("mentioned", uid, now=now_f)
            t = text or ""
            if _QUESTION_RE.search(t):
                self.endo.stimulate("question", uid, now=now_f)
            if _WARM_RE.search(t):
                self.endo.stimulate("warm", uid, now=now_f)
        except Exception as exc:  # noqa: BLE001
            log.debug("brain.perceive 失败：%s", exc)

    def feel(self, kind: str, uid: str = "", scale: float = 1.0, now: float | None = None) -> None:
        """情绪事件（被夸/被呛/办成事…）→ 激素。emotion.py 的 add() 走这里。"""
        if not self.enabled:
            return
        try:
            self.endo.stimulate(kind, str(uid or ""), scale=scale, now=now)
            if kind in ("fun", "novel"):
                self.drives.novel(now)
        except Exception as exc:  # noqa: BLE001
            log.debug("brain.feel 失败：%s", exc)

    def readout(self, now: float | None = None) -> tuple[float, float]:
        """情绪读出 = 激素 + 驱力（孤独让人低落，无聊让人没劲）。"""
        v, a = self.endo.readout(now)
        try:
            d = self.drives.state(now)
            v -= 0.18 * max(0.0, d["loneliness"] - 0.3)
            a -= 0.12 * max(0.0, d["boredom"] - 0.4)
        except Exception:
            pass
        return max(-1.0, min(1.0, v)), max(0.0, min(1.0, a))

    # ------------------------------------------------------------------ 回忆

    def _primed(self, session: str, uid: str = "", now: float | None = None) -> dict[int, float]:
        """合并三层前额叶工作记忆：当前会话 + 当前说话人跨会话焦点 + 全局最近焦点。"""
        now_f = time.time() if now is None else float(now)
        merged: dict[int, float] = {}

        got = self._wm.get(session)
        if got:
            ids, ts = got
            left = 1.0 - (now_f - ts) / (self.prime_min * 60.0)
            if left <= 0:
                self._wm.pop(session, None)
            else:
                for k, v in ids.items():
                    merged[k] = max(merged.get(k, 0.0), v * left)

        if uid:
            ugot = self._wm_user.get(str(uid))
            if ugot:
                ids, ts = ugot
                left = 1.0 - (now_f - ts) / (self.user_prime_min * 60.0)
                if left <= 0:
                    self._wm_user.pop(str(uid), None)
                else:
                    for k, v in ids.items():
                        merged[k] = max(merged.get(k, 0.0), v * left * 0.85)

        g_ids, g_ts = self._wm_global
        if g_ids and g_ts > 0:
            left = 1.0 - (now_f - g_ts) / (self.prime_min * 60.0)
            if left > 0:
                for k, v in g_ids.items():
                    merged[k] = max(merged.get(k, 0.0), v * left * 0.6)
        return merged

    def _update_wm(self, session: str, uid: str, weight_map: dict[int, float], now: float) -> None:
        if not weight_map:
            return
        if session:
            self._wm[session] = (dict(weight_map), now)
        if uid and uid != "self":
            prev, prev_ts = self._wm_user.get(uid, ({}, 0.0))
            decay = max(0.0, 1.0 - (now - prev_ts) / (self.user_prime_min * 60.0)) if prev_ts else 0.0
            combined = {k: v * decay for k, v in prev.items() if v * decay >= 0.03}
            for k, v in weight_map.items():
                combined[k] = max(combined.get(k, 0.0), v)
            top = dict(sorted(combined.items(), key=lambda x: -x[1])[:10])
            self._wm_user[uid] = (top, now)
        self._wm_global = (dict(list(weight_map.items())[:8]), now)

    def recall_stream(self, session: str, uid: str, query: str,
                      recalled_neurons: list[dict] | None = None,
                      now: float | None = None, limit: int = 2) -> list[str]:
        """从全局短时流（含其他会话尚未提炼的缓冲）里捞 0~2 条刚在别处发生的相关对话。

        作用：弥合「在 A 群刚聊了两句还没满 batch_turns，立刻切到私聊/B 群接着说」的空窗期，
        同时绝不把整段聊天记录塞进上下文。
        """
        now_f = time.time() if now is None else float(now)
        uid_s = str(uid or "")
        viewer = canon_session(session)
        wl = self.is_whitelisted(viewer)
        qtoks = set(tokenize(query, limit=14))
        people = self.memory.index.detect_people(
            query, current_uid=uid_s, names_map=self._names, owner_qq=self.owner_qq,
        )
        mentioned_others = people - ({uid_s} if uid_s else set())
        wants_cross = bool(_CROSS_REF_RE.search(query or ""))

        # 收集其他会话的短时候选：先看内存里还没 flush 的缓冲，再看最近 6 小时的全局流
        raw_entries: list[dict] = []
        seen_keys: set[tuple[str, str, str]] = set()
        for sess, buf in self._buf.items():
            if canon_session(sess) == viewer:
                continue
            for t in reversed(buf):
                key = (sess, str(t.get("uid") or ""), str(t.get("q") or "")[:60])
                if key not in seen_keys:
                    seen_keys.add(key)
                    raw_entries.append({
                        "ts": float(t.get("ts") or now_f), "session": sess,
                        "who": str(t.get("uid") or ""), "name": str(t.get("name") or ""),
                        "text": str(t.get("q") or ""), "answer": str(t.get("a") or ""),
                    })
        for row in self.store.stream_since(now_f - 6 * 3600.0, limit=120):
            sess = str(row.get("session") or "")
            if canon_session(sess) == viewer:
                continue
            key = (sess, str(row.get("who") or ""), str(row.get("text") or "")[:60])
            if key not in seen_keys:
                seen_keys.add(key)
                raw_entries.append(row)

        if not raw_entries:
            return []

        existing_toks = [
            set(tokenize(str(m.get("content") or ""), limit=20))
            for m in (recalled_neurons or [])
        ]
        scored: list[tuple[float, str]] = []
        for e in raw_entries:
            esess = canon_session(str(e.get("session") or ""))
            ewho = str(e.get("who") or "")
            q_text = str(e.get("text") or "").strip()
            a_text = str(e.get("answer") or "").strip()
            if not q_text:
                continue
            # 敏感隔离：私聊进来的短时流默认敏感隔离，只有白名单会话能跨出去读；群聊产生的短时流默认全共享
            if not wl and (esess.startswith("p") or _SECRET_RE.search(q_text)):
                continue
            combined = f"{q_text} {a_text}"
            etoks = set(tokenize(combined, limit=24))
            if not etoks:
                continue
            # 如果长期记忆胞体已经覆盖了同一件事，不重复塞短时流
            if any(len(etoks & mt) / max(1, min(len(etoks), len(mt))) >= 0.75 for mt in existing_toks if mt):
                continue

            overlap = len(qtoks & etoks) / max(1, len(qtoks)) if qtoks else 0.0
            age_min = max(0.0, now_f - float(e.get("ts") or now_f)) / 60.0
            recency = math.exp(-age_min / 90.0)  # 90 分钟特征衰减

            score = 0.0
            if overlap > 0:
                score += 0.65 * overlap + 0.25 * recency
            if ewho and ewho in mentioned_others:
                score += 0.35 + 0.20 * recency
            if uid_s and ewho == uid_s and age_min <= 45.0:
                # 同一个人刚在另一个窗口说过话，切过来接着聊
                score += 0.28 * math.exp(-age_min / 20.0)
            if wants_cross and age_min <= 120.0:
                score += 0.25 * recency

            if score < 0.32:
                continue
            who_name = str(e.get("name") or "") or self._display_who(ewho) or "有人"
            where_tag = "私聊里" if esess.startswith("p") else "群里"
            snippet = f"在{where_tag}{who_name}刚聊到：{q_text[:70]}"
            if a_text:
                snippet += f"（{self.self_name}回了：{a_text[:50]}）"
            scored.append((score, snippet))

        scored.sort(key=lambda x: -x[0])
        out: list[str] = []
        for _sc, text in scored:
            if len(out) >= limit:
                break
            if text not in out:
                out.append(text)
        return out

    async def recall(self, session: str, uid: str, query: str, *, limit: int | None = None,
                     now: float | None = None) -> list[dict]:
        if not self.enabled or not (query or "").strip():
            return []
        now = time.time() if now is None else float(now)
        uid_s = str(uid or "")
        qvec = await self.embedder.embed(query) if self.embedder.available else None
        mood, _ = self.readout(now)
        bond = max(0.0, self.endo.bond(uid_s, now) - self.endo.setpoint("oxytocin")) if uid_s else 0.0
        wl = self.is_whitelisted(session)
        items = self.memory.recall(
            query, who=uid_s, session=str(session or ""), qvec=qvec, mood=mood,
            gain=self.endo.recall_gain(now), bond=bond,
            primed=self._primed(session, uid_s, now),
            names_map=self._names, owner_qq=self.owner_qq,
            whitelisted=wl,
            limit=limit, now=now,
        )
        # 前额叶：这轮想起的同步写进「当前会话 + 说话人跨会话 + 全局」三层工作记忆
        wm_weights = {it["id"]: min(0.22, it["act"] * 0.4) for it in items}
        self._update_wm(session, uid_s, wm_weights, now)
        return items

    async def recall_note(self, session: str, uid: str, query: str, name: str = "") -> str:
        self._remember_name(uid, name)
        try:
            now_f = time.time()
            items = await self.recall(session, uid, query, now=now_f)
            stream_items = self.recall_stream(session, uid, query, recalled_neurons=items, now=now_f)
            meta = dict(getattr(self.memory, "last_meta", None) or {})
        except Exception as exc:  # noqa: BLE001
            log.debug("brain.recall 失败：%s", exc)
            return ""
        return enc.recall_note(items, self.self_name, stream_items=stream_items, meta=meta)

    def mood_note(self, now: float | None = None, uid: str = "") -> str:
        """身体感受（激素/亲密分量偏离基线时）。emotion.prompt 已经说了情绪词，这里只补「体感」。"""
        if not self.enabled:
            return ""
        bits = self.endo.describe(now, qq=str(uid or ""))
        return ("（身体的感觉：" + "，".join(bits) + "。别直接说出来，让它体现在语气里。）") if bits else ""

    def drive_note(self, who_name: str = "", now: float | None = None) -> str:
        if not self.enabled:
            return ""
        try:
            return self.drives.note(now, who_name)
        except Exception:
            return ""

    def behavior_bias(self, now: float | None = None) -> dict[str, float]:
        """激素与驱力对行为参数的温和调制（倍率，外层仍有硬顶预算保护）。"""
        if not self.enabled:
            return {"random_reply_mult": 1.0, "idle_mult": 1.0}
        now = time.time() if now is None else float(now)
        try:
            da_d = self.endo.level("dopamine", now) - self.endo.setpoint("dopamine")
            cort_d = self.endo.level("cortisol", now) - self.endo.setpoint("cortisol")
            dr = self.drives.state(now)
            lonely = float(dr.get("loneliness", 0.0))
            bored = float(dr.get("boredom", 0.0))
            reply_mult = 1.0 + 0.6 * da_d + 0.25 * max(0.0, bored - 0.4) - 0.8 * max(0.0, cort_d)
            idle_mult = 1.0 - 0.35 * max(0.0, lonely - 0.3) - 0.2 * max(0.0, bored - 0.4) + 0.5 * max(0.0, cort_d)
            return {
                "random_reply_mult": round(max(0.5, min(1.6, reply_mult)), 3),
                "idle_mult": round(max(0.65, min(1.4, idle_mult)), 3),
            }
        except Exception:
            return {"random_reply_mult": 1.0, "idle_mult": 1.0}

    # ------------------------------------------------------------------ 编码

    def observe_turn(self, session: str, uid: str, name: str, question: str, answer: str,
                     now: float | None = None) -> None:
        """一轮对话结束：立刻写入跨会话全局短时流 + 海马体缓冲；攒够轮次或重要时提炼成长期胞体。"""
        if not self.enabled or not (question or answer):
            return
        now = time.time() if now is None else float(now)
        uid_s = str(uid or "")
        disp_name = name or uid_s
        self._remember_name(uid_s, disp_name, now)
        try:
            self.store.stream_add(now, session, uid_s, disp_name, question or "", answer or "", kind="turn")
        except Exception as exc:  # noqa: BLE001
            log.debug("写全局短时流失败：%s", exc)
        self._flush_other_sessions_for(uid_s, str(session or ""), now)
        buf = self._buf.setdefault(session, [])
        buf.append({"uid": uid_s, "name": disp_name, "q": question or "",
                    "a": answer or "", "ts": now})
        if len(buf) > 20:
            del buf[:-20]
        if len(buf) >= self.batch_turns or enc.importance_of(question or "") >= 6:
            self._spawn(self.flush(session, now))

    def overhear(self, session: str, uid: str, name: str, text: str,
                 now: float | None = None) -> None:
        """群聊旁听（没人 @ 它）：零模型调用，只记人名并把有内容的话写入全局短时流，供跨群/私聊召回。"""
        if not self.enabled or not text:
            return
        t = (text or "").strip()
        if len(t) < 4:
            return
        now_f = time.time() if now is None else float(now)
        uid_s = str(uid or "")
        disp_name = name or uid_s
        self._remember_name(uid_s, disp_name, now_f)
        if len(t) >= 8 or enc.importance_of(t) >= 4:
            try:
                self.store.stream_add(now_f, session, uid_s, disp_name, t, "", kind="listen")
            except Exception:
                pass

    def record_action(self, summary: str, *, entity: str = "", category: str = "action",
                      importance: float = 6.5, valence: float = 0.0, arousal: float = 0.25,
                      session: str = "", now: float | None = None) -> int:
        """记录一条自己刚做完的动作（建仓/平仓/止盈/任务执行…），作为自传体事实长期可回忆。"""
        summary = (summary or "").strip()
        if not self.enabled or not summary:
            return 0
        now_f = time.time() if now is None else float(now)
        if not re.match(r"^\d{2}-\d{2}\s+\d{2}:\d{2}", summary):
            summary = f"[{time.strftime('%m-%d %H:%M', time.localtime(now_f))}] {summary}"
        extra_keys = [entity] if entity else []
        extra_keys.extend(tokenize(entity, limit=8))
        extra_keys.extend(tokenize(summary, limit=16))
        gain = self.endo.encode_gain(now_f)
        try:
            nid, _is_new = self.memory.encode(
                summary, who="self", session=session, kind=category,
                importance=importance, valence=valence, arousal=arousal,
                open_=False, secret=False, vec=None, gain=gain, now=now_f,
                extra_keys=extra_keys,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("brain.record_action 编码失败：%s", exc)
            return 0
        if not nid:
            return 0
        try:
            self.memory.link_self_action(nid, summary, entity=entity, now=now_f)
        except Exception as exc:  # noqa: BLE001
            log.debug("brain.record_action 建突触失败：%s", exc)
        if abs(float(valence)) >= 0.35:
            try:
                self.endo.stimulate("novel", now=now_f, scale=min(1.0, 0.45 + abs(float(valence)) * 0.5))
            except Exception:
                pass
        self.store.stream_add(now_f, session, "self", self.self_name,
                              f"{category}: {summary}", "", kind="action")
        self._update_wm(session, "self", {nid: 0.22}, now_f)
        if self.embedder.available:
            async def _backfill(nid: int = nid, text: str = summary, ts: float = now_f) -> None:
                try:
                    vec = await self.embedder.embed(text)
                    if vec:
                        self.store.update_neuron(nid, vec=pack(vec))
                except Exception:  # noqa: BLE001
                    pass
            self._spawn(_backfill())
        return nid

    def _spawn(self, coro) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def flush(self, session: str, now: float | None = None) -> list[int]:
        """把缓冲里的对话提炼成记忆胞体。返回写入/强化的胞体 id。"""
        if session in self._flushing:
            return []
        turns = self._buf.pop(session, [])
        if not turns:
            return []
        self._flushing.add(session)
        try:
            return await self._encode_turns(session, turns, now)
        except Exception as exc:  # noqa: BLE001
            log.warning("海马体提炼失败（这批对话没记住）：%s", exc)
            return []
        finally:
            self._flushing.discard(session)

    async def _encode_turns(self, session: str, turns: list[dict], now: float | None) -> list[int]:
        now = time.time() if now is None else float(now)
        for t in turns:
            self._remember_name(t.get("uid", ""), t.get("name", ""), now)
        wl = self.is_whitelisted(session)
        all_loops = self.memory.open_loops(now, min_age_hours=0, max_age_days=30.0, limit=16)
        loops = [n for n in all_loops if can_access(n, session, wl)][:12]
        valid_uids = {t["uid"] for t in turns if t.get("uid")}
        loop_ids = {int(n["id"]) for n in loops}
        recent_mems = [
            m for m in self.memory.recent_for_people(list(valid_uids), session=session, whitelisted=wl, limit=12)
            if int(m["id"]) not in loop_ids
        ]
        mems: list[dict] = []
        resolved: list[int] = []
        superseded: list[int] = []
        if self.ask is not None:
            try:
                text = await self.ask(
                    enc.extract_messages(turns, loops, self.self_name, self.owner_qq, recent_memories=recent_mems)
                )
                mems, resolved, superseded = enc.parse_extract_full(text)
            except Exception as exc:  # noqa: BLE001
                log.debug("海马体 LLM 提炼失败，退回规则：%s", exc)
                mems = [m for m in enc.rule_extract(turns) if not enc.is_transient_snapshot(m["content"])]
        else:
            mems = [m for m in enc.rule_extract(turns) if not enc.is_transient_snapshot(m["content"])]
        gain = self.endo.encode_gain(now)
        ids: list[int] = []
        new_count = 0
        raw_questions = " ".join(str(t.get("q") or "") for t in turns)
        turn_secret = bool(_SECRET_RE.search(raw_questions))
        for m in mems:
            who = m["who"]
            if who not in valid_uids and who != "self":
                who = next(iter(valid_uids)) if len(valid_uids) == 1 else ""
            vec = await self.embedder.embed(m["content"]) if self.embedder.available else None
            nid, is_new = self.memory.encode(
                m["content"], who=who, session=session,
                kind="self" if who == "self" else "episodic",
                importance=m["importance"], valence=m["valence"], arousal=m["arousal"],
                open_=m["open"], secret=turn_secret, vec=vec, gain=gain, now=now,
            )
            if not nid:
                continue
            ids.append(nid)
            new_count += int(is_new)
            if is_new:
                self.memory.link_person(nid, who, now=now)
        for rid in resolved:
            if rid in loop_ids:
                self.memory.close_loop(rid)
        known_ids = loop_ids | {int(r["id"]) for r in recent_mems}
        valid_superseded = [sid for sid in superseded if sid in known_ids and sid not in ids]
        if valid_superseded:
            self.memory.supersede(valid_superseded, replaced_by=ids[0] if ids else None, now=now)
            # 预测误差再巩固：旧认知被新事实推翻时，触发惊奇调制，强化新胞体稳态
            try:
                self.endo.stimulate("novel", now=now, scale=0.6)
            except Exception:
                pass
            if ids:
                cur = self.store.get_neuron(ids[0])
                if cur:
                    self.store.update_neuron(
                        ids[0],
                        importance=min(10.0, max(float(cur["importance"]), 6.5) + 0.5),
                        arousal=min(1.0, float(cur["arousal"]) + 0.25),
                    )
        # 同一批记住的 + 参与者前额叶工作记忆里当前会话可见的胞体 → 建突触
        primary_uid = next(iter(valid_uids)) if len(valid_uids) == 1 else ""
        self.memory.index.sync()
        primed = [
            pid for pid in self._primed(session, primary_uid, now).keys()
            if pid in self.memory.index.neurons and can_access(self.memory.index.neurons[pid], session, wl)
        ]
        self.memory.link(ids + primed, 0.15, now)
        # 事件分割 + 时序链：同一会话 45 分钟内连续记住的胞体用有向 next 边串联
        if ids:
            prev = self._last_encoded.get(session)
            if prev and prev[0] != ids[0]:
                self.memory.link_temporal(prev[0], ids[0], gap_sec=now - prev[1], same_topic=False, now=now)
            for i in range(len(ids) - 1):
                self.memory.link_temporal(ids[i], ids[i + 1], gap_sec=1.0, same_topic=True, now=now)
            self._last_encoded[session] = (ids[-1], now)
            for u in valid_uids:
                self._update_wm(session, u, {i: 0.18 for i in ids}, now)
        if new_count:
            self.drives.novel(now)
            self.endo.stimulate("novel", now=now, scale=min(1.0, 0.4 + 0.2 * new_count))
            log.debug("海马体：%s 记下 %d 条新记忆（共 %d 条）", session, new_count, len(ids))
        return ids

    def record_prediction_error(self, expectation: str, reality: str, *, entity: str = "",
                                magnitude: float = 0.7, session: str = "",
                                now: float | None = None) -> int:
        """预测误差驱动的主动再巩固（Schultz 1997 / Nader 2000）：
        现实与预期冲突时，拉高去甲肾上腺素与多巴胺，降低旧预期稳态并用 contradict 边连向修正记忆。
        """
        if not self.enabled or not (reality or "").strip():
            return 0
        now_f = time.time() if now is None else float(now)
        mag = max(0.1, min(1.0, float(magnitude)))
        try:
            self.endo.stimulate("novel", now=now_f, scale=mag)
            self.endo.stimulate("mentioned", now=now_f, scale=mag * 0.7)
        except Exception:
            pass
        summary = (
            f"预期修正（原预期：{expectation.strip()[:50]}）：实际是{reality.strip()[:90]}"
            if (expectation or "").strip()
            else reality.strip()[:160]
        )
        nid = self.record_action(
            summary,
            entity=entity,
            category="action",
            importance=min(10.0, 6.8 + 2.2 * mag),
            valence=-0.3 * mag,
            arousal=min(1.0, 0.35 + 0.5 * mag),
            session=session,
            now=now_f,
        )
        if nid and (entity or expectation):
            q = (entity or expectation).strip()
            prior = self.memory.recall(q, who="self", session=session, limit=3, now=now_f, reinforce=False)
            for p in prior:
                pid = int(p["id"])
                if pid == nid:
                    continue
                old = self.store.get_neuron(pid)
                if old:
                    self.store.update_neuron(pid, stability=max(0.5, float(old["stability"]) * 0.5))
                self.store.add_edge(pid, nid, rel="contradict", amount=0.6, now=now_f)
        return nid

    # ------------------------------------------------------------------ 睡眠

    def _should_sleep(self, now: float) -> bool:
        got = self.store.kv_get("sleep:last")
        if not got:
            self.store.kv_set("sleep:last", 0.0, now)
            return False
        last = got[1]
        if now - last < 20 * 3600:
            return False
        h = datetime.datetime.fromtimestamp(now).hour
        lo, hi = self.sleep_hours
        return (lo <= h < hi) or (now - last > 48 * 3600)

    async def sleep(self, now: float | None = None) -> dict:
        """一次睡眠：巩固（零散 → 认识）、遗忘、激素复位、性格漂移、短时流修剪。"""
        now = time.time() if now is None else float(now)
        self.store.kv_set("sleep:last", 1.0, now)
        for session in list(self._buf):
            await self.flush(session, now)
        report: dict[str, Any] = {"insights": 0, "rem_bridges": 0}
        if self.sleep_consolidate and self.ask is not None:
            try:
                report["insights"] = await self._consolidate(now)
            except Exception as exc:  # noqa: BLE001
                log.debug("睡眠巩固失败：%s", exc)
            try:
                report["rem_bridges"] = await self._rem_replay(now)
            except Exception as exc:  # noqa: BLE001
                log.debug("REM 跨领域重放失败：%s", exc)
        report.update(self.memory.forget(now))
        self.store.stream_prune(now - 24 * 3600.0)
        for name in HORMONES:
            avg = self.store.kv_get(f"avg:{name}")
            if avg:
                self.endo.drift_setpoint(name, avg[0], self.sleep_drift)
        self.endo.settle_sleep(now)
        self.endo.stimulate("rest", now=now)
        n, s = self.store.count()
        report.update({"neurons": n, "synapses": s})
        self.store.log("sleep", " ".join(f"{k}={v}" for k, v in report.items()), now)
        log.info("大脑睡了一觉：%s", report)
        return report

    async def _consolidate(self, now: float) -> int:
        """把新增的零散情景记忆（跨所有群和私聊汇总），带着真实人名与既有语义认识，增量归纳成长期认识。"""
        last_con = self.store.kv_get("consolidate:last")
        since = max(now - 3 * 86400, float(last_con[1]) - 3600) if last_con else (now - 3 * 86400)
        rows = self.store.neurons("kind = 'episodic' AND created >= ? AND who != ''",
                                  (since,), limit=400, with_vec=False)
        by_who: dict[str, list[dict]] = {}
        for r in rows:
            by_who.setdefault(r["who"], []).append(r)
        made = 0
        for who, items in by_who.items():
            if len(items) < 3 or who == "self":
                continue
            who_name = self._display_who(who)
            existing_sem = self.store.neurons(
                "kind = 'semantic' AND who = ?", (who,), limit=8, order="created DESC", with_vec=False,
            )
            msgs = enc.consolidate_messages(
                who_name, [i["content"] for i in items], self.self_name, existing_semantics=existing_sem,
            )
            text = await self.ask(msgs)  # type: ignore[misc]
            insights, superseded = enc.parse_consolidate_full(text)
            new_ids: list[int] = []
            for ins in insights:
                vec = await self.embedder.embed(ins["content"]) if self.embedder.available else None
                nid, is_new = self.memory.encode(
                    ins["content"], who=who, kind="semantic", importance=max(6.0, ins["importance"]),
                    valence=ins["valence"], vec=vec, now=now,
                )
                if nid:
                    new_ids.append(nid)
                    made += int(is_new)
                    for src in items[:6]:
                        self.store.strengthen(nid, int(src["id"]), 0.3, now)
            known_sem = {int(s["id"]) for s in existing_sem}
            valid_sup = [sid for sid in superseded if sid in known_sem and sid not in new_ids]
            if valid_sup:
                self.memory.supersede(valid_sup, replaced_by=new_ids[0] if new_ids else None, now=now)

        # 自身行动归纳：把最近确实做过的动作整理成 1~2 条长期自我总结（who='self', kind='semantic'）
        self_rows = self.store.neurons(
            "kind IN ('action', 'self') AND who = 'self' AND created >= ?",
            (since,), limit=100, with_vec=False,
        )
        if len(self_rows) >= 3:
            existing_self = self.store.neurons(
                "kind = 'semantic' AND who = 'self'", (), limit=8, order="created DESC", with_vec=False,
            )
            msgs = enc.consolidate_self_messages(
                [r["content"] for r in self_rows], self.self_name, existing_semantics=existing_self,
            )
            try:
                text = await self.ask(msgs)  # type: ignore[misc]
                insights, superseded = enc.parse_consolidate_full(text)
            except Exception as exc:  # noqa: BLE001
                log.debug("自身行动归纳失败：%s", exc)
                insights, superseded = [], []
            new_ids: list[int] = []
            for ins in insights:
                vec = await self.embedder.embed(ins["content"]) if self.embedder.available else None
                nid, is_new = self.memory.encode(
                    ins["content"], who="self", session="", kind="semantic",
                    importance=max(6.0, ins["importance"]), valence=ins["valence"],
                    vec=vec, now=now,
                )
                if nid:
                    new_ids.append(nid)
                    made += int(is_new)
                    for src in self_rows[:6]:
                        self.store.strengthen(nid, int(src["id"]), 0.3, now)
            known_self = {int(s["id"]) for s in existing_self}
            valid_sup = [sid for sid in superseded if sid in known_self and sid not in new_ids]
            if valid_sup:
                self.memory.supersede(valid_sup, replaced_by=new_ids[0] if new_ids else None, now=now)
        self.store.kv_set("consolidate:last", 1.0, now)
        return made

    async def _rem_replay(self, now: float) -> int:
        """REM 睡眠跨领域重放：混合不同人物与自身动作的高显著记忆，生成跨场景顿悟并搭建新突触桥。"""
        rows = self.store.neurons(
            "kind IN ('action', 'episodic', 'self') AND created >= ? AND secret = 0",
            (now - 7 * 86400.0,), limit=80, order="created DESC", with_vec=False,
        )
        if len(rows) < 4:
            return 0
        # 按情绪显著度 + 重要度排序，选出覆盖至少 2 个不同来源（kind/who）的跨领域样本
        ranked = sorted(
            rows,
            key=lambda r: float(r.get("importance") or 3.0)
            + 3.0 * float(r.get("arousal") or 0.0)
            + 2.0 * abs(float(r.get("valence") or 0.0)),
            reverse=True,
        )
        picked: list[dict] = []
        bucket_cnt: dict[str, int] = {}
        for r in ranked:
            bkey = f"{r.get('kind')}:{r.get('who')}"
            if bucket_cnt.get(bkey, 0) >= 3:
                continue
            bucket_cnt[bkey] = bucket_cnt.get(bkey, 0) + 1
            picked.append(r)
            if len(picked) >= 10:
                break
        if len(bucket_cnt) < 2 or len(picked) < 4:
            return 0
        valid_ids = {int(r["id"]) for r in picked}
        msgs = enc.rem_replay_messages(picked, self.self_name)
        text = await self.ask(msgs)  # type: ignore[misc]
        insights = enc.parse_rem_replay(text)
        bridged = 0
        for ins in insights:
            vec = await self.embedder.embed(ins["content"]) if self.embedder.available else None
            nid, is_new = self.memory.encode(
                ins["content"], who="self", kind="semantic",
                importance=max(6.5, ins["importance"]), valence=ins["valence"], vec=vec, now=now,
            )
            if not nid:
                continue
            src_ids = [bid for bid in ins.get("bridge_ids") or [] if bid in valid_ids and bid != nid]
            for bid in src_ids[:4]:
                self.store.add_edge(bid, nid, rel="causal", amount=0.4, now=now)
                self.store.strengthen(bid, nid, 0.35, now)
            if len(src_ids) >= 2:
                self.memory.link(src_ids[:4], 0.25, now)
            bridged += int(is_new) or (1 if src_ids else 0)
        return bridged

    def heal_legacy_state(self, now: float | None = None) -> dict[str, int]:
        """一次性自愈：清掉旧版遗留的瞬时交易快照、超长稳态枢纽、陈旧 open_loop 与饱和激素。"""
        now = time.time() if now is None else float(now)
        rows = self.store.neurons("", (), limit=self.memory.max_neurons, with_vec=False)
        drop_ids: list[int] = []
        closed = 0
        rescaled = 0
        for r in rows:
            nid = int(r["id"])
            content = str(r.get("content") or "")
            imp = float(r.get("importance") or 3.0)
            stab = float(r.get("stability") or 2.0)
            if enc.is_transient_snapshot(content):
                if imp < 7.0:
                    drop_ids.append(nid)
                    continue
                if r.get("open"):
                    self.store.update_neuron(nid, open=0)
                    closed += 1
            elif r.get("open") and float(r.get("last_fire") or 0) < now - 7 * 86400 and imp < 7.5:
                self.store.update_neuron(nid, open=0)
                closed += 1
            cap = 365.0 if imp >= 8.0 else 180.0
            if stab > cap:
                self.store.update_neuron(nid, stability=cap)
                rescaled += 1
        if drop_ids:
            self.store.delete_neurons(drop_ids)
        recentered = 0
        for name in HORMONES:
            sp = self.endo.setpoint(name)
            lv = self.endo.level(name, now)
            if abs(lv - sp) > 0.20:
                self.store.kv_set(f"h:{name}", sp + (lv - sp) * 0.4, now)
                recentered += 1
            avg = self.store.kv_get(f"avg:{name}")
            if avg and abs(avg[0] - sp) > 0.15:
                self.store.kv_set(f"avg:{name}", sp + (avg[0] - sp) * 0.4, now)
        self.store.kv_set("schema:heal_v2", 1.0, now)
        rep = {
            "dropped_noise": len(drop_ids),
            "closed_loops": closed,
            "rescaled_stability": rescaled,
            "recentered_hormones": recentered,
        }
        self.store.log("heal", " ".join(f"{k}={v}" for k, v in rep.items()), now)
        log.info("仿生大脑自愈完成：%s", rep)
        return rep

    def _sample_hormones(self, now: float) -> None:
        """每分钟采样一次，算约一天窗口的滑动平均，给性格漂移用。"""
        alpha = 1.0 / 1440.0
        for name in HORMONES:
            lv = self.endo.level(name, now)
            got = self.store.kv_get(f"avg:{name}")
            avg = got[0] if got else self.endo.setpoint(name)
            self.store.kv_set(f"avg:{name}", avg + (lv - avg) * alpha, now)

    def add_sync_hook(self, fn: Callable[[], Any], interval_sec: float = 300.0) -> None:
        """注册周期同步回调（如交易账本增量同步），由后台 tick() 按间隔安全执行。"""
        if callable(fn):
            self._sync_hooks.append([fn, max(30.0, float(interval_sec or 300.0)), 0.0])

    async def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else float(now)
        for session, buf in list(self._buf.items()):
            if buf and now - buf[0]["ts"] >= self.flush_sec:
                await self.flush(session, now)
        for hook in list(self._sync_hooks):
            fn, gap, last_ts = hook
            if now - last_ts >= gap:
                hook[2] = now
                try:
                    res = fn()
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as exc:  # noqa: BLE001
                    log.debug("brain sync hook 失败：%s", exc)
        self._sample_hormones(now)
        if self._should_sleep(now):
            await self.sleep(now)

    async def run(self, interval: float = 60.0) -> None:
        log.info("大脑后台循环启动（记忆 %d 条 / 突触 %d 条，embedding=%s）",
                 *self.store.count(), "开" if self.embedder.enabled else "关")
        while True:
            await asyncio.sleep(interval)
            if not self.enabled:
                continue
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001
                log.warning("大脑后台循环出错：%s", exc)

    # ------------------------------------------------------------------ 观察

    def stats(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        v, a = self.readout(now)
        n, s = self.store.count()
        lv = self.endo.levels(now)
        return {
            "valence": round(v, 2), "arousal": round(a, 2),
            "hormones": {CN[k]: (lv[k], round(self.endo.setpoint(k), 3)) for k in HORMONES},
            "drives": self.drives.state(now),
            "bonds": [(self._display_who(q), val) for q, val in self.endo.top_bonds(3, now)],
            "neurons": n, "synapses": s,
            "embedding": self.embedder.enabled,
            "whitelist": self.list_whitelist(),
            "recent": [
                {"id": r["id"], "content": r["content"], "who": r["who"],
                 "stability": round(r["stability"], 1), "open": r["open"]}
                for r in self.store.neurons("", (), limit=5, order="created DESC", with_vec=False)
            ],
            "logs": self.store.logs(3),
        }

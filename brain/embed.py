#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""embed.py — 向量化（豆包 doubao-embedding-vision，火山方舟多模态 embedding 接口）。

接口（方舟 v3）::

    POST {base_url}/embeddings/multimodal
    {"model": "doubao-embedding-vision", "input": [{"type": "text", "text": "..."}], "dimensions": 1024}
    → {"data": {"embedding": [...]}}           （有的版本 data 是列表，两种都认）

注意多模态接口会把 input 里的多段**融合成一个向量**，所以一段文本发一次请求。

失败策略：embedding 是「锦上添花」—— 超时/报错就返回 None，检索自动退回关键词联想；
连续失败多次会熔断一段时间，免得每句话都白等一次超时。
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
import time
from array import array
from collections import OrderedDict
from typing import Any

log = logging.getLogger("selfbot.brain.embed")

_LOCAL_LOCK = threading.Lock()
_LOCAL_MODELS: dict[tuple[str, str], Any] = {}

try:  # numpy 可选：有就用（快），没有就纯 Python
    import numpy as _np  # type: ignore
except Exception:  # pragma: no cover
    _np = None


def normalize(vec: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / n for x in vec]


def pack(vec: list[float] | None) -> bytes | None:
    if not vec:
        return None
    return array("f", vec).tobytes()


def unpack(blob: bytes | None) -> list[float] | None:
    if not blob:
        return None
    arr = array("f")
    arr.frombytes(blob)
    return list(arr)


def cosine(a: list[float] | None, b: list[float] | None) -> float:
    """两个都已归一化 → 点积就是余弦。维度不一致（换过模型）直接算 0。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    return float(sum(x * y for x, y in zip(a, b)))


def cosine_many(q: list[float], mat: list[list[float] | None]) -> list[float]:
    """一次算 q 和一堆向量的余弦；有 numpy 时一次矩阵乘。"""
    if not q:
        return [0.0] * len(mat)
    if _np is not None:
        dim = len(q)
        idx = [i for i, v in enumerate(mat) if v and len(v) == dim]
        out = [0.0] * len(mat)
        if idx:
            m = _np.asarray([mat[i] for i in idx], dtype=_np.float32)
            sims = m @ _np.asarray(q, dtype=_np.float32)
            for i, s in zip(idx, sims.tolist()):
                out[i] = float(s)
        return out
    return [cosine(q, v) for v in mat]


class Embedder:
    def __init__(self, cfg: dict[str, Any] | None, llm_cfg: dict[str, Any] | None = None,
                 http=None):
        cfg = dict(cfg or {})
        llm_cfg = dict(llm_cfg or {})
        self.enabled = bool(cfg.get("enable", False))
        self.provider = str(cfg.get("provider") or "http").strip().lower()
        self.model = str(
            cfg.get("model")
            or ("BAAI/bge-small-zh-v1.5" if self.provider == "local" else "doubao-embedding-vision")
        )
        self.cache_dir = str(cfg.get("cache_dir") or "").strip()
        self.threads = int(cfg.get("threads", 0) or 0)
        self.base_url = str(cfg.get("base_url") or llm_cfg.get("base_url") or "").rstrip("/")
        self.api_key = str(
            cfg.get("api_key") or llm_cfg.get("api_key")
            or os.getenv("EMBEDDING_API_KEY") or os.getenv("LLM_API_KEY") or ""
        )
        self.path = str(cfg.get("path") or "/embeddings/multimodal")
        self.dimensions = int(cfg.get("dimensions", 0) or 0)
        self.timeout = float(cfg.get("timeout", 4) or 4)
        self.http = http
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._cache_max = int(cfg.get("cache", 512) or 512)
        self._fails = 0
        self._open_until = 0.0
        if self.provider != "local" and not (self.base_url and self.api_key):
            self.enabled = False

    @property
    def available(self) -> bool:
        return self.enabled and time.time() >= self._open_until

    def _body(self, text: str) -> dict:
        if "multimodal" in self.path:
            body: dict[str, Any] = {"model": self.model, "input": [{"type": "text", "text": text}]}
        else:
            body = {"model": self.model, "input": [text]}
        if self.dimensions:
            body["dimensions"] = self.dimensions
        return body

    @staticmethod
    def _parse(obj: Any) -> list[float] | None:
        data = (obj or {}).get("data")
        if isinstance(data, list) and data:
            data = data[0]
        if isinstance(data, dict):
            emb = data.get("embedding")
            if isinstance(emb, list) and emb and isinstance(emb[0], (int, float)):
                return [float(x) for x in emb]
        return None

    def _get_local_model(self):
        key = (self.model, self.cache_dir)
        model = _LOCAL_MODELS.get(key)
        if model is not None:
            return model
        with _LOCAL_LOCK:
            model = _LOCAL_MODELS.get(key)
            if model is not None:
                return model
            from fastembed import TextEmbedding  # type: ignore
            kw: dict[str, Any] = {}
            if self.cache_dir:
                kw["cache_dir"] = self.cache_dir
            if self.threads > 0:
                kw["threads"] = self.threads
            model = TextEmbedding(model_name=self.model, **kw)
            _LOCAL_MODELS[key] = model
            return model

    def _embed_local_sync(self, text: str) -> list[float] | None:
        model = self._get_local_model()
        arr = next(iter(model.embed([text])), None)
        if arr is None:
            return None
        vec = [float(x) for x in arr.tolist()]
        if self.dimensions and 0 < self.dimensions < len(vec):
            vec = vec[: self.dimensions]
        return vec

    def embed_batch_sync(self, texts: list[str], batch_size: int = 64) -> list[list[float] | None]:
        """本地模型批量向量化（供离线重刷全库使用）。"""
        if self.provider != "local" or not self.enabled or not texts:
            return [None] * len(texts)
        model = self._get_local_model()
        clean = [(t or "").strip()[:1000] for t in texts]
        out: list[list[float] | None] = []
        for arr in model.embed(clean, batch_size=batch_size):
            vec = [float(x) for x in arr.tolist()]
            if self.dimensions and 0 < self.dimensions < len(vec):
                vec = vec[: self.dimensions]
            out.append(normalize(vec))
        return out

    async def embed(self, text: str) -> list[float] | None:
        text = (text or "").strip()[:1000]
        if not text or not self.available:
            return None
        if self.provider != "local" and self.http is None:
            return None
        if text in self._cache:
            self._cache.move_to_end(text)
            return self._cache[text]
        try:
            if self.provider == "local":
                vec = await asyncio.to_thread(self._embed_local_sync, text)
            else:
                resp = await asyncio.wait_for(
                    self.http.post(
                        self.base_url + self.path,
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        json=self._body(text),
                    ),
                    timeout=self.timeout,
                )
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                vec = self._parse(resp.json())
            if not vec:
                raise RuntimeError("返回里没有 embedding")
        except Exception as exc:  # noqa: BLE001
            self._fails += 1
            if self._fails >= 3:
                # 熔断：连挂三次就歇 10 分钟，退回关键词联想
                self._open_until = time.time() + 600
                self._fails = 0
                log.warning("embedding 连续失败，熔断 10 分钟：%s", exc)
            else:
                log.debug("embedding 失败：%s", exc)
            return None
        self._fails = 0
        vec = normalize(vec)
        self._cache[text] = vec
        if len(self._cache) > self._cache_max:
            self._cache.popitem(last=False)
        return vec

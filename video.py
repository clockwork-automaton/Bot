"""视频理解：ffmpeg 抽帧 + 字幕轨 / 语音转写（faster-whisper）。

给模型"看视频"的近似做法：

  1. 用 ffprobe 读时长、分辨率、音轨与字幕轨；
  2. 按时间均匀抽 ~10 帧（默认 640px 内），当作普通图片附给模型；
  3. 有文本字幕轨就直接抽出来；没有就把音轨转成 16k 单声道，交给
     faster-whisper 转写成带时间戳的文字。

为什么不是把视频整个塞给模型：QQ 视频动辄几十 MB，base64 进上下文会直接
爆掉；抽帧 + 转写是"看见画面 + 听见声音"的最小可用近似。

模块只做纯处理，不认识 OneBot：路径由调用方（bot_core）换好。

缓存：按文件 md5 存在 video.cache_dir，重复视频不重跑抽帧/转写。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import mimetypes
import os
import re
import shutil
import time
from pathlib import Path

import httpx

log = logging.getLogger("selfbot.video")

# 字幕轨里认识的文本字幕编码；图形字幕（PGS/VobSub）抽不出文字，直接跳过。
_TEXT_SUBS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}


class VideoError(RuntimeError):
    """视频处理失败（ffmpeg 不在、文件损坏、抽不出帧等）。"""


def _cfg(cfg: dict | None) -> dict:
    return cfg or {}


def _ffmpeg(cfg: dict) -> str:
    return str(_cfg(cfg).get("ffmpeg") or "ffmpeg")


def _ffprobe(cfg: dict) -> str:
    return str(_cfg(cfg).get("ffprobe") or "ffprobe")


async def _run(cmd: list[str], timeout: float = 60) -> tuple[int, bytes, bytes]:
    """跑一条外部命令，超时就杀掉。返回 (退出码, stdout, stderr)。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise VideoError(f"找不到命令 {cmd[0]}（ffmpeg 没装？）") from exc
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, TimeoutError):
        proc.kill()
        await proc.wait()
        return -9, b"", b"timeout"
    return proc.returncode or 0, out or b"", err or b""


async def probe(path: str, cfg: dict | None = None) -> dict:
    """读视频元信息：时长、宽高、有没有音轨/字幕轨。"""
    code, out, err = await _run(
        [
            _ffprobe(cfg),
            "-v", "error",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        timeout=20,
    )
    if code != 0:
        raise VideoError(f"ffprobe 失败：{(err or b'').decode('utf-8', 'replace')[:200]}")
    try:
        data = json.loads(out.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError as exc:
        raise VideoError(f"ffprobe 输出不是 JSON：{exc}") from exc

    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]

    durations = [fmt.get("duration")]
    durations += [s.get("duration") for s in streams if s.get("codec_type") in ("video", "audio")]
    duration = 0.0
    for raw in durations:
        try:
            duration = max(duration, float(raw or 0))
        except (TypeError, ValueError):
            continue

    # 手机竖拍视频常见：编码宽高是横的，旋转 90° 在 side_data 里。
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    rotation = 0
    for side in video.get("side_data_list") or []:
        if "rotation" in side:
            try:
                rotation = int(float(side["rotation"]))
            except (TypeError, ValueError):
                rotation = 0
    if abs(rotation) % 180 == 90:
        width, height = height, width

    return {
        "duration": round(duration, 2),
        "width": width,
        "height": height,
        "has_audio": bool(audio),
        "subtitles": [
            {
                "index": int(s.get("index") or -1),
                "codec": str(s.get("codec_name") or ""),
                "language": str((s.get("tags") or {}).get("language") or ""),
                "text": str(s.get("codec_name") or "") in _TEXT_SUBS,
            }
            for s in subs
        ],
    }


def frame_count(duration: float, max_frames: int) -> int:
    """抽几帧：大约每秒一帧，封顶 max_frames；极短视频至少 2 帧。"""
    cap = max(1, int(max_frames))
    if duration <= 0:
        return 1
    return max(1, min(cap, max(2, int(math.ceil(duration))) if duration >= 1 else 1))


async def extract_frames(
    path: str,
    out_dir: str | Path,
    count: int,
    cfg: dict | None = None,
) -> list[dict]:
    """按时间均匀抽 count 帧，返回 [{"t": 秒, "path": 文件}]。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = await probe(path, cfg)
    duration = float(meta.get("duration") or 0)
    max_side = max(160, int(_cfg(cfg).get("frame_max_side", 640)))
    limit = max(1, int(count))

    if duration <= 0:
        times = [0.0]
    else:
        # (i + 0.5) / n：避开开头全黑的第一帧，也避开正好落在片尾
        times = [min(max(duration * (i + 0.5) / limit, 0.0), max(duration - 0.05, 0.0))
                 for i in range(limit)]

    frames: list[dict] = []
    for i, t in enumerate(times, 1):
        out = out_dir / f"frame-{i:02d}.jpg"
        code, _out, err = await _run(
            [
                _ffmpeg(cfg),
                "-v", "error",
                "-ss", f"{t:.3f}",
                "-i", str(path),
                "-frames:v", "1",
                "-vf", f"scale={max_side}:{max_side}:force_original_aspect_ratio=decrease",
                "-q:v", "4",
                "-y", str(out),
            ],
            timeout=30,
        )
        if code != 0 or not out.is_file() or out.stat().st_size == 0:
            log.debug("第 %d 帧抽取失败（t=%.2fs）：%s", i, t, (err or b"").decode("utf-8", "replace")[:120])
            continue
        frames.append({"t": round(t, 2), "path": str(out)})
    if not frames:
        raise VideoError("一帧都没抽出来（视频损坏或编码不支持）")
    return frames


_SRT_TIME = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})")
_TAG = re.compile(r"<[^>]+>|\{\\[^}]*\}")


def parse_srt(text: str) -> list[dict]:
    """SRT → [{"t": 开始秒, "text": 纯文本}]。ASS 由 ffmpeg 先转成 SRT。"""
    items: list[dict] = []
    for block in re.split(r"\n\s*\n", (text or "").replace("\r\n", "\n").replace("\r", "\n")):
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if idx is None:
            continue
        m = _SRT_TIME.search(lines[idx])
        if not m:
            continue
        start = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 1000
        body = " ".join(lines[idx + 1:]).strip()
        body = re.sub(r"\s+", " ", _TAG.sub("", body)).strip()
        if body:
            items.append({"t": round(start, 2), "text": body})
    return items


async def extract_subtitles(path: str, meta: dict, cfg: dict | None = None) -> list[dict]:
    """抽第一条文本字幕轨。没有/抽不出就返回空列表。"""
    track = next((s for s in (meta.get("subtitles") or []) if s.get("text")), None)
    if not track:
        return []
    code, out, err = await _run(
        [
            _ffmpeg(cfg),
            "-v", "error",
            "-i", str(path),
            "-map", f"0:{track['index']}",
            "-f", "srt",
            "-",
        ],
        timeout=60,
    )
    if code != 0:
        log.info("字幕轨 %s 抽取失败：%s", track.get("index"), (err or b"").decode("utf-8", "replace")[:160])
        return []
    return parse_srt(out.decode("utf-8", "replace"))


async def extract_audio(path: str, out_path: str | Path, cfg: dict | None = None) -> str:
    """音轨 → 16kHz 单声道 wav。max_seconds 用于封顶转写时长。"""
    out_path = Path(out_path)
    max_seconds = float(_cfg(cfg).get("max_seconds", 300) or 300)
    code, _out, err = await _run(
        [
            _ffmpeg(cfg),
            "-v", "error",
            "-i", str(path),
            "-vn",
            "-ac", "1",
            "-ar", "16000",
            "-t", f"{max_seconds:.1f}",
            "-y", str(out_path),
        ],
        timeout=max(60, max_seconds * 2),
    )
    if code != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        raise VideoError(f"音轨抽取失败：{(err or b'').decode('utf-8', 'replace')[:160]}")
    return str(out_path)


# ---------------------------------------------------------------- 语音转写

_MODEL = None
_MODEL_KEY: tuple | None = None
_MODEL_LOCK = asyncio.Lock()


def _asr_settings(cfg: dict | None) -> dict:
    asr = dict(_cfg(cfg).get("asr") or {})
    asr.setdefault("enable", True)
    asr.setdefault("model", "small")
    asr.setdefault("model_dir", "~/.cache/qqbot-whisper")
    asr.setdefault("language", "zh")
    asr.setdefault("compute_type", "int8")
    asr.setdefault("timeout", 120)
    asr.setdefault("hf_endpoint", "https://hf-mirror.com")
    return asr


def asr_available() -> bool:
    """faster-whisper 装没装（不触发模型下载）。"""
    try:
        import faster_whisper  # noqa: F401
    except Exception:
        return False
    return True


def _load_model(asr: dict):
    global _MODEL, _MODEL_KEY
    # 镜像站不支持 Xet 的 CAS 协议（401），必须关掉；同时默认走 hf-mirror，
    # 否则国内直连 huggingface.co 经常卡死。
    if asr.get("hf_endpoint"):
        os.environ.setdefault("HF_ENDPOINT", str(asr["hf_endpoint"]))
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

    from faster_whisper import WhisperModel

    key = (str(asr["model"]), str(asr["compute_type"]), str(asr["model_dir"]))
    if _MODEL is not None and _MODEL_KEY == key:
        return _MODEL
    model_dir = Path(os.path.expanduser(str(asr["model_dir"])))
    model_dir.mkdir(parents=True, exist_ok=True)

    # 模型已经下过就别再问 HF：一是每次加载都发 HEAD 请求很慢，二是断网/被墙时
    # huggingface_hub 会卡在超时上（机器人一条视频等几十秒，最后还报"转写不可用"）。
    repo = str(asr["model"])
    if "/" not in repo:
        repo = f"Systran/faster-whisper-{repo}"
    slug = "models--" + repo.replace("/", "--")
    local_only = bool(asr.get("local_files_only", False)) or any(
        (model_dir / slug).glob("snapshots/*/model.bin")
    )
    log.info("加载语音模型 %s（%s）…", asr["model"], "本地" if local_only else "首次使用会下载，耐心等")
    started = time.time()
    _MODEL = WhisperModel(
        str(asr["model"]),
        device="cpu",
        compute_type=str(asr["compute_type"]),
        download_root=str(model_dir),
        local_files_only=local_only,
        cpu_threads=min(8, os.cpu_count() or 4),
    )
    _MODEL_KEY = key
    log.info("语音模型就绪（%.1fs）", time.time() - started)
    return _MODEL


def _transcribe_sync(model, audio: str, language: str | None) -> list[dict]:
    segments, _info = model.transcribe(
        audio,
        language=language or None,
        vad_filter=True,
        beam_size=1,
        condition_on_previous_text=False,
    )
    items: list[dict] = []
    for seg in segments:
        text = str(getattr(seg, "text", "") or "").strip()
        if not text:
            continue
        items.append({"t": round(float(getattr(seg, "start", 0) or 0), 2), "text": text})
    return items


async def transcribe(audio_path: str, cfg: dict | None = None) -> list[dict] | None:
    """faster-whisper 转写。

    返回 [] 表示"跑完了但没有语音"，**None 表示没跑成**（没装包 / 超时 / 出错）。
    两者要分开：前者可以缓存，后者下次还得重试。
    """
    asr = _asr_settings(cfg)
    if not asr.get("enable", True):
        return []
    if not asr_available():
        log.warning("语音转写跳过：没装 faster-whisper（pip install faster-whisper）")
        return None

    timeout = float(asr.get("timeout", 120) or 120)
    try:
        async with _MODEL_LOCK:
            model = await asyncio.to_thread(_load_model, asr)
        items = await asyncio.wait_for(
            asyncio.to_thread(_transcribe_sync, model, audio_path, str(asr.get("language") or "")),
            timeout=timeout,
        )
        return items
    except (asyncio.TimeoutError, TimeoutError):
        # to_thread 没法真正取消：这里只是不再等它，后台线程跑完就结束。
        log.warning("语音转写超时（%.0fs），本轮只给画面", timeout)
        return None
    except Exception as exc:
        log.warning("语音转写失败：%s", exc)
        return None


# ---------------------------------------------------------------- Gemini 原生直看

_GEMINI_VIDEO_PROMPT = (
    "请直接观看这段视频（结合画面、屏幕文字和音频/口播），用简洁客观的中文总结视频内容：\n"
    "1. 画面与情节：按时间顺序说明主要场景、人物动作、屏幕文字或图表里的关键信息/数字；\n"
    "2. 语音与台词：概括口播、对话或字幕的核心内容，保留关键原话、梗、反转或结论；\n"
    "3. 只写视频里真实出现的内容，不要脑补，控制在 600 字以内。"
)

_VIDEO_MIME = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}


def _gemini_settings(cfg: dict | None) -> dict:
    g = dict(_cfg(cfg).get("gemini") or {})
    g.setdefault("enable", False)
    g.setdefault("base_url", "http://127.0.0.1:8765/v1")
    g.setdefault("api_key", "")
    g.setdefault("model", "gemini-flash")
    g.setdefault("max_bytes", 25_000_000)
    g.setdefault("timeout", 90)
    return g


def _encode_video_data_uri(path: str) -> str:
    p = Path(path)
    mime = _VIDEO_MIME.get(p.suffix.lower()) or mimetypes.guess_type(p.name)[0] or "video/mp4"
    if not mime.startswith("video/"):
        mime = "video/mp4"
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


async def analyze_with_gemini(path: str, cfg: dict | None = None) -> str | None:
    """把原视频直接发给 Gemini 代理做原生多模态理解；失败或超限返回 None（由调用方回退抽帧+转写）。"""
    g = _gemini_settings(cfg)
    if not g.get("enable"):
        return None
    base_url = str(g.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        return None
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        return None
    max_bytes = int(g.get("max_bytes") or 25_000_000)
    if size <= 0 or (max_bytes > 0 and size > max_bytes):
        log.info(
            "视频体积 %d 字节超过 Gemini 直看上限 %d，回退抽帧与转写",
            size, max_bytes,
        )
        return None

    timeout = float(g.get("timeout") or 90)
    try:
        data_uri = await asyncio.to_thread(_encode_video_data_uri, path)
    except Exception as exc:
        log.warning("编码视频失败，回退抽帧与转写：%s", exc)
        return None

    headers = {"Content-Type": "application/json"}
    api_key = str(g.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": str(g.get("model") or "gemini-flash"),
        "temperature": 0.2,
        "stream": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _GEMINI_VIDEO_PROMPT},
                    {"type": "video_url", "video_url": {"url": data_uri}},
                ],
            }
        ],
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json=payload,
            )
        if resp.status_code != 200:
            log.warning(
                "Gemini 直看视频返回 HTTP %d，回退抽帧与转写：%s",
                resp.status_code, (resp.text or "")[:200],
            )
            return None
        data = resp.json()
        choices = data.get("choices") or []
        msg = (choices[0] or {}).get("message") or {} if choices else {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "\n".join(
                str(it.get("text") or "") for it in content if isinstance(it, dict)
            )
        text = str(content or "").strip()
        if not text:
            log.warning("Gemini 直看视频返回空内容，回退抽帧与转写")
            return None
        return text
    except Exception as exc:
        log.warning("Gemini 直看视频失败，回退抽帧与转写：%s", exc)
        return None


# ---------------------------------------------------------------- 总入口

def _md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _cache_dir(cfg: dict, digest: str) -> Path:
    base = Path(os.path.expanduser(str(_cfg(cfg).get("cache_dir") or "~/.cache/qqbot-video")))
    return base / digest


def _cleanup(cfg: dict, keep_days: float, current: Path) -> None:
    """顺手清理过期缓存（只在写新缓存时做一次，失败不影响主流程）。"""
    if keep_days <= 0:
        return
    base = current.parent
    cutoff = time.time() - keep_days * 86400
    try:
        for p in base.iterdir():
            if p == current or not p.is_dir():
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                continue
    except OSError:
        return


async def analyze(
    path: str, cfg: dict | None = None, subtitles: list[dict] | None = None
) -> dict:
    """处理一个本地视频，返回 {meta, frames, transcript, source, cached}。

    - frames: [{"t": 秒, "path": jpg}]
    - transcript: [{"t": 秒, "text": ...}]（字幕或 ASR）
    - source: "subtitle" / "asr" / "none"

    subtitles 是外部字幕（B 站 CC 之类）：给了就用它，不再抽内嵌字幕/跑 ASR。
    这种情况通常比机器转写准，也省 CPU；字幕变了会只重算文本，帧继续复用。
    """
    cfg = _cfg(cfg)
    path = str(path)
    if not Path(path).is_file():
        raise VideoError(f"文件不存在：{path}")

    digest = await asyncio.to_thread(_md5, path)
    out_dir = _cache_dir(cfg, digest)
    meta_file = out_dir / "meta.json"
    want_frames = int(cfg.get("frames", 10) or 10)
    max_side = int(cfg.get("frame_max_side", 640) or 640)
    max_seconds = float(cfg.get("max_seconds", 300) or 300)
    asr = _asr_settings(cfg)

    cached: dict = {}
    if meta_file.is_file():
        try:
            cached = json.loads(meta_file.read_text("utf-8"))
        except Exception:
            cached = {}

    meta = await probe(path, cfg)

    # 优先尝试 Gemini 原生视频直看：成功则跳过抽帧与 Whisper 转写，并复用同一份磁盘缓存；
    # 失败、超时或超体积时无缝回退到下方原有的抽帧 + 字幕/转写流程。
    gcfg = _gemini_settings(cfg)
    if gcfg.get("enable"):
        gemini_key = f"{gcfg.get('model')}|{gcfg.get('base_url')}"
        if (
            cached
            and str(cached.get("source") or "") == "gemini"
            and str(cached.get("gemini_key") or "") == gemini_key
            and str(cached.get("gemini_summary") or "").strip()
        ):
            return {**cached, "meta": meta, "frames": [], "cached": True}

        summary = await analyze_with_gemini(path, cfg)
        if summary:
            result = {
                "meta": meta,
                "frames": [],
                "transcript": [],
                "source": "gemini",
                "gemini_summary": summary,
                "gemini_key": gemini_key,
                "transcript_done": True,
                "transcript_seconds": max_seconds,
                "transcript_capped": False,
                "asr_enabled": bool(asr.get("enable", True)),
                "ext_key": "",
                "cached": False,
                "frames_requested": 0,
                "frame_max_side": max_side,
                "asr_key": "",
                "updated": int(time.time()),
            }
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                meta_file.write_text(json.dumps(result, ensure_ascii=False, indent=1), "utf-8")
                _cleanup(cfg, float(cfg.get("cache_days", 7) or 7), out_dir)
            except OSError as exc:
                log.debug("写视频缓存失败：%s", exc)
            return result

    n = frame_count(float(meta.get("duration") or 0), want_frames)

    frames: list[dict] = []
    if (
        cached
        and int(cached.get("frames_requested") or 0) == n
        and int(cached.get("frame_max_side") or 0) == max_side
        and all(Path(f.get("path") or "").is_file() for f in (cached.get("frames") or []))
    ):
        frames = list(cached.get("frames") or [])

    if not frames:
        out_dir.mkdir(parents=True, exist_ok=True)
        frames = await extract_frames(path, out_dir, n, cfg)

    # 字幕优先（人工/内嵌的比机器准）；没有字幕才转写。
    transcript: list[dict] = list(cached.get("transcript") or [])
    source = str(cached.get("source") or "none")
    # max_seconds 也要进 key：否则把 300 改成 900 后会继续复用"只转写了 5 分钟"的旧结果。
    asr_cfg_key = (
        f"{asr.get('model')}|{asr.get('language')}|{bool(asr.get('enable', True))}|{max_seconds:g}"
    )
    ext_key = (
        hashlib.md5(json.dumps(subtitles, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        if subtitles else ""
    )
    # transcript_done=False：上次转写失败（没装包/超时），这次要重试，
    # 不能把"没跑成"缓存成"没有语音"。
    transcript_done = bool(cached.get("transcript_done"))
    reuse_transcript = (
        bool(cached)
        and str(cached.get("asr_key") or "") == asr_cfg_key
        and str(cached.get("ext_key") or "") == ext_key
        and transcript_done
    )

    if not reuse_transcript:
        transcript, source = [], "none"
        transcript_done = True
        if subtitles:
            # 外部字幕（B 站 CC 等）直接用；空文本行丢掉。
            transcript = [
                {"t": round(float(x.get("t") or 0), 2), "text": str(x.get("text") or "").strip()}
                for x in subtitles
                if str(x.get("text") or "").strip()
            ]
            source = "subtitle" if transcript else "none"
        elif any(s.get("text") for s in (meta.get("subtitles") or [])):
            transcript = await extract_subtitles(path, meta, cfg)
            source = "subtitle" if transcript else "none"
        if not transcript and not subtitles and meta.get("has_audio") and asr.get("enable", True):
            audio = out_dir / "audio.wav"
            try:
                await extract_audio(path, audio, cfg)
                got = await transcribe(str(audio), cfg)
                if got is None:
                    transcript_done = False
                else:
                    transcript = got
                    source = "asr" if got else "none"
            except VideoError as exc:
                log.info("音轨处理失败：%s", exc)
                transcript_done = False
            finally:
                audio.unlink(missing_ok=True)

    result = {
        "meta": meta,
        "frames": frames,
        "transcript": transcript,
        "source": source,
        "transcript_done": transcript_done,
        "transcript_seconds": max_seconds,
        "transcript_capped": bool(source == "asr" and float(meta.get("duration") or 0) > max_seconds),
        "asr_enabled": bool(asr.get("enable", True)),
        "ext_key": ext_key,
        "cached": bool(cached),
        "frames_requested": n,
        "frame_max_side": max_side,
        "asr_key": asr_cfg_key,
        "updated": int(time.time()),
    }
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        meta_file.write_text(json.dumps(result, ensure_ascii=False, indent=1), "utf-8")
        _cleanup(cfg, float(cfg.get("cache_days", 7) or 7), out_dir)
    except OSError as exc:
        log.debug("写视频缓存失败：%s", exc)
    return result


def format_time(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60:02d}:{s % 60:02d}"


def describe(result: dict, max_chars: int = 3000) -> str:
    """把 analyze 的结果写成一段给模型看的说明（帧本身由调用方附图）。"""
    meta = result.get("meta") or {}
    frames = result.get("frames") or []
    transcript = result.get("transcript") or []
    duration = float(meta.get("duration") or 0)
    size = f"{meta.get('width')}×{meta.get('height')}" if meta.get("width") else "尺寸未知"
    lines = [f"时长 {duration:g} 秒，{size}，{'有声音' if meta.get('has_audio') else '没有音轨'}"]

    gemini_summary = str(result.get("gemini_summary") or "").strip()
    if result.get("source") == "gemini" and gemini_summary:
        body = gemini_summary
        if len(body) > max_chars:
            body = body[:max_chars].rstrip() + "\n…（视频描述太长，后面截掉了）"
        lines.append("视频内容（原生直看，含画面与声音）：")
        lines.append(body)
        return "\n".join(lines)

    if frames:
        stamps = "、".join(f"第{i}帧≈{format_time(float(f.get('t') or 0))}"
                           for i, f in enumerate(frames, 1))
        lines.append(f"画面：均匀抽了 {len(frames)} 帧（{stamps}），已随本条消息附在最后。")
    else:
        lines.append("画面：这一帧都没抽出来。")

    if transcript:
        if result.get("source") == "subtitle":
            lines.append("声音：视频自带字幕，原文如下（时间轴为字幕开始时间）：")
        else:
            lines.append("声音：机器转写（可能有错、同音字别当原文引用；时间轴为该句开始时间）：")
        body = "\n".join(f"[{format_time(float(it.get('t') or 0))}] {it.get('text')}" for it in transcript)
        if len(body) > max_chars:
            body = body[:max_chars].rstrip() + f"\n…（转写太长，后面截掉了，共 {len(transcript)} 句）"
        lines.append(body)
        if result.get("transcript_capped"):
            lines.append(
                f"（原片共 {format_time(duration)}，只转写了前 "
                f"{format_time(float(result.get('transcript_seconds') or 0))}）"
            )
    elif not meta.get("has_audio"):
        lines.append("声音：没有音轨，只能按画面理解。")
    elif not result.get("asr_enabled", True):
        lines.append("声音：没开语音转写，只能按画面理解。")
    elif not result.get("transcript_done", True):
        lines.append("声音：转写没跑成（模型没装或超时），只能按画面理解。")
    else:
        lines.append("声音：没检测到可转写的语音（可能是纯音乐/环境音）。")

    return "\n".join(lines)

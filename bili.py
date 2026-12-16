"""B 站链接解析：把网页链接换成能直接下载的 mp4 地址 + 标题/UP/CC 字幕。

为什么不用 yt-dlp：实测 yt-dlp 2026.03.17 对 B 站走的是 WBI 签名后的
x/player/wbi/playurl，在本机直接 412（缺 buvid/风控）。但老接口
x/player/playurl 用 x/web-interface/view 返回的 cid 就能拿到 durl
（360P/720P mp4），所以这里只做三件事：view → playurl → player/v2（字幕）。

只处理白名单域名（默认 bilibili.com / b23.tv），不把任意 URL 交给解析器，
免得一条群消息把机器人变成内网探测器。
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import httpx

# 和浏览器一致的 UA：B 站对默认 python-httpx UA 会直接 412。
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_REFERER = "https://www.bilibili.com/"
_BV_RE = re.compile(r"/video/(BV[0-9A-Za-z]{10})")
_AV_RE = re.compile(r"/video/av(\d+)", re.I)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_TRAIL = " \t\r\n,.;:!?，。；：！？、）)]}》】"


class BiliError(RuntimeError):
    """B 站链接解析失败（接口非 0、没有 durl、视频不存在等）。"""


def _web_cfg(cfg: dict | None) -> dict:
    return ((cfg or {}).get("web") or {})


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower().split(":")[0]
    except ValueError:
        return ""


def _allowed(url: str, cfg: dict | None) -> bool:
    host = _host(url)
    if not host:
        return False
    for domain in _web_cfg(cfg).get("domains") or ["bilibili.com", "b23.tv", "bili2233.cn"]:
        d = str(domain).lower().strip()
        if d and (host == d or host.endswith("." + d)):
            return True
    return False


def parse_video_id(url: str) -> tuple[str, str]:
    """返回 (bvid, aid)；两个必有一个为空。"""
    m = _BV_RE.search(url)
    if m:
        return m.group(1), ""
    m = _AV_RE.search(url)
    if m:
        return "", m.group(1)
    return "", ""


def page_of(url: str) -> int:
    try:
        raw = (parse_qs(urlparse(url).query).get("p") or ["1"])[0]
        return max(1, int(raw))
    except (ValueError, TypeError):
        return 1


def extract_links(text: str, cfg: dict | None = None) -> tuple[str, list[dict]]:
    """找出文本里的 B 站链接，在每个链接后面补一个 [视频] 占位符。

    返回 (新文本, [{"web": "bilibili", "url": ...}])。只认白名单域名，
    同一条消息里同一个链接只算一次（分享链接经常被重复粘贴）。
    """
    if not text:
        return text, []
    max_links = max(0, int(_web_cfg(cfg).get("max_links", 2) or 0))
    entries: list[dict] = []
    seen: set[str] = set()

    def repl(m: re.Match) -> str:
        raw = m.group(0).rstrip(_TRAIL)
        if not _allowed(raw, cfg):
            return m.group(0)
        key = raw.split("#", 1)[0]
        if key in seen or len(entries) >= max_links:
            return m.group(0)
        seen.add(key)
        entries.append({"web": "bilibili", "url": raw})
        return raw

    new_text = _URL_RE.sub(repl, text)
    # 占位符统一补在文末：这样它们排在引用/转发/直接发的视频之后，
    # 和调用方 videos 列表的追加顺序严格一致（编号不会串位）。
    if entries:
        new_text = new_text.rstrip() + " " + " ".join("[视频]" for _ in entries)
    return new_text, entries


async def _get_json(
    http: httpx.AsyncClient, url: str, params: dict | None = None, timeout: float = 20
) -> dict:
    try:
        resp = await http.get(
            url,
            params=params,
            headers={"User-Agent": UA, "Referer": _REFERER},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise BiliError(f"请求 {urlparse(url).path} 失败：{exc}") from exc
    if not isinstance(data, dict):
        raise BiliError("接口返回的不是 JSON 对象")
    if int(data.get("code") or 0) != 0:
        raise BiliError(f"接口返回 code={data.get('code')}：{data.get('message') or ''}".strip())
    return data.get("data") or {}


async def _fetch_subtitles(
    http: httpx.AsyncClient, bvid: str, cid: int, timeout: float
) -> list[dict]:
    """拿 B 站 CC 字幕。没有字幕/接口失败都返回 []，不影响抽帧转写。"""
    try:
        data = await _get_json(
            http,
            "https://api.bilibili.com/x/player/v2",
            {"bvid": bvid, "cid": cid},
            timeout,
        )
    except BiliError:
        return []
    items = ((data.get("subtitle") or {}).get("subtitles") or [])
    if not items:
        return []
    # 优先中文人工字幕，其次第一条
    items = sorted(items, key=lambda it: 0 if str(it.get("lan") or "").startswith("zh") else 1)
    url = str(items[0].get("subtitle_url") or "")
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith("http"):
        return []
    try:
        resp = await http.get(url, headers={"User-Agent": UA, "Referer": _REFERER}, timeout=timeout)
        resp.raise_for_status()
        body = resp.json().get("body") or []
    except Exception:
        return []
    out: list[dict] = []
    for line in body:
        text = str(line.get("content") or "").strip()
        if not text:
            continue
        try:
            t = float(line.get("from") or 0)
        except (TypeError, ValueError):
            t = 0.0
        out.append({"t": round(t, 2), "text": text})
    return out


async def hot(http: httpx.AsyncClient, cfg: dict | None = None, limit: int = 20) -> list[dict]:
    """B 站热门/排行榜（公开接口，不需要登录）。

    先走 ranking/v2（综合质量榜），失败再退 popular（热门）。只给生活循环和
    `bili_hot` 工具用，因此只返回标题/链接/UP/分区/播放量，不带一坨原始字段。
    """
    web = _web_cfg(cfg)
    timeout = float(web.get("api_timeout", 20) or 20)
    urls = (
        ("https://api.bilibili.com/x/web-interface/ranking/v2", {"rid": 0, "type": "all"}),
        ("https://api.bilibili.com/x/web-interface/popular", {"ps": max(1, int(limit)), "pn": 1}),
    )
    data: dict = {}
    last: Exception | None = None
    for url, params in urls:
        try:
            data = await _get_json(http, url, params, timeout)
            if data.get("list"):
                break
        except Exception as exc:
            last = exc
    if not data.get("list"):
        raise BiliError(f"B 站热门拿不到：{last or '接口没返回 list'}")
    out: list[dict] = []
    for item in (data.get("list") or [])[: max(1, int(limit))]:
        if not isinstance(item, dict):
            continue
        bvid = str(item.get("bvid") or "")
        if not bvid:
            continue
        owner = item.get("owner") or {}
        stat = item.get("stat") or {}
        out.append({
            "bvid": bvid,
            "title": str(item.get("title") or "").strip(),
            "owner": str(owner.get("name") or "").strip(),
            "tname": str(item.get("tname") or "").strip(),
            "url": f"https://www.bilibili.com/video/{bvid}",
            "views": int(stat.get("view") or 0),
            "pubdate": int(item.get("pubdate") or 0),
        })
    return out


async def resolve(url: str, http: httpx.AsyncClient, cfg: dict | None = None) -> dict:
    """解析一个 B 站视频页，返回下载直链与元信息。

    返回 dict：bvid / cid / title / owner / duration / pages /
    segments（mp4 直链列表）/ subtitles / headers。
    """
    web = _web_cfg(cfg)
    timeout = float(web.get("api_timeout", 20) or 20)
    final = url
    host = _host(url)
    if any(d == host or host.endswith("." + d) for d in ("b23.tv", "bili2233.cn")):
        try:
            resp = await http.get(
                url, headers={"User-Agent": UA}, timeout=timeout, follow_redirects=True
            )
            final = str(resp.url)
        except Exception as exc:
            raise BiliError(f"短链接展开失败：{exc}") from exc

    bvid, aid = parse_video_id(final)
    if not bvid and not aid:
        raise BiliError("链接里没有 BV/av 号")

    params = {"bvid": bvid} if bvid else {"aid": aid}
    view = await _get_json(
        http, "https://api.bilibili.com/x/web-interface/view", params, timeout
    )
    pages = view.get("pages") or []
    page = page_of(final)
    if pages:
        page = min(page, len(pages))
        page_info = pages[page - 1]
        cid = int(page_info.get("cid") or 0)
        duration = float(page_info.get("duration") or view.get("duration") or 0)
        title = str(view.get("title") or "")
        if len(pages) > 1:
            title = f"{title}（P{page}）"
    else:
        cid = int(view.get("cid") or 0)
        duration = float(view.get("duration") or 0)
        title = str(view.get("title") or "")
    if not cid:
        raise BiliError("view 接口没给 cid")

    qn = max(16, int(web.get("qn", 32) or 32))
    play = await _get_json(
        http,
        "https://api.bilibili.com/x/player/playurl",
        {"bvid": bvid or view.get("bvid"), "cid": cid, "qn": qn, "fnval": 0, "fnver": 0, "fourk": 0},
        timeout,
    )
    segments = [str(d.get("url") or "") for d in (play.get("durl") or []) if d.get("url")]
    if not segments:
        raise BiliError("playurl 没给 durl（可能需要登录或该视频不可下载）")

    subtitles = await _fetch_subtitles(http, bvid or str(view.get("bvid") or ""), cid, timeout)
    return {
        "bvid": bvid or str(view.get("bvid") or ""),
        "cid": cid,
        "title": title,
        "owner": str((view.get("owner") or {}).get("name") or ""),
        "duration": duration,
        "pages": len(pages) or 1,
        "segments": segments,
        "subtitles": subtitles,
        "headers": {"User-Agent": UA, "Referer": _REFERER},
    }

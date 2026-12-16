"""抖音链接解析：分享文案 / v.douyin.com 短链 → 无水印 mp4 直链或图文图集。

三个实测结论决定了这里的写法（2026-10，本机直连，无登录）：

  1. **ttwid 是硬门槛**。`iesdouyin.com/share/video/{id}` 不带 ttwid 时只回一个前端壳
     （`_ROUTER_DATA` 里压根没有 `videoInfoRes`）；带上从 `iesdouyin.com/` 那个 301
     白拿的 ttwid，同一个请求就吐出完整 `item_list`。所以 cookie 是本模块的地基，
     不是优化项 —— 它还会长过期，解析不出数据时要能自己重取一次。
  2. **绝不跟 `www.douyin.com/video/{id}`**。那条是 SPA，200 但永远只有壳（72KB 空页）。
     所以统一先把链接里的数字作品 id 抽出来，再重建成 share 页 —— 短链、规范链接、
     `discover?modal_id=` 三种写法由此归成同一条路径。
  3. **不用 yt-dlp**：实测 2026.03.17 直接 `ERROR: Fresh cookies (not necessarily
     logged in) are needed`，和当年 B 站 412 是同一类问题。

下载直链自己拼 `aweme/v1/play/`（无水印），不用接口给的 `playwm/`（带水印）：
实测同一条 11 秒视频，playwm 是 2.06MB/14.3 秒（多出 3 秒水印片尾卡），
play 是 1.27MB/11.3 秒。**注意别拿"带水印更清晰"当理由改回 playwm**：它全图高频是
水印边缘撑起来的假象（332.7 vs 129.7），避开水印量中心区两者其实一样（65.7 vs 65.3），
而 play 的 1080p 缩回同尺寸后细节更高（69.7）—— 详见 README 的抖音一节。

图文帖（note）和视频共用同一条 share 页解析路径，只是 item 里带 `images` 而不是
可播的 `video.play_addr`：这时返回 `kind="note"` + `images=[原图直链...]`，
由 bot_core 下载后按图片附给模型（不走 ffmpeg、不抽帧）。

只处理白名单域名（默认 douyin.com / iesdouyin.com），不把任意 URL 交给解析器，
免得一条群消息把机器人变成内网探测器。
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import urlparse

import httpx

log = logging.getLogger("selfbot.douyin")

# 抖音 share 页只认手机 UA：桌面 UA 会被扔进 SPA 壳，跟 www.douyin.com 一样没数据。
UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
_REFERER = "https://www.douyin.com/"

SHARE_BASE = "https://www.iesdouyin.com/share/video/"
NOTE_BASE = "https://www.iesdouyin.com/share/note/"
# 这个 301 自己就带 Set-Cookie: ttwid，不用跟下去（省一次无用的跨站请求）。
COOKIE_SEED = "https://www.iesdouyin.com/"
PLAY_BASE = "https://aweme.snssdk.com/aweme/v1/play/"

DEFAULT_DOMAINS = ["douyin.com", "iesdouyin.com"]

# 共享白名单（web.domains）里哪些项算「抖音域名」。见 _allowed 的注释：
# 那张表里同时躺着 bilibili.com，不筛一下就会拿抖音解析器去啃 B 站链接。
_DOUYIN_HINTS = ("douyin", "amemv")

_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_TRAIL = " \t\r\n,.;:!?，。；：！？、）)]}》】"

# 数字作品 id 的几种落点。注意 v.douyin.com/XXXXXX 短链里【没有】数字 id，
# 那种要先展开成 share 页才能拿到 —— 见 resolve() 里的 _expand()。
_ID_PATTERNS = (
    re.compile(r"/share/video/(\d{6,})"),
    re.compile(r"/video/(\d{6,})"),
    re.compile(r"/share/note/(\d{6,})"),
    re.compile(r"/note/(\d{6,})"),
    re.compile(r"/share/slides/(\d{6,})"),
    re.compile(r"/slides/(\d{6,})"),
    re.compile(r"[?&]modal_id=(\d{6,})"),
)
_ROUTER_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", re.S)

# ttwid 会过期。失效的表征是"页面 200 但没有 videoInfoRes"，所以不靠 TTL 单独判断：
# TTL 只用来避免每次都重新取，真正兜底的是"解析不到就强制重取再试一次"。
_TTWID: dict = {"value": "", "ts": 0.0}


class DouyinError(RuntimeError):
    """抖音链接解析失败（不是抖音域名、没作品 id、视频已删除、风控等）。"""


def _web_cfg(cfg: dict | None) -> dict:
    # 调用方传进来的是 config 的 video 段（和 bili.py 的口径一致）。
    return ((cfg or {}).get("web") or {})


def _dy_cfg(cfg: dict | None) -> dict:
    web = _web_cfg(cfg)
    dy = dict(web.get("douyin") or {})
    dy.setdefault("ratio", "1080p")
    dy.setdefault("api_timeout", float(web.get("api_timeout", 20) or 20))
    dy.setdefault("ttwid_ttl", 6 * 3600)
    return dy


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower().split(":")[0]
    except ValueError:
        return ""


def _allowed(url: str, cfg: dict | None) -> bool:
    """这条链接归不归抖音解析。两道：本模块自己的域名表 + 共享白名单里「像抖音的」域名。

    共享白名单要并进来，是因为管理员往 `web.domains` 里加 `douyin.com` 必须生效
    （那是他理解中的「网页视频域名白名单」）。但**不能整张全收** —— `web.domains`
    默认还写着 `bilibili.com` / `b23.tv`，全收的话本模块会去解析 B 站链接，结果每次
    发 B 站视频都多一条
    `抖音视频解析失败：链接里没有抖音作品 id（可能是用户页…）` 的假警报。
    那条假警报很坑：排查"链接为什么不回复"时会把人往"解析失败"上引，而真正的
    B 站解析其实早就成功了（2026-10-23 就是这么绕过一圈的）。

    所以共享白名单只认**域名里带抖音特征词**的项（douyin / amemv），其余视为别的站点。
    """
    host = _host(url)
    if not host:
        return False
    web = _web_cfg(cfg)

    def hit(domain: str) -> bool:
        d = str(domain).lower().strip()
        return bool(d) and (host == d or host.endswith("." + d))

    if any(hit(d) for d in (web.get("douyin_domains") or DEFAULT_DOMAINS)):
        return True
    return any(hit(d) for d in (web.get("domains") or []) if any(h in str(d).lower() for h in _DOUYIN_HINTS))


def aweme_id(url: str) -> str:
    """从各种写法的抖音链接里抽数字作品 id；抽不到返回 ""（短链就是这种情况）。"""
    for pat in _ID_PATTERNS:
        m = pat.search(url or "")
        if m:
            return m.group(1)
    return ""


def extract_links(text: str, cfg: dict | None = None) -> tuple[str, list[dict]]:
    """找出文本里的抖音链接，返回 (新文本, [{"web": "douyin", "url": ...}])。

    占位符 `[视频]` 统一补在文末，和 bili.extract_links 同样的约定：这样它们排在
    调用方 videos 列表的末尾，编号不会串位。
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
        entries.append({"web": "douyin", "url": raw})
        return raw

    new_text = _URL_RE.sub(repl, text)
    if entries:
        new_text = new_text.rstrip() + " " + " ".join("[视频]" for _ in entries)
    return new_text, entries


def _cookie_from(resp: httpx.Response) -> str:
    """从响应（含 301 那一跳）的 Set-Cookie 里挑 ttwid。

    不读 client.cookies：整个机器人共用一个 AsyncClient，别把抖音的 cookie 存进
    公共罐子里再发给别的站点 —— 显式解析、显式带，泄漏面最小。
    """
    for one in list(resp.history or []) + [resp]:
        for head in one.headers.get_list("set-cookie"):
            m = re.match(r"\s*ttwid=([^;]+)", head)
            if m:
                return m.group(1)
    return ""


async def fetch_ttwid(http: httpx.AsyncClient, cfg: dict | None = None, force: bool = False) -> str:
    """拿（并缓存）一个 ttwid。没拿到不报错：调用方解析失败时会自然走到重取分支。"""
    dy = _dy_cfg(cfg)
    ttl = float(dy.get("ttwid_ttl", 21600) or 21600)
    if not force and _TTWID["value"] and time.time() - float(_TTWID["ts"] or 0) < ttl:
        return str(_TTWID["value"])
    try:
        resp = await http.get(
            COOKIE_SEED,
            headers={"User-Agent": UA},
            timeout=float(dy.get("api_timeout", 20) or 20),
            follow_redirects=False,
        )
        value = _cookie_from(resp)
    except Exception as exc:
        log.warning("取抖音 ttwid 失败：%s", exc)
        return str(_TTWID["value"] or "")
    if value:
        _TTWID["value"] = value
        _TTWID["ts"] = time.time()
    else:
        log.warning("抖音首页没给 ttwid（%s）", resp.status_code)
    return str(_TTWID["value"] or "")


async def _get_page(http: httpx.AsyncClient, url: str, cfg: dict, tt: str) -> str:
    resp = await http.get(
        url,
        headers={"User-Agent": UA, "Referer": _REFERER, "Cookie": f"ttwid={tt}"},
        timeout=float(_dy_cfg(cfg).get("api_timeout", 20) or 20),
        follow_redirects=True,
    )
    resp.raise_for_status()
    return resp.text or ""


def _page_info(page: dict) -> dict:
    """从一页 loaderData 里挑出作品数据：视频叫 videoInfoRes，图文叫 noteInfoRes。"""
    for key in ("videoInfoRes", "noteInfoRes", "imageInfoRes"):
        info = page.get(key)
        if isinstance(info, dict) and (info.get("item_list") or info.get("filter_list")):
            return info
    return {}


def _video_info_res(html: str) -> dict:
    """取 share 页里那坨 videoInfoRes（含 item_list / filter_list）；没有返回 {}。"""
    m = _ROUTER_RE.search(html or "")
    if not m:
        return {}
    try:
        router = json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}
    loader = router.get("loaderData") or {}
    if not isinstance(loader, dict):
        return {}
    for key in ("video_(id)/page", "note_(id)/page", "image_(id)/page"):
        info = _page_info(loader.get(key) or {})
        if info:
            return info
    # 路由 key 带 video_(id)/page 这种字面量，哪天改版就可能换成别的形状，
    # 兜一层「任何带 item_list 的 dict」，好过直接判死刑。
    for value in loader.values():
        if isinstance(value, dict):
            info = _page_info(value)
            if info:
                return info
    return {}


def _first_item(info: dict) -> dict:
    items = info.get("item_list") or []
    return items[0] if items and isinstance(items[0], dict) else {}


def _play_url(item: dict, ratio: str) -> str:
    """无水印播放地址：优先用 play_addr.uri 自己拼，退回去接口给的去水印。"""
    video = item.get("video") or {}
    addr = video.get("play_addr") or {}
    uri = str(addr.get("uri") or "").strip()
    if uri:
        return f"{PLAY_BASE}?video_id={uri}&ratio={ratio}&line=0"
    for cand in addr.get("url_list") or []:
        text = str(cand or "")
        if text.startswith("http"):
            # 接口给的是 playwm（带水印，还多塞一段片尾卡）：换成 play 就是干净版。
            return text.replace("/playwm/", "/play/")
    return ""


def _image_urls(item: dict) -> list[str]:
    """图文帖的原图直链。

    `images` 里每一项的 url_list 通常有好几个尺寸，**最后一条一般最大**（原图），
    所以倒着挑第一条 http 链接；不同版本接口也可能只给 download_url_list。
    返回顺序就是图文里的页序，下游按同一顺序编号。
    """
    out: list[str] = []
    for img in item.get("images") or []:
        cands: list = []
        if isinstance(img, str):
            cands = [img]
        elif isinstance(img, dict):
            cands = list(img.get("url_list") or []) + list(img.get("download_url_list") or [])
        for cand in reversed(cands):
            text = str(cand or "").strip()
            if text.startswith(("http://", "https://")):
                out.append(text)
                break
    return out


async def _expand(url: str, http: httpx.AsyncClient, cfg: dict, tt: str) -> str:
    """v.douyin.com 短链 → 最终地址（里面才有数字 id）。"""
    resp = await http.get(
        url,
        headers={"User-Agent": UA, "Cookie": f"ttwid={tt}"},
        timeout=float(_dy_cfg(cfg).get("api_timeout", 20) or 20),
        follow_redirects=True,
    )
    return str(resp.url)


async def hot(http: httpx.AsyncClient, cfg: dict | None = None, limit: int = 20) -> list[dict]:
    """抖音热榜（公开接口，实测不带登录也能取）。

    只返回 `word / hot`，不把榜单原始结构塞给模型；生活循环拿它挑话题，
    `douyin_hot` 工具也用它。深链需要 sentence_id 才能点进去，这里只做话题参考。
    """
    dy = _dy_cfg(cfg)
    timeout = float(dy.get("api_timeout", 20) or 20)
    url = "https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/"
    try:
        resp = await http.get(url, headers={"User-Agent": UA, "Referer": _REFERER}, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise DouyinError(f"抖音热榜请求失败：{exc}") from exc
    words = data.get("word_list") if isinstance(data, dict) else None
    if not isinstance(words, list):
        raise DouyinError("抖音热榜没返回 word_list（接口可能改版）")
    out: list[dict] = []
    for item in words[: max(1, int(limit))]:
        if not isinstance(item, dict):
            continue
        word = str(item.get("word") or "").strip()
        if not word:
            continue
        out.append({
            "word": word,
            "hot": int(item.get("hot_value") or 0),
            "sentence_id": str(item.get("sentence_id") or ""),
        })
    return out


async def resolve(url: str, http: httpx.AsyncClient, cfg: dict | None = None) -> dict:
    """解析一个抖音作品，返回下载直链与元信息。

    返回 dict 与 bili.resolve 同契约（title/owner/duration/segments/subtitles/headers），
    这样 bot_core 的下载/合并/抽帧那段完全不用区分站点。
    """
    cfg = cfg or {}
    dy = _dy_cfg(cfg)
    if not _allowed(url, cfg):
        raise DouyinError("不是白名单里的抖音域名（要放行别的写法，加进 config.json 的 video.web.douyin_domains）")

    aid = aweme_id(url)
    note_hint = any(k in (url or "") for k in ("/note/", "/share/note", "/slides/", "/share/slides"))
    tt = await fetch_ttwid(http, cfg)

    # 短链里没有数字 id：先展开拿 id。
    if not aid:
        try:
            final = await _expand(url, http, cfg, tt)
        except Exception as exc:
            raise DouyinError(f"短链接展开失败：{exc}") from exc
        aid = aweme_id(final)
        note_hint = note_hint or any(k in (final or "") for k in ("/note/", "/slides/"))
        # 展开后仍拿不到 id：可能是用户页/话题页，也可能分享链接本身失效。
        if not aid:
            raise DouyinError("链接里没有抖音作品 id（可能是用户页、话题页或分享已失效）")

    # 无论原链接是短链、www.douyin.com/video/ 还是 discover?modal_id=，
    # 一律重建成 share 页再取（见模块 docstring 结论 2）。展开短链时其实已经拿过
    # 一次响应，但那份不能复用：跳转可能落在 www.douyin.com/video/{id} 那种 SPA 壳上，
    # 只有按 id 重建 share 页才保证拿得到数据 —— 多一次请求换确定性。
    #
    # 图文和视频的 share 路由不同（/share/note/ vs /share/video/）：先按链接里的
    # 暗示走，拿不到 item 再换另一条路由试一次，免得短链展开丢了提示就判死刑。
    bases = [NOTE_BASE, SHARE_BASE] if note_hint else [SHARE_BASE, NOTE_BASE]
    info: dict = {}
    last_exc: Exception | None = None
    for base in bases:
        for attempt in (0, 1):
            try:
                html = await _get_page(http, f"{base}{aid}/", cfg, tt)
            except Exception as exc:
                last_exc = exc          # 这条路由打不开，换下一条再试
                break
            info = _video_info_res(html)
            if _first_item(info) or info.get("filter_list"):
                break
            # 200 但既没 item 也没 filter ≈ ttwid 过期/被风控：强制重取 cookie 再试一次，
            # 第二次还这样才换路由/认输。
            if attempt == 0:
                tt = await fetch_ttwid(http, cfg, force=True)
        if _first_item(info) or info.get("filter_list"):
            break
    else:
        if last_exc and not info:
            raise DouyinError(f"请求抖音分享页失败：{last_exc}") from last_exc
        raise DouyinError("抖音分享页没给作品数据（cookie 失效、该作品风控或需要登录）")

    item = _first_item(info)
    if not item:
        filters = info.get("filter_list") or []
        reason = str((filters[0] or {}).get("filter_reason") or "").strip() if filters else ""
        raise DouyinError(
            "这条抖音拿不到视频"
            + (f"：{reason}" if reason else "（可能已删除、仅自己可见或需要登录）")
        )
    images = _image_urls(item)
    video = item.get("video") or {}
    common = {
        "bvid": str(item.get("aweme_id") or aid),
        "cid": 0,
        "title": str(item.get("desc") or "").strip(),
        "owner": str(((item.get("author") or {}).get("nickname")) or "").strip(),
        "pages": 1,
        "subtitles": [],
        "headers": {"User-Agent": UA, "Referer": _REFERER},
    }
    if images:
        # 图文帖：没有可播的 mp4，给下游一组原图直链（顺序=页序）。
        return {
            **common,
            "kind": "note",
            "duration": 0.0,
            "segments": [],
            "images": images,
            "cover": images[0],
        }
    if item.get("images"):
        raise DouyinError("这是抖音图文帖，但没拿到图片地址（接口改版或需要登录）")
    play = _play_url(item, str(dy.get("ratio") or "1080p"))
    if not play:
        raise DouyinError("没拿到无水印播放地址")

    return {
        **common,
        "kind": "video",
        # 接口给的是毫秒，统一成秒（bili 那边 duration 也是秒）。
        "duration": round(float(video.get("duration") or 0) / 1000.0, 2),
        "segments": [play],
        "cover": str(((video.get("cover") or {}).get("url_list") or [""])[0]),
    }

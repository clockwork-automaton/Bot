r"""发文件：out/ 落地目录、路径闸门、回复标记解析、OneBot 上传、清理、流水账。

为什么单开一个模块（而不是塞进 tools.py 或插件）
--------------------------------------------------
这条路有**两个入口**，必须共用同一套白名单与路径校验：

  1. 模型/子代理**写**文件 → 落进 out/（`write_text`）
  2. 回复正文里的**标记** → 机器人解析后**上传**（`take_markers` + `upload`）

入口在插件（工具 `write_out`），出口在主程序的发送闸门（`SelfBot._reply`）。
两边各写一遍 os.path 校验，迟早一边松一边紧 —— 松的那边就是任意文件读取。
所以落地、校验、上传、记账全在这里，两边只管调用。

三道闸门（缺一道都能被绕过）
----------------------------
1. **目录**：只认 out/ 之内。用 `resolve()` 求 realpath 再 `relative_to(out)`，
   `../`、绝对路径、指向外面的符号链接一律在 realpath 这一步露馅 —— 不看字面量。
2. **后缀**：白名单之外直接拒绝（`.sh` `.exe` `.so` 这些不出去）。
3. **大小**：超过上限不传（QQ 侧也有自己的限制，传上去也是白等）。

失败绝不静默
------------
上传失败必须回到聊天里：能读的文本贴前 20 行，读不了（png/pdf/二进制）就直说
「发不出去」。这个仓库的老病就是「静默就是未来的工单」——文件没发出去而群里
一个字都没有，用户只会以为机器人没理他。
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("selfbot.fileout")

BASE_DIR = Path(__file__).parent

# 能发出去的后缀。**只放这几种**：都是「看一眼就知道是什么」的东西。
# 不放 exe/sh/js/py? —— py 在名单里（贴代码是常见需求），它不执行、只是文本。
DEFAULT_EXTS = ("txt", "md", "csv", "json", "py", "html", "png", "pdf")
# 能当文本念出来的（失败时贴前 N 行）；png/pdf 是二进制，贴出来是乱码，宁可直说。
TEXT_EXTS = frozenset({"txt", "md", "csv", "json", "py", "html"})

_DEFAULTS: dict[str, Any] = {
    "enable": True,
    "dir": "out",
    "max_mb": 25,
    "keep_days": 3,
    "max_per_reply": 2,
    "fallback_lines": 20,
    "upload_timeout": 180,
}

# 回复里的标记。两种写法都认：
#   [[发文件: 报表.csv]]   —— 方括号形式，模型最常写这个
#   发文件：报表.csv        —— 裸行形式（整行只干这件事，避免正文里一句「发文件」被误吞）
# **不带名字也认**：`[[发文件]]` = 把本会话最近写好的那个发出去。
# 为什么要这个：文件名带时间戳+随机串（`20261029-2231-5f3a9c-报表.csv`），
# 模型照着抄一遍很容易抄错一个字符 —— 抄错就等于「文件不存在」，白干一轮。
_BRACKET_RX = re.compile(
    r"[\[【]{1,2}\s*(?:发文件|发送文件|发个文件|file|sendfile)\s*"
    r"(?:[:：]\s*([^\]】\n]{0,160}?))?\s*[\]】]{1,2}",
    re.I,
)
# 裸行形式额外要求「看起来像个文件名（带 .后缀）」：不然「发文件：已生成」这种
# 正常句子也会被当成指令，然后给用户回一句「这个发不了：没有这个文件」——纯噪音。
_LINE_RX = re.compile(
    r"^[ \t]*#?[ \t]*(?:发文件|发送文件)\s*[:：]\s*([^\n]{1,150}?\.[A-Za-z0-9]{2,5})[ \t]*$",
    re.M,
)
# 摘掉标记后正文可能剩个悬空的逗号（「给你，[[发文件: a.md]]」→「给你，」），顺手削掉
_DANGLE = " \t\r\n，。、；;:：,"


# ---------------------------------------------------------------- 配置

def settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """合并默认值。config 里没写 `file_out` 也能跑。"""
    raw = (cfg or {}).get("file_out") or {}
    out = dict(_DEFAULTS)
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if v is not None})
    exts = raw.get("exts") if isinstance(raw, dict) else None
    if isinstance(exts, (list, tuple)) and exts:
        out["exts"] = tuple(str(x).strip().lower().lstrip(".") for x in exts if str(x).strip())
    else:
        out["exts"] = DEFAULT_EXTS
    out["max_bytes"] = int(float(out.get("max_mb") or 25) * 1024 * 1024)
    return out


def out_dir(cfg: dict[str, Any] | None) -> Path:
    """落地目录（已 resolve 的绝对路径）。不存在就建。"""
    st = settings(cfg)
    p = Path(str(st.get("dir") or "out")).expanduser()
    if not p.is_absolute():
        p = BASE_DIR / p
    try:
        p.mkdir(parents=True, exist_ok=True)
        # resolve 之后再建一次：目录本身若是指向别处的软链接，realpath 才是真身，
        # 后面 `relative_to` 比对必须用同一个坐标系。
        p = p.resolve()
        p.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("out 目录建不了（%s）：%s", p, exc)
    return p


# ---------------------------------------------------------------- 文件名

_BAD_CHARS = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")


def base_and_ext(name: str) -> tuple[str, str]:
    """拆主干和后缀（都洗过）。后缀取最后一个点之后，小写。"""
    raw = str(name or "").strip().strip("\"'`")
    raw = raw.replace("\\", "/").rsplit("/", 1)[-1]     # 只留文件名，丢掉任何目录部分
    suffix = Path(raw).suffix.lower().lstrip(".")
    stem = raw[: len(raw) - len(suffix) - 1] if suffix else raw
    stem = _BAD_CHARS.sub("_", stem).strip("._-")[:40] or "file"
    return stem, suffix


def stamped(stem: str, ext: str, *, now: datetime.datetime | None = None) -> str:
    """`20261029-223105-5f3a9c-报表.csv`：时间戳 + 随机尾巴，永不覆盖。

    随机串不是防重名（时间戳到秒已经够），是防**同一秒两次写同名**：
    模型一次回复里写两份 `报表.csv` 是常事，覆盖了就等于前一份凭空消失。
    """
    ts = (now or datetime.datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"{ts}-{secrets.token_hex(3)}-{stem}.{ext}"


# ---------------------------------------------------------------- 写

def write_text(
    cfg: dict[str, Any] | None,
    name: str,
    content: Any,
    *,
    session: str = "",
    uid: str = "",
) -> tuple[str, str]:
    """把文本写进 out/，返回（落地的文件名，错误说明）。

    只写文本，不写二进制：图片走别的路（她本来就能发表情/图），这条路的用途是
    「把一段东西整理成文件发给他」。写成功就记进「本会话最近一份」，好让模型
    在标记里省掉那个容易抄错的长文件名。
    """
    st = settings(cfg)
    if st.get("enable") is False:
        return "", "发文件功能关着（config.file_out.enable）"
    stem, ext = base_and_ext(name)
    if not ext:
        return "", f"文件名要带后缀，能发的是：{'、'.join(st['exts'])}"
    if ext not in st["exts"]:
        return "", f".{ext} 不在白名单里，能发的是：{'、'.join(st['exts'])}"
    text = content if isinstance(content, str) else str(content or "")
    data = text.encode("utf-8")
    if len(data) > st["max_bytes"]:
        return "", f"内容 {len(data) / 1048576:.1f}MB，超过 {st['max_mb']}MB 上限，得拆短一点"
    root = out_dir(cfg)
    fn = stamped(stem, ext)
    path = root / fn
    try:
        path.write_bytes(data)
    except OSError as exc:
        return "", f"写盘失败：{exc}"
    remember(session, path)
    record(cfg, action="write", session=session, uid=uid, name=fn,
           size=len(data), ok=True)
    log.info("写文件 %s（%d 字节，会话=%s）", fn, len(data), session or "-")
    return fn, ""


# 每个会话「最近写好的那一份」。进程内内存即可 —— 它只是给标记省个名字，
# 重启后模型照样可以在标记里写全名，功能不受影响。
_RECENT: dict[str, Path] = {}


def remember(session: str, path: Path) -> None:
    _RECENT[str(session or "")] = path


def last_written(session: str) -> Path | None:
    p = _RECENT.get(str(session or ""))
    return p if p is not None and p.is_file() else None


# ---------------------------------------------------------------- 校验路径

def _candidates(root: Path, raw: str) -> list[Path]:
    """模型可能给 `报表.csv`、`out/报表.csv`、`./out/报表.csv` 或绝对路径，都接住。"""
    raw = str(raw or "").strip().strip("\"'`")
    raw = raw.replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    if raw.startswith(root.name + "/"):
        raw = raw[len(root.name) + 1:]
    p = Path(raw)
    return [p] if p.is_absolute() else [root / raw]


def _vet(real: Path, root: Path, st: dict[str, Any]) -> tuple[Path | None, str]:
    """一个候选文件的全部检查：越界 → 后缀 → 大小。

    ⚠ 顺序不能反：**先判越界**。反过来的话，「out 之外但确实存在」的文件会走进
    后缀/大小那些分支，被当成「可以发」的理由。
    """
    try:
        real.relative_to(root)
    except ValueError:
        return None, "只能在 out 目录里拿文件，这个在外面"
    if not real.is_file():
        return None, "这不是一个文件"
    ext = real.suffix.lower().lstrip(".")
    if ext not in st["exts"]:
        return None, f".{ext or '无后缀'} 不在白名单里，能发的是：{'、'.join(st['exts'])}"
    try:
        size = real.stat().st_size
    except OSError as exc:
        return None, f"读不到文件大小：{exc}"
    if size > st["max_bytes"]:
        return None, f"文件 {size / 1048576:.1f}MB，超过 {st['max_mb']}MB 上限"
    return real, ""


def _newest_by_basename(root: Path, raw: str) -> Path | None:
    """按「-主干.后缀」在 out/ 本层找最新的那份。

    磁盘名是 `时间戳-随机-报表.csv`，人和模型都说「报表.csv」。只在本层找、
    不递归、跳过软链接（软链接的真实目标可能在外面，交给 `_vet` 之前就别放进来）。
    """
    base = Path(str(raw).replace("\\", "/")).name
    if not base or base in (".", ".."):
        return None
    hits: list[Path] = []
    try:
        for p in root.iterdir():
            if not p.name.endswith("-" + base):
                continue
            try:
                if p.is_file() and not p.is_symlink():
                    hits.append(p)
            except OSError:
                continue
    except OSError:
        return None
    if not hits:
        return None
    try:
        return max(hits, key=lambda p: p.stat().st_mtime)
    except OSError:
        return hits[-1]


def resolve(cfg: dict[str, Any] | None, name: str) -> tuple[Path | None, str]:
    """把「名字」变成「可以传出去的真实文件」，不合规就返回原因。

    这是唯一一处判断「能不能发」。**必须用 realpath 判**，别看字面量：
    `../../../etc/passwd`、`out/../config.json`、`out/link -> /etc/shadow`，
    字面量看着都在 out 里，realpath 一算就现原形。
    """
    st = settings(cfg)
    if st.get("enable") is False:
        return None, "发文件功能关着（config.file_out.enable）"
    root = out_dir(cfg).resolve()
    raw = str(name or "").strip()
    if not raw:
        return None, "没给文件名"
    if "\x00" in raw:
        return None, "文件名不合法"
    err = "没有这个文件"
    for cand in _candidates(root, raw):
        try:
            real = cand.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        got, why = _vet(real, root, st)
        if got is not None:
            return got, ""
        # 越界是**硬失败**：名字指向 out 之外就没得商量，不许再往下模糊匹配。
        if "out 目录" in why:
            return None, why
        err = why
    # 名字对不上，但基本能猜到是哪份：磁盘上的名字是
    # `20261029-223105-5f3a9c-报表.csv`，而人和模型都会说「报表.csv」。
    # 这一层只在 out/ 本层按「-主干.后缀」找**最新的**那个，仍然过同一套校验。
    hit = _newest_by_basename(root, raw)
    if hit is not None:
        got, why = _vet(hit, root, st)
        if got is not None:
            log.info("文件按自然名命中：%r → %s", raw, hit.name)
            return got, ""
        return None, why
    return None, err


# ---------------------------------------------------------------- 回复标记

def take_markers(text: str) -> tuple[list[str], str]:
    """从回复正文里摘出「要发的文件」，返回（文件名列表，摘干净后的正文）。

    名字可能是空串 —— 意思是「本会话最近写好的那份」，由调用方补全。

    标记**必须从正文里删掉**：它是给程序看的，漏到群里就是「[[发文件: a.md]]」
    这种不该被用户看见的东西。宁可多摘（万一正文里真写了这句，也只是少一行废话），
    不能漏摘。
    """
    t = str(text or "")
    if not t:
        return [], t
    names: list[str] = []

    def _grab(m: re.Match) -> str:
        name = (m.group(1) or "").strip().strip("\"'`")
        names.append(("" if name.lower() in ("", "last", "最近", "刚写的", "刚才那个") else name))
        return ""

    t = _BRACKET_RX.sub(_grab, t)
    # 裸行形式单独再扫一遍：`_BRACKET_RX` 已经把那行删了的话这里自然没命中
    t = _LINE_RX.sub(_grab, t)
    if not names:
        return [], str(text or "")
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    t = t.strip(_DANGLE) if t else ""
    return names, t


# ---------------------------------------------------------------- 上传

def _ok(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    if str(result.get("status") or "") == "ok":
        return True
    # 有的实现只给 retcode，status 字段缺省
    return result.get("retcode") == 0 and str(result.get("status") or "") != "failed"


def _why(result: Any) -> str:
    if not isinstance(result, dict):
        return str(result)[:120]
    return str(result.get("wording") or result.get("message") or result)[:120]


async def _upload_group(onebot, self_id: str, event: dict, path: Path, display: str,
                        timeout: float) -> dict:
    """群文件：`upload_group_file`，参数是 group_id。文件会留在群文件区，谁都能下。"""
    return await onebot.call(
        self_id,
        "upload_group_file",
        {"group_id": event.get("group_id"), "file": str(path), "name": display},
        timeout=timeout,
    )


async def _upload_private(onebot, self_id: str, event: dict, path: Path, display: str,
                          timeout: float) -> dict:
    """私聊文件：`upload_private_file`，参数是 user_id。直接推给对方，不进任何公共区域。

    两套接口**故意分成两个函数**：字段名一样（file/name）但目标字段一个是 group_id
    一个是 user_id，塞进一个 if 里迟早把 group_id 传给私聊接口（或反过来），
    那要么发错人，要么协议端直接拒。
    """
    return await onebot.call(
        self_id,
        "upload_private_file",
        {"user_id": event.get("user_id"), "file": str(path), "name": display},
        timeout=timeout,
    )


async def upload(onebot, self_id: str, event: dict, path: Path, display: str,
                 cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
    """按会话类型选接口上传。返回（成没成，失败原因）。"""
    st = settings(cfg)
    timeout = float(st.get("upload_timeout") or 180)
    is_group = event.get("message_type") == "group"
    try:
        if is_group:
            res = await _upload_group(onebot, self_id, event, path, display, timeout)
        else:
            res = await _upload_private(onebot, self_id, event, path, display, timeout)
    except Exception as exc:  # noqa: BLE001  协议端异常也要变成一句人话，别往上抛
        return False, f"{type(exc).__name__}: {exc}"
    if _ok(res):
        return True, ""
    return False, _why(res)


async def send(
    onebot,
    self_id: str,
    event: dict,
    name: str,
    cfg: dict[str, Any] | None,
    *,
    session: str = "",
    uid: str = "",
) -> tuple[bool, str, Path | None]:
    """校验 → 上传 → 记账，一条龙。返回（成没成，原因，真实路径）。"""
    path, err = resolve(cfg, name)
    if path is None:
        record(cfg, action="send", session=session, uid=uid, name=name, size=0, ok=False, why=err)
        log.warning("拒绝发文件 %r（会话=%s）：%s", name, session or "-", err)
        return False, err, None
    ok, why = await upload(onebot, self_id, event, path, path.name, cfg)
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    record(cfg, action="send", session=session, uid=uid, name=path.name, size=size, ok=ok, why=why)
    if ok:
        log.info("已发出文件 %s（%d 字节，会话=%s）", path.name, size, session or "-")
    else:
        log.warning("发文件失败 %s（会话=%s）：%s", path.name, session or "-", why)
    return ok, why, path


# ---------------------------------------------------------------- 兜底

def head_lines(path: Path, n: int = 20, *, max_chars: int = 1200) -> str:
    """取前 n 行当兜底正文。二进制（png/pdf）返回空串 —— 贴出来是乱码，不如直说。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if b"\x00" in raw[:4096]:
        return ""
    text = raw.decode("utf-8", "replace")
    lines = text.splitlines()[: max(1, n)]
    body = "\n".join(lines).strip()
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "……"
    return body


def fallback_text(path: Path | None, why: str, cfg: dict[str, Any] | None = None) -> str:
    """上传/校验失败时要发到聊天里的那句话。**不许空手而归**。

    两种失败要分开说：
      - 压根没通过校验（`path is None`）：得把**原因**告诉他（超了多大、什么格式不行、
        哪个目录不能碰），否则他只会觉得「我叫它发个文件它没反应」。
      - 校验过了但没传上去：能读的贴前 20 行，读不了就直说「发不出去」。
    """
    st = settings(cfg)
    if path is None:
        return f"这个发不了：{why}"
    n = int(st.get("fallback_lines") or 20)
    head = head_lines(path, n) if path.suffix.lower().lstrip(".") in TEXT_EXTS else ""
    if head:
        return f"发不出去（{why}）。前 {n} 行我贴这儿：\n{head}"
    return "发不出去，你直接说，我贴给你看"


# ---------------------------------------------------------------- 清理

def cleanup(cfg: dict[str, Any] | None, *, now: float | None = None) -> int:
    """删掉 out/ 里超过 keep_days 的文件，返回删了几个。

    只删**文件**、只在本层：不递归、不碰子目录、不碰 `.` 开头的（`.last_cleanup`）。
    这条清理是被定时器每天调一次的，写得太"勤快"（比如敢递归）就等于给自己
    留一个删掉别人东西的机会。
    """
    st = settings(cfg)
    days = float(st.get("keep_days") or 3)
    if days <= 0:
        return 0
    root = out_dir(cfg)
    cutoff = (now if now is not None else time.time()) - days * 86400
    killed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for p in entries:
        if p.name.startswith("."):
            continue
        try:
            if not p.is_file() or p.is_symlink():
                continue
            if p.stat().st_mtime >= cutoff:
                continue
            p.unlink()
            killed += 1
        except OSError as exc:
            log.warning("清理 out 失败（%s）：%s", p.name, exc)
    if killed:
        log.info("out 目录清理：删了 %d 个超过 %g 天的文件", killed, days)
    return killed


def cleanup_if_due(cfg: dict[str, Any] | None) -> int:
    """一天只清一次。用 out/.last_cleanup 记日期，重启/热重载都不会重复清。"""
    root = out_dir(cfg)
    stamp = root / ".last_cleanup"
    today = datetime.date.today().isoformat()
    try:
        if stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == today:
            return 0
    except OSError:
        pass
    killed = cleanup(cfg)
    try:
        stamp.write_text(today, encoding="utf-8")
    except OSError:
        pass
    return killed


# ---------------------------------------------------------------- 流水账

def record(
    cfg: dict[str, Any] | None,
    *,
    action: str,
    session: str = "",
    uid: str = "",
    name: str = "",
    size: int = 0,
    ok: bool = True,
    why: str = "",
) -> None:
    """一行一条，追加到 logs/files.jsonl：谁、要了什么、多大、成没成。

    单独一个文件而不是混进主日志：主日志一天几万行、还会滚，三天前「谁要了那个 csv」
    根本翻不出来。这里只记文件相关的事，`grep` 一下就完事。
    写失败只 warning，绝不让「记日志」把发文件带崩（和 journal 一个口径）。
    """
    try:
        base = (cfg or {}).get("file_out") or {}
        fdir = base.get("log_dir") or "logs"
        root = Path(str(fdir)).expanduser()
        if not root.is_absolute():
            root = BASE_DIR / root
        root.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            {
                "t": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "action": action,
                "session": session,
                "uid": uid,
                "file": name,
                "bytes": int(size or 0),
                "ok": bool(ok),
                "why": why,
            },
            ensure_ascii=False,
        )
        with (root / "files.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        log.warning("写发文件流水账失败：%s", exc)

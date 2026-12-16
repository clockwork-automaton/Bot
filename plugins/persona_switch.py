"""插件：/切换性格 —— 按人换性格，谁切只影响谁自己。

她始终是同一头鲸鱼娘（形象、梗、背景全不变），换的只是**性格那一层**：
默认是 config 里的 persona.current，另外内置「熟女御姐」「天才少女」「小萝莉」。

**按人不同人格**：`/切换性格 X` 只给**发命令这个人**记一条
`persona_state(scope=user, ident=QQ, source=manual)`。他一开口就用这层性格，
私聊、群聊都一样；其他群友各用各的，互不覆盖。不写 config.json、不改
bot.system_prompt —— 全局默认人格只负责「没自己切过的人」。

优先级：用户手动选择（永不过期）> 自动推断（TTL）> 群氛围 > 全局默认。
bot 重启 / config 热更新后，全局默认由本插件在每条消息前自愈；
每个人的手动选择存在 profiles.db 里，重启不丢。

玩法（任何群友都能切自己；owner_only=true 可关掉这个权限）：
    /切换性格            → 列出可选性格，标出「你现在看到的」
    /切换性格 御姐        → 只有你自己面对她时是「熟女御姐」
    /切换性格 少女        → 只有你自己面对她时是「天才少女」
    /切换性格 默认        → 只有你自己回到原型大肥鱼

config.json::

    "persona": {
      "variants": {"dafeiyu": "personas/dafeiyu.md", ...},
      "current": "dafeiyu"
    },
    "persona_switch": {
      "enable": true,
      "owner_only": false,     # false = 所有人都能切自己那份
      "owner_qq": "",          # 留空则继承 cli_bridge.owner_qq
      "command": "/切换性格"
    }

新人设怎么加：在 personas/ 下丢一个 .md（开头写上
`> persona-key: xxx` / `> persona-name: 名字` / `> persona-desc: 一句话`
/ `> persona-aliases: 别名1, 别名2`），再到 config.json 的
persona.variants 里登记 `"xxx": "personas/xxx.md"`，完事。
"""

import json
import os
import re
from pathlib import Path

from config import is_owner_actor

PLUGIN = {"name": "切换性格", "enable": True, "interval": 30}

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / os.getenv("BOT_CONFIG", "config.json")

_CQ_RE = re.compile(r"\[CQ:[^\]]*\]")
_META_RE = re.compile(r"^\s*>\s*persona-(key|name|desc|aliases)\s*[:：]\s*(.*)$")
_STRIP_RE = re.compile(r"[\s·、，,。.]")

# 已应用的人设状态：(key, 文件 mtime) + 我们写进去的 prompt 原文。
# 后一半用来发现「外面把 system_prompt 改了」—— config 热更新（reconfigure）
# 会把人设重置回 persona.file 默认值，光靠 key/mtime 是发现不了的。
_applied: tuple[str, float] = ("", 0.0)
_applied_prompt: str = ""


def _cfg(ctx) -> dict:
    return (ctx.cfg.get("persona_switch") or {}) if isinstance(ctx.cfg, dict) else {}


def _owner(cfg: dict, ctx) -> str:
    got = str(cfg.get("owner_qq") or "")
    if got:
        return got
    bridge = (ctx.cfg.get("cli_bridge") or {}) if isinstance(ctx.cfg, dict) else {}
    return str(bridge.get("owner_qq") or "")


def parse_command(text: str, command: str):
    """把消息解析成 /切换性格 的参数；不是本插件的命令返回 None。

    命令和参数之间必须有空格/冒号分隔 —— 「/切换性格御姐」这种不认，
    免得以后加别的 /切换 开头命令时互相踩。
    """
    t = _CQ_RE.sub(" ", text or "").strip()
    cmd = (command or "/切换性格").strip()
    if t == cmd:
        return ""
    if t.startswith(cmd):
        rest = t[len(cmd):]           # 先别 strip：分隔符得留着判断
        if rest[:1] in (" ", "：", ":", "\t"):
            return rest.lstrip(" ：:\t").strip()
    return None


def persona_meta(path: Path) -> dict:
    """从人设文件的 `>` 备注行里读 persona-key/name/desc/aliases。"""
    meta = {"key": path.stem, "name": path.stem, "desc": "", "aliases": []}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[:40]
    except OSError:
        return meta
    for ln in lines:
        m = _META_RE.match(ln)
        if not m:
            continue
        field, val = m.group(1), m.group(2).strip()
        if field == "key" and val:
            meta["key"] = val
        elif field == "name" and val:
            meta["name"] = val
        elif field == "desc" and val:
            meta["desc"] = val
        elif field == "aliases" and val:
            meta["aliases"] = [a.strip() for a in re.split(r"[,，、]", val) if a.strip()]
    return meta


def read_variants(cfg: dict) -> dict:
    """config 里登记的人设表 {key: 绝对路径}；没登记就只挂默认文件。"""
    persona = cfg.get("persona") or {}
    variants = dict(persona.get("variants") or {})
    if not variants:
        fp = persona.get("file") or ""
        if fp:
            variants = {"dafeiyu": fp}
    out = {}
    for key, rel in variants.items():
        fp = Path(rel)
        if not fp.is_absolute():
            fp = ROOT / fp
        out[str(key)] = fp
    return out


def list_personas(cfg: dict) -> list[dict]:
    """列出全部人设（含元信息），按 config 登记顺序。"""
    out = []
    for key, fp in read_variants(cfg).items():
        if not fp.is_file():
            continue
        meta = persona_meta(fp)
        meta["key"] = key
        out.append(meta)
    return out


def resolve_arg(arg: str, personas: list[dict]) -> str | None:
    """把用户给的别名/名字解析成人设 key；认不出返回 None。"""
    a = _STRIP_RE.sub("", str(arg or "")).lower()
    if not a:
        return None
    for p in personas:
        keys = {p["key"].lower(), p["name"].lower()}
        keys |= {x.lower() for x in (p.get("aliases") or [])}
        if a in {_STRIP_RE.sub("", k) for k in keys if k}:
            return p["key"]
    # 默认大肥鱼也接受这些叫法（它自己没配别名时也能用）
    if a in ("默认", "原设", "原版", "大肥鱼", "鲸鱼娘", "默认大肥鱼", "最初"):
        for p in personas:
            if p["key"] in ("dafeiyu", "default"):
                return p["key"]
    return None


def _current_key(cfg: dict) -> str:
    """config.json 里登记的当前人格；没配/配错就默认。"""
    cur = str((cfg.get("persona") or {}).get("current") or "").strip()
    return cur or "dafeiyu"


def load_persona_text(fp: Path) -> str:
    """读人设正文：剥掉 `>` 备注行（和 bot.load_persona 同一套规矩）。"""
    text = fp.read_text(encoding="utf-8").strip()
    kept = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(kept).strip()


def apply_persona(ctx, key: str, *, force: bool = False) -> bool:
    """把 key 对应的人设应用到 bot（system_prompt + 触发词）。

    返回是否真的应用了。判定「不用重复应用」要看三样：key 没变、文件没改、
    且 bot.system_prompt 还**确实是我们写进去的那份** —— 最后一条是必须的，
    config 热更新会把 system_prompt 重置回默认人格，不比对就会发现不了。
    兼容未改动的核心：不 import bot 模块，自己读文件、自己拼 TriggerMatcher。
    """
    global _applied, _applied_prompt
    variants = read_variants(_live_cfg(ctx))
    fp = variants.get(key)
    if fp is None or not fp.is_file():
        return False
    try:
        mtime = fp.stat().st_mtime
    except OSError:
        return False

    try:
        prompt = load_persona_text(fp)
        raw = fp.read_text(encoding="utf-8")
    except OSError:
        return False
    if not prompt:
        return False

    bot = ctx.bot
    if (not force
            and _applied == (key, mtime)
            and _applied_prompt == prompt
            and getattr(bot, "system_prompt", None) == prompt):
        return False

    bot.system_prompt = prompt
    try:
        from triggers import TriggerMatcher
        bot.triggers = TriggerMatcher(bot.trigger_cfg, raw)
    except Exception as exc:
        ctx.log("触发词重建失败（%s），沿用旧的", exc)
    _applied = (key, mtime)
    _applied_prompt = prompt
    ctx.log("人格已应用：%s（%s）", key, fp.name)
    return True


def _live_cfg(ctx) -> dict:
    """以 config.json 磁盘内容为准的人格配置（切完写回后立即能看到）。"""
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return ctx.cfg


def ensure_applied(ctx) -> None:
    """按 config.json 的 persona.current 保证 bot 用的是对应人格。

    每条消息分发时都会跑（早于任何回复）：bot 重启后第一次说话、
    config 热更新把人设重置回默认之后，都在这里自愈。
    """
    cfg = _live_cfg(ctx)
    key = _current_key(cfg)
    if key not in read_variants(cfg):
        key = "dafeiyu"
    apply_persona(ctx, key)


def _user_key(ctx, event, personas: list[dict]) -> str:
    """这个人现在面对的是哪层性格：有手动选择就用它，没有就跟随全局默认。"""
    uid = str(event.get("user_id") or "")
    prof = getattr(ctx.bot, "profiles", None)
    if prof is not None and uid:
        try:
            st = prof.get_persona_state("user", uid)
            if st and any(p["key"] == st[0] for p in personas):
                return st[0]
        except Exception:
            pass
    key = _current_key(_live_cfg(ctx))
    return key if any(p["key"] == key for p in personas) else (personas[0]["key"] if personas else key)


def _set_user_persona(ctx, event, key: str) -> bool:
    """只给发命令的这个人记手动选择；不碰全局 config / system_prompt。

    顺带清掉他名下的 hold，否则刚切完的下一句可能还在 30 分钟防抖窗口里，
    用的还是上一个人格。
    """
    uid = str(event.get("user_id") or "")
    prof = getattr(ctx.bot, "profiles", None)
    if prof is None or not uid:
        return False
    prof.set_persona_state("user", uid, key, "manual")
    hold = getattr(ctx.bot, "_persona_hold", None)
    if isinstance(hold, dict):
        for k in [k for k in hold if str(k).endswith(f":{uid}")]:
            hold.pop(k, None)
    return True


def _label(personas: list[dict], key: str) -> str:
    for p in personas:
        if p["key"] == key:
            return f"{p['name']}（{p['desc']}）" if p.get("desc") else p["name"]
    return key


async def on_message(ctx, event):
    cfg = _cfg(ctx)
    if cfg.get("enable") is False:
        return None

    # 先保证当前人格已应用（自愈重启/热更新造成的重置），再处理命令
    try:
        ensure_applied(ctx)
    except Exception as exc:
        ctx.log("人格自愈失败：%s", exc)

    if cfg.get("owner_only", True):
        owner = _owner(cfg, ctx)
        if owner and not is_owner_actor(ctx.cfg, event, owner):
            arg = parse_command(event.get("raw_message") or "", cfg.get("command"))
            if arg is not None:
                await ctx.reply("切换性格这个开关只有我能用哦", event)
                return True
            return None

    arg = parse_command(event.get("raw_message") or "", cfg.get("command"))
    if arg is None:
        return None

    personas = list_personas(_live_cfg(ctx))
    if not personas:
        return None
    cur = _user_key(ctx, event, personas)

    if not arg:
        lines = [f"你现在看到的是「{_label(personas, cur)}」。可选："]
        for i, p in enumerate(personas, 1):
            mark = "（当前）" if p["key"] == cur else ""
            desc = f"—— {p['desc']}" if p["desc"] else ""
            lines.append(f"{i}. {p['name']}{desc} {mark}")
        lines.append("用法：/切换性格 + 名字，比如「/切换性格 御姐」。只影响你自己，别人不受影响。")
        await ctx.reply("\n".join(lines), event)
        return True

    key = resolve_arg(arg, personas)
    if key is None:
        names = "、".join(p["name"] for p in personas)
        await ctx.reply(f"没有「{arg}」这个人格。现在有：{names}。直接发「/切换性格」看列表", event)
        return True

    if key == cur:
        await ctx.reply(f"你现在看到的就是「{_label(personas, key)}」啦，不用换", event)
        return True

    if not _set_user_persona(ctx, event, key):
        await ctx.reply("档案库没开，性格切换记不下来。", event)
        return True
    target = next((p for p in personas if p["key"] == key), None)
    name = (target or {}).get("name", key)
    desc = (target or {}).get("desc", "")
    # 只在私聊里补一句上下文提示：群聊 history 是所有人共享的，
    # 写「换成了 X」会让其他人以为自己也跟着变了。
    if event.get("message_type") != "group":
        try:
            ctx.history.append(
                ctx.session_of(event), "assistant",
                f"（你把只在他面前呈现的性格换成了「{name}」{desc}；"
                f"之前那套语气别带过来，其他群友看到的仍是各自那份）",
            )
        except Exception:
            pass
    await ctx.reply(f"好，从现在起只在你面前我是「{name}」。别人看到的还是他们各自的，想换回来就「/切换性格 默认」", event)
    ctx.log("按人切换性格：%s → %s（qq=%s）", cur, key, event.get("user_id"))
    return True


async def on_interval(ctx):
    """定时兜底：主动搭话之类不走消息分发的路径，也靠这个保持人格不丢。"""
    try:
        ensure_applied(ctx)
    except Exception:
        pass

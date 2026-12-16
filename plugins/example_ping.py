"""示例插件：发「/ping」回「pong」。

同时用来验证热加载：**改完保存，几秒内自动生效，不用重启机器人**。
想看效果，可以把下面的文案改一改，再发一次 /ping。
"""

PLUGIN = {
    "name": "ping",        # 展示名（/插件 list 里显示）
    "enable": True,        # 默认开关；config.json 的 plugins.disabled 可覆盖
    "interval": 300,       # on_interval 的调用间隔（秒）
}


async def on_message(ctx, event):
    """每条用户消息都会调一次；返回 True 表示这条被本插件消费，内置逻辑不再管。"""
    text = (event.get("raw_message") or "").strip()
    if text in ("/ping", "!ping", "！ping"):
        await ctx.reply("pong 🐟（来自插件，改代码不用重启）", event)
        return True
    return None


async def on_interval(ctx):
    """定时钩子（每 PLUGIN['interval'] 秒一次）。这里只是演示，什么都没做。"""
    return None

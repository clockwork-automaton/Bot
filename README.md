# QQBot（精简通用版）

基于 OneBot v11 反向 WebSocket 的 QQ AI 接管机器人，支持多轮对话、群聊/私聊触发、表情包识图与发送、仿生记忆网络、多套人设切换以及插件扩展。

> 注意：非官方协议实现存在风控或封号风险，建议使用测试小号部署，不要使用主号。

## 快速开始

1. 准备协议端（如 NapCat 或其他兼容 OneBot v11 的协议端），登录你的 QQ 小号。
2. 创建虚拟环境并安装依赖：
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
3. 复制并修改配置文件：
   ```bash
   cp config.example.json config.json
   ```
   至少在 `config.json` 的 `llm.api_key`（或 `.env` 中的 `LLM_API_KEY`）填入兼容 OpenAI 接口的大模型密钥，并按需调整 `listen`、`persona` 和 `trigger` 配置。
4. 启动机器人：
   ```bash
   python bot.py
   ```
   或使用 `./run.sh` 启动。
5. 在协议端控制台添加反向 WebSocket 客户端，指向 `ws://<本机IP>:<listen.port><listen.path>`（默认 `ws://127.0.0.1:6700/onebot/v11/ws`）。日志出现「OneBot 已连接」即配置成功。

## 目录结构

- `bot.py` / `bot_core.py`：主入口与核心调度逻辑
- `onebot.py`：OneBot v11 协议收发、消息段解析与图片编解码
- `llm.py` / `subagent.py`：大模型调用、限流与后台子代理循环
- `history.py` / `brain/`：会话历史与仿生记忆模块
- `emoji.py` / `qqface.py`：表情库与 QQ 系统表情映射
- `plugins/`：通用插件目录（群管工具、人设切换、合并转发、文件输出、记忆状态等）
- `personas/`：内置人设模板与世界观设定

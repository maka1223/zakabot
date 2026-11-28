# Zaka AI 同款 Telegram 机器人

对标 [@zakadeep_bot](https://t.me/zakadeep_bot)（Zaka AI，25 万月活）自建版。
纯 Python，一个 token + 一个模型 key 就能跑，不依赖任何第三方 SaaS。

仓库里有两套实现，功能一致，**选一套用就行**：

| | `lite_bot.py` 零依赖版 | `bot.py` 完整版 |
|---|---|---|
| 安装 | 不需要，Python 自带标准库 | `pip install -r requirements.txt` |
| 启动 | `python lite_bot.py` / 双击 `启动.bat` | `python bot.py` / 双击 `启动-完整版.bat` |
| 依赖 | 无（纯标准库） | aiogram + openai SDK |
| 并发 | 每用户一线程 | asyncio 原生异步 |
| 适合 | 立刻跑通、小规模自用 | 高并发、二次开发 |

> 下面所有配置（`.env`）两套通用。新机器上先试零依赖版，30 秒就能见到 bot 说话。

## 功能对照

| Zaka AI 的玩法 | 本项目实现 | 位置 |
|---|---|---|
| 无限对话 | 任意长度，超 4096 自动分片 | `utils.split_markdown` |
| 上下文记忆 | SQLite 按用户存，滑动窗口 + 字符预算 | `db.py` |
| 频道订阅门禁 | `getChatMember` 校验 + 5 分钟缓存 + 重新检测按钮 | `gate.py` |
| 流式输出 | 同一条消息节流刷新，带光标 ▌ | `bot._stream_answer` |
| 多模型 | `/model` 内联按钮，选择按用户持久化 | `bot.cb_model` |
| 图片理解 | 图片转 data-url 走视觉模型 | `llm.ImagePart` |
| 防刷 | 每分钟 N 条 + 最小间隔 | `gate.RateLimiter` |
| 群组使用 | @提及 / 回复触发，三种模式 | `_should_answer` |
| 运营 | `/stats` 统计、`/broadcast` 群发 | `bot.py` |

## 目录

```
zakabot/
├── lite_bot.py         零依赖版主程序（只用标准库）
├── bot.py              完整版主程序（aiogram）
├── config.py           完整版配置解析
├── db.py               完整版 SQLite 层
├── llm.py              完整版 OpenAI 兼容客户端
├── gate.py             完整版订阅门禁 + 限流
├── utils.py            Markdown→Telegram HTML、分片（两版共用）
├── test_e2e.py         端到端自测：本地假 TG + 假模型，真跑全链路
├── selftest.py         完整版离线自检（需要先装依赖）
├── .env.example        配置模板
├── 启动.bat            零依赖版一键跑
├── 启动-完整版.bat     完整版一键跑（自动装依赖）
├── Dockerfile / docker-compose.yml
└── deploy/zaka-bot.service
```

## 一、5 分钟跑起来

**1. 拿 bot token**
Telegram 找 [@BotFather](https://t.me/BotFather) → `/newbot` → 起名 → 复制 `123456789:AA...` 那串。

**2. 拿模型 key**（任选一个）

- DeepSeek：https://platform.deepseek.com/api_keys —— 便宜，中文好，无视觉
- OpenRouter：https://openrouter.ai/keys —— 一个 key 通吃 GPT/Gemini/Claude，含视觉
- OpenAI：https://platform.openai.com/api-keys

**3. 填配置**

```bash
copy .env.example .env
```

打开 `.env`，至少改这 4 行：

```ini
BOT_TOKEN=你刚拿到的 token
ADMIN_IDS=你自己的数字 ID          # 找 @userinfobot 拿
DEEPSEEK_API_KEY=sk-你的key
REQUIRE_CHANNELS=                  # 先留空，跑通了再开门禁
```

**4. 启动**

Windows 双击 `启动.bat`（直接用系统 Python 跑，零依赖）。

Linux / macOS：

```bash
python3 lite_bot.py
```

看到这行就是活了：

```
启动 Zaka (@your_bot)，模型 2 个，门禁 关闭
```

去 Telegram 给 bot 发一句话试试。

用完整版的话：双击 `启动-完整版.bat`，或者

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python bot.py
```

**5. 先自测**（可选，不联网不花钱）

```bash
python test_e2e.py     # 端到端：假 TG + 假模型，22 项断言，期望「端到端全部通过 ✅」
python selftest.py     # 完整版离线自检（需先装依赖），期望「全部通过 ✅」
```

## 二、频道订阅门禁（Zaka 的核心玩法）

Zaka 靠"关注频道才能用"涨粉，这套是同样的机制，但 **必须做对一步，否则不生效**：

1. 建一个频道，把 bot 加进去当 **管理员**（只要"查看成员"权限就够，给全部管理员更省事）
2. `.env` 里填：

```ini
REQUIRE_CHANNELS=@your_channel
CHANNEL_LINKS=加入频道|https://t.me/your_channel
```

3. 重启 bot

未关注的用户发消息会收到「先关注下面的频道」+ 跳转按钮 + 「✅ 我关注了，重新检测」。

> 三个频道也行：`REQUIRE_CHANNELS=@a,@b,-1001234567890`（私有频道用数字 id）。
> 后台会自动缓存 5 分钟，避免每次提问都打一次 Telegram API。
> 如果 bot 不是频道管理员，日志会打 `[gate] 无法校验 ...`，此时**放行**不拦用户——不会把你自己锁在门外。

## 三、换模型 / 加模型

`.env` 的 `MODELS` 是一个 JSON 数组，第一项是默认模型：

```ini
MODELS=[{"id":"ds","label":"DeepSeek V3","model":"deepseek-chat","base_url":"https://api.deepseek.com/v1","api_key_env":"DEEPSEEK_API_KEY","vision":false},{"id":"gem","label":"Gemini 2.0 Flash","model":"google/gemini-2.0-flash-001","base_url":"https://openrouter.ai/api/v1","api_key_env":"OPENROUTER_API_KEY","vision":true}]
```

| 字段 | 说明 |
|---|---|
| `id` | 内部短 id，随便起 |
| `label` | `/model` 按钮上显示的名字 |
| `model` | 接口里的模型名，必须写对 |
| `base_url` | OpenAI 兼容地址，注意结尾 `/v1` |
| `api_key_env` | key 放在哪个环境变量名里 |
| `vision` | `true` 才能收图片 |

本地 Ollama 直接接：`"base_url":"http://127.0.0.1:11434/v1"`，`"api_key_env":"OLLAMA"`，再填 `OLLAMA=ollama` 占位即可。

用户 `/model` 选过的模型会记在数据库里，重启不丢。

## 四、部署到服务器

**Docker（推荐）**

```bash
cd zakabot
docker compose up -d --build
docker compose logs -f
```

**systemd（裸机）**

```bash
sudo mkdir -p /opt/zakabot && sudo cp -r ./* /opt/zakabot/
cd /opt/zakabot && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
sudo cp deploy/zaka-bot.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now zaka-bot
sudo journalctl -u zaka-bot -f
```

## 五、调参速查（.env）

| 变量 | 默认 | 作用 |
|---|---|---|
| `SYSTEM_PROMPT` | Zaka 助手 | 人设，换成你的提示词就是另一个 bot |
| `CONTEXT_MESSAGES` | 30 | 记多少条历史 |
| `CONTEXT_CHARS` | 12000 | 上下文预算，超了丢最旧的 |
| `STREAM` | true | 边生成边刷新 |
| `STREAM_INTERVAL` | 1.2 | 刷新间隔，**别低于 0.6**，Telegram 会 429 |
| `RATE_PER_MIN` | 15 | 每人每分钟消息上限 |
| `RATE_COOLDOWN` | 1.5 | 两条之间最小间隔 |
| `GROUP_MODE` | mention | mention / reply / all |
| `DB_PATH` | data/zaka.db | 数据落盘位置 |

## 六、常见坑

**回「出错了：上游限流了（429）」**
换 key 或换模型。免费额度模型容易被打满。

**群里不理人**
BotFather → `/setprivacy` → 选你的 bot → **Disable**。否则 bot 收不到群里的普通消息，只能看到 `/命令` 和被回复的消息。

**长回复发到一半断了**
Telegram 单条上限 4096 字符，代码会自动切片续发，不用管。如果切片后 Markdown 标签碎了，会自动降级成纯文本发送。

**图片发了没反应**
当前模型 `vision` 是 `false`。`/model` 换成带 🖼 标记的。

**数据库锁死 / 想清空重来**
删掉 `data/zaka.db`（WAL 模式，同时删 `-wal`、`-shm`）重启。

**想加付费/次数限制**
`db.users` 表已经有 `msg_count` 和 `tokens` 两列，在 `_handle_turn` 开头读一下做判断就行，不用改表结构。

## 七、继续加功能的位置

- 语音：`on_other` 里接 Whisper（`openai.audio.transcriptions`）转文字后复用 `_handle_turn`
- 图片生成：加一个 `/img` 命令走 `images.generate`，结果用 `bot.send_photo`
- 邀请返利：`/start <payload>` 已经解析出来了，把 `payload` 存进 users 表再加计数
- 管理后台：`db.stats()` 直接喂给任意 web 框架

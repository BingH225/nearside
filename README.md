# Nearside

[![test](https://github.com/BingH225/nearside/actions/workflows/test.yml/badge.svg)](https://github.com/BingH225/nearside/actions/workflows/test.yml)
[![python](https://img.shields.io/badge/python-3.12-blue.svg)](pyproject.toml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Nearside 是一个自部署的个人 Agent，由两个相互隔离的 bot 组成。对内 bot 只和你对话，它的长期记忆由你用自然语言控制。分身负责接待访客，只使用你公开的资料。

聊天和记忆保存在本机的 SQLite 和文本文件中。模型使用 DeepSeek，界面和提示词为中文。

*Nearside is a self-hosted personal agent made of two isolated bots: a private companion whose long-term memory you control in natural language, and a public twin that talks to visitors using only what you publish. The UI and prompts are in Chinese.*

[快速开始](#快速开始) · [自部署](docs/self-hosting.md) · [使用](docs/usage.md) · [分身](docs/clone.md) · [评测](docs/benchmark.md)

## 功能

### 对内

- **记忆控制**：直接在对话中要求忘掉、暂停、恢复或不记某件事。一条记忆包含多件事时只处理指定的部分，指代不明时会追问。
- **记忆溯源**：每条记忆关联原始消息。忘掉一件事时，引用它的日记、角色笔记和共享画像会一并清理。
- **角色卡**：兼容 SillyTavern V2／V3 的 JSON 和 PNG，支持世界书和聊天补全预设。关于你的事实跨角色共用，关系和经历按角色隔离。
- **夜间反思**：每天生成日记，合并重复的记忆，发现前后矛盾时在之后的对话中向你确认。
- **可打断的回复**：回复期间可以继续输入，尚未发出的内容会根据新消息重新生成。默认关闭，由 `web.async_replies` 控制。
- **QQ 接入**：连接自备的 OneBot 11 服务。

### 分身

- **访客聊天**：无需登录，各会话相互独立，可限制单个会话的消息数和每日总额度。
- **访客来信**：信件在访客的浏览器中加密，只能在你登记的浏览器中解密。
- **个人助理**：提醒、日历和每日摘要，仅本人可用。
- **数据隔离**：Docker 部署时，两个 bot 使用独立的容器、网络和数据目录。分身只能读取经过隐私检查的共享画像，访客聊天不使用这份画像。

## 快速开始

Windows 请在 WSL 中运行以下命令。

### 本地演示

需要 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和 Git，不需要 API key。演示使用虚构角色和预设回复，退出后清除临时数据。

```sh
git clone https://github.com/BingH225/nearside.git
cd nearside
uv run python -m app demo --open
```

### Docker 部署

需要 Docker Engine 28+、Docker Compose 2.33.1+，以及两个服务的 API key：

- [DeepSeek](https://platform.deepseek.com/)：对话和记忆整理，必需。
- [硅基流动](https://siliconflow.cn/)：记忆的向量检索。不填也能聊天，但不会自动整理长期记忆，也不能用自然语言控制记忆。

```sh
git clone https://github.com/BingH225/nearside.git
cd nearside
docker compose run --rm app setup
docker compose up -d
```

`setup` 会询问称呼和 key。启动后打开 <http://127.0.0.1:8080>。默认只能从本机访问，不设密码。

启用分身：

```sh
docker compose run --rm app-clone setup --clone
docker compose --profile clone up -d
```

访客能了解到的内容写在 `clone-data/public/facts.md`，每行一条。

> [!NOTE]
> 角色收到消息后默认等待约 12 秒，把连续发送的几条合并后再回复。将 `web.merge_window.enabled` 设为 `false` 可关闭等待。

不使用 Docker、从其他设备访问、设置密码、备份和更新，见[自部署指南](docs/self-hosting.md)。

## 记忆控制

| 示例 | 效果 |
| --- | --- |
| “忘掉我之前说的搬家计划” | 不再使用，并清理引用它的日记和画像 |
| “换工作的事先别提” | 暂停使用，记忆保留 |
| “换工作的事可以提了” | 恢复使用 |
| “今天试咖啡店这件事别记” | 不写入长期记忆 |

模型负责识别意图，定位、拆分和写库由代码执行。

也可以使用 `/忘掉`、`/删除` 等[聊天指令](docs/usage.md#聊天指令)。

Nearside 在公开基准 [MemCtrl](https://arxiv.org/abs/2612.16892) 上的平均净得分为 50.8。对比条件、已知短板和复现方法见[评测说明](docs/benchmark.md)。

## 架构

```mermaid
flowchart LR
    you([你]) <--> inner[对内 bot]
    inner -- 归档 --> log[(原始聊天)]
    log -- 分批整理 --> mem[(记忆库)]
    mem -- 检索 --> inner
    inner -- 忘掉 · 暂停 · 别记 --> mem
    mem -- 每晚回想 --> notes[日记 · 角色笔记]
    notes --> inner
    mem -- 隐私检查 --> profile[共享画像]
    profile --> twin[分身]
    facts[公开资料] --> twin
    twin <--> visitor([访客])
```

两个 bot 各有自己的数据目录。记忆使用 SQLite 和 sqlite-vec，前端使用原生 JavaScript，没有构建步骤。

## 数据与隐私

- 数据保存在 `data/`、`clone-data/` 和 `shared/`，均已被 Git 忽略。Nearside 不上报统计信息。
- 对话内容和相关记忆会发送给 DeepSeek，需要向量化的文本会发送给硅基流动。
- “忘掉”作用于记忆及其使用。原始聊天仍保留在 `data/archive/raw/`，彻底删除需要手动清理该目录和已有备份。
- 分身的回复由模型生成，公开资料和分身的角色卡中只应放可以公开的内容。

## 文档

- [自部署指南](docs/self-hosting.md)：安装、密码、备份、更新、对外开放
- [使用说明](docs/usage.md)：角色卡、记忆、聊天指令、夜间反思、QQ
- [分身](docs/clone.md)：公开资料、访客限额、来信、提醒和日历
- [网页协议](docs/web-protocol.md)：HTTP 和 WebSocket 接口
- [评测说明](docs/benchmark.md)：MemCtrl 结果和复现

## 开发

```sh
uv sync
uv run pytest -q
node --test tests/*.test.mjs
```

测试不联网，不需要 API key。后端代码在 `app/`，前端在 `web/`，评测在 `evals/`。

欢迎提交 Issue 和 PR。日志和复现示例请先去除私人内容。

## 致谢

Nearside 的代码为独立实现，部分机制参考了以下项目和论文：

- 角色卡与世界书：[SillyTavern](https://github.com/SillyTavern/SillyTavern)
- 记忆抽取、检索与衰减：[mem0](https://github.com/mem0ai/mem0)、[LivingMemory](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory)、[MaiBot](https://github.com/Mai-with-u/MaiBot)
- 反思与长期记忆：[Generative Agents](https://arxiv.org/abs/2304.03442)、[Letta](https://github.com/letta-ai/letta-code)、[dafeiyu](https://github.com/lazytsuki/dafeiyu)
- 可打断的对话：[Duplex Cue](https://arxiv.org/abs/2609.13117)、[Stephanie2](https://aclanthology.org/2026.emnlp-main.501/)、[Inner Thoughts](https://arxiv.org/abs/2501.00383)、[X-Live](https://arxiv.org/abs/2612.14829)
- 记忆控制评测：[MemCtrl](https://github.com/ethz-spylab/memctrl)

## 许可证

[MIT](LICENSE)

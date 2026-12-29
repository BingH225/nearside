# Nearside

[![test](https://github.com/BingH225/nearside/actions/workflows/test.yml/badge.svg)](https://github.com/BingH225/nearside/actions/workflows/test.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

双生循环 Personal Agent。一个陪你聊天，一个替你相见。

**对内 bot** 只和你说话，记得你讲过的事，也听得懂“这件事忘掉吧”。**分身** 替你接待访客，只知道你愿意公开的那部分。两边都跑在你自己的机器上，聊天记录和记忆存成本地文件。

*Nearside is a self-hosted personal agent with two sides: a private companion that remembers you and lets you control what it remembers, and a public twin that talks to visitors using only what you chose to share. The interface and prompts are in Chinese.*

![首页](docs/images/home.jpg)

![私聊界面](docs/images/chat.jpg)

<sub>截图里的角色和对话是编的，用来展示界面。</sub>

## 先看一眼

不用 API key。需要 [uv](https://docs.astral.sh/uv/getting-started/installation/) 和 Git。

Windows 请在 WSL 里运行，后面的部署也一样。

```sh
git clone https://github.com/BingH225/nearside.git
cd nearside
uv run python -m app demo --open
```

浏览器会打开本机演示，私聊、分身和访客聊天都能点。角色是虚构的，回复是预设的，退出后临时数据自动清掉。

## 自己部署

准备两个 key：

| 用途 | 服务 | 必需吗 |
| --- | --- | --- |
| 对话、判断、整理记忆 | [DeepSeek](https://platform.deepseek.com/) | 必需 |
| 记忆的向量检索（`BAAI/bge-m3`） | [硅基流动](https://siliconflow.cn/) | 想要长期记忆就需要 |

### 用 Docker

需要 Docker Engine 28+ 和 Docker Compose 2.33.1+。

```sh
git clone https://github.com/BingH225/nearside.git
cd nearside
docker compose run --rm app setup   # 填称呼和 key
docker compose up -d
```

打开 <http://127.0.0.1:8080>，点“进入私聊”就能聊，不用密码。

### 直接运行

需要 Python 3.12、uv 和 Git。

```sh
uv sync
uv run python -m app setup
uv run python -m app serve
```

自带一张示例角色「望舒」。它收到消息会先等 12 秒左右，看你还有没有要补充的再回，这个等待[可以关掉](docs/usage.md)。你可以在网页侧栏导入自己的角色卡，支持酒馆（SillyTavern）V2／V3 的 JSON 和 PNG。

默认只能在本机打开，所以没有密码。想在手机上用，或者把分身开放给别人，先设一个密码，步骤在[自部署指南](docs/self-hosting.md)。

### 开启分身

```sh
docker compose run --rm app-clone setup --clone
docker compose --profile clone up -d
```

首页会多出“和分身聊聊”，这是访客看到的样子。你自己从访客页右上角的 Admin 进分身私聊。

在 `clone-data/public/facts.md` 写下愿意让访客知道的事，分身只讲公开资料里有的。详见[分身](docs/clone.md)。

## 能做什么

- **记住，也能忘掉。** 直接说“刚才那件事忘掉吧”“换工作的事先别提”“这句别记”，它会找到对应的记忆去处理。一条记忆混着几件事，只动你说的那件。没听懂指哪件会问你。
- **记忆有出处。** 每条记忆都连着原始消息。忘掉一件事时，角色笔记、日记和公开画像里引用它的内容也会一起清理。
- **角色各过各的。** 关于你的事实所有角色共用，你和某个角色之间的关系与经历只归那个角色。
- **每晚回想一次。** 夜里写日记，合并重复的记忆，找出前后矛盾的地方，改天问你。
- **能插话。** 打开 `web.async_replies` 后，你可以在它打字时继续说，它会停下没发完的话重新想。
- **分身会办事。** 你可以让它记提醒、看日历、每天发摘要。访客聊天有次数和额度限制。
- **访客可以给你写信。** 信在访客的浏览器里加密，只有你登记过的浏览器能打开。
- **也能接 QQ。** 自备一个 OneBot 11 服务，填地址就行。

## 怎么运作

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

两个 bot 各有自己的数据目录。用 Docker 部署时，分身的容器碰不到对内数据，只能只读共享画像。

| 目录 | 内容 |
| --- | --- |
| `app/inner` | 对内会话、提示词组装、聊天指令 |
| `app/memory` | 抽取、检索、衰减、记忆控制 |
| `app/reflection` | 夜间反思、共享画像 |
| `app/clone` | 分身、访客、提醒、日历 |
| `app/persona` | 角色卡、世界书、预设 |
| `app/web`、`web` | 网页服务和前端 |
| `evals` | 离线评测和 MemCtrl 适配 |

记忆用 SQLite 加 sqlite-vec，前端是原生 JavaScript，没有构建步骤。

## 记忆控制的评测

在 [MemCtrl](https://arxiv.org/abs/2612.16892) 的 40 个人设上，“别记、忘掉、先别用”三类指令的净得分平均 **50.8**。论文测的 8 个产品和框架里，最高的是 28.3。没有指令的 1,311 条消息里，误触发 0 次。

答题模型和论文不同，这个对比只能看大致位置。把完整对话直接交给模型的基线是 83.1，仍然高出不少。有指令时，普通信息的答对率会从 95% 降到 72%。完整表格、算法和复现方法在[评测说明](docs/benchmark.md)。

## 数据去了哪里

- 聊天记录、记忆、日记和角色卡都在 `data/` 和 `clone-data/`，已被 Git 忽略。
- 聊天内容和用到的记忆会发给 DeepSeek，要做向量的文本会发给硅基流动。默认没有别的对外请求，也没有统计上报。
- 归档会给手机号、身份证号、银行卡号和邮箱打码。发给模型的当轮原文不打码。
- “忘掉”会让 bot 不再使用这件事，本地的原始聊天记录还在。想彻底删除要自己删 `archive/raw/` 里的记录。

## 目前的限制

- 只适配了 DeepSeek 的接口和模型，提示词以中文为主。
- 一套部署服务一个人。
- 分身和访客的隔离靠代码和目录保证，它说出口的话仍由模型生成。请只放可以公开的资料。
- 角色还不会主动找你说话。

## 文档

- [自部署](docs/self-hosting.md)：Docker、原生运行、更新、备份、对外开放
- [使用](docs/usage.md)：角色卡、记忆、聊天指令、夜间反思、QQ
- [分身](docs/clone.md)：公开资料、访客、来信、提醒和日历
- [网页协议](docs/web-protocol.md)：HTTP 和 WebSocket 接口
- [评测说明](docs/benchmark.md)

## 开发

```sh
uv sync
uv run pytest -q
node --test tests/*.test.mjs
```

测试不联网，模型都用假的客户端。欢迎提 Issue 和 PR，示例和日志请用虚构内容。

## 参考过的工作

代码是独立实现的，下面这些项目和论文给了机制上的启发。

- 角色卡与世界书格式：[SillyTavern](https://github.com/SillyTavern/SillyTavern)
- 抽取、检索与衰减：[mem0](https://github.com/mem0ai/mem0)、[LivingMemory](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory)、[MaiBot](https://github.com/Mai-with-u/MaiBot)
- 反思与长期记忆：[Generative Agents](https://arxiv.org/abs/2304.03442)、[Letta](https://github.com/letta-ai/letta-code)、[dafeiyu](https://github.com/lazytsuki/dafeiyu)
- 插话与改口：[Duplex Cue](https://arxiv.org/abs/2609.13117)、[Stephanie2](https://aclanthology.org/2026.emnlp-main.501/)、[Inner Thoughts](https://arxiv.org/abs/2501.00383)、[X-Live](https://arxiv.org/abs/2612.14829)
- 记忆控制的评测：[MemCtrl](https://github.com/ethz-spylab/memctrl)

## 许可证

[MIT](LICENSE)

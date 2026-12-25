# 分身

访客聊天开放时，首页默认显示 Outside。点“和分身聊聊”进入 `#/talk`，无需密码。切到 Nearside 可以进入对内私聊。

在本机打开 `#/clone`、`#/login/clone` 或点访客页右上角的 **Admin**，默认直接进入分身私聊。只有本人能安排提醒、查看日程和收信。

从其他设备或公网访问前，先给分身[设置密码](self-hosting.md#设置密码)。把生成的 `WEB_PASSWORD_HASH` 写入 `clone-data/.env`，重启分身。反向代理要保留原始 `Host`。

打开 `#/clone` 时，如果未能取得本人会话，访客聊天开放就先进入访客页，关闭就进入登录页。点 **Admin** 可登录。没设密码又从其他设备访问时，点 **Admin** 会提示只能在本机打开。

暂时读不到配置时，浏览器若记得本站开放过访客聊天，仍会进入访客页，否则进入登录页。详见[首页和分身跳转规则](web-protocol.md#页面)。

## 启动和设定

```sh
docker compose run --rm app-clone setup --clone
docker compose --profile clone up -d
```

在本机打开 <http://127.0.0.1:8080/#/clone> 就能聊。原生部署见[自部署指南](self-hosting.md#开启分身)。以下设置都在 `clone-data/` 中，修改配置和角色卡后重启分身。

- `config.yaml` 中的 `owner.name` 是分身对你的称呼。访客提示也会用到它，建议使用昵称。
- `persona/clone_card.json` 是初始化时放入的示例分身卡。换卡时，把 V2 或 V3 的 JSON 或 PNG 文件放到 `persona/`，修改 `persona.card`。分身只使用一张卡，可以带内嵌世界书。卡名会显示给访客。卡片、世界书和示例对话都只放可以公开的内容。
- 首次运行 `setup --clone` 时，输入称呼和 DeepSeek API key。填写 key 后，程序将它写入 `.env` 的 `DEEPSEEK_CLONE_API_KEY`，并设置 `PA_LIVE_LLM=1`。访客聊天也会消耗模型额度。留空则设置 `PA_LIVE_LLM=0`，使用假回复。
- 本人私聊可读[共享画像](usage.md#共享画像和审核)。访客不能读取该文件、对内记忆库或本人的私聊记录。

## 公开资料

默认模式下，直接编辑 `clone-data/public/facts.md`，每行一件事。例如：

```text
我喜欢做手冲咖啡，最近在学画水彩。
我愿意交流开源项目，不接受商业代言。
```

保留文件开头的说明行即可，程序会跳过它。新消息会重新读取资料。修改文件不会清除现有对话历史。

还可以提供 `clone-data/public/bio.json`，例如 `{"name":"小舟","interests":["水彩","咖啡"]}`。分身先读取支持的简介字段，再读取 `facts.md`。两份合计默认最多 6000 字。不要放真实联系方式、精确住址或私人行程。

如果将 `web.async_replies` 改为 `true`，访客可以在分身回复时插话。此时只读取你手动准备的 `clone-data/public/approved-profile.md`，不会回退到前两份资料或共享画像。启用前先逐条核对这个文件。

## 访客聊天和限额

`setup --clone` 会打开访客聊天。要关闭，把 `visitors.enabled` 设为 `false`。不同浏览器会话的对话历史彼此独立。普通访客消息会进入模型请求，并保存在分身数据库和 `archive/visitors/` 中。摘要可能引用聊天片段。聊天不能保证本人看到或回复。

以下字段位于 `clone-data/config.yaml` 的 `visitors` 下。

| 字段 | 默认值 | 作用 |
| --- | ---: | --- |
| `max_messages` | 30 | 每个会话能发送的消息数 |
| `min_interval_seconds` | 3 | 同一会话两次发送的最短间隔 |
| `idle_timeout_seconds` | 86400 | 空闲多久后会话过期，单位为秒 |
| `daily_sessions_per_ip` | 10 | 每个来源地址每天可新建的会话数 |
| `daily_message_budget` | 300 | 所有访客每天共用的消息额度 |
| `max_message_chars` | 500 | 单条消息字数上限 |
| `max_concurrent_replies` | 2 | 同时处理的访客回复数 |
| `public_max_chars` | 6000 | 每次提供给模型的公开资料字数上限 |

每日额度按 `assistant.timezone` 的本地日期计算。服务接收消息后即扣额度，生成回复失败也会计入。使用反向代理时，请按[对外开放说明](self-hosting.md#通过-https-对外开放)配置来源地址。

## 访客来信

在自己的常用浏览器中进入分身私聊，打开“访客来信”，点“在此浏览器开通收信”。需要开启访客聊天，并通过 HTTPS 或本机安全上下文访问。开通后访客才能选择“写给本人”。

- 来信和普通聊天分开。浏览器加密后投递，信件正文不交给聊天模型或工具。
- 每个访客会话可投递一次，最多 500 字，也受单条消息上限限制。投递占用一条会话额度和一条每日额度。会话有效时可撤下服务器副本，撤下不退额度，也不能重投。
- 在开通收信的浏览器里读信。信件最多保留 7 天。删除和撤下无法收回已下载的副本或清理旧备份。
- 私钥只保存在当前浏览器。清除站点数据、换域名或丢失设备后，旧信可能无法再打开。换设备前先读完旧信，暂停接收并删除剩余信件，再在新浏览器开通。

## 人机验证

要用 Cloudflare Turnstile 限制批量创建会话，请为站点登记域名，例如 `example.com`。将 `visitors.turnstile.enabled` 改为 `true`，在 `visitors.turnstile.site_key` 填入站点公钥。把验证密钥写入 `clone-data/.env` 的 `TURNSTILE_SECRET_KEY`，重启分身。

只有新会话需要验证。已有有效会话可以继续使用。验证服务不可用时，新访客无法建立会话。

## 提醒、摘要和日历

真实模式下，在分身私聊里说“明天早上九点提醒我寄包裹”“每周一下午三点提醒我浇花”“列出我的提醒”。需要取消时，先查编号，再说“取消 3 号提醒”。取消重复提醒会结束整个系列。支持每天、周一至周五或每周重复。

时间以 `assistant.timezone` 为准，默认 `Asia/Shanghai`。提醒优先送到已连接的分身网页，否则尝试在线的 QQ。两个通道都离线时，恢复连接后默认补发 12 小时内的提醒。修改 `assistant.reminder_catchup_hours` 可调整时限。

摘要默认每天最早 06:00 在通道可用时发送，包含今日提醒、日程、错过的提醒和未汇报的访客活动。用 `assistant.summary_time` 改时间。没有内容时默认跳过，想收到问候可设置 `assistant.summary_greeting: true`。关闭摘要用 `assistant.summary_enabled: false`。

要读本地日历，先将文件放到 `clone-data/calendar/my.ics`，再修改分身配置：

```yaml
calendar:
  provider: ics_file
  ics_path: calendar/my.ics
```

重启后可以问“今天有哪些日程”。分身只读文件，不修改日历。标题、时间和地点会用于模型回复或摘要。更新日程时替换本地文件即可。

## 接入 QQ

为分身准备独立的 OneBot 11 正向 WebSocket 服务和机器人账号。将 `owner.qq_id` 填为本人 QQ 号，`onebot.qq_id` 填为分身账号，`onebot.url` 填服务地址。设置 `onebot.enabled: true`。在分身的 `.env` 配置 `ONEBOT_CLONE_ACCESS_TOKEN` 并重启。

分身会核对登录账号，只处理本人私聊。`contacts` 用于区分联系人身份，不能授予提醒或日历权限。访客请使用网页入口。

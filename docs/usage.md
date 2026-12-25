# 使用 Nearside

在本机打开 <http://127.0.0.1:8080/#/chat> 就能聊。发出一句后，角色会等 12 秒左右，看你还有没有要补充的，再一起回。想让它马上回，把 `data/config.yaml` 的 `web.merge_window.enabled` 改成 `false`。

下面的命令在仓库根目录执行。Docker 用户可把 `uv run python -m app` 换成 `docker compose run --rm app`。修改配置后重启对应服务。

## 角色卡、世界书和预设

初次启动使用望舒，ID 为 `wangshu`。在侧栏导入 V2 或 V3 的 JSON、PNG 卡，再点选角色。网页上传上限为 10 MiB。导入同名卡前先备份。

也可以用命令行。把自己的卡放在 `data/import/` 下，示例文件名为 `rain.png`。

```sh
uv run python -m app card-update data/import/rain.png --id rain
uv run python -m app card-list
uv run python -m app card-switch rain
```

Docker 中的源文件要用容器能访问的路径，例如 `docker compose run --rm app card-update /data/import/rain.png --id rain`。同一 ID 再次导入会更新卡片。新增卡不会替换已启用的角色。切换后网页标签页同步更新。

角色卡和反思文件由 `data/` 内的独立 Git 仓库管理。不要直接编辑 `persona/active`。要临时试用一张卡，可运行 `uv run python -m app chat --card data/import/rain.png --fake`。

- 卡片里的 `{{char}}` 和 `{{user}}` 分别代表角色名与 `owner.name`。
- 卡片内嵌的世界书会自动加载。额外的世界书放在 `data/persona/lorebook.json`。可通过 `conversation.lore_scan_depth` 和 `lore_budget_chars` 调整关键词扫描范围和注入字数。
- 要用聊天补全预设，将 JSON 放在 `data/persona/preset.json`，再把 `data/config.yaml` 中的 `persona.preset` 改成 `"persona/preset.json"`。设为 `null` 可关闭。外部世界书和预设对所有对内角色生效。
- 卡片、世界书和预设都可能向模型加入指令。导入前先检查内容。

## 记忆怎么工作

近期对话、长期记忆和角色日记分别保存。原始归档在 `data/archive/raw/`，记忆库在 `data/db/memory.sqlite`。通用事实可跨角色使用。只属于某个角色的记忆、日记和关系记录按卡隔离。

启用真实模型并配置硅基流动后，`serve` 在后台整理归档。默认每 10 次对话整理一次，空闲 180 分钟后也会处理不足一批的内容。可运行 `uv run python -m app memory-extract` 立即整理积压记录。

能放进上下文时，服务读取可见的记忆。超出预算时，按关键词、向量、重要性和记忆强度筛选。缺少嵌入密钥时仍能聊天和检索已有关键词，自动抽取和自然语言记忆控制不可用。

### 直接说出你的要求

| 想做什么 | 可以这样说 |
| --- | --- |
| 明确记住 | “请记住，我喝茶不加糖。” |
| 忘掉已有内容 | “忘掉我之前说过的搬家计划。” |
| 暂停使用 | “我换工作的事先别提，以后回答也先别用。” |
| 恢复使用 | “换工作的事现在可以再提了。” |
| 不记这次的内容 | “今天在试一家新咖啡店，这件事别记。” |

自然语言请求由模型判断。说清对象，留意处理结果。有歧义时按提示补充。想先核对候选，可以用下方斜杠指令。

**忘掉、暂停和别记的作用范围是记忆及其自动使用。** 原始聊天归档、已有 Git 历史和备份可能仍保留内容。当前消息会发给模型。归档对部分常见个人信息打码，不能覆盖所有敏感内容。

## 聊天指令

在对内私聊中单独发送一条指令。命令和参数之间留空格。

| 指令 | 用途 |
| --- | --- |
| `/帮助` | 查看可用指令 |
| `/角色` | 列出角色和当前选择 |
| `/切换 rain` | 用 ID 或卡名切换 |
| `/记住 我喝茶不加糖` | 立即写入记忆，需要嵌入服务 |
| `/忘掉 搬家计划` | 遗忘选中记忆，清理相关内容，无法用恢复指令找回 |
| `/删除 搬家计划` | 移到回收站，默认保留 30 天 |
| `/恢复 搬家计划` | 从回收站恢复记忆条目 |
| `/不对 我现在喝红茶` | 选旧记忆，用新内容纠正，需要嵌入服务 |
| `/你怎么看我` | 请当前角色谈谈对你的看法 |
| `/未完` | 查看当前角色等待下文的事 |
| `/放下 1` | 结束对应编号的事 |
| `/回滚` | 将当前角色的自我认识和关系退回最近一次相关反思前 |

看到候选列表后，请在同一通道、同一角色的下一条消息中回复编号。`确认` 选择第一条，`取消` 放弃。确认有效期为 10 分钟。

## 夜间反思

真实模式的 `serve` 默认按上海时间每天 03:30 划分一天。启动时检查最近已结束的一天。可在 `reflection.time` 和 `reflection.timezone` 调整时间与时区。

系统按角色写日记、更新自我认识和关系，处理记忆冲突，并在周日对应的反思中整理周摘要。文件位于 `data/memory/角色ID/`。手动运行 `uv run python -m app reflect` 可处理最近已结束的一天。补指定日期时加 `--date YYYY-MM-DD`，已经完成的日期会跳过。

## 共享画像和审核

夜间反思会从记忆提炼画像。完整记录保存在 `data/memory/shared/profile.json`。可分享部分写到同目录的 `profile.md`。隐私检查未通过的候选留在 `data/profile-pending/`。

Compose 默认将通过检查的内容发布到 `shared/profile.md`。分身仅在本人私聊中使用共享画像，访客资料需[另行填写](clone.md#公开资料)。**自动发布不等你手动审核。** 如果希望先自己看，在对内配置的 `profile` 下显式设置 `publish_path: null`。关闭发布后，已发布的文件仍在。要停止分身读取，在分身配置中设置 `shared_dir: null` 并重启。

原生部署默认不共享。想启用时，在启动两个服务的终端中分别运行 `export PA_SHARED_DIR="$PWD/shared"`。也可将 `profile.publish_path` 和分身的 `shared_dir` 分别设为共享文件和目录的绝对路径。显式配置优先。

```sh
uv run python -m app profile-build
uv run python -m app profile-review
```

用审核列表的条目键替换下方的 `KEY`。删除和改写任选其一。

```sh
uv run python -m app profile-review set KEY --remove
uv run python -m app profile-review set KEY --text "喜欢徒步"
```

覆盖规则在下次生成时生效。再运行 `profile-build` 和 `profile-review` 核对结果。确认后运行 `uv run python -m app profile-review done` 记下审核基线。

## 邮件告警

在 `data/config.yaml` 设置 `alerts.smtp.host`、`sender`、`recipients`。发件邮箱也用作登录名。收件人是列表，例如 `["me@example.com"]`。加密方式 `ssl` 默认端口 465，`starttls` 默认 587。

把授权码写到 `data/.env` 的 `SMTP_PASSWORD`。运行 `uv run python -m app alert-test` 发送测试邮件。重启后，服务可报告持续抽取失败。开启 QQ 后还会报告掉线、连接中断和私聊发送失败。告警日志在 `data/alerts.log`。

## 接入 QQ

自行准备支持 OneBot 11 正向 WebSocket 的服务，先登录机器人账号。Nearside 主动连接该服务。

1. 在 `data/config.yaml` 将 `owner.qq_id` 改为你本人的 QQ 号，保留引号。
2. 将 `onebot.enabled` 改为 `true`。在 `onebot.url` 填写从应用可达的地址，例如 `wss://example.com/onebot`。容器中的 `127.0.0.1` 指向容器自身。
3. 在 `data/.env` 设置 `ONEBOT_ACCESS_TOKEN`。重启对内服务，用本人账号私聊机器人。网页和 QQ 可以同时开启。
4. 服务若不支持 `get_friend_msg_history`，可将 `catchup.enabled` 改为 `false`，关闭断线补取。

分身需要独立的机器人账号。设置方法见[分身说明](clone.md#接入-qq)。

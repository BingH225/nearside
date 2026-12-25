# Nearside 网页协议

## 页面

对内和分身分别设置密码。默认免密，本机打开私聊或登录页都会直接进入对应私聊，聊天页隐藏“退出”。用其他主机名访问时，登录页只显示“还没有设置网页密码，只能在本机打开”，隐藏密码框和“进入”按钮。

| 路由 | 说明 |
| --- | --- |
| `#/` | 首页，根据访客配置显示入口 |
| `#/talk` | 分身访客聊天，右上角 Admin 指向 `#/login/clone` |
| `#/login` | 对内登录，成功后进入 `#/chat` |
| `#/chat` | 对内私聊，未取得会话时转到 `#/login` |
| `#/login/clone` | 本人登录分身，有会话后进入 `#/clone` |
| `#/clone` | 有会话时进入分身私聊，未取得会话时按下表跳转 |

前端是纯静态文件（无构建步骤），由后端在同一域名下提供；也可以 `?mock=1` 不连后端，用内置的假数据预览。

首页和未取得本人会话的 `#/clone` 都会读取 `GET /clone/api/visitor/config`。浏览器在 `localStorage` 中记录本站曾返回 `enabled: true`，收到 `enabled: false` 或 HTTP 404 时清除记录。

| 访客配置 | 首页 | 未取得本人会话时打开 `#/clone` |
| --- | --- | --- |
| `enabled: true` | 默认显示 Outside 的“和分身聊聊”，可切换到 Nearside 私聊 | `#/talk` |
| `enabled: false` 或 404 | 只显示“进入私聊” | `#/login/clone` |
| 其他读取失败（如 502），无记录 | 只显示“进入私聊”，不重试 | `#/login/clone` |
| 其他读取失败，有记录 | Outside 显示“分身暂时连不上，正在重试…” | `#/talk` |

重试期间，首页每 5 秒读取一次配置，保留用户选择的 Outside 或 Nearside。读取成功、收到 404 或离开首页时停止重试。

进入 `#/login/clone` 时，如果 `GET /clone/api/me` 因网络错误或非 401 的错误响应失败（例如原生部署的 404 或 Docker 网关的 502），登录页显示“连不上分身。还没开启的话，步骤见 docs/clone.md”，并隐藏密码框和“进入”按钮。401 仍按原有登录规则处理。通过 `#/clone` 进入时，先按上表判断是否转到 `#/talk`。

打开 `#/talk` 后，页面先检查配置和现有访客 Cookie。已有会话直接加载历史。需要新会话且启用了 Turnstile 时，页面才加载验证脚本并用站点公钥显示组件。未启用访客聊天时，页面提示“访客聊天暂未开放”。

访客页显示剩余条数，按配置限制输入的字符数，同步模式在请求期间显示“等待回复”，异步模式只在服务端返回 `typing` 时显示。会话失效时重新建立会话并重试一次。网络重试沿用同一条消息的 `client_id`，发送太快时显示倒计时，消息额度用完时禁用输入。回复生成失败时提示并刷新历史。

用 `/?mock=1#/talk` 离线预览。模拟会话关闭 Turnstile，发两条消息即可用完额度。也可以用 `/?mock=1&mock_visitor=exhausted#/talk` 直接查看额度用完的页面，或用 `/?mock=1&mock_visitor=disabled#/talk` 查看未开放的页面。

## HTTP 接口

对内接口都在 `/api/` 下，返回 JSON，出错时返回 `{"error": {"code": "...", "message": "..."}}`。

| 方法 | 路径 | 请求 | 响应 |
| --- | --- | --- | --- |
| POST | `/api/login` | `{"password": "..."}` | 200 `{"user": {"name": "小舟"}, "password": true}`，并设置会话 Cookie。401 密码错误或未设置密码，429 尝试过多 |
| POST | `/api/logout` | 无 | 204，清除 Cookie |
| GET | `/api/me` | 无 | 200 `{"user": {"name": "小舟"}, "password": false}`，无法取得会话时返回 401 |
| POST | `/api/cards` | `multipart/form-data`，一个名为 `card` 的 V2/V3 `.json` 或 `.png` 文件，最大 10 MB | 200 `{"card": {"id": "...", "name": "..."}, "created": true, "cards": [{"id": "...", "name": "..."}]}`；400 卡或上传格式无效；401 未登录；409 临时角色卡或单卡配置（`card_switch_unavailable`）；413 文件过大 |

- `/api/me` 和 `/api/login` 成功时，顶层 `password` 表示是否设置了密码。两种模式都需要 `WEB_SESSION_SECRET`，`setup` 会自动生成。
- `WEB_PASSWORD_HASH` 为空时，`GET /api/me` 只接受 `localhost`、`127.0.0.1` 和 `[::1]`，可带端口。有效会话直接复用，否则签发会话 Cookie。反向代理要保留原始 `Host`。
- 免密时，其他 `Host` 的 `GET /api/me` 和所有 `POST /api/login` 都返回 401，错误码为 `password_required`，消息为“还没有设置网页密码，只能在本机打开”。不签发 Cookie。
- 设了密码时，`GET /api/me` 缺少有效会话会返回 401 `unauthorized`。5 分钟内密码错误 5 次后暂时限制登录。
- 会话有效期为 7 天，服务重启后失效。私聊 WebSocket 收到 4401 或私聊接口返回 401 时，免密模式自动重新请求 `/api/me` 并重连，设了密码时回到对应登录页。
- 会话 Cookie 带 `HttpOnly`、`SameSite=Strict`、`Path=/`。`web.secure_cookie` 决定是否带 `Secure`。
- `/api/cards` 使用同一会话 Cookie 和 Origin 校验。同名卡更新时 `created` 为 `false`，新增时为 `true`。导入保持当前启用卡，成功后给所有已连接的对内网页广播 `cards`。

## 本人选记忆试答

有检索库时，对内 `ready` 多一个 `can_recall: true`。本人同源 `POST /api/recall` 沿用 8 KiB 上限、独立请求锁和角色复查。响应不缓存。查找和试答只接受以下两种结构。

```json
{"card_id":"alpha","query":"餐厅"}
{"card_id":"alpha","question":"帮朋友挑哪家？","use":[{"query":"餐厅","key":"0123456789abcdef0123456789abcdef"}]}
```

查找返回 `{"items":[{"key":"…","text":"…"}]}`。关键词不超过 160 字。FTS5 先取前 32 条，沿用当前卡的作用范围、置信度和活跃状态，排除金丝雀、已撤回来源、未生效、已失效、强度低于休眠阈值和无法完整展示的记录。最多显示 4 条不同正文，每条上限为配置的单条预算和 480 字中较小者。可多次查找。

试答返回 `{"say":"…"}`。问题最多 640 字，选择 0–3 条。每条携带查找时的关键词和内容版本。服务端重新搜索，在模型调用前后核实版本、完整正文和可见性。结果失效或总预算不足报 409。不会把检索词当作额外提示，也不接受客户端提交的记忆正文。撤回只能阻止之后的使用或显示，已发给模型的内容无法收回。

## WebSocket `/api/ws`

启用 `web.async_replies` 时，对内普通消息及登录后的分身消息在存档后就会确认。输入新消息可暂停未发部分，后台结果也能触发重拟。只在有草稿等待发出时显示 `typing`。切卡撤销未发内容，旧角色已经发出的消息保留在原角色的历史中。下文的固定合并窗口和单次重写仅适用于未开启异步回复的对内服务。

取得会话后建立同源连接，自动带 Cookie。会话无效时服务端以 4401 关闭。所有帧是 JSON 对象，用 `type` 区分。

### 服务端 → 前端

| type | 字段 | 说明 |
| --- | --- | --- |
| `ready` | `user {name}`、`cards [{id, name, subtitle?, avatar?}]`、`active_card`、`bot_online` | 连上后第一帧 |
| `cards` | `cards [{id, name}]` | 导入成功后的完整角色卡列表，前端据此重绘列表 |
| `history` | `card_id`、`messages [Message]`、`has_more` | 回应 `history` 请求；按时间升序 |
| `message` | `Message` | 新消息（含 bot 回复，也回显本人发的消息） |
| `ack` | `client_id`、`id`、`ts` | 本人发的消息已落库 |
| `typing` | `card_id`、`on` | bot 正在“输入” |
| `card_switched` | `active_card` | 切卡成功（所有标签页同步） |
| `status` | `bot_online` | 服务状态变化 |
| `error` | `code`、`message`、`client_id?` | 出错，带 `client_id` 时表示那条消息发送失败 |

`Message`：`{id, card_id, role: "user" | "bot", text, ts}`，`ts` 是 Unix 秒。一条 bot 回复可以拆成多条 `message` 依次发来，中间穿插 `typing`。

### 前端 → 服务端

| type | 字段 | 说明 |
| --- | --- | --- |
| `send` | `client_id`、`text` | 发消息给当前卡；`client_id` 是前端生成的 UUID，用来对应 `ack` / `error` |
| `history` | `card_id`、`before?`（消息 id） | 拉历史，默认最近 50 条 |
| `switch_card` | `card_id` | 切换启用的卡（等同 `card-switch` 命令） |
| `ping` | 无 | 心跳，服务端回 `{"type": "pong"}` |

### 行为约定

- 断线后前端自动重连（指数退避，封顶 30 秒），重连后服务端重新发 `ready`，前端补拉当前卡的历史。
- 对内网页以服务端收到消息的时间合并同卡连发。默认每条消息到达后等 12 秒，整批从首条到达起最多攒 30 秒。原消息逐条归档和确认，`ack` 通常在窗口结束、开始处理时到达。`typing` 在开始生成回复后出现。初稿发出前，如果在整批上限内已收到同卡的普通补充消息，服务会合并后重新生成一次。
- 新客户端只需发送 `send` 帧。对内服务忽略 `composing` 帧。
- 已知命令和有效的确认回答跳过合并等待。服务正常关闭时会立即提交正在等待合并的批次。前端重连后会以原 `client_id` 重发当前卡未确认的消息。
- 网页通道的消息进统一消息格式时：`platform = "web"`，`sender_id` 为 owner 的 ID，鉴权等同 QQ 私聊里的 owner；归档、抽取、检索、补回、告警都复用现有逻辑。
- 网页上的消息内容不写进服务端日志。

## 分身入口

分身的提醒和晨间摘要走网页上的分身私聊入口，和对内 bot 并列。

- 私聊侧栏的“分身”指向 `#/clone`，按[页面路由表](#页面)跳转。访客页的 Admin 直接打开本人入口，本机免密时进入私聊。
- 会话和聊天协议使用 `/clone/api/` 前缀（`/clone/api/login`、`/clone/api/me`、`/clone/api/ws` 等）。角色卡导入仅用于对内网页。
- 网关（只绑宿主机 127.0.0.1）把 `/clone/api/*` 去掉 `/clone` 前缀转给分身容器（Compose 内网 `app-clone:8081`），其余请求转给对内 app（`app:8080`）。分身容器不发布端口，也不提供静态文件。
- 分身独立配置可选密码和必填的会话密钥，Cookie `Path=/clone/`；`cards` 只有分身一张卡，`switch_card` 回 `error`；提醒和晨间摘要作为 bot 的 `message` 推给在线连接，已发送的通知可通过 `history` 补取。
- 两个容器各自挂载数据目录，分身只读共享目录。

### 拟稿与分身盲测

`POST /clone/api/draft` 只给分身本人。请求 `{"scene":"来信可空","intent":"本人想表达的意思"}`，去首尾空白后分别限 0–600 字和 1–300 字。返回 `{"replies":[... ]}`，四条互不相同、每条 1–300 字。一次请求只生成一组，不提供工具，不与盲测并发。仅选择或复制不会更新偏好。

选择「选中词换代号」后，浏览器先替换两个字段中逐字匹配的词，仍只发上述两个字段。词表仅在本次对话框内存中，最多 4 项，每项 1 至 60 个 UTF-16 单元，原文含保留括号、替换后仍有同样的字串或超限时不发。未选词时接口保持原样。直接调用 API 不提供这项保护。填回要求定稿和遮词后的 `intent` 有相同的非空代号序列。只按本人点击在定稿里填回，未填的保留括号阻止按钮复制。这一组不提交写法差值。还原不能保证词义正确，同音、另一种写法及可推断线索不在字面检查内。

`GET /clone/api/writing-style` 返回本人私下拟稿的 `revision`、`count` 和各维总权重 `weights`。用 `POST` 提交 `{"revision":0,"delta":[0,0.5,0,0,0,0,0,0,0]}` 记录一次选择。只允许九维、非零、二范数不大于 1 的有限数值，`delta: null` 清空。服务端最多保留三组，返回与 GET 相同的结构。版本过期返回 409。浏览器本地计算差值和排序。统计量反映写作习惯，按私人数据管理。

`POST /clone/api/rehearse` 使用分身本人的登录会话。传 `{"scene":"新来信"}` 返回 `{"replies":["独立作答"]}`。对照题可增加 `"example":{"scene":"上一题来信","reply":"本人上一题的回答"}`，结果按独立作答、参考示范的顺序返回，页面随机盲排。各文本去首尾空白后限 1–600 字，忽略标点、空白、大小写与全半角后相同的题目不接受。不传本题答案。

每个服务进程同时运行一组，忙时返回 429。无效请求返回 400，未授权或生成期间会话撤销返回 401，任一路失败、返回工具或空内容时整组返回 502。响应不缓存。页面离开分身或关窗时清空试答，不持久化选择。

## 访客聊天

默认同步回复使用 `clone-data/public/bio.json` 和 `clone-data/public/facts.md`。当 `config` 返回 `async_replies: true` 时，改用以下流程。

- `POST /messages` 收到消息后返回 `{client_id, remaining, pending, typing, failed}`，允许在符合发送间隔时插话。重试原 ID 不额外扣减额度。
- `GET /history` 在历史和余额之外返回同样的三个状态。仅在 `pending` 为真时继续轮询。每条气泡单独进入历史，`typing` 只表示正在模拟输入，`failed` 表示本次生成失败。安静等待可以结束轮询且不新增气泡。
- 访客可用资料限定为分身服务的 `public/approved-profile.md` 审定快照和当前访客会话。快照需要单独维护。

对外使用同源 HTTP + JSON，浏览器前缀为 `/clone/api/visitor/`。分身直连 8081 时，路径去掉开头的 `/clone`。响应带 `Cache-Control: no-store`。错误沿用 `{"error":{"code":"...","message":"..."}}`。

| 方法 | 对外路径 | 请求 | 200 响应 |
| --- | --- | --- | --- |
| GET | `/clone/api/visitor/config` | 无需 Cookie | `{enabled, display_name, turnstile: {enabled, site_key}, max_message_chars, max_messages}`。Turnstile 关闭时 `site_key` 为空字符串。 |
| POST | `/clone/api/visitor/session` | JSON `{}` 或 `{"token":"..."}`，可携带现有访客 Cookie | `{visitor_id, remaining}`，设置或刷新访客 Cookie。现有会话有效时直接恢复。 |
| GET | `/clone/api/visitor/history` | 访客 Cookie | `{messages: [VisitorMessage], remaining}`，从早到晚。生成中或失败的消息可能只有访客侧。 |
| POST | `/clone/api/visitor/messages` | 访客 Cookie，JSON `{client_id, text}` | `{client_id, reply: VisitorMessage, remaining}`。等待生成后返回，`reply.role` 为 `"bot"`。 |

- `VisitorMessage` 为 `{id, role: "user" | "bot", text, ts, client_id?}`。ID 在会话内唯一，`ts` 是 Unix 秒，`client_id` 只在访客发出的消息上出现。历史和回复会对邮箱等常见个人信息打码。
- 前端为每条新消息生成一个 `client_id`（推荐 UUID，支持 1–128 个 ASCII 字母、数字、点、下划线和短横线）。网络重试沿用原 ID，同一会话的成功重试返回原回复和当前剩余量。不同会话独立去重。服务端先去掉消息中的控制字符和首尾空白，再按 Unicode 字符数检查长度。已接收的消息占用额度，包含回复生成失败的消息。
- 会话 Cookie 名为 `pa_clone_visitor_session`，`Path=/clone/api/visitor/`、`HttpOnly`、`SameSite=Strict`，`Secure` 沿用分身网页配置。成功操作刷新空闲有效期。浏览器由同源请求自动携带 Cookie。访客和 owner 各自使用独立的会话。
- 先读 `config`，仅在 `enabled` 为真时显示聊天入口。调用 `session` 并携带已有 Cookie，服务端会优先恢复。Turnstile 开启且需要创建会话时，用 `turnstile.site_key` 渲染组件，把本次组件返回的 token 放进 `session` 的 JSON 请求。收到 `turnstile_failed` 后刷新组件并取新 token。Turnstile 关闭时直接发 `{}`。收到 `no_session` 或 `session_expired` 时回到创建或恢复流程。 [Cloudflare Turnstile 服务端校验](https://developers.cloudflare.com/turnstile/get-started/server-side-validation/)

| HTTP | `error.code` | 含义 |
| --- | --- | --- |
| 400 | `invalid_message` | 消息 JSON、`client_id` 或清理后的正文不合法 |
| 401 | `no_session` | 缺少可识别的访客 Cookie |
| 401 | `session_expired` | 服务端记录的访客会话空闲过期。Cookie 已从浏览器过期清除时返回 `no_session`。 |
| 403 | `turnstile_failed` | 创建会话所需的 token 缺失、无效、已使用或校验服务不可用 |
| 403 | `forbidden_origin` | Origin 与当前站点不匹配 |
| 429 | `rate_limited` | 发送间隔过短，`error.retry_after` 和 `Retry-After` 响应头为向上取整的重试秒数 |
| 429 | `session_limit` | 本会话消息额度已用完 |
| 429 | `ip_session_limit` | 本来源当天创建的会话数已达上限 |
| 429 | `daily_budget_exhausted` | 当天全局访客消息额度已用完，按分身时区次日恢复 |
| 502 | `reply_failed` | 消息已接收，这条消息没有可重放的回复。可刷新历史查看已接收的消息。 |
| 503 | `busy` | 本会话正在生成回复，或访客回复并发已满，可稍后重试 |
| 503 | `visitors_disabled` | 访客聊天未开放，`config` 仍可读取 |

## 访客来信

仅在访客服务可用时，本人的 `user.visitor_letters` 为真。收到此字段只开放本人侧设置。首次启用需要本人在安全上下文中主动登记。未登记时访客页面不显示入口。已启用站点的本人 WebSocket 在 `ready` 带 `letter_count`，投递、撤下、删除后以 `{type:"letters", count}` 更新当前数量。没有正文、信封和访客标识。数量包含读过但没删的来信，打开列表会重新核对有效期。

| 接口 | 凭据和输入 | 行为 |
| --- | --- | --- |
| `POST /clone/api/visitor/session` | 沿用会话接口 | 可选 `letter` 字段。开放时为 `{state:"open", n}`。已用过的会话只给 `submitted` 或 `withdrawn` 状态，无法据此判断本人是否查看或删除。 |
| `POST /clone/api/visitor/letter` | 有效访客会话与 `{visitor_id, envelope}` 或 `{visitor_id, withdraw:true}` | 会话需与请求相符。占一条现有会话和每日配额，受最小间隔约束，完全相同的在存信封重试不重复计费。撤下不退额度，不能改投。 |
| `GET /clone/api/letters` | 本人分身登录 | 返回登记公钥模数、是否接收、数量及每封的编号和投递时间。清单不含信封。 |
| `POST /clone/api/letters` | 本人分身登录，单一操作 | `{enable:n}` 在此设备开通，`{pause:n}` 停收，`{remove:id}` 删除，均返回更新后的清单。换设备须先停收且无在存信件。`{read:id}` 仅返回该封信封，已撤下、失效或已删除返回 410。 |

密钥由浏览器生成，私钥为不可导出的 CryptoKey，保存在开通浏览器的 IndexedDB。开通时网页会申请持久存储，浏览器不同意时仍可开通，并提示密钥可能被清除。密钥丢失后旧信无法再打开，与换设备一样，须先停收并删除旧信，再重新开通。信封是 [JWE](https://www.rfc-editor.org/rfc/rfc7516.html#section-7.1) 的固定子集，接收者使用 [JWK 指纹](https://www.rfc-editor.org/rfc/rfc7638.html)。服务器只校验头部、接收者、编码与固定长度，无法检验内文或保证任何人一定看到。访客写信独立于聊天输入框，网页限制为 `min(max_message_chars, 500)` 个码点。接收端仅呈现文本，不把内文送入模型或工具。

七天后不能再取信。在线服务约每小时清空到期信封，打开收件列表也触发清理。撤下与删除只清除当前库的信封，保留限额和投递记录，不能清理历史备份、已下载的内容或设备副本。浏览器和提供脚本、公钥的站点需要可信。它没有验证发信人身份，无法抵御被替换的站点脚本、同源脚本或已被控制的设备，也不提供匿名网络传输。

# 自部署 Nearside

以下命令都在仓库根目录运行。一套部署供一个人使用。先在本机试好，再决定是否对外开放。

## 准备

- Docker 部署需要 Docker Engine 28+ 和 Docker Compose 2.33.1+。用 `docker compose version` 查看版本。
- 原生部署需要 Python 3.12、uv 和 Git。使用 Linux、macOS 或 Windows 上的 WSL。原生部署两个网页服务时，还需要同源反向代理。
- 真实聊天需要 DeepSeek API key。自动整理长期记忆还需要硅基流动 API key。模型和嵌入服务按实际请求计费。

只想看界面，可在原生环境运行 `uv run python -m app demo --open`。演示使用预设回复，关闭进程会清理临时数据。

## Docker 部署

仓库带有 `data/`、`clone-data/` 和 `shared/` 三个挂载目录。容器默认用 UID 和 GID 1000 写入。在 Linux 上先运行 `id -u` 和 `id -g`。如果不同，在根目录新建 `.env`，按 `.env.example` 设置 `PA_UID` 和 `PA_GID`。不要用 root 运行初始化命令。

```sh
docker compose run --rm app setup
docker compose up -d
docker compose ps
```

按提示输入称呼和两项 key。输入 key 时不显示内容。在本机打开 <http://127.0.0.1:8080/#/chat> 就能聊，默认不设密码。

默认部署只启动对内服务和网关。此时网关对 `/clone/api/visitor/config` 返回 502。首次访问时首页只显示“进入私聊”，不会反复请求分身。

- `data/config.yaml` 保存设置。`data/.env` 保存密钥、密码哈希和会话密钥，权限为 600。根目录的 `.env` 只用于 Compose。
- 留空 DeepSeek key 时，服务以假回复启动。之后在 `data/.env` 填入 `DEEPSEEK_INNER_API_KEY`，将 `PA_LIVE_LLM` 改为 `1`。硅基流动的字段是 `SILICONFLOW_API_KEY`。
- 修改配置后运行 `docker compose restart app`。修改根目录的 Compose 选项后运行 `docker compose up -d`。自定义端口用 `PA_WEB_PORT`。
- 重跑 `setup` 会保留已有配置、凭据和角色卡。可选密钥字段见 `data.env.example`。

网关仅发布到宿主机回环地址。两个应用不共享网络。网关在独立的入口网络监听，分别向两个应用转发请求。分身没有挂载对内数据目录，只能读取共享目录。

## 原生部署

```sh
uv sync --locked
uv run python -m app setup
uv run python -m app serve
```

在本机打开 <http://127.0.0.1:8080/#/chat> 就能聊。按 Ctrl+C 停止。修改配置后重新启动。想在终端试聊，可运行 `uv run python -m app chat --fake`，聊天会写入数据目录。

自定义目录时，在 `setup`、`serve` 及后续管理命令后都加上相同的 `--data-dir`。两个服务的数据目录要彼此独立。

## 开启分身

分身初始化后会开放访客聊天。请先检查[分身的公开资料和限额](clone.md)。

首次运行 `setup --clone` 时，按提示输入称呼和 DeepSeek API key。程序将 key 写入 `clone-data/.env` 的 `DEEPSEEK_CLONE_API_KEY`，并设置 `PA_LIVE_LLM=1`。留空时使用假回复，`PA_LIVE_LLM=0`。之后也可以在该文件中填入 key，把 `PA_LIVE_LLM` 改为 `1` 并重启分身。

**Docker**

```sh
docker compose run --rm app-clone setup --clone
docker compose --profile clone up -d
```

**原生**

```sh
uv run python -m app setup --clone
uv run python -m app clone serve
```

分身在本机 8081 端口提供 API。网页由对内服务提供。为了让浏览器通过同一地址访问两者，把 `data/config.yaml` 中的 `web.port` 改为 `8082`，重启对内服务。另开终端，用 Caddy 运行下面的本地配置。保存为 `Caddyfile.local`，运行 `caddy run --config Caddyfile.local --adapter caddyfile`。

```caddyfile
http://127.0.0.1:8080 {
    bind 127.0.0.1
    handle_path /clone/* {
        reverse_proxy 127.0.0.1:8081
    }
    handle {
        reverse_proxy 127.0.0.1:8082
    }
}
```

在本机打开 <http://127.0.0.1:8080/#/clone> 就能和分身私聊。访客聊天开放时，首页默认显示 Outside，点“和分身聊聊”进入访客页 `#/talk`。点右上角的 **Admin** 可回到本人私聊。

分身设了密码且还没登录时，打开 `#/clone` 会先进入开放的访客页。点 **Admin** 或打开 `#/login/clone` 登录。没设密码时，从其他设备打开也会先进入访客页，点 **Admin** 才会看到只能在本机打开的提示。

暂时连不上分身时，只有记得本站开放过访客聊天的浏览器才会在首页 Outside 提示“分身暂时连不上，正在重试…”，每 5 秒重试一次。等待时可以切到 Nearside 进入对内私聊。配置显示访客聊天已关闭或接口返回 404 时，浏览器会清除记录，首页只显示私聊，未登录时打开 `#/clone` 会转到分身登录页。

## 设置密码

从其他设备或公网访问前，先给每个要开放的服务设置强密码。默认免密时，只有用 `localhost`、`127.0.0.1` 或 `[::1]` 打开网页才能进入本人私聊。客户端可以自行指定 `Host`，免密时请保持端口只在本机监听。

Docker 用第一条命令，原生部署用第二条。按提示输入两遍密码，生成哈希。

```sh
docker compose run --rm app web-passwd
uv run python -m app web-passwd
```

用输出的整行替换 `data/.env` 中的 `WEB_PASSWORD_HASH=`。分身单独生成，写入 `clone-data/.env`。保留 `setup` 自动生成的 `WEB_SESSION_SECRET`。不要把输出贴到聊天或工单里。

重启对应服务后生效，旧会话随即失效。Docker 用 `docker compose restart app` 或 `docker compose restart app-clone`。改密码时重复以上操作。要恢复免密，先关闭外部访问，再把这一行改回 `WEB_PASSWORD_HASH=` 并重启。

## 备份与恢复

1. Docker 运行 `docker compose --profile clone down`。原生部署停止两个进程。
2. 备份整个数据目录，包含隐藏文件、数据 Git 仓库和数据库。下面的命令会在仓库外生成带时间戳的文件。

   ```sh
   (umask 077 && tar -czf "../nearside-$(date +%Y%m%d-%H%M%S).tar.gz" data clone-data shared)
   ```

3. 备份含聊天记录和密钥。请加密保管。单独记下当前代码版本和 Compose 选项。访客来信的解密密钥保存在原浏览器，服务器备份不含它。
4. 恢复时先停止服务，移走现有数据目录。从同一版本的仓库根目录运行 `tar -xzf ../备份文件名.tar.gz`。核对目录所有者、写入权限和密钥文件权限，再启动服务。

## 更新版本

先备份。运行 `git pull --ff-only`，对照配置样例检查新增字段。已有配置不会被初始化命令更新。

- Docker 运行 `docker compose up -d --build`。已启用分身时用 `docker compose --profile clone up -d --build`。
- 原生运行 `uv sync --locked`，然后重新启动各服务。

## 通过 HTTPS 对外开放

1. 先给对内和已启用的分身分别[设置密码](#设置密码)，重启后确认私聊需要登录。检查所有对外资料。
2. 将反向代理或隧道的 HTTPS 入口接到 `http://127.0.0.1:8080`。例如将 `https://example.com` 的所有路径转发给本机网关。保持应用端口仅本机可访问。
3. 反向代理必须保留原始 `Host` 和 `Origin`，不能把 `Host` 改成本机地址。开启 WebSocket 升级。由受信任的外层代理设置 `X-Forwarded-Proto: https`。清除客户端传来的 `CF-Connecting-IP`，由代理用实际客户端 IP 填写。否则访客限额可能按代理地址合并，或被伪造请求头绕过。
4. Compose 网关会核对 HTTPS 来源并转换为后端 HTTP 来源。原生部署需要让代理做同样的校验。可以用下方配置替换本地 Caddy 配置。仅启用对内服务时也将其端口改为 8082，去掉分身的转发段。
5. 将 `data/config.yaml` 和已启用的 `clone-data/config.yaml` 中的 `web.secure_cookie` 都设为 `true`，重启服务。从 HTTPS 地址重新登录，试发一条消息。

```caddyfile
http://:8080 {
    bind 127.0.0.1
    @foreign expression `{http.request.header.Origin} != "" && {http.request.header.Origin} != "https://example.com"`
    @same header Origin https://example.com
    route {
        respond @foreign 403
        request_header @same Origin http://example.com
        handle_path /clone/* {
            reverse_proxy 127.0.0.1:8081
        }
        handle {
            reverse_proxy 127.0.0.1:8082
        }
    }
}
```

将示例中的域名换成自己的域名。开启访客功能前建议配置[人机验证](clone.md#人机验证)。

## 网络慢时换源

在根目录 `.env` 设置 `DEBIAN_MIRROR` 和 `PYPI_MIRROR`。前者填写 Debian 镜像站根地址，后者填写 Python 包索引的完整地址，通常以 `/simple` 结尾。只使用可信镜像。运行 `docker compose build` 后重新启动。这两个选项不改变容器镜像的下载来源。

原生部署可从锁文件导出依赖再换源。将示例地址换成可信索引。安装后直接用虚拟环境里的 Python 启动。

```sh
uv venv --python 3.12
uv export --locked --no-dev --no-emit-project | uv pip sync --require-hashes --default-index https://example.com/simple -
.venv/bin/python -m app setup
.venv/bin/python -m app serve
```

## 常见问题

| 现象 | 检查方法 |
| --- | --- |
| 数据目录无法写入 | 对照 `id -u`、`id -g` 与挂载目录所有者。改完 Compose 选项后重新创建容器。 |
| 首页打不开 | 查看 `docker compose ps` 和 `docker compose logs --tail 80 app web-gateway`。确认端口没有被其他程序占用。 |
| 登录后又回登录页 | 检查 HTTP 与 `secure_cookie` 是否匹配。HTTPS 反代还要检查 Host、Origin 和 WebSocket。 |
| 回复总以“假回复”开头 | 检查对应服务的模型密钥和 `PA_LIVE_LLM`，然后重启。 |
| 能聊天，记忆没有更新 | 检查硅基流动密钥，确认运行的是 `serve`，再看抽取日志。 |
| 看不到访客入口 | 检查分身是否运行、`visitors.enabled` 是否开启，以及 `/clone/api/visitor/config` 是否能返回 JSON。 |

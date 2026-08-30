# MediaSync

MediaSync 的 SyncCore 接收 Plex webhook，通过必需的 TMDB 元数据 API 统一编号和剧集状态，
再将标准化请求分发给本地标注插件。仓库内置 Bangumi、NeoDB 与 TMDB 账号插件。

- 电影收到 `media.scrobble`：标记为 `complete`（看过）。
- 剧集收到 `media.scrobble`：查询 TMDB；非最后一集为 `progress`（在看），最后一集为
  `complete`（看过）。
- 电影、整部剧、单季或单集收到 `media.rate`：以 `status=null` 按原始评分层级分发，
  由模块决定是否以及如何处理。
- `media.play`、暂停等事件只写日志，不修改 NeoDB。
- NeoDB 电影按作品、电视剧按季更新；整剧状态/评分和单集评分会忽略。状态只能按
  “未标记 → 想看 → 在看 → 看过”升级，绝不降级；新评分可覆盖旧评分。

## Docker 启动

```bash
cp .env.example .env
# 编辑 .env，至少设置 ADMIN_PASSWORD 和 SESSION_SECRET
docker compose up -d --build
```

`compose.yaml` 会把宿主机 `./plugins` 映射到容器 `/plugins`。每个插件使用独立目录，入口
为 `plugins/<plugin_id>/plugin.py`，配置文件和插件自己的运行数据也放在该目录。新增或替换
插件后，刷新后台即可发现；重启容器也会加载最新版本，无需重新构建镜像。插件是与主进程
同权限运行的受信任代码，请勿安装来源不明的文件。

默认端口：

- `8080`：webhook，路径 `/webhooks/plex`
- `8081`：管理后台，访问 `http://服务器地址:8081`

如设置了 `WEBHOOK_SECRET=abc`，Plex 中填写：

```text
http://服务器地址:8080/webhooks/plex?secret=abc
```

首次进入后台必须填写 TMDB API Read Access Token。它属于 SyncCore，负责元数据查询，不
等于 TMDB 标注插件的用户登录。随后可在动态插件区域配置或登录账号，并用各模块右上角的
开关决定 SyncCore 是否向它分发信息。验证和保存配置不会自动启用模块。

NeoDB 插件中填写已有 OAuth 应用的 Client ID 与 Client Secret，保存后写入
`plugins/neodb/app_credentials.json`，随后即可点击“登录 NeoDB”。两项都能在后台继续
编辑，Secret 留空时保留原值。回调地址固定为
`ADMIN_PUBLIC_URL/oauth/plugins/neodb/callback`。

Bangumi 插件填写 Access Token 后，按季同步想看、在看、看过和评分，并把 Plex 完播单集
标为看过；整剧状态/评分及单集评分会忽略。插件优先使用 Bangumi 官方 Archive 的本地
JSONLines 索引，未命中才调用搜索 API。Archive 默认每 168 小时在后台检查更新，下载包会
校验官方 SHA-256 后安全解压并原子替换；更新间隔可在插件设置中调整。首次已有解压数据时
会在 `plugins/bangumi` 下生成本地 SQLite 索引。

## Plex 配置说明

Plex webhook 通常要求 Plex Pass。将上述 webhook URL 添加到 Plex 的 Webhooks 设置即可。

## 数据与安全

SQLite 数据库保存在 `./data`，其中包含 TMDB/NeoDB 凭据和 webhook 日志，应限制该目录权限并
纳入备份。token 不会显示在后台日志中。公网部署管理后台时，请在前面使用 HTTPS 反向代理，
并设置随机、足够长的 `SESSION_SECRET` 和管理密码。

健康检查：`GET /health`。标准请求字段、插件 capability、最小实现和后台设置/OAuth 扩展
接口见 `docs/plugin-request-spec.txt`。

## 本地开发

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.lock
DATABASE_PATH=/tmp/mediasync.db PLUGIN_DIR=./plugins \
  ADMIN_PASSWORD=dev SESSION_SECRET=dev-secret \
  uvicorn mediasync.admin_app:app --port 8081
```

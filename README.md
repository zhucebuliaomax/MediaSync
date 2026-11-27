# MediaSync

MediaSync 通过 Plex 适配器或标准 JSON webhook 接收媒体事件。SyncCore 只处理平台无关事件，
优先通过本地 ID 数据库统一编号，未命中时 fallback 到 TMDB 元数据 API，再将标准化请求分发给本地标注插件。仓库
内置 Bangumi、NeoDB、TMDB、豆瓣与 Yamtrack 插件。

- 电影收到 `playback.completed`：标记为 `complete`（看过）。
- 剧集收到 `playback.completed`：查询 TMDB；非最后一集为 `progress`（在看），最后一集为
  `complete`（看过）。
- 电影、整部剧、单季或单集收到 `rating.changed`：以 `status=null` 按原始评分层级分发，
  由模块决定是否以及如何处理。
- 标准入口还接受 `status.changed`，可表达 `wishlist`、`progress`、`complete` 和 `dropped`。
- Plex 的 `media.play`、暂停等未映射事件只写日志，不触发插件操作。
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
插件后需要重启容器才会加载最新版本，无需重新构建镜像。管理页不会扫描或热加载插件。
插件是与主进程
同权限运行的受信任代码，请勿安装来源不明的文件。

默认端口：

- `8080`：webhook，Plex 路径 `/webhooks/plex`，标准 JSON 路径 `/webhooks/standard`
- `8081`：管理后台，访问 `http://服务器地址:8081`

如设置了 `WEBHOOK_SECRET=abc`，Plex 中填写：

```text
http://服务器地址:8080/webhooks/plex?secret=abc
```

Plex webhook 会包含服务器上其他成员的事件。首次使用时还需在后台“事件来源”区域为 Plex
填写需要同步的 Account ID；未配置或 Account ID 不匹配的请求会直接忽略，不会进入
SyncCore、查询 TMDB 或调用标注插件。

容器每次启动会检查 [MediaSyncIDData 最新 Release](https://github.com/zhucebuliaomax/MediaSyncIDData/releases/latest)，
校验 SHA-256 后将数据库原子更新到 `./data/mediasync_ids.sqlite3`。SyncCore 优先按 IMDb、
TMDB 或 TheTVDB ID 查询本地数据库，并把同一作品查到的 Wikidata、IMDb、TMDB、TheTVDB、
Douban 和 Letterboxd ID 全部传给下游插件。数据库未命中时才使用 TMDB API 匹配；单集完播
仍需从 TMDB 获取季度集数来判断是否为最后一集。

建议首次进入后台填写 TMDB API Read Access Token，以覆盖数据库未命中和单集完播判断。
它属于 SyncCore，负责 fallback 元数据查询，不等于 TMDB 标注插件的用户登录。随后可在标注插件区域配置或登录账号，并用各模块右上角的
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

### 自建 Yamtrack

已在上游正式镜像 `ghcr.io/fuzzygrim/yamtrack:0.26.3` 验证。升级 MediaSync 时运行
`docker compose up -d --build` 安装新增的 HTML 解析依赖。在管理后台打开 Yamtrack，
填写 MediaSync 容器能访问的实例地址、Yamtrack 本地用户名和密码，保存后启用。
插件使用 Yamtrack 网页的登录、CSRF 和标注表单，每次写入后回读确认。仅支持 SSO 登录的
账号需要先具备本地密码登录方式。上游更改表单时应重新验证插件。

| 发送的标注 | Yamtrack 行为 |
| --- | --- |
| 电影、整剧、单季的状态 | 按 TMDB ID 和原始层级同步想看、在看、看过或弃看，保留已有的较高观看进度。整季和整剧的显式状态变更沿用 Yamtrack 网页的联动规则。 |
| 电影、整剧、单季的评分 | 对已有标注更新十分制个人评分，保留一位小数，0 清分。作品没有标注时忽略单独评分，以免凭空增加观看状态。 |
| 单集完播或显式标为看过 | 只标记指定季、集。已看过即跳过，重复投递不会追加重看记录。 |
| 单集的其他状态、评分 | 忽略，保留所属季和整剧的标注。 |

参考上游 [部署说明](https://fuzzygrim.github.io/Yamtrack/dev/setup/) 和
[0.26.3 标注入口](https://github.com/FuzzyGrim/Yamtrack/blob/v0.26.3/src/app/views.py)。

## Plex 配置说明

Plex webhook 通常要求 Plex Pass。将上述 webhook URL 添加到 Plex 的 Webhooks 设置即可。

## 数据与安全

SQLite 数据库保存在 `./data`，其中包含 TMDB/NeoDB 凭据和 webhook 日志，应限制该目录权限并
纳入备份。token 不会显示在后台日志中。公网部署管理后台时，请在前面使用 HTTPS 反向代理，
并设置随机、足够长的 `SESSION_SECRET` 和管理密码。

健康检查：`GET /health`。标准请求字段、插件 capability、最小实现和后台设置/OAuth 扩展
接口见 `docs/plugin-request-spec.txt`。外部发送端的标准 POST 契约见
`docs/standard-webhook-spec.txt`；新增事件来源及其设置字段时见
`docs/inbound-adapter-spec.txt`。

## 本地开发

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.lock
DATABASE_PATH=/tmp/mediasync.db PLUGIN_DIR=./plugins \
  ADMIN_PASSWORD=dev SESSION_SECRET=dev-secret \
  uvicorn mediasync.admin_app:app --port 8081
```

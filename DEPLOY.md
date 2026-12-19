# 部署到服务器（Docker 方式）

目标：`https://reserve.youthol.com.cn` → OpenResty 反代 → `127.0.0.1:5000` → 容器

> 部署环境：山东理工大学「青春在线」社团的 youthol 服务器
> （openEuler 22.03 / 1Panel / OpenResty），目录约定 `/data/1panel/docker/compose/reserve/`

## 0. 前置

- Tailscale 已连（节点名 `youthol`；地址见部署记录，此处不写入仓库）
- `reserve.youthol.com.cn` 泛域名解析已开好（不用再配 DNS）
- SSH 能登录服务器

## 1. 上传文件

```bash
scp reserve-site.tar.gz <user>@<server>:/tmp/
```

## 2. 在服务器上解包 + 起容器

```bash
mkdir -p /data/1panel/docker/compose/reserve
tar -xzf /tmp/reserve-site.tar.gz -C /data/1panel/docker/compose/reserve
cd /data/1panel/docker/compose/reserve

# 检查 .env（SITE_PASSWORD / SECRET_KEY 是否已填）
cat .env

# 构建 + 启动（首次会拉 python:3.9-slim、装 flask/ddddocr...，约 1~3 分钟）
docker compose up -d --build

# 看日志
docker compose logs -f reserve
```

预期：日志出现 `* Running on http://0.0.0.0:5000` 和 `synced N articles`。

自检：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:5000/login   # 期望 200
docker ps --filter name=reserve-site
```

## 3. 用 1Panel 建反代站点 + 签证书

- 网站 → 新建网站：域名 `reserve.youthol.com.cn`、类型「反向代理」、代理地址 `127.0.0.1:5000`
- SSL 证书 → 申请 Let's Encrypt（HTTP-01）→ 域名 `reserve.youthol.com.cn`
- 网站 → HTTPS → 选择该证书 → 启用

## 4. 上线后

- 打开 `https://reserve.youthol.com.cn` → 登录页 → 用 `.env` 里设置的账号密码
- 首页点一下「同步」刷新文章列表

## 常用运维

```bash
cd /data/1panel/docker/compose/reserve
docker compose logs -f reserve     # 看日志
docker compose restart reserve     # 重启（改模板后重启即可生效）
docker compose up -d --build       # 改代码后重建
docker compose down                # 停
```

数据在 docker 卷里（`docker volume ls | grep reserve`）：
- `reserve-data` → `/data/reserve.db`（SQLite）
- `reserve-backups` → `/app/backups`（删前备份 json）

模板在宿主机的 `./templates/`，通过 `./templates:/app/templates` 挂载：
改完 `templates/index.html` 后 **只重启容器** 就行（不用 rebuild）。

## 常见问题

| 现象 | 排查 |
|---|---|
| 容器起不来 | `docker compose logs reserve` 看报错 |
| 500 | 看日志；确认 `.env` 有 `SECRET_KEY` |
| 登录后空白/401 | 确认 `.env` 的 `SITE_USER/SITE_PASSWORD` |
| 到点没处理 | 确认 `.env` 里 **没有** `RESERVE_NO_WORKER=1`；看日志有没有 `due reservations` |
| 同步失败 | 服务器要能访问 `https://web.sdut.edu.cn`（`curl -I` 看 200）；代码已强制 IPv4 |
| 反代 502 | 容器没起 / 端口不对；`curl 127.0.0.1:5000/login` 应 200 |
| 改了模板没生效 | 模板是挂载的，**重启容器**即可（不是 rebuild）；确认 compose 里有 `./templates:/app/templates` |
| 1Panel 编排 `env_file` 不生效 | 本项目把环境变量写在 compose 的 `environment:` 里（`${VAR}` 从 .env 读），不依赖 env_file |
| Docker Hub 拉不动 | 配置 1Panel 镜像加速，或先手动 pull `python:3.9-slim` |

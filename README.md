# 信息公开 · 公示期预约

部门自助填「选文章 + 截止日期」。到点后自动处理：
**备份原文章 → 删除（进回收站）→ 新建占位文章（`原题 [公示结束]`，正文「公示已结束」，直接发布）**。

线上地址：<https://reserve.youthol.com.cn>（山东理工大学「青春在线」社团内部工具）

## 目录

```
app.py                   Flask 预约站 + 内置调度（后台线程）
webplus_client.py        WebPlus 客户端（登录/列表/删除/新建占位/备份）
create_placeholder_impl.py  新建占位文章的稳健实现
scripts/                 WebPlus skill 脚本（sdut_login / wp / changes）
templates/index.html     主页
templates/login.html     登录页
requirements.txt         依赖
Dockerfile               容器构建
docker-compose.yml       compose（端口映射 / 数据卷 / 模板挂载）
.env.example             环境变量模板（复制成 .env 再改）
DEPLOY.md                部署步骤（Docker / 1Panel 方式）
```

## 快速开始（Docker）

```bash
cp .env.example .env
# 编辑 .env：设置 SITE_PASSWORD 和 SECRET_KEY
docker compose up -d --build
# http://127.0.0.1:5000
```

## 本地开发（不启动调度线程）

```bash
set RESERVE_NO_WORKER=1   # Windows；Linux/macOS: export RESERVE_NO_WORKER=1
pip install -r requirements.txt
python app.py             # http://127.0.0.1:5000
```

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `PORT` | 5000 | 端口（容器里 compose 固定 5000） |
| `HOST` | 127.0.0.1（本地）/ 0.0.0.0（容器） | 监听地址 |
| `SITE_USER` / `SITE_PASSWORD` | admin / — | 登录账号密码 |
| `SECRET_KEY` | — | Flask session 密钥 |
| `RESERVE_NO_WORKER` | 0 | 1=不启动调度线程（仅测试用） |
| `RESERVE_POLL_INTERVAL` | 60 | 调度轮询秒数 |
| `RESERVE_DB` | ./reserve.db（容器内 /data/reserve.db） | SQLite 路径 |
| `WEBPLUS_USERNAME` / `WEBPLUS_PASSWORD` | （无默认值，须在 `.env` 里填） | WebPlus 后台账号（登录 web.sdut.edu.cn 用） |
| `WEBPLUS_OCR` | 1 | 1=ddddocr 自动识别验证码 |
| `WEBPLUS_SKILL_SCRIPTS` | ./scripts | skill 脚本目录 |

## 页面

- `/login` 登录
- `/` 主页：选择文章 → 填截止日期 → 提交预约；下方是预约列表（状态：待到期 / 已处理 / 失败）
- `/api/articles` 文章列表（`?q=关键词` 搜索）
- `POST /api/reservations` 新建预约
- `POST /api/reservations/<id>/delete` 删除预约
- `POST /api/sync` 手动同步 WebPlus 文章列表
- `POST /api/check` 立即检查到期预约（调试用）

## 注意

- `.env` 含密码，已在 `.gitignore` 里排除，**不要提交**
- `docker-compose.yml` 里密码/密钥是从 `.env` 读的（`${SITE_PASSWORD}`），仓库里没有真实值
- 模板通过 `./templates:/app/templates` 挂进容器：改模板后 **restart 容器**即可生效，不用 rebuild

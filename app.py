#!/usr/bin/env python3
"""信息公开·公示期满预约站（Flask）。

功能：
  - 部门自助提交：选文章（列表点选 / 完整标题 / 关键词）+ 填关闭时间
  - 内置调度：按每条预约的 deadline 轮询，到点处理
  - 到点处理：备份原文章 → 删除（进回收站）→ 新建占位文章（原题 [公示结束]，正文「公示已结束」，直接发布）→ 回读
  - 每天同步一次信息公开文章列表（供选择）
"""
import os
import re
import sqlite3
import threading
import time
import logging
from datetime import datetime, date

from flask import (Flask, request, jsonify, render_template,
                   redirect, url_for, session)

import webplus_client as wp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ------------------------------------------------------------------ .env
def load_dotenv(path):
    """极简 .env 读取：KEY=VALUE，按行。不覆盖已存在的环境变量。"""
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and (k not in os.environ):
                    os.environ[k] = v
    except Exception:
        pass


load_dotenv(os.path.join(BASE_DIR, ".env"))

SITE_USER = os.environ.get("SITE_USER", "admin")
SITE_PASSWORD = os.environ.get("SITE_PASSWORD", "")
SECRET_KEY = os.environ.get("SECRET_KEY", "")
DB_PATH = os.environ.get("RESERVE_DB", os.path.join(BASE_DIR, "reserve.db"))
BACKUP_DIR = os.path.join(BASE_DIR, "backups")

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("reserve")

app = Flask(__name__)
app.secret_key = SECRET_KEY or "dev-secret-change-me"

# 无需登录就能访问的路径
PUBLIC_PATHS = {"/login", "/logout"}


@app.before_request
def require_login():
    """未登录一律跳登录页（API 返回 401）。"""
    if request.path in PUBLIC_PATHS:
        return None
    if request.path.startswith("/static"):
        return None
    if session.get("auth"):
        return None
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "未登录"}), 401
    return redirect(url_for("login", next=request.path))


# ------------------------------------------------------------------ DB
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS articles (
            site_article_id INTEGER PRIMARY KEY,
            article_id      INTEGER,
            title           TEXT,
            publish_time    TEXT,
            state           TEXT,
            exp_time        TEXT,
            synced_at       TEXT
        );
        CREATE TABLE IF NOT EXISTS reservations (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            site_article_id INTEGER NOT NULL,
            title         TEXT,
            deadline      TEXT NOT NULL,          -- 'yyyy-MM-dd'
            submitter     TEXT,
            contact       TEXT,
            note          TEXT,
            status        TEXT NOT NULL DEFAULT 'pending',  -- pending / done / failed
            created_at    TEXT,
            processed_at  TEXT,
            error         TEXT
        );
        CREATE TABLE IF NOT EXISTS meta (
            k TEXT PRIMARY KEY,
            v TEXT
        );
        """)


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def meta_get(conn, k):
    r = conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def meta_set(conn, k, v):
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) "
                 "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


# ------------------------------------------------------------------ 文章同步
def sync_articles():
    """从 WebPlus 拉信息公开文章列表，写入 articles 表。"""
    s = wp.login()
    site = wp.make_site(s)
    rows = wp.list_articles(site)
    with db() as conn:
        for r in rows:
            conn.execute("""
            INSERT INTO articles(site_article_id, article_id, title, publish_time,
                                 state, exp_time, synced_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(site_article_id) DO UPDATE SET
              article_id=excluded.article_id, title=excluded.title,
              publish_time=excluded.publish_time, state=excluded.state,
              exp_time=excluded.exp_time, synced_at=excluded.synced_at
            """, (r["siteArticleId"], r["articleId"], r["title"],
                  r["publishTime"], r["state"], r["expTime"], now_str()))
        # 清掉缓存里已不在最新列表中的文章（比如被删除的）
        alive = {r["siteArticleId"] for r in rows}
        stale = [row[0] for row in conn.execute("SELECT site_article_id FROM articles")]
        stale = [sid for sid in stale if sid not in alive]
        if stale:
            conn.executemany("DELETE FROM articles WHERE site_article_id=?",
                             [(sid,) for sid in stale])
            log.info("sync: removed %d stale article(s) from cache", len(stale))
        meta_set(conn, "last_sync", now_str())
    return len(rows)


# ------------------------------------------------------------------ 到点处理
def process_one(site, res):
    """处理一条到期的预约：备份 → 删除 → 新建占位 → 回读。"""
    sid = res["site_article_id"]
    title = res["title"]
    log.info("processing reservation #%s article=%s title=%s", res["id"], sid, title)

    backup_path = wp.backup_article(site, sid, BACKUP_DIR)
    log.info("backup -> %s", backup_path)

    ok = wp.delete_articles(site, [sid])
    if not ok:
        raise RuntimeError("删除接口未返回 success")
    log.info("deleted article %s (to recycle bin)", sid)

    ph = wp.create_placeholder(site, title)
    log.info("created placeholder %s: %s", ph["siteArticleId"], ph["title"])
    return {"backup": backup_path, "placeholder": ph}


def check_due():
    """轮询：找 deadline 已到且 pending 的预约，逐条处理。"""
    today = date.today().isoformat()
    with db() as conn:
        due = conn.execute(
            "SELECT * FROM reservations WHERE status='pending' AND deadline<=?",
            (today,),
        ).fetchall()
    if not due:
        return 0
    log.info("due reservations: %d", len(due))

    try:
        s = wp.login()
        site = wp.make_site(s)
    except Exception as e:
        log.error("login failed: %s", e)
        return 0

    done = 0
    for res in due:
        try:
            r = process_one(site, res)
            with db() as conn:
                conn.execute(
                    "UPDATE reservations SET status='done', processed_at=?, error=? WHERE id=?",
                    (now_str(), None, res["id"]),
                )
            done += 1
            log.info("reservation #%s done", res["id"])
        except Exception as e:
            log.exception("reservation #%s failed", res["id"])
            with db() as conn:
                conn.execute(
                    "UPDATE reservations SET status='failed', processed_at=?, error=? WHERE id=?",
                    (now_str(), str(e), res["id"]),
                )
    return done


def loop_worker():
    """后台线程：每隔 N 秒查一次到期 + 每天同步一次文章列表。"""
    interval = int(os.environ.get("RESERVE_POLL_INTERVAL", "60"))
    with db() as conn:
        init_db()
    while True:
        try:
            # 每天同步一次
            with db() as conn:
                last_sync = meta_get(conn, "last_sync")
            need_sync = True
            if last_sync:
                try:
                    need_sync = last_sync[:10] != date.today().isoformat()
                except Exception:
                    need_sync = True
            if need_sync:
                try:
                    n = sync_articles()
                    log.info("synced %d articles", n)
                except Exception as e:
                    log.error("sync failed: %s", e)

            check_due()
        except Exception:
            log.exception("worker loop error")
        time.sleep(interval)


# ------------------------------------------------------------------ 路由
@app.route("/login", methods=["GET", "POST"])
def login():
    """登录页。账号/密码来自 .env 的 SITE_USER / SITE_PASSWORD。"""
    if request.method == "POST":
        user = (request.form.get("username") or "").strip()
        pw = (request.form.get("password") or "").strip()
        if SITE_PASSWORD and user == SITE_USER and pw == SITE_PASSWORD:
            session["auth"] = True
            session["user"] = user
            nxt = request.args.get("next") or request.form.get("next") or "/"
            # 只允许站内跳转
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = "/"
            return redirect(nxt)
        return render_template("login.html", error="账号或密码错误",
                               next=request.args.get("next", ""),
                               username=user), 401
    return render_template("login.html", error=None, next=request.args.get("next", ""),
                           username="")


@app.route("/logout")
def logout():
    session.pop("auth", None)
    return redirect(url_for("login"))


@app.route("/")
def index():
    with db() as conn:
        arts = conn.execute(
            "SELECT * FROM articles ORDER BY publish_time DESC, site_article_id DESC"
        ).fetchall()
        show_all = request.args.get("all") == "1"
        if show_all:
            resv = conn.execute(
                "SELECT * FROM reservations ORDER BY id DESC"
            ).fetchall()
        else:
            resv = conn.execute(
                "SELECT * FROM reservations ORDER BY id DESC LIMIT 50"
            ).fetchall()
        last_sync = meta_get(conn, "last_sync")
    return render_template("index.html", articles=arts, reservations=resv,
                           last_sync=last_sync, show_all=show_all)


@app.route("/api/articles")
def api_articles():
    """文章搜索（供前端搜索/下拉用）。?q=关键词"""
    q = (request.args.get("q") or "").strip()
    with db() as conn:
        if q:
            rows = conn.execute(
                "SELECT * FROM articles WHERE title LIKE ? ORDER BY publish_time DESC",
                (f"%{q}%",),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM articles ORDER BY publish_time DESC"
            ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/reservations", methods=["POST"])
def api_add_reservation():
    data = request.get_json(silent=True) or request.form
    sid = data.get("site_article_id")
    deadline = (data.get("deadline") or "").strip()
    if not sid:
        return jsonify({"ok": False, "error": "未选择文章"}), 400
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline):
        return jsonify({"ok": False, "error": "日期格式应为 yyyy-MM-dd"}), 400
    try:
        datetime.strptime(deadline, "%Y-%m-%d")
    except ValueError:
        return jsonify({"ok": False, "error": "日期不存在，请检查（如 2026-02-30）"}), 400

    with db() as conn:
        art = conn.execute(
            "SELECT * FROM articles WHERE site_article_id=?", (sid,)
        ).fetchone()
        if not art:
            return jsonify({"ok": False, "error": "文章不存在"}), 400
        # 同一篇重复预约：如已有 pending，则更新
        ex = conn.execute(
            "SELECT id FROM reservations WHERE site_article_id=? AND status='pending'",
            (sid,),
        ).fetchone()
        if ex:
            conn.execute(
                "UPDATE reservations SET deadline=?, submitter=?, note=? WHERE id=?",
                (deadline, data.get("submitter"), data.get("note"), ex["id"]),
            )
            rid = ex["id"]
        else:
            cur = conn.execute(
                "INSERT INTO reservations(site_article_id, title, deadline, submitter,"
                " note, status, created_at) VALUES(?,?,?,?,?,'pending',?)",
                (sid, art["title"], deadline, data.get("submitter"),
                 data.get("note"), now_str()),
            )
            rid = cur.lastrowid
    return jsonify({"ok": True, "id": rid})


@app.route("/api/reservations/<int:rid>/delete", methods=["POST"])
def api_del_reservation(rid):
    with db() as conn:
        conn.execute("DELETE FROM reservations WHERE id=?", (rid,))
    return jsonify({"ok": True})


@app.route("/api/sync", methods=["POST"])
def api_sync():
    try:
        n = sync_articles()
        return jsonify({"ok": True, "count": n})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/check", methods=["POST"])
def api_check():
    try:
        n = check_due()
        return jsonify({"ok": True, "processed": n})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def start_worker():
    t = threading.Thread(target=loop_worker, daemon=True, name="reserve-worker")
    t.start()


# 模块一被 import 就确保表存在（gunicorn/systemd 直接 import app:app 时也要建表）
init_db()


if __name__ == "__main__":
    if os.environ.get("RESERVE_NO_WORKER", "0") != "1":
        start_worker()
    app.run(host=os.environ.get("HOST", "127.0.0.1"),
            port=int(os.environ.get("PORT", "5000")),
            debug=bool(os.environ.get("FLASK_DEBUG")))

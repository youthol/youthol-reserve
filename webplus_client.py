#!/usr/bin/env python3
"""WebPlus Pro 客户端：登录、文章查询、删除、新建占位文章、回读校验。

复用 E:\\webplus-skill\\webplus-pro\\scripts 里的 sdut_login / wp / changes 逻辑。
每一步都「先备份 → 再操作 → 后回读」。
"""
import os
import re
import sys
import time
import json
import socket

# ---- 强制 IPv4（本机 IPv6 到 web.sdut.edu.cn 不通，会卡在 TCP 握手） ----
_orig_getaddrinfo = socket.getaddrinfo


def _v4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)


socket.getaddrinfo = _v4_getaddrinfo

_HERE = os.path.dirname(os.path.abspath(__file__))
# 默认：本目录下的 scripts/（部署包里已带 sdut_login/wp/changes）
# 仍可用 WEBPLUS_SKILL_SCRIPTS 覆盖（比如指到 E:\webplus-skill\webplus-pro\scripts）
SKILL_SCRIPTS = os.environ.get(
    "WEBPLUS_SKILL_SCRIPTS", os.path.join(_HERE, "scripts")
)
if SKILL_SCRIPTS not in sys.path:
    sys.path.insert(0, SKILL_SCRIPTS)

import sdut_login  # noqa: E402
import wp as _wp  # noqa: E402
import changes as _changes  # noqa: E402

from lxml import html as LH  # noqa: E402
from html import escape as _esc  # noqa: E402

# ---- 站点常量 ----
INFO_FOLDER_ID = 26648      # 信息公开 文件夹 siteFolderId
INFO_COLUMN_ID = 6967       # 信息公开 栏目 columnId
INFO_MENU_ID = "21"         # 内容管理 菜单 id（Site.route 用）
WEBPLUS_USERNAME = os.environ.get("WEBPLUS_USERNAME", "")
WEBPLUS_PASSWORD = os.environ.get("WEBPLUS_PASSWORD", "")
WEBPLUS_OCR = os.environ.get("WEBPLUS_OCR", "1") == "1"

PLACEHOLDER_SUFFIX = "[公示结束]"
PLACEHOLDER_BODY = "公示已结束"


class LoginError(RuntimeError):
    pass


def _read_captcha(jpeg):
    """验证码识别（ddddocr）。失败抛 LoginError 由上层重试。"""
    if WEBPLUS_OCR:
        try:
            from ddddocr import DdddOcr

            code = DdddOcr(show_ad=False).classification(jpeg).strip()
            if re.fullmatch(r"[0-9]{4}", code):
                return code
        except Exception:
            pass
    raise LoginError("验证码识别失败")


def login():
    """用账号+密码+OCR 登录，返回已登录的 Session。"""
    s = sdut_login.Session()
    url, html_txt, page = s._html("/")
    _, headers, jpeg = s._request(page.image, referer=url)
    code = _read_captcha(jpeg)

    password = sdut_login.encrypt(WEBPLUS_PASSWORD, html_txt)
    fields = dict(page.fields, userName=WEBPLUS_USERNAME, password=password,
                  validateCode=code)
    home, html2, result = s._html(
        page.action, sdut_login.urlencode(fields).encode("ascii"), url
    )
    ok = (
        sdut_login.urlsplit(home).path == "/index.jsp"
        and "注销" in html2
        and "内容管理" in html2
    )
    if not ok:
        raise LoginError("登录失败（账号密码或验证码可能错误）")
    s.home_url = home
    s.tokens = result.tokens
    return s


def make_site(session):
    """把 sdut_login.Session 包成 wp.Site。"""
    return _wp.Site(session)


def _plain(v):
    if not v:
        return ""
    if "<" in v:
        try:
            return " ".join(
                LH.fragment_fromstring(v, create_parent="div").text_content().split()
            )
        except Exception:
            return " ".join(re.sub(r"<[^>]+>", " ", v).split())
    return " ".join(v.split())


# ---------------------------------------------------------------- 列表
def list_articles(site, folder_id=INFO_FOLDER_ID):
    """列出信息公开文件夹的全部文章（含 expTime / publishTime / state）。"""
    out = []
    page = 1
    while True:
        data = site.query(
            INFO_MENU_ID,
            "_cms/folder/api/articles.rst",
            {"page": page, "rows": 50},
            siteFolderId=folder_id,
            viewId=0,
            containChild=0,
            hasOnlyDraft="false",
        )
        rows = data.get("rows") or []
        total = int(data.get("total") or 0)
        for r in rows:
            out.append({
                "siteArticleId": r.get("id"),
                "articleId": r.get("artId"),
                "title": _plain(r.get("articleTitle")),
                "publishTime": r.get("publishTime") or "",
                "state": _plain(r.get("state")),
                "expTime": r.get("expTime") or "",
                "locked": r.get("locked"),
            })
        if len(out) >= total or not rows:
            break
        page += 1
    return out


# ---------------------------------------------------------------- 详情
def get_detail(site, site_article_id):
    """读取后台文章详情 HTML 页面，返回 text。"""
    url = site.route(
        INFO_MENU_ID,
        f"_cms/folder/api/siteArticle/{site_article_id}.rst",
        artTypeName="basicArticle",
    )
    page = site.s.get(url)
    doc = LH.fromstring(page)
    for node in doc.xpath("//script|//style"):
        node.drop_tree()
    return " ".join(doc.text_content().split())


# ---------------------------------------------------------------- 删除
def delete_articles(site, site_article_ids, folder_id=INFO_FOLDER_ID):
    """删除一/多篇文章（进回收站）。

    接口：POST api/articles.rst?_p=...&_method=delete&siteFolderId=...&selectedIds=<ids>&t=<rand>
    其中 selectedIds 是 siteArticleId（即 rows[i].id）逗号分隔。
    返回 True 表示返回 success。
    """
    if not site_article_ids:
        return False
    ids = ",".join(str(x) for x in site_article_ids)
    path = site.route(INFO_MENU_ID, "_cms/folder/api/articles.rst",
                      siteFolderId=folder_id, _method="delete")
    # site.route 会把 params 拼进 query；再手动追加 selectedIds 和 t
    sep = "&" if "?" in path else "?"
    url = path + sep + "selectedIds=" + ids + "&t=" + str(time.time())
    final, headers, body = site.s._request(
        url, b"", site_url_ref(site, folder_id)
    )
    txt = body.decode("utf-8-sig", errors="replace").strip()
    return txt == "success"


def site_url_ref(site, folder_id):
    """删除请求的 Referer（文章管理页）。"""
    try:
        return site.entry(INFO_MENU_ID)
    except Exception:
        return None


# ---------------------------------------------------------------- 新建占位
# 说明：变化页面的 URL 是 JS 拼接的（拆成两段字符串），changes.new_article_form
# 的正则匹配不到；这里用 create_placeholder_impl.py 里的稳健实现。
def _create_placeholder_old(site, original_title, folder_id=INFO_FOLDER_ID):
    """（旧实现，仅保留参考）新建一篇占位文章并直接发布。"""
    title = original_title + PLACEHOLDER_SUFFIX
    # 标题长度限制 250 字符（UTF-16 500 字节）
    if len(title.encode("utf-16-le")) > 500:
        title = title[:120] + PLACEHOLDER_SUFFIX

    body = PLACEHOLDER_BODY

    # 走 changes.new_article_form(mode='publish') 拿表单字段/target（它内部做了大量校验）
    cid, ref, target, fields, notice = _changes.new_article_form(site, folder_id, "publish", True)

    # 确认没有同名文章
    before_ids = {r["siteArticleId"] for r in list_articles(site, folder_id)}
    content_html = "<p>" + _esc(body, quote=False) + "</p>"
    values = [(k, {"title": title, "pageContent0": content_html}.get(k, v))
              for k, v in fields]
    resp = _changes.post(site, target, values, ref)
    # resp 形如 b'success,<id>'
    m = re.fullmatch(rb"success(?:,([0-9]+))?", resp.strip())
    if not m:
        raise RuntimeError("新建占位文章未返回 success: " + repr(resp[:200]))

    # 回读：在列表中找新标题
    for _ in range(5):
        time.sleep(1)
        rows = list_articles(site, folder_id)
        hit = [r for r in rows if r["title"] == title and r["siteArticleId"] not in before_ids]
        if hit:
            return hit[0]
    raise RuntimeError("回读未找到新建的占位文章: " + title)


def create_placeholder(site, original_title, folder_id=None):
    """新建占位文章并直接发布（稳健实现，见 create_placeholder_impl.py）。"""
    from create_placeholder_impl import create_placeholder as _impl
    return _impl(site, original_title, folder_id)


# ---------------------------------------------------------------- 备份
def backup_article(site, site_article_id, backup_dir):
    """删前备份：列表信息 + 详情文本。写到 backup_dir/<id>.json。"""
    rows = list_articles(site)
    row = next((r for r in rows if str(r["siteArticleId"]) == str(site_article_id)), None)
    if row is None:
        raise RuntimeError(f"备份失败：列表里找不到 {site_article_id}")
    detail = ""
    try:
        detail = get_detail(site, site_article_id)
    except Exception as e:
        detail = f"(detail error: {e})"
    os.makedirs(backup_dir, exist_ok=True)
    path = os.path.join(backup_dir, f"{site_article_id}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"article": row, "detail": detail}, f, ensure_ascii=False, indent=2)
    return path

#!/usr/bin/env python3
"""create_placeholder 的稳健实现：自己拼新建表单 URL（不依赖 changes.new_article_form 的
那段正则，因为当前页面把 URL 拆成了两段字符串拼接，正则匹配不到）。

流程复刻 changes.new_article_form(mode='publish') + changes.article_create 的 publish 分支：
  1. 从 articleManage.jsp 拿 defColumnId / flowDefId
  2. GET articleEdit/new.rst?...&act=add&artTypeId=1 拿表单
  3. 校验表单字段
  4. 发布前检查：firstarticleValidte -> articleEditValidte.jsp 提示页
  5. POST createArticleAndPublishURL 整表提交（title + pageContent0）
  6. 回读：列表里出现新标题
"""
import os, re, sys, time
from urllib.parse import parse_qs, urlsplit

import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import webplus_client as wp

from lxml import html as LH
from html import escape as esc


def _action(base, url, path, params):
    from changes import check
    from sdut_login import site_url
    from urllib.parse import urljoin

    check(url, "表单缺少目标地址")
    target = site_url(urljoin(site_url(base), url))
    parsed = urlsplit(target)
    query = parse_qs(parsed.query, keep_blank_values=True)
    check(parsed.path == "/_web/" + path and not parsed.fragment
          and len(query.get("_p", [])) <= 1
          and all(query.get(k) == [v] for k, v in params.items())
          and all(k in params or k == "_p" for k in query),
          "提交地址或参数与目标不符")
    return target


def create_published(site, title, body, folder_id=None):
    """新建一篇文章并直接发布（已发布状态）。返回新建出来的文章 dict。"""
    import webplus_client as _wp
    fid = folder_id or _wp.INFO_FOLDER_ID        # noqa: F841
    root = "_cms/folder/"

    # 1) 文章管理页 → 拿 defColumnId / flowDefId
    manager = site.route(_wp.INFO_MENU_ID, root + "articleManage.jsp", siteFolderId=fid)
    menu = site.s.get(manager)
    # 当前页面：api/articleEdit/new.rst?...&defColumnId=6967&siteFolderId=26648' + "&flowDefId=0&act=add&artTypeId=" + typeId
    m = re.search(
        r"api/articleEdit/new\.rst\?[^']*&defColumnId=(\d+)&siteFolderId=(\d+)'\s*\+\s*"
        r"\"&flowDefId=(\d+)&act=add&artTypeId=\"",
        menu)
    if m:
        cid, fid2, flow = m.group(1), m.group(2), m.group(3)
        if int(fid2) != fid:
            raise RuntimeError("文章管理页的 siteFolderId 与目标不符")
    else:
        # 兜底：从页面里找 defColumnId / flowDefId 数值
        mm = re.search(r"defColumnId=(\d+)&siteFolderId=" + str(fid), menu)
        mf = re.search(r"flowDefId=(\d+)", menu)
        if not mm or not mf:
            raise RuntimeError("无法从文章管理页确认 defColumnId / flowDefId")
        cid, flow = mm.group(1), mf.group(1)

    if int(cid) <= 0 or flow != "0":
        raise RuntimeError("默认栏目或工作流不符合（需要 flowDefId=0 才可直接发布）")

    # 2) 新建表单
    ref = site.route(_wp.INFO_MENU_ID, root + "api/articleEdit/new.rst",
                     defColumnId=cid, siteFolderId=fid, flowDefId=flow,
                     act="add", artTypeId=1)
    page = site.s.get(ref)
    doc = LH.fromstring(page)
    form, = doc.xpath('//form[@id="articleFM"]')
    if not (form.method.lower() == "post" and "var isAddArticle = true;" in page):
        raise RuntimeError("未确认新建表单")

    fields = form.form_values()
    for key in ("title", "pageNum", "pageContent0", "artTypeId"):
        if sum(1 for k, _ in fields if k == key) != 1:
            raise RuntimeError("新建表单字段异常: " + key)

    # 3) 发布检查
    if 'var isOpenCheckParam = "1" == "";' not in page or 'var isOpenPrivacy = "1" == "";' not in page:
        raise RuntimeError("站点校阅配置变化，需人工在后台完成审核")
    publish, = re.findall(r"var createArticleAndPublishURL = '([^']+)'", page)
    params = {"siteFolderId": str(fid), "artTypeId": "1",
              "_p": parse_qs(urlsplit(ref).query)["_p"][0]}
    target = _action(ref, publish, root + "api/publishArticle/create.rst", params)

    # 4) 填字段
    content_html = "<p>" + esc(body, quote=False) + "</p>"
    values = [(k, {"title": title, "pageContent0": content_html}.get(k, v))
              for k, v in fields]

    from changes import post
    before_ids = {r["siteArticleId"] for r in _wp.list_articles(site, fid)}
    resp = post(site, target, values, ref)
    mm2 = re.fullmatch(rb"success(?:,([0-9]+))?", resp.strip())
    if not mm2:
        raise RuntimeError("新建占位文章未返回 success: " + repr(resp[:200]))

    # 5) 回读
    for _ in range(6):
        time.sleep(1)
        rows = _wp.list_articles(site, fid)
        hit = [r for r in rows if r["title"] == title and r["siteArticleId"] not in before_ids]
        if hit:
            return hit[0]
    raise RuntimeError("回读未找到新建的占位文章: " + title)


def create_placeholder(site, original_title, folder_id=None):
    """新建占位文章并直接发布：标题 = 原题 + [公示结束]，正文 = 公示已结束。"""
    import webplus_client as _wp
    return create_published(site,
                            original_title + _wp.PLACEHOLDER_SUFFIX,
                            _wp.PLACEHOLDER_BODY,
                            folder_id)

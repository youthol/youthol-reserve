"""单对象修改。预览不打开文章编辑器，写入不自动重试。"""
import difflib
import json
import os
import re
import sys
import time
from html import escape
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from lxml import html
from sdut_login import Session, site_url

CHANGES = {
    "article-create": "文件夹ID draft|publish 标题 正文.txt",
    "article-replace": "文件夹ID 站内文章ID 公开页路径 原文 新文",
    "save-page": "模板ID 页面ID 原文件 新文件",
    "bind": "模板ID 栏目ID 页面类型 原页面ID 新页面ID",
}


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def backup(name, data):
    path = Path.cwd() / f"webplus-{name}-{time.time_ns()}.json"
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode()
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    check(path.read_bytes() == raw, "备份失败，未提交")
    print("原值备份", path, file=sys.stderr)
    return str(path)


def action(base, url, path, params):
    check(url, "表单缺少目标地址")
    target = site_url(urljoin(site_url(base), url))
    parsed = urlsplit(target)
    query = parse_qs(parsed.query, keep_blank_values=True)
    check(parsed.path == "/_web/" + path and not parsed.fragment and len(query.get("_p", [])) <= 1 and
          all(query.get(k) == [v] for k, v in params.items()) and
          all(k in params or k == "_p" for k in query), "提交地址或参数与目标不符")
    return target


def post(site, target, fields, referer):
    check(all(k not in ("_method", "_p") for k, _ in fields), "提交参数存在冲突")
    final, _, body = site.s._request(target, urlencode(fields).encode("ascii"), site_url(referer))
    check(urlsplit(final).path == urlsplit(target).path, "提交后发生跳转，请先回读")
    return body.strip()


def save_page(site, args, apply):
    tid, pid, original, edited = args
    before, after = [Path(p).read_text(encoding="utf-8") for p in (original, edited)]
    check(before.strip() and after.strip() and before != after and "\x00" not in after,
          "文件为空、含空字符或没有改动")
    ref, form = site.run("save-page", [tid, pid])
    check(form.fields["content"] == before, "线上源码与原文件不一致，请重新 pull 并合并")
    result = {"templateId": tid, "pageId": pid, "backup": original}
    check(form.method == "POST" and form.fields["id"] == pid, "模板表单提交方式或页面编号改变")
    target = action(ref, form.get("action"), "_tpl/api/page/0.rst",
                    {"_method": "PUT", "templateId": tid, "editType": "e"})
    values = form.form_values()
    for name in ("name", "id", "content", "saveType"):
        check(sum(k == name for k, _ in values) == 1, "模板字段缺失或重复")
    data = dict(values)
    check(data["id"] == pid and data["content"] == before and
          all(v == tid for k, v in values if k == "templateId"), "实际提交的模板、页面编号或原文不匹配")
    if not apply:
        result["diff"] = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                                     original, edited))
        return result
    fields = [(k, {"content": after, "saveType": "sure"}.get(k, v)) for k, v in values]
    post(site, target, fields, ref)
    _, current = site.run("save-page", [tid, pid])
    check(current.fields["content"] == after, "模板源码回读不一致")
    return result


def bind(site, args, apply):
    tid, cid, kind, old, new = args
    check(kind in ("1", "2", "3") and old != new, "页面类型应为 1、2 或 3，且新旧页面须不同")
    key = {"1": "mainPageId", "2": "listPageId", "3": "detailPageId"}[kind]
    mode = "4" if kind == "2" else "3"

    def current():
        row, = [r for r in site.run("bindings", [tid]) if str(r["id"]) == cid]
        return str(row[key])

    check(current() == old, "原绑定与预期不符，先查 bindings")
    page, = [p for p in site.run("pages", [tid]) if str(p["id"]) == new]
    check(str(page.get("fileName") or "").lower().endswith((".htm", ".html")) and
          str(page.get("type")) in (kind, "100"), "新页面文件或类型不匹配")
    route = "_column/api/templateBinding/"
    ref = site.route("13", route+"new.rst", templateId=tid, columnId=cid, pageType=kind)
    form, = html.fromstring(site.s.get(ref)).xpath('//form[@id="fm1"]')
    fields = form.form_values()
    for keyname in ("id", "parentId", "pageType", "pageId", "pageScript", "bindingType"):
        check(sum(k == keyname for k, _ in fields) == 1, "请核对绑定表单字段")
    data = dict(fields)
    check(data["pageType"] == kind and data["pageId"] == old and data["bindingType"] == mode
          and not data["pageScript"].strip(), "仅支持已有的独立绑定，且页面脚本须为空")
    check(all(v == cid for k, v in fields if k == "columnId") and
          all(v == tid for k, v in fields if k == "templateId"), "表单栏目或模板不符")
    result = dict(templateId=tid, columnId=cid, pageType=kind, bindingType=mode, before=old, after=new)
    if not apply:
        return result
    check(form.method == "POST", "绑定表单提交方式改变")
    target = site.route("13", route+"create.rst", columnId=cid, bindingType=mode)
    result["backup"] = backup("binding-"+cid, result)
    check(current() == old, "绑定发生变化，未提交")
    post(site, target, [(k, new if k == "pageId" else v) for k, v in fields if k != "bindingType"], ref)
    check(current() == new, "绑定回读不一致")
    return result


def replace_body(source, old, new):
    doc = html.fragment_fromstring(source, create_parent="div")
    matches = doc.xpath('.//text()[contains(., $text)]', text=old)
    check(source.count(old) == 1 and len(matches) == 1 and doc.text_content().count(old) == 1,
          "正文必须唯一命中一处连续纯文本")
    node = matches[0]
    parent = node.getparent()
    if node.is_tail:
        parent = parent.getparent()
    check(not any(e.tag in ("script", "style", "textarea", "template", "a")
                  for e in [parent, *parent.iterancestors()]), "不能修改链接、脚本或样式")
    changed = source.replace(old, escape(new, quote=False), 1)
    check(html.fragment_fromstring(changed, create_parent="div").text_content()
          == doc.text_content().replace(old, new, 1), "替换后文本不一致")
    return changed


def article_replace(site, args, apply):
    fid, sid, path, old, new = args
    check(old.strip() and new.strip() and old != new, "请提供不同的非空文本")
    match = re.fullmatch(r"/_s[0-9]+/[0-9]{4}/[0-9]{4}/c([0-9]+)a([0-9]+)/page\.psp", path)
    check(match, "请使用本站 /_s…/年份/月日/c栏目号a文章号/page.psp 路径")
    cid, aid = match.groups()
    row, = [r for r in site.run("articles", [fid])["rows"] if str(r["siteArticleId"]) == sid]
    check(str(row["articleId"]) == aid and row["locked"] is False and row["title"], "文章编号不符或已锁定")
    check(row["state"] in ("已发布", "发布", "已发稿"), "未确认文章已发布，请在后台核对状态")
    public = Session()

    def resources(block):
        return [(node.tag, key, node.get(key)) for node in block.iterdescendants()
                for key in ("href", "src", "data", "poster", "srcset") if node.get(key) is not None]

    def read():
        final, headers, body = public._request(path + "?tt=" + str(time.time_ns()))
        check(urlsplit(final).path == path, "公开页跳转")
        doc = html.fromstring(body.decode(headers.get_content_charset() or "utf-8"))
        check(row["title"] in doc.text_content(), "公开页标题不符")
        block, = doc.find_class("wp_articlecontent")
        return block.text_content(), resources(block)

    before, links = read()
    check(before.count(old) == 1, "公开页正文未唯一命中原文")
    after = before.replace(old, new, 1)
    result = dict(title=row["title"], siteArticleId=sid, articleId=aid, path=path, before=old, after=new)
    if not apply:
        return result
    root = "_cms/folder/"
    manager = site.s.get(site.route("21", root+"articleManage.jsp", siteFolderId=fid))
    for name, expected in (("defColumnId", cid), ("flowDefId", "0")):
        values = re.findall(r"""\b""" + name + r"""['"]?\s*[:=]\s*['"]?(\d+)\b""", manager)
        check(set(values) == {expected}, "无法确认默认栏目或需要审核，未打开编辑器")
    api = root + "api/"
    ref = site.route("21", api+"articleEdit/edit"+sid+".rst", defColumnId=cid, siteFolderId=fid,
                     flowDefId=0, articleId=aid, act="edit", siteArticleId=sid, tt=time.time() % 1)
    page = site.s.get(ref)

    def link(name, endpoint):
        found = re.search(r"""var\s+""" + name + r"""\s*=\s*['"]([^'"]+)['"]""", page)
        check(found, "未识别编辑页操作，请检查编辑锁")
        params = {"siteArticleId": sid}
        if endpoint == "lockingArticle":
            actual = parse_qs(urlsplit(found[1]).query, keep_blank_values=True)
            if "siteArticleId" not in actual:
                params.clear()
            if "articleId" in actual:
                params["articleId"] = aid
            if "_method" in actual:
                check(actual["_method"] in (["PUT"], ["put"]), "取消编辑方式改变，请核对锁")
                params["_method"] = actual["_method"][0]
        return action(ref, found[1], api+endpoint+"/"+sid+".rst", params)

    form, = html.fromstring(page).xpath('//form[@id="articleFM"]')
    check(form.method == "POST" and "var isAddArticle = false" in page,
          "未确认取得编辑表单，请检查编辑锁")
    cancel = link("cancelArticleEditUrl", "lockingArticle")
    submitted = False
    try:
        fields = form.form_values()
        data = dict(fields)
        for key in ("title", "pageNum", "pageContent0", "publishTime", "pushToOthers", "pushWeibo"):
            check(sum(k == key for k, _ in fields) == 1, "文章字段缺失或重复")
        for key, expected in (("siteArticleId", sid), ("articleId", aid), ("siteFolderId", fid),
                              ("flowDefId", "0"), ("defColumnId", cid)):
            check(all(v == expected for k, v in fields if k == key), "编辑表单编号或工作流不匹配")
        check(data["title"] == row["title"] and data["pageNum"] == "1" and data["publishTime"]
              and not data["pushToOthers"] and not data["pushWeibo"], "标题、分页、日期或推送设置不符")
        check("setAction(updateArticleAndPublishURL)" in page and '"&_method=PUT"' in page,
              "正式发布流程已改变")
        target = link("updateArticleAndPublishURL", "publishArticle")
        source = data["pageContent0"]
        updated = replace_body(source, old, new)
        editor = html.fragment_fromstring(source, create_parent="div")
        check(editor.text_content().strip() == before.strip() and resources(editor) == links,
              "编辑器正文、附件或链接与公开页不一致")
        result["backup"] = backup("article-"+sid, {**result, **{k: data.get(k) for k in
                                    ("pageNum", "pageContent0", "summary", "publishTime")}})
        check(read() == (before, links), "公开页发生变化，未提交")
        fields = [(k, updated if k == "pageContent0" else v) for k, v in fields]
        submitted = True
        check(post(site, target+"&_method=PUT", fields, ref) == b"success", "服务端未确认发布")
    finally:
        if not submitted:
            check(post(site, cancel, [], ref) == b"success", "取消编辑未确认，请核对锁")
    for delay in (0, 2, 5):
        time.sleep(delay)
        if read() == (after, links):
            return result
    raise RuntimeError("公开页回读不一致")


def new_article_form(site, fid, mode, apply):
    root = "_cms/folder/"
    manager = site.route("21", root+"articleManage.jsp", siteFolderId=fid)
    menu = site.s.get(manager)
    check("openEditWindow('新建文档', 0, '1')" in menu, "没有普通文档新建入口")
    links = re.findall(r"'api/articleEdit/new\.rst\?[^']*&defColumnId=(\d+)&siteFolderId=(\d+)'"
                       r'\s*\+\s*"&flowDefId=(\d+)&act=add&artTypeId="', menu)
    check(len(links) == 1 and links[0][1] == fid, "无法确认新建文档的栏目和工作流")
    cid, _, flow = links[0]
    if mode == "publish":
        check(flow == "0" and int(cid) > 0, "未确认默认栏目或需要送审，不能直接发布")
    if apply:
        check("api/addArticleCheck/create.rst?" in menu and 'onclick="checkadd()"' in menu,
              "无法确认新建检查入口")
        endpoint = site.route("21", root+"api/addArticleCheck/create.rst", siteFolderId=fid)
        check(post(site, endpoint, [], manager) == b"success", "后台未允许新建，未提交文章")
    ref = site.route("21", root+"api/articleEdit/new.rst", defColumnId=cid, siteFolderId=fid,
                     flowDefId=flow, act="add", artTypeId=1)
    page = site.s.get(ref)
    doc = html.fromstring(page)
    form, = doc.xpath('//form[@id="articleFM"]')
    check(form.method == "POST" and "var isAddArticle = true;" in page and "var act = 'add';" in page,
          "未确认新建表单")
    fields = form.form_values()
    needed = {"title": "", "pageNum": "1", "pageContent0": "", "artTypeId": "1",
              "pushToOthers": "", "pushWeibo": "", "deliverySiteFolderIds": "",
              "deliveryColumnIds": "", "forcePublish": "", "pubColumn": "", "linkUrl": ""}
    for key, expected in needed.items():
        check([v for k, v in fields if k == key] == [expected], "新建表单字段异常 "+key)
    check(not any(k in ("_p", "_method", "isSaveDraft", "preview", "pushToOther") or
                  (v and k in ("articleId", "siteArticleId", "id", "publishTime", "expTime",
                               "flowId", "thumbImagePath", "thumbImagePath1", "summary",
                               "quoteTitle", "shortTitle", "auxiliaryTitle", "sourceUrl")) or
                  (k.startswith("pageContent") and k != "pageContent0") for k, v in fields),
          "新建表单带有额外操作或已有内容")
    for k, v in (("siteFolderId", fid), ("defColumnId", cid), ("flowDefId", flow)):
        check(all(x == v for name, x in fields if name == k), "表单文件夹、栏目或工作流不符")
    params = {"siteFolderId": fid, "artTypeId": "1", "_p": parse_qs(urlsplit(ref).query)["_p"][0]}
    draft = action(ref, form.get("action"), root+"api/articleEdit/create.rst", params)
    check([v for k, v in fields if k == "oldFormActionUrl"] == [form.get("action")],
          "草稿提交地址不一致")
    if mode == "draft":
        check(doc.xpath('//*[@id="editor_save" and @onclick="saveArticle();" and not(@disabled)]')
              and 'setAction(currentFormActionUrl + "&isSaveDraft=1")' in page, "无法确认草稿保存方式")
        return cid, ref, draft+"&isSaveDraft=1", fields, ""
    check(doc.xpath('//*[@id="editor_publish" and @onclick="publishArticleIsValide();" and not(@disabled)]')
          and "setAction(createArticleAndPublishURL)" in page and "publishArticleValide()" in page,
          "没有可核实的直接发布入口")
    check('var isOpenCheckParam = "1" == "";' in page and 'var isOpenPrivacy = "1" == "";' in page,
          "站点校阅配置变化，请在后台完成审核")
    publish, = re.findall(r"var createArticleAndPublishURL = '([^']+)'", page)
    target = action(ref, publish, root+"api/publishArticle/create.rst", params)
    notice, = re.findall(r"var firstarticleValidte = '([^']+)'", page)
    notice_url = action(ref, notice, root+"articleEditValidte.jsp",
                        {"articleId": "", "siteFolderId": fid, "_p": params["_p"]})
    prompt = site.s.get(notice_url+"&parent=aticleEdit")
    check("parent.publishArticle();" in prompt, "发布检查流程已改变")
    message = html.fromstring(prompt)
    for node in message.xpath("//script|//style"):
        node.drop_tree()
    text = " ".join(message.text_content().split())
    check("发布前请确认" in text, "发布检查提示已改变")
    return cid, ref, target, fields, text


def article_create(site, args, apply):
    fid, mode, title, filename = args
    check(mode in ("draft", "publish"), "新建方式只允许 draft 或 publish")
    check(title and title == title.strip() and len(title.encode("utf-16-le")) <= 500 and
          not re.search(r"[<>\x00-\x1f\x7f]", title), "标题须是 1 到 250 个字符的单行纯文本")
    path = Path(filename)
    check(path.is_file() and path.suffix.lower() == ".txt", "请选择 UTF-8 编码的 .txt 正文")
    body = path.read_text(encoding="utf-8-sig")
    check(body.strip() and not re.search(r"[\x00-\x08\x0b-\x1f\x7f]", body), "正文为空或含控制字符")
    content = "".join("<p>"+(escape(line, quote=False) or "<br>")+"</p>" for line in body.splitlines())
    key = " ".join(title.split())

    def listing():
        return site.run("articles", [fid])["rows"]

    rows = listing()
    check(not any(r["title"] == key for r in rows), "目标文件夹已有同名文章，请先核对")
    cid, ref, target, fields, notice = new_article_form(site, fid, mode, apply)
    result = dict(siteFolderId=fid, columnId=cid, mode=mode, title=title)
    if not apply:
        return {**result, "body": body, "notice": notice}
    if mode == "publish":
        print(json.dumps({**result, "body": body, "notice": notice}, ensure_ascii=False, indent=2),
              file=sys.stderr)
        check(input("完成上述检查并确认公开发布，请输入完整标题，其他输入取消：") == title, "已取消发布")
    rows = listing()
    check(not any(r["title"] == key for r in rows), "提交前发现同名文章，已停止")
    prior = {r["siteArticleId"] for r in rows}
    values = [(k, {"title": title, "pageContent0": content}.get(k, v)) for k, v in fields]
    response = post(site, target, values, ref)
    return verify_created(site, result, response, prior, body)


def verify_created(site, result, response, prior, body):
    fid, mode, title = result["siteFolderId"], result["mode"], result["title"]
    match = re.fullmatch(rb"success(?:,([1-9][0-9]{0,17}))?", response)
    check(match, "未收到明确成功响应，请先回读列表，勿重复新建")
    key = " ".join(title.split())
    rows = site.run("articles", [fid])["rows"]
    matches = [r for r in rows if r["title"] == key and r["siteArticleId"] not in prior]
    check(len(matches) == 1, "新记录未唯一匹配，请核对列表，勿重复新建")
    row = matches[0]
    sid = row["siteArticleId"]
    check(not match[1] or int(match[1]) == sid, "新建响应与列表编号不符，请核对后台")
    if mode == "draft":
        check(row["state"] == "草稿", "未确认草稿状态，请立即核对后台")
    else:
        check(row["state"] in ("定稿", "已发布", "发布"), "列表未确认定稿或发布，请核对后台")
    url = site.route("21", f"_cms/folder/api/siteArticle/{sid}.rst", artTypeName="basicArticle")
    detail = html.fromstring(site.s.get(url))
    check(detail.xpath('//span[@title=$title]', title=title), "详情标题与原稿不一致")
    blocks = detail.find_class("panel-box-p7")
    lines = body.splitlines()
    check(len(blocks) == 1 and not (blocks[0].text or "").strip() and len(blocks[0]) == len(lines),
          "详情正文段落不一致，请核对后台")
    for p, line in zip(blocks[0], lines):
        check(p.tag == "p" and not (p.tail or "").strip() and p.text_content() == line
              and (not len(p) or (not line and len(p) == 1 and p[0].tag == "br")),
              "详情正文与原稿不一致，请核对后台")
    states = detail.xpath('//span[normalize-space(.)="发布状态："]/following-sibling::span[1]/text()')
    expected = "未发布" if mode == "draft" else "已发布"
    check([s.strip() for s in states] == [expected], "详情发布状态与目标不符，请立即核对后台")
    return {**row, **result, "publishState": expected, "bodyVerified": True}


def change(site, cmd, args, apply):
    handler = {"article-create": article_create, "article-replace": article_replace,
               "save-page": save_page, "bind": bind}[cmd]
    try:
        result = handler(site, args, apply)
    except (Exception, KeyboardInterrupt):
        if apply:
            print("操作未验证完成。请回读目标并核对编辑锁，勿自动重试。", file=sys.stderr)
        raise
    return {"status": "已提交并回读" if apply else "预览，未提交", **result}

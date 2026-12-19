#!/usr/bin/env python3
"""WebPlus Pro 山理工版。通过后台当前站点的菜单查询，不保存登录状态。"""
import argparse
import json
import re
import shlex
import sys
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlencode, urlsplit, parse_qs

from lxml import html
from sdut_login import login, site_url
from changes import CHANGES, change


def require(condition, message):
    if not condition:
        raise ValueError(message)


def plain(value):
    if value is None:
        return ""
    text = str(value)
    if "<" in text:
        text = html.fragment_fromstring(text, create_parent="div").text_content()
    return " ".join(text.split())


def rows(data):
    require(isinstance(data, dict) and isinstance(data.get("rows"), list), "响应缺少 rows")
    return data["rows"]


def flatten(nodes):
    require(isinstance(nodes, list), "未收到树形列表")
    for node in nodes:
        yield node
        yield from flatten(node.get("children") or [])


def project(records, keys):
    return [{k: plain(row[k]) if isinstance(row.get(k), str) else row.get(k)
             for k in keys.split()} for row in records]


def number(value):
    require(re.fullmatch(r"[1-9][0-9]{0,17}", str(value)), "编号必须是正整数")
    return int(value)


def articles(fetch):
    found = {}
    total = None
    page = 1
    while True:
        result = fetch(page)
        batch = rows(result)
        size = int(result["total"])
        if total is None:
            total = size
        require(size == total and total >= 0, "翻页时总数发生变化，请重新查询")
        for row in batch:
            key = number(row["id"])
            require(key not in found, "翻页出现重复站内记录，请重新查询")
            found[key] = {"siteArticleId": key, "articleId": number(row["artId"]),
                          "title": plain(row["articleTitle"]), "publishTime": row.get("publishTime"),
                          "state": plain(row.get("state")), "locked": row.get("locked")}
        if len(found) == total:
            return {"total": total, "rows": list(found.values())}
        require(batch and len(found) < total, "分页不完整，已停止")
        page += 1


class Site:
    def __init__(self, session):
        self.s = session
        home = session.get(session.home_url)
        match = re.search(r"left\.jsp\?_p=([^&'\"\s]+)", home)
        require(match and "注销" in home, "无法识别当前站点菜单")
        self.groups = {x.get("id"): x.get("title") for x in html.fromstring(home).xpath(
            '//li[@title and @id and starts-with(@class,"toolbox")]') if x.get("id").isdigit()}
        require(self.groups, "当前账号没有可见菜单组")
        self.context = match[1]
        self.menus = {}
        self.loaded = set()

    def menu(self, group):
        require(group in self.groups, "当前账号没有这个菜单组")
        if group in self.loaded:
            return
        data = self.s.get("/left.jsp?" + urlencode({"_p": self.context, "groupId": group}))
        for node in html.fromstring(data).xpath("//li[@menuid and @url and @title]"):
            if node.get("groupid") == group:
                self.menus[node.get("menuid")] = (group, node.get("title"), site_url(node.get("url")))
        self.loaded.add(group)

    def entry(self, mid):
        self.menu(mid[0])
        require(mid in self.menus, "当前账号没有所需的后台菜单")
        return self.menus[mid][2]

    def route(self, mid, route, **params):
        context = parse_qs(urlsplit(self.entry(mid)).query)["_p"][0]
        return "/_web/" + route + "?" + urlencode({"_p": context, **params})

    def query(self, mid, route, post=None, **params):
        path = self.route(mid, route, **params)
        final, _, body = self.s._request(path, None if post is None else urlencode(post).encode(),
                                         self.entry(mid))
        require(urlsplit(final).path == urlsplit(path).path, "查询被重定向，请确认登录状态")
        try:
            data = json.loads(body.decode("utf-8-sig"))
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError("未返回 JSON，请检查会话和页面版本") from None
        require(isinstance(data, (list, dict)) and not (isinstance(data, dict) and data.get("errMsg")),
                "后台返回错误，已停止")
        return data

    def templates(self):
        page = self.s.get(self.entry("12") + "&groupId=1")
        selected = re.search(r"var\s+selectedTplId\s*=\s*(\d+)", page)
        items = [{"id": number(x.get("id")), "title": x.get("title"),
                  "selected": bool(selected and selected[1] == x.get("id"))}
                 for x in html.fromstring(page).xpath("//li[@isquote and @id and @title]")]
        require(items, "模板页结构不匹配或没有可见模板")
        return items

    def tree(self, kind):
        if kind == "folders":
            return self.query("21", "_cms/folder/api/folder/tree.rst", {}, isNeedShowAllFolder="true")
        if kind == "columns":
            return self.query("11", "_column/api/column/tree.rst", {})
        if kind == "roles":
            return self.query("32", "_permit/role/api/role/tree.rst")
        if kind == "orgs":
            return self.query("31", "_ids/org/api/org/tree.rst")
        raise ValueError("未知树类型")

    def visible_id(self, kind, value):
        target = number(value)
        require(any(str(x.get("id")) == str(target) for x in flatten(self.tree(kind))),
                "编号不在本次可见树中，请先在后台核对站点或展开节点")
        return target

    def page_form(self, records, tid, pid):
        row, = [x for x in records if str(x.get("id")) == str(pid)]
        match = re.search(r"openFullScreen\('([^']+/api/page/edit0\.rst\?[^']+)'", row["action"])
        require(match, "该项没有可用的模板页编辑表单")
        target = site_url(match[1])
        params = parse_qs(urlsplit(target).query)
        require(urlsplit(target).path == "/_web/_tpl/api/page/edit0.rst" and
                params.get("templateId") == [str(tid)] and params.get("pageId") == [str(pid)]
                and params.get("act") == ["edit"] and "_method" not in params, "模板页链接不匹配")
        doc = html.fromstring(self.s.get(target))
        form, = doc.xpath('//form[@id="fm1"]')
        require(form.fields["id"] == str(pid), "返回的模板页编号不匹配")
        return target, form

    def page_source(self, records, tid, pid):
        return self.page_form(records, tid, pid)[1].fields["content"]

    def run(self, cmd, args):
        if cmd == "menus":
            for group in self.groups:
                self.menu(group)
            return [{"group": self.groups[g], "id": k, "title": title, "path": urlsplit(url).path}
                    for k, (g, title, url) in self.menus.items()]
        if cmd == "templates":
            return self.templates()
        if cmd in ("columns", "folders", "roles", "orgs"):
            def branch(node):
                return {"id": node["id"], "name": plain(node["text"]), "state": node.get("state"),
                        "children": [branch(x) for x in node.get("children") or []]}
            return [branch(x) for x in self.tree(cmd)]
        if cmd == "modes":
            data = self.query("12", "sopplus/portlet/api/modeTypes/new.rst")
            require(str(data["resultCode"]) == "0", "设计器未返回模式")
            return [{k: row[k] for k in ("label", "title", "structureTags", "attrTags")}
                    for row in data["result"]["data"]]
        if cmd in ("pages", "bindings", "windows", "pull", "designer", "portlets", "save-page"):
            tid = number(args[0])
            require(tid in [x["id"] for x in self.templates()], "模板不在当前站点列表内")
            if cmd in ("designer", "portlets"):
                data = self.query("12", "sopplus/portlet/api/getPages.rst", templateId=tid)
                require(str(data["resultCode"]) == "0", "设计器未返回页面")
                items = data["result"]["data"]["items"]
                if cmd == "designer":
                    return project(items, "id name type")
                page, = [x for x in items if str(x["id"]) == str(number(args[1]))]
                result = self.query("12", "sopplus/portlet/api/portlets.rst", templateId=tid,
                                    pageId=page["id"], pageType=page["type"])
                require(str(result["resultCode"]) == "0", "设计器未返回组件目录")
                return {k: project(v, "zjid zjmc") for group in result["result"]["data"]
                        for k, v in group.items()}
            if cmd == "bindings":
                tree = self.query("13", "_column/api/columnTpl/tree.rst", templateId=tid)
                result = []
                for node in flatten(tree):
                    item = project([node], "id parentId name mainPage listPage detailPage")[0]
                    for key in ("main", "list", "detail"):
                        link = re.search(r"[?&]pageId=(\d+)", node.get(key+"Oper") or "")
                        item[key+"PageId"] = int(link[1]) if link else None
                    result.append(item)
                return result
            data = self.query("12", "_tpl/api/pages.rst", templateId=tid,
                              configPageVer="null", browserType=-1)
            records = rows(data)
            if cmd == "pages":
                return project(records, "id name fileName type columnId bindPage lastModifiedTime")
            if cmd == "save-page":
                return self.page_form(records, tid, number(args[1]))
            source = self.page_source(records, tid, number(args[1]))
            require(source and source.strip(), "空模板页，不写文件")
            if cmd == "windows":
                return [{"frag": n.get("frag"), "mode": n.get("portletmode")}
                        for n in html.fromstring(source).xpath('//*[@frag]')
                        if re.fullmatch(r"窗口\d+", n.get("frag"))]
            dest = Path(args[2])
            with dest.open("x", encoding="utf-8") as out:
                out.write(source)
            return {"saved": str(dest), "characters": len(source)}
        if cmd == "articles":
            fid = self.visible_id("folders", args[0])
            return articles(lambda page: self.query("21", "_cms/folder/api/articles.rst",
                {"page": page, "rows": 50}, siteFolderId=fid, viewId=0, containChild=0, hasOnlyDraft="false"))
        if cmd == "styles":
            return project(rows(self.query("14","_style/api/moreStyles.rst")), "id name")
        if cmd == "types":
            return project(self.query("33","_permit/permission/api/resType/combobox.rst",{},
                                      authRange="inDomain"), "id text")
        if cmd == "grants":
            who, resource = args
            require(who in ("role","org","user","group"), "对象类型不匹配")
            require(resource and resource in [x["id"] for x in self.run("types", [])], "资源类型不匹配")
            data = self.query("33", "_permit/permission/api/permissions.rst",
                              {"page": 1, "rows": 15, "permObjType": who, "resType": resource})
            rows(data)
            return {"subject": who, "resource": resource, "total": int(data["total"])}
        if cmd == "role-access":
            role = self.visible_id("roles", args[0])
            data = self.query("32", "_permit/role/api/permissions.rst", {"page": 1, "rows": 50}, roleId=role)
            return {"total": int(data["total"]), "firstPage": project(rows(data), "type resource folderName action condition")}
        raise ValueError("未知查询")


COMMANDS = {"menus":"","templates":"","pages":"模板ID","windows":"模板ID 页面ID",
            "designer":"模板ID","portlets":"模板ID 页面ID","modes":"",
            "pull":"模板ID 页面ID 新文件路径","bindings":"模板ID","styles":"",
            "columns":"","folders":"","articles":"文件夹ID","roles":"","orgs":"",
            "types":"","grants":"对象类型 资源类型","role-access":"角色ID", **CHANGES}


def validate(parts):
    require(parts and parts[0] in COMMANDS, "未知命令，请查看 --help")
    cmd, *args = parts
    apply = bool(args and args[-1] == "--apply")
    if apply:
        require(cmd in CHANGES, "仅修改命令支持 --apply")
        args.pop()
    require("--apply" not in args, "--apply 只能在末尾出现一次")
    require(len(args) == len(COMMANDS[cmd].split()), "用法 " + cmd + " " + COMMANDS[cmd])
    for val, label in zip(args, COMMANDS[cmd].split()):
        if label.endswith("ID"):
            number(val)
    if cmd == "article-create":
        require(args[1] in ("draft", "publish"), "新建方式只允许 draft 或 publish")
    return cmd, args, apply


def main():
    p = argparse.ArgumentParser(description="WebPlus Pro。修改默认预览，末尾加 --apply 提交。article-create publish 和 article-replace 提交后会正式发布。",
        epilog="\n".join(k+" "+v+(" [--apply]" if k in CHANGES else "") for k,v in COMMANDS.items()),formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("query", nargs=argparse.REMAINDER)
    args = p.parse_args()
    if args.query:
        validate(args.query)
    site = Site(login())
    while True:
        parts = args.query or shlex.split(input("webplus> "))
        if not parts or parts == ["exit"]:
            break
        try:
            cmd, values, apply = validate(parts)
            result = change(site, cmd, values, apply) if cmd in CHANGES else site.run(cmd, values)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        except ValueError as e:
            if args.query:
                raise
            print(str(e), file=sys.stderr)
        if args.query:
            break


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("已退出。")
    except (ValueError, RuntimeError) as exc:
        sys.exit(str(exc))
    except (KeyError, TypeError, IndexError, AttributeError):
        sys.exit("后台数据结构有变化，未继续。")
    except FileExistsError:
        sys.exit("目标文件已存在，未覆盖。")
    except (OSError, HTTPException):
        sys.exit("无法读取网站或本地文件，请检查连接、证书和文件权限。")

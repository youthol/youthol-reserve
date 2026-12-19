#!/usr/bin/env python3
"""山东理工大学网站群登录。复用 login() 返回的会话，退出后不保存凭据。"""

import getpass
import os
import re
import shutil
import subprocess
import sys
import tempfile
import warnings
from html.parser import HTMLParser
from http.client import HTTPException
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from urllib.request import (BaseHandler, HTTPCookieProcessor, HTTPRedirectHandler,
                            ProxyHandler, Request, build_opener)

ORIGIN = "https://web.sdut.edu.cn"
TUNNEL = os.environ.get("WEBPLUS_TUNNEL", "")


def site_url(path):
    url = urljoin(ORIGIN + "/", path).replace(" ", "%20")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "web.sdut.edu.cn":
        raise ValueError("已阻止向网站群以外的地址发送请求。")
    return url


class Tunnel(BaseHandler):
    def https_request(self, req):
        if TUNNEL:
            if not re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", TUNNEL) or not 1 <= int(TUNNEL.split(":")[1]) <= 65535:
                raise ValueError("WEBPLUS_TUNNEL 应为本机回环地址和端口。")
            req.set_proxy(TUNNEL, "http")
        return req


class Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, site_url(newurl))


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.action = self.image = ""
        self.in_login = False
        self.fields = {}
        self.tokens = {}
        self.feed(html)
        self.close()

    def collect(self, name, value):
        if name and value and re.search(r"token|csrf|xsrf", name, re.I):
            self.tokens[name] = value

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        name = a.get("name")
        if tag == "form" and a.get("id") == "loginForm":
            self.in_login = True
            self.action = a.get("action", "")
        elif tag == "img" and (a.get("src") or "").startswith("/_control/validateimage?"):
            self.image = a["src"]
        elif tag == "input" and a.get("type") == "hidden" and name:
            if self.in_login:
                self.fields[name] = a.get("value", "")
            self.collect(name, a.get("value"))
        elif tag == "meta":
            self.collect(name, a.get("content"))

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_login = False


def encrypt(password, html):
    # 对应页面 RSAUtils.encryptedString 的小端分块和十六进制输出。
    def key(name):
        m = re.search(r"""\bvar\s+""" + name + r"""\s*=\s*['"]([\da-fA-F]+)['"]""", html)
        if not m:
            raise ValueError("登录页缺少 RSA 公钥。")
        return int(m[1], 16)

    exponent, modulus = key("exponent"), key("modulus")
    if not 1024 <= modulus.bit_length() <= 8192 or exponent != 65537:
        raise ValueError("登录页的 RSA 公钥格式已改变。")
    if not password or not password.isascii():
        raise ValueError("当前脚本只支持非空 ASCII 密码。")
    size = 2 * ((modulus.bit_length() - 1) // 16)
    data = password.encode("ascii")
    blocks = []
    for i in range(0, len(data), size):
        block = int.from_bytes(data[i:i + size], "little")
        cipher = format(pow(block, exponent, modulus), "x")
        blocks.append(cipher.zfill((len(cipher) + 3) // 4 * 4))
    return " ".join(blocks)


def read_code(jpeg):
    if os.environ.get("WEBPLUS_OCR") == "1":
        if input("仅授权本机识别当前这一张验证码并登录一次？输入 yes 确认：").strip() != "yes":
            raise RuntimeError("已取消，未提交。")
        try:
            from ddddocr import DdddOcr
        except ImportError:
            raise RuntimeError("未安装 ddddocr。取消 WEBPLUS_OCR 可改用手工输入。") from None
        code = DdddOcr(show_ad=False).classification(jpeg).strip()
        if not re.fullmatch(r"[0-9]{4}", code):
            raise RuntimeError("验证码未识别为四位数字，未提交。")
        return code
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "网站群验证码.jpg"
        path.write_bytes(jpeg)
        if sys.platform == "darwin":
            subprocess.run(["/usr/bin/open", "-g", "-a", "Preview", str(path)], check=True)
        elif os.name == "nt":
            os.startfile(str(path))
        elif shutil.which("xdg-open") and (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
            subprocess.run(["xdg-open", str(path)], check=True)
        else:
            print("请在本机查看临时图片", path)
        return input("请输入图片中的验证码：").strip()


class Session:
    def __init__(self):
        self.cookies = CookieJar()
        self.tokens = {}
        self.home_url = None
        self._opener = build_opener(ProxyHandler({}), Tunnel(), Redirect(),
                                    HTTPCookieProcessor(self.cookies))

    def _request(self, path, data=None, referer=None):
        headers = {"Referer": site_url(referer)} if referer else {}
        if data is not None:
            headers["Origin"] = ORIGIN
        req = Request(site_url(path), data=data, headers=headers)
        try:
            with self._opener.open(req, timeout=20) as response:
                return response.url, response.headers, response.read()
        except HTTPError as exc:
            exc.close()
            if exc.code == 403:
                self.home_url = None
                self.tokens.clear()
                raise RuntimeError("HTTP 403 无权限，请检查校内 IPv4 出口和账号权限。") from None
            raise RuntimeError(f"网站群返回 HTTP {exc.code}。") from None

    def _html(self, path, data=None, referer=None):
        url, headers, body = self._request(path, data, referer)
        html = body.decode(headers.get_content_charset() or "utf-8", errors="replace")
        page = Page(html)
        for name, value in [*headers.items(), *parse_qsl(urlsplit(url).query)]:
            page.collect(name, value)
        return url, html, page

    def get(self, path):
        """在登录会话中获取同站 HTML，遇到重新登录或拒绝访问时停止。"""
        if not self.home_url:
            raise RuntimeError("请先登录。")
        url, html, page = self._html(path, referer=self.home_url)
        if page.in_login or page.action or urlsplit(url).path == "/login.jsp" or "No Permission" in html:
            self.tokens.clear()
            self.home_url = None
            raise RuntimeError("会话已失效或无权访问。")
        self.tokens.update(page.tokens)
        return html


def login():
    """交互登录一次，返回含 Cookie 和页面令牌的 Session。"""
    session = Session()
    url, html, page = session._html("/")
    if (not page.action or urlsplit(site_url(page.action)).path != "/login.jsp"
            or not page.image or page.fields.get("isSubmitted") != "1"):
        raise RuntimeError("无法识别当前网站群登录表单。")
    username = "".join(input("网站群账号：").split())
    if not username:
        raise ValueError("账号不能为空。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = encrypt("".join(getpass.getpass("密码：").split()), html)
        except getpass.GetPassWarning:
            raise RuntimeError("当前终端无法隐藏密码，请在交互式终端运行。") from None
    _, headers, jpeg = session._request(page.image, referer=url)
    if headers.get_content_type() != "image/jpeg" or not jpeg.startswith(b"\xff\xd8\xff"):
        raise RuntimeError("未收到有效的验证码图片。")
    code = read_code(jpeg)
    if not code or any(c.isspace() for c in code):
        raise ValueError("验证码为空或含空格，未提交。")
    fields = dict(page.fields, userName=username, password=password, validateCode=code)
    home, html, result = session._html(page.action, urlencode(fields).encode("ascii"), url)
    if result.action or urlsplit(home).path == "/login.jsp":
        raise RuntimeError("仍在登录页，请核对账号、密码和验证码。")
    if (urlsplit(home).path != "/index.jsp" or "No Permission" in html
            or "注销" not in html or not any(x in html for x in ("内容管理", "网站建设", "权限管理", "组件管理", "系统管理"))
            or not list(session.cookies)):
        raise RuntimeError("没有确认进入后台，已停止。")
    session.tokens = result.tokens
    session.home_url = home
    return session


if __name__ == "__main__":
    try:
        session = login()
        print("登录成功，已进入网站群后台。")
        print("会话 Cookie 名称：", "、".join(sorted({c.name for c in session.cookies})))
        print("页面及响应令牌名称：", "、".join(sorted(session.tokens)) or "未发现")
    except (KeyboardInterrupt, EOFError):
        sys.exit("已取消。")
    except (RuntimeError, ValueError) as error:
        sys.exit(str(error))
    except subprocess.CalledProcessError:
        sys.exit("无法打开验证码预览，未提交。")
    except (OSError, HTTPException):
        sys.exit("连接失败，请检查校园网、隧道和网站证书。")

"""HTTP 请求、串行限速和 CAS 登录，共用一个会话。"""
import getpass
import os
import sys
import random
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from http.cookies import SimpleCookie
from urllib.parse import urlencode, urljoin, urlsplit

import requests
from config import BEIJING, log
from parsers import parse_execution, requires_captcha

CAS = "https://sso.buaa.edu.cn/login"


def quiet_hours():
    return datetime.now(BEIJING).hour < 7


def retry_after(value):
    if not value:
        return 0
    try:
        if value.strip().isdigit():
            return int(value)
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return 0


class Client:
    def __init__(self, cfg):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.headers["User-Agent"] = cfg["userAgent"]
        self.next_at = 0.0
        self.deadline = None
        self.authenticated = False
        self.department_page = None

    def request(self, method, path, **kwargs):
        base = self.cfg["base"].rstrip("/")
        url = path if path.startswith(("https://", "http://")) else base + path
        target, origin = urlsplit(url), urlsplit(base)
        if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
            raise ValueError("拒绝向医院以外的地址发送会话请求。")
        delay = max(0, self.next_at - time.monotonic())
        if self.deadline is not None:
            delay = min(delay, max(0, self.deadline - time.time()))
        if delay:
            time.sleep(delay)
        if self.deadline is not None and time.time() >= self.deadline:
            raise TimeoutError("已到截止时间，停止请求。")
        try:
            response = self.session.request(method, url, timeout=15, allow_redirects=False, **kwargs)
            if not response.encoding or response.encoding.lower() == "iso-8859-1":
                response.encoding = "utf-8"
            response.raise_for_status()
            if response.is_redirect:
                raise requests.HTTPError("医院返回重定向，请检查登录状态。", response=response)
            return response
        finally:
            gap = (self.cfg["minRequestIntervalMs"] + random.random() * self.cfg["jitterMs"]) / 1000
            self.next_at = time.monotonic() + gap

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, data):
        return self.request("POST", path, data=data, headers={"X-Requested-With": "XMLHttpRequest"})

    def close(self):
        self.session.close()


    def _follow(self, url, user_agent):
        for _ in range(13):
            response = self.session.get(url, headers={"User-Agent": user_agent}, timeout=15, allow_redirects=False)
            response.encoding = "utf-8"
            if response.status_code not in (301, 302, 303, 307, 308) or not response.headers.get("Location"):
                return response
            url = urljoin(response.url, response.headers["Location"])
            if urlsplit(url).scheme != "https":
                raise ValueError("CAS 重定向不是 HTTPS，停止登录。")
        raise requests.TooManyRedirects("CAS 重定向次数过多，停止登录。")


    def _check_session(self):
        try:
            response = self.get("/opregister/choosedept?v=5")
        except requests.HTTPError as error:
            if error.response.status_code == 401 or error.response.is_redirect:
                return False
            raise
        if parse_execution(response.text):
            return False
        self.authenticated = True
        self.department_page = {"text": response.text, "at": time.monotonic()}
        return True


    def ensure_session(self, refresh=False):
        if self.authenticated and not refresh:
            return
        if refresh or self.cfg["cookie"]:
            if self.cfg["cookie"] and not self.authenticated:
                cookies = SimpleCookie()
                cookies.load(self.cfg["cookie"])
                for name, item in cookies.items():
                    self.session.cookies.set(name, item.value, domain=urlsplit(self.cfg["base"]).hostname, path="/")
            if self._check_session():
                return
            if not self.cfg["username"]:
                raise RuntimeError("医院会话已失效，请重新登录。")
            log("会话已失效，改用账号密码登录。")
        if not self.cfg["username"]:
            raise ValueError("配置缺少 username 或有效 cookie。")
        password = os.environ.get("BUAA_PASSWORD") or self.cfg["password"]
        if not password:
            if not sys.stdin.isatty():
                raise ValueError("没有密码，请设置 BUAA_PASSWORD 或配置 password。")
            password = getpass.getpass("CAS 密码: ")
        first = self._follow(CAS + "?" + urlencode({"service": self.cfg["casService"]}), self.cfg["casUserAgent"])
        if first.status_code != 200:
            raise RuntimeError(f"CAS 登录页返回 HTTP {first.status_code}。")
        if requires_captcha(first.text):
            raise RuntimeError("CAS 要求图形验证码，请在官方页面处理或改用 cookie。")
        execution = parse_execution(first.text)
        if not execution:
            raise RuntimeError("CAS 登录页缺少 execution，页面结构可能已变化。")
        log("CAS 登录中...")
        response = self.session.post(first.url, data={
            "username": self.cfg["username"], "password": password, "type": "username_password",
            "execution": execution, "_eventId": "submit", "submit": "LOGIN",
        }, headers={"User-Agent": self.cfg["casUserAgent"], "Referer": first.url}, timeout=15, allow_redirects=False)
        response.encoding = "utf-8"
        if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
            destination = urljoin(response.url, response.headers["Location"])
            if urlsplit(destination).scheme != "https":
                raise ValueError("CAS 返回了非 HTTPS 跳转，停止。")
            response = self._follow(destination, self.cfg["userAgent"])
        response.raise_for_status()
        if requires_captcha(response.text) or parse_execution(response.text):
            raise RuntimeError("CAS 登录失败或要求验证码，请检查账号并在官方页面处理。")
        host = urlsplit(self.cfg["base"]).hostname
        if not any(cookie.name == "PHPSESSID" and (host == cookie.domain.lstrip(".")
                   or host.endswith("." + cookie.domain.lstrip("."))) and not cookie.is_expired()
                   for cookie in self.session.cookies):
            raise RuntimeError("CAS 登录后未获得医院 PHPSESSID。")
        log("登录成功，已获得医院会话。")
        if not self._check_session():
            raise RuntimeError("CAS 登录后医院会话仍无效。")

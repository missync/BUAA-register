"""纯解析函数，不请求网络，不执行页面中的 JavaScript。"""
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit


class _Elements(HTMLParser):
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.items, self.stack = [], []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        item = {"tag": tag, "attrs": dict(attrs), "text": "",
                "parent": self.stack[-1] if self.stack else None}
        self.items.append(item)
        if tag not in {"input", "img", "br", "hr", "meta", "link", "source", "area", "wbr", "embed", "param", "col", "base", "track"}:
            self.stack.append(item)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i]["tag"] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        for item in self.stack:
            item["text"] += data


def elements(text):
    return _Elements(text or "").items


def requires_captcha(html):
    return bool(re.search(r"config\.captcha\s*=\s*true", html) or any(
        item["attrs"].get("id") in ("captchaParent", "captcha")
        and re.search(r"display\s*:\s*(block|inline)", item["attrs"].get("style") or "", re.I)
        for item in elements(html)))


def split_args(text):
    result, current, quote, escaped, depth = [], [], None, False, 0
    for char in text:
        if quote:
            if escaped:
                current.append(char)
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            else:
                current.append(char)
        elif char in "\"'":
            quote = char
        elif char == "," and depth == 0:
            result.append(unescape("".join(current).strip()))
            current = []
        else:
            depth += (char in "({[") - (char in ")}]")
            current.append(char)
    result.append(unescape("".join(current).strip()))
    return result


def balanced(text, start, opening="(", closing=")"):
    """start 位于开括号之后；返回其内容，保留字符串中的括号。"""
    depth, quote, escaped = 1, None, False
    for index in range(start, len(text)):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if not depth:
                return text[start:index]
    return None


def parse_execution(html):
    return next((item["attrs"].get("value") for item in elements(html)
                 if item["tag"] == "input" and item["attrs"].get("name") == "execution"), None)


def parse_links(html, base):
    root, entries = urlsplit(base), []
    prefix = root.path.rstrip("/") + "/opregister/choosedoctor/"
    links = []
    for item in elements(html):
        attrs = item["attrs"]
        value = attrs.get("data-url") or attrs.get("data-href") or attrs.get("href")
        if value:
            links.append((value, attrs.get("data-dept") or " ".join(item["text"].split())))
    links.extend((m, "") for m in re.findall(r'''location\.href\s*=\s*["']([^"']+)["']''', html or ""))
    for value, label in links:
        url = urljoin(base.rstrip("/") + "/", value)
        target = urlsplit(url)
        if (target.scheme, target.netloc) != (root.scheme, root.netloc) or not target.path.startswith(prefix):
            continue
        raw = target.path[len(prefix):].rstrip("/")
        if not raw or "/" in raw:
            continue
        code = unquote(raw)
        existing = next((entry for entry in entries if entry["departmentCode"] == code), None)
        if existing:
            existing["label"] = existing["label"] or label
        else:
            entries.append({"departmentCode": code, "url": url, "label": label})
    return entries


def parse_departments(html, base):
    rows = []
    for item in elements(html):
        match = re.search(r'''chooseDisOrNor\(\s*["'](\d+)["']''', item["attrs"].get("onclick") or "")
        name = " ".join(item["text"].split())
        if match and name and not any(row["locId"] == match[1] for row in rows):
            rows.append({"locId": match[1], "name": name, "entries": []})
    for entry in parse_links(html, base):
        if entry["label"]:
            row = next((r for r in rows if r["name"] == entry["label"]), None)
            if row:
                row["entries"].append(entry)
            else:
                rows.append({"locId": "", "name": entry["label"], "entries": [entry]})
    return rows


FIELDS = ("timeRangeStr", "doctor", "title", "expert", "dept", "admTime", "weekday",
          "scheduleCode", "fee", "status", "presentation")


def parse_cards(html):
    text, cards, seen = unescape(html or ""), [], set()
    for match in re.finditer(r"\bshowTimeRange\s*\(", text):
        if re.search(r"function\s*$", text[:match.start()]):
            continue
        content = balanced(text, match.end())
        args = split_args(content) if content is not None else []
        if len(args) < 8:
            continue
        card = dict(zip(FIELDS, (args + [""] * len(FIELDS))[:len(FIELDS)]))
        key = tuple(card[k] for k in ("scheduleCode", "doctor", "admTime", "timeRangeStr"))
        if key not in seen:
            seen.add(key)
            cards.append(card)
    return cards


def parse_patient(html):
    match = re.search(r"\bvar\s+patInfo\s*=\s*\{", html)
    body = balanced(html, match.end(), "{", "}") if match else None
    return dict(re.findall(r'''["'](\w+)["']\s*:\s*["']([^"']*)["']''', body or ""))


def parse_slots(html):
    slots = []
    for item in elements(html):
        value = item["attrs"].get("data", "") or ""
        if re.fullmatch(r"\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}", value.strip()):
            value = re.sub(r"\s+", "", value)
            if value not in slots:
                slots.append(value)
    return slots


def parse_cancel_candidates(html, page_url, trade_no):
    candidates, seen = [], set()

    def add(candidate):
        target = urlsplit(candidate["url"])
        identifiers = [unquote(part) for part in target.path.split("/")]
        identifiers += [value for _, value in parse_qsl(target.query)]
        identifiers += [str(value) for value in candidate.get("data", {}).values()]
        if str(trade_no) not in identifiers:
            return
        # 只接受这笔订单所在区域明确显示待支付的取消入口。
        node = item
        while node:
            text = node["text"]
            if re.search(r"已支付|支付成功|已缴费|已取消|已退款|已失效|已过期", text):
                return
            if re.search(r"待支付|未支付|待付费|未付费|待缴费|未缴费", text):
                break
            node = node["parent"]
        else:
            return
        key = (candidate["method"], candidate["url"], tuple(sorted(candidate.get("data", {}).items())))
        if key not in seen:
            seen.add(key)
            candidates.append(candidate)

    for item in elements(html):
        attrs = item["attrs"]
        href = attrs.get("href") or attrs.get("data-url") or ""
        text = " ".join(item["text"].split())
        if href and not href.lower().startswith("javascript:") and (
                re.search(r"cancel|tuihao|refund|退号|取消", href, re.I) or
                (item["tag"] == "a" and re.search(r"取消|退号", text))):
            add({"url": urljoin(page_url, href), "method": "GET"})
        call = attrs.get("onclick") or ""
        if not re.search(r"cancel|tuihao|refund|退号|取消", call, re.I):
            continue
        invoked = re.fullmatch(r"\s*([\w$]+)\s*\((.*?)\)\s*;?\s*", call, re.S)
        function = re.search(r"function\s+" + re.escape(invoked[1]) + r"\s*\(([^)]*)\)\s*\{", html) if invoked else None
        body = balanced(html, function.end(), "{", "}") if function else None
        endpoint = (re.search(r'''\$\.(post|get)\s*\(\s*["']([^"']+)["']''', body or "") or
                    re.search(r'''(?:url\s*:|location\.href\s*=)\s*["']([^"']+)["']''', body or ""))
        if not endpoint:
            continue
        url = endpoint[2] if endpoint.lastindex == 2 else endpoint[1]
        method = endpoint[1].upper() if endpoint.lastindex == 2 else ("GET" if "location.href" in endpoint[0] else "POST")
        explicit = re.search(r'''(?:type|method)\s*:\s*["'](GET|POST)["']''', body, re.I)
        if explicit:
            method = explicit[1].upper()
        params, arguments = [p.strip() for p in function[1].split(",")], split_args(invoked[2])
        mapped = dict(zip(params, arguments))
        data_match = re.search(r"(?:\$\.(?:post|get)\s*\([^,]+,\s*|data\s*:\s*)(\{[^}]*\})", body, re.S)
        data = {}
        if data_match:
            for pair in data_match[1][1:-1].split(","):
                key, separator, value = pair.partition(":")
                if not separator:
                    continue
                key, value = key.strip().strip("\"'"), value.strip()
                if re.fullmatch(r'''["'].*["']''', value, re.S):
                    data[key] = value[1:-1]
                elif value in mapped:
                    data[key] = mapped[value]
                elif re.fullmatch(r"-?\d+(?:\.\d+)?", value):
                    data[key] = value
                else:
                    # 不完整的表单不能作为可直接执行的取消候选。
                    data = None
                    break
        if data is not None:
            add({"url": urljoin(page_url, url), "data": data, "method": method})
    return candidates

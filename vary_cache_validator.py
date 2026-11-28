"""Vary 缓存键验证器。

模拟代理缓存以 URL 为主键、源站响应带 Vary 的场景，验证代理对请求头做
规范化 / 转换后是否把不同变体折叠到同一缓存键，并计算每个请求真正应该
命中的变体键。

只做纯计算，不发送任何真实 HTTP 请求。

兼容 Python 3.8.2。
"""

import re

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

MISSING = "<missing>"          # 请求中缺失的 header 在变体键中的占位符
VARY_STAR = "<vary-star>"      # Vary: * 的占位符，表示不可复用

# RFC 7230 token 字符集，用于校验 Vary 中的字段名是否合法
_TCHAR = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

# 合并重复字段时不能用逗号拼接的 header（RFC 7230 例外）
_NO_COMMA_COMBINE = frozenset(["set-cookie"])

# 内容协商相关、需要按 q 值解析的 header
_QVALUE_HEADERS = frozenset([
    "accept", "accept-encoding", "accept-language", "accept-charset",
])


# ---------------------------------------------------------------------------
# Header 规范化
# ---------------------------------------------------------------------------

def normalize_headers(headers):
    """把任意形态的 header 列表规范化为 {小写名: 合并后的值}。

    输入: [(name, value), ...] 或 {name: value}。
    - 字段名大小写不敏感，统一转小写；
    - 去掉值两端的 OWS（可选空白）；
    - 重复字段按 RFC 7230 用 ", " 合并（set-cookie 除外，保留 " | " 分隔）。
    """
    if hasattr(headers, "items"):
        items = list(headers.items())
    else:
        items = list(headers)

    normalized = {}
    for name, value in items:
        if not isinstance(name, str) or not name.strip():
            continue
        key = name.strip().lower()
        val = "" if value is None else str(value).strip(" \t")
        if key in normalized:
            if key in _NO_COMMA_COMBINE:
                normalized[key] = normalized[key] + " | " + val
            else:
                normalized[key] = normalized[key] + ", " + val
        else:
            normalized[key] = val
    return normalized


def _parse_qvalues(value):
    """解析带 q 值的协商 header，返回 {token: q}，q=0 的项被丢弃。"""
    result = {}
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        token, _, params = part.partition(";")
        token = token.strip().lower()
        if not token:
            continue
        q = 1.0
        for param in params.split(";"):
            param = param.strip()
            if param.lower().startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        if q <= 0.0:
            result.pop(token, None)
        else:
            result[token] = max(q, result.get(token, 0.0))
    return result


def canonical_negotiation_value(name, value):
    """把内容协商 header 规范成与顺序无关的形式。

    例如 "gzip, br" 与 "br;q=1, gzip;q=1" 规范化后相同——
    源站对二者会选择同一个变体，因此应得到同一个缓存键。
    """
    parsed = _parse_qvalues(value)
    return ";".join(
        "%s;q=%g" % (token, parsed[token]) for token in sorted(parsed)
    )


def canonical_header_value(name, value):
    """按字段语义规范化单个 header 值。"""
    if name in _QVALUE_HEADERS:
        return canonical_negotiation_value(name, value)
    # 普通逗号列表：去掉每项两端空白，保持顺序
    return ",".join(piece.strip() for piece in value.split(","))


# ---------------------------------------------------------------------------
# Vary 解析
# ---------------------------------------------------------------------------

class VarySpec(object):
    """解析后的 Vary 头。

    fields: 排序去重后的字段名列表（小写）。
    star:   是否为 Vary: *（响应不可被后续请求复用）。
    errors: 解析中发现的非法字段名。
    """

    def __init__(self, fields, star=False, errors=None):
        self.fields = tuple(fields)
        self.star = star
        self.errors = list(errors or [])

    def __repr__(self):
        return "VarySpec(fields=%r, star=%r, errors=%r)" % (
            self.fields, self.star, self.errors)


def parse_vary(vary_value):
    """解析 Vary 头，容忍大小写与多余空白，记录非法字段名。"""
    if vary_value is None:
        return VarySpec(())
    fields = []
    errors = []
    star = False
    for raw in vary_value.split(","):
        token = raw.strip()
        if not token:
            continue
        if token == "*":
            star = True
            continue
        lowered = token.lower()
        if not _TCHAR.match(token):
            errors.append("invalid vary field: %r" % token)
            continue
        if lowered not in fields:
            fields.append(lowered)
    return VarySpec(sorted(fields), star=star, errors=errors)


# ---------------------------------------------------------------------------
# 代理转换
# ---------------------------------------------------------------------------

class ProxyTransform(object):
    """对请求头的一次代理改写。"""

    def __init__(self, name, func):
        self.name = name
        self.func = func

    def apply(self, headers):
        """headers 为规范化后的 dict，返回新的 dict。"""
        return self.func(dict(headers))

    def __repr__(self):
        return "ProxyTransform(%s)" % self.name


def lowercase_names():
    return ProxyTransform("lowercase-names",
                          lambda h: {k.lower(): v for k, v in h.items()})


def inject_accept_encoding(value="gzip"):
    """客户端没发 Accept-Encoding 时，代理注入一个默认值。"""

    def _inject(headers):
        if "accept-encoding" not in headers:
            headers["accept-encoding"] = value
        return headers

    return ProxyTransform("inject-accept-encoding(%s)" % value, _inject)


def remove_header(name):
    lowered = name.lower()

    def _remove(headers):
        headers.pop(lowered, None)
        return headers

    return ProxyTransform("remove-header(%s)" % lowered, _remove)


def collapse_accept_encoding():
    """把 Accept-Encoding 粗暴折叠成单个值（有问题的代理行为）。"""

    def _collapse(headers):
        if "accept-encoding" in headers:
            first = headers["accept-encoding"].split(",")[0].strip()
            headers["accept-encoding"] = first
        return headers

    return ProxyTransform("collapse-accept-encoding", _collapse)


# ---------------------------------------------------------------------------
# 缓存键计算
# ---------------------------------------------------------------------------

def compute_variant_key(url, vary, headers):
    """按 Vary 计算请求应命中的变体键。

    vary 为 VarySpec；headers 为规范化后的请求头 dict。
    缺失的 header 用 MISSING 占位，保证 "缺失" 与 "空值" 是不同的变体。
    """
    if vary.star:
        return "%s|%s" % (url, VARY_STAR)
    parts = [url]
    for field in vary.fields:
        if field in headers:
            value = canonical_header_value(field, headers[field])
        else:
            value = MISSING
        parts.append("%s=%s" % (field, value))
    return "|".join(parts)


def compute_proxy_key(url, headers):
    """代理实际使用的主键：只有 URL（问题所在）。"""
    return url


# ---------------------------------------------------------------------------
# 请求 / 响应 / 报告
# ---------------------------------------------------------------------------

class Request(object):
    """一次请求：URL + 原始 header + 代理规范化/转换后的 header。"""

    def __init__(self, url, original_headers, transforms=None):
        self.url = url
        self.original = normalize_headers(original_headers)
        self.transforms = list(transforms or [])
        normalized = dict(self.original)
        for transform in self.transforms:
            normalized = transform.apply(normalized)
        self.normalized = normalize_headers(normalized)


class Response(object):
    """源站响应：状态码 + 响应头（含 Vary / Content-Encoding）。"""

    def __init__(self, status, headers, body=""):
        self.status = status
        self.headers = normalize_headers(headers)
        self.body = body
        self.vary = parse_vary(self.headers.get("vary"))
        self.content_encoding = self.headers.get("content-encoding")


class ValidationReport(object):
    """单个请求的验证结果。"""

    def __init__(self, request, response):
        self.url = request.url
        self.expected_key = compute_variant_key(
            request.url, response.vary, request.original)
        self.proxy_key = compute_proxy_key(request.url, request.normalized)
        self.vary_fields = response.vary.fields
        self.vary_errors = list(response.vary.errors)
        self.uncacheable = response.vary.star
        # 代理转换是否改动了参与变体计算的 header
        self.collapsed = self._detect_collapse(request, response.vary)

    def _detect_collapse(self, request, vary):
        collapsed = []
        for field in vary.fields:
            before = request.original.get(field, MISSING)
            after = request.normalized.get(field, MISSING)
            if before != after:
                collapsed.append(field)
        return collapsed

    @property
    def wrong_hit_risk(self):
        """代理键无法区分本请求的变体时，存在错误命中风险。"""
        return self.uncacheable or bool(self.collapsed)

    def __repr__(self):
        return "ValidationReport(url=%r, expected=%r, collapsed=%r)" % (
            self.url, self.expected_key, self.collapsed)


# ---------------------------------------------------------------------------
# 缓存模拟与验证器
# ---------------------------------------------------------------------------

class CacheEntry(object):
    def __init__(self, request, response):
        self.expected_key = compute_variant_key(
            request.url, response.vary, request.original)
        self.vary = response.vary
        self.response = response


class SimulatedCache(object):
    """以 URL 为主键的代理缓存（复现错误行为）。"""

    def __init__(self):
        self._entries = {}

    def store(self, request, response):
        self._entries[request.url] = CacheEntry(request, response)

    def lookup(self, url):
        return self._entries.get(url)

    def keys_for_url(self, url):
        return [url] if url in self._entries else []

    def invalidate_url(self, url):
        self._entries.pop(url, None)


class CacheKeyValidator(object):
    """对一串 请求/响应 交互做缓存键验证。"""

    def __init__(self, transforms=None):
        self.transforms = list(transforms or [])
        self.cache = SimulatedCache()
        self.reports = []
        self.wrong_hits = []
        self.split_keys = {}
        self.invalidations = []
        self.vary_errors = []

    def process(self, url, original_headers, response):
        """处理一次 请求 -> 源站响应 的完整交互。"""
        request = Request(url, original_headers, self.transforms)
        report = ValidationReport(request, response)
        self.reports.append(report)

        if response.vary.errors:
            self.vary_errors.extend(response.vary.errors)

        cached = self.cache.lookup(url)
        if cached is not None:
            # 1) Vary 变化 -> 旧条目失效范围
            if cached.vary.fields != response.vary.fields:
                self.invalidations.append({
                    "url": url,
                    "reason": "vary-changed",
                    "old_vary": cached.vary.fields,
                    "new_vary": response.vary.fields,
                    "scope": self.cache.keys_for_url(url),
                })
                self.cache.invalidate_url(url)
            # 2) 错误命中：缓存条目的变体键与本请求应命中的键不一致
            elif cached.expected_key != report.expected_key:
                self.wrong_hits.append({
                    "url": url,
                    "served_key": cached.expected_key,
                    "expected_key": report.expected_key,
                    "content_encoding": cached.response.content_encoding,
                })

        # 3) 应拆分的键：同一 URL 下出现过的不同变体键
        bucket = self.split_keys.setdefault(url, [])
        if report.expected_key not in bucket:
            bucket.append(report.expected_key)

        self.cache.store(request, response)
        return report

    def summary(self):
        return {
            "wrong_hits": self.wrong_hits,
            "split_keys": {
                url: keys for url, keys in self.split_keys.items()
                if len(keys) > 1
            },
            "invalidations": self.invalidations,
            "vary_errors": self.vary_errors,
        }

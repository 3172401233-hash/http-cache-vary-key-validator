# http-cache-vary-key-validator

验证 Vary 缓存键、代理改写和变体选择。

## 背景

代理缓存以 URL 作为主键，但源站响应带有 `Vary`。请求头被代理规范化 /
改写（如注入 `Accept-Encoding: gzip`、删除或折叠字段）后，本应属于不同
变体的请求命中了同一条缓存，产生错误命中。

本工具对每个请求做纯计算验证：根据 **原始** 请求头和响应的 `Vary`
算出该请求真正应命中的变体键，与代理实际使用的键（仅 URL）对比，
输出错误命中、应拆分的键和 Vary 变化时的失效范围。

## 重要说明

**本工具不发送任何真实 HTTP 请求。** 所有输入（URL、请求头、响应头、
代理转换）都以 Python 数据结构传入，所有计算在本地完成。

## 功能

- Header 规范化：字段名大小写不敏感、去除 OWS、重复字段按 RFC 7230
  合并（`Set-Cookie` 例外）。
- Vary 解析：容忍大小写与空白，去重排序；识别 `Vary: *`（不可复用）；
  非法字段名记入错误。
- 内容协商：`Accept` / `Accept-Encoding` 等按 q 值解析，与书写顺序无关；
  `q=0` 的编码被丢弃；缺失 header 与空值是不同变体。
- 代理转换：注入 / 删除 / 折叠 `Accept-Encoding` 等可组合的转换器。
- 输出：
  - `wrong_hits`：缓存条目的变体键与请求应命中的键不一致的记录；
  - `split_keys`：同一 URL 下应拆分的所有变体键；
  - `invalidations`：Vary 变化时需要失效的缓存范围；
  - `vary_errors`：响应中非法的 Vary 字段。

## 用法

```python
from vary_cache_validator import (
    CacheKeyValidator, Response, inject_accept_encoding,
)

validator = CacheKeyValidator(transforms=[inject_accept_encoding("gzip")])
url = "http://example.com/api/data"
resp = Response(200, {"Vary": "Accept-Encoding", "Content-Encoding": "gzip"})

validator.process(url, {"Accept-Encoding": "gzip"}, resp)
validator.process(url, {}, resp)  # 客户端未声明 gzip，却命中 gzip 变体

print(validator.summary()["wrong_hits"])
```

## 测试

```sh
python -m unittest
```

代码兼容 Python 3.8.2（不使用 3.9+ 语法）。测试覆盖 header 规范化、
Vary 解析与 Vary 变化失效、内容协商和压缩变体（gzip / br / 缺失）。

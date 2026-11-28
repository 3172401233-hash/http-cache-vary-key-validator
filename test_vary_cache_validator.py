# -*- coding: utf-8 -*-
"""vary_cache_validator 的单元测试（python -m unittest）。"""

import unittest

from vary_cache_validator import (
    MISSING,
    VARY_STAR,
    CacheKeyValidator,
    Request,
    Response,
    canonical_header_value,
    collapse_accept_encoding,
    compute_variant_key,
    inject_accept_encoding,
    normalize_headers,
    parse_vary,
    remove_header,
)

URL = "http://example.com/api/data"


def gzip_response(vary="Accept-Encoding"):
    return Response(200, {
        "Vary": vary,
        "Content-Encoding": "gzip",
    }, body="gzip-body")


class HeaderNormalizationTest(unittest.TestCase):
    def test_names_are_case_insensitive(self):
        result = normalize_headers({"Accept-Encoding": "gzip"})
        self.assertEqual(result, {"accept-encoding": "gzip"})

    def test_dict_and_list_input_equivalent(self):
        from_dict = normalize_headers({"Accept": "text/html"})
        from_list = normalize_headers([("Accept", "text/html")])
        self.assertEqual(from_dict, from_list)

    def test_duplicate_fields_combined_with_comma(self):
        result = normalize_headers([
            ("Accept", "text/html"),
            ("accept", "application/json"),
        ])
        self.assertEqual(result["accept"], "text/html, application/json")

    def test_set_cookie_not_comma_combined(self):
        result = normalize_headers([
            ("Set-Cookie", "a=1"),
            ("set-cookie", "b=2"),
        ])
        self.assertEqual(result["set-cookie"], "a=1 | b=2")

    def test_optional_whitespace_stripped(self):
        result = normalize_headers({"X-Foo": "  bar\t"})
        self.assertEqual(result["x-foo"], "bar")

    def test_missing_header_uses_sentinel_in_key(self):
        vary = parse_vary("Accept-Encoding")
        with_header = compute_variant_key(URL, vary, {"accept-encoding": ""})
        without_header = compute_variant_key(URL, vary, {})
        self.assertNotEqual(with_header, without_header)
        self.assertIn(MISSING, without_header)


class VaryParsingTest(unittest.TestCase):
    def test_case_and_whitespace_tolerated(self):
        vary = parse_vary(" Accept-Encoding , USER-AGENT ")
        self.assertEqual(vary.fields, ("accept-encoding", "user-agent"))

    def test_duplicate_fields_deduplicated(self):
        vary = parse_vary("Accept, accept, ACCEPT")
        self.assertEqual(vary.fields, ("accept",))

    def test_none_vary_has_no_fields(self):
        self.assertEqual(parse_vary(None).fields, ())

    def test_star_marks_uncacheable(self):
        vary = parse_vary("*")
        self.assertTrue(vary.star)
        key = compute_variant_key(URL, vary, {"accept": "x"})
        self.assertIn(VARY_STAR, key)

    def test_invalid_field_names_recorded(self):
        vary = parse_vary("Accept-Encoding, Bad Header, Worse@Header!")
        self.assertEqual(vary.fields, ("accept-encoding",))
        self.assertEqual(len(vary.errors), 2)

    def test_empty_tokens_ignored(self):
        vary = parse_vary("Accept,, ,")
        self.assertEqual(vary.fields, ("accept",))
        self.assertEqual(vary.errors, [])


class ContentNegotiationTest(unittest.TestCase):
    def test_accept_encoding_order_insensitive(self):
        first = canonical_header_value("accept-encoding", "gzip, br")
        second = canonical_header_value("accept-encoding", "br;q=1.0, gzip;q=1")
        self.assertEqual(first, second)

    def test_q_zero_dropped(self):
        value = canonical_header_value("accept-encoding", "gzip, br;q=0")
        self.assertNotIn("br", value)

    def test_distinct_encodings_distinct_keys(self):
        vary = parse_vary("Accept-Encoding")
        gzip_key = compute_variant_key(URL, vary, {"accept-encoding": "gzip"})
        br_key = compute_variant_key(URL, vary, {"accept-encoding": "br"})
        self.assertNotEqual(gzip_key, br_key)

    def test_non_negotiation_header_keeps_order(self):
        value = canonical_header_value("via", "1.1 a, 1.0 b")
        self.assertEqual(value, "1.1 a,1.0 b")


class ProxyTransformTest(unittest.TestCase):
    def test_inject_accept_encoding_collapses_variants(self):
        request = Request(URL, {}, transforms=[inject_accept_encoding("gzip")])
        self.assertNotIn("accept-encoding", request.original)
        self.assertEqual(request.normalized["accept-encoding"], "gzip")

    def test_remove_header_transform(self):
        request = Request(
            URL, {"Accept-Encoding": "gzip"},
            transforms=[remove_header("Accept-Encoding")])
        self.assertNotIn("accept-encoding", request.normalized)

    def test_collapse_accept_encoding_keeps_first_only(self):
        request = Request(
            URL, {"Accept-Encoding": "gzip, br"},
            transforms=[collapse_accept_encoding()])
        self.assertEqual(request.normalized["accept-encoding"], "gzip")


class ValidatorTest(unittest.TestCase):
    def test_compression_variants_split_keys(self):
        validator = CacheKeyValidator()
        validator.process(URL, {"Accept-Encoding": "gzip"}, gzip_response())
        validator.process(URL, {"Accept-Encoding": "br"}, gzip_response())
        validator.process(URL, {}, gzip_response())
        summary = validator.summary()
        self.assertEqual(len(summary["split_keys"][URL]), 3)

    def test_wrong_hit_when_proxy_collapses_encoding(self):
        # 代理把缺失 Accept-Encoding 的请求改写成 gzip，
        # 以 URL 为主键的缓存会把 gzip 变体发给不支持 gzip 的客户端。
        validator = CacheKeyValidator(transforms=[inject_accept_encoding("gzip")])
        validator.process(URL, {"Accept-Encoding": "gzip"}, gzip_response())
        report = validator.process(URL, {}, gzip_response())
        summary = validator.summary()
        self.assertEqual(len(summary["wrong_hits"]), 1)
        hit = summary["wrong_hits"][0]
        self.assertEqual(hit["content_encoding"], "gzip")
        self.assertIn(MISSING, hit["expected_key"])
        self.assertTrue(report.wrong_hit_risk)
        self.assertIn("accept-encoding", report.collapsed)

    def test_no_wrong_hit_for_same_variant(self):
        validator = CacheKeyValidator()
        validator.process(URL, {"Accept-Encoding": "gzip"}, gzip_response())
        validator.process(URL, {"Accept-Encoding": "gzip"}, gzip_response())
        self.assertEqual(validator.summary()["wrong_hits"], [])

    def test_vary_change_triggers_invalidation(self):
        validator = CacheKeyValidator()
        validator.process(URL, {"Accept-Encoding": "gzip"}, gzip_response())
        wider = Response(200, {
            "Vary": "Accept-Encoding, User-Agent",
            "Content-Encoding": "gzip",
        })
        validator.process(
            URL, {"Accept-Encoding": "gzip", "User-Agent": "curl"}, wider)
        summary = validator.summary()
        self.assertEqual(len(summary["invalidations"]), 1)
        invalidation = summary["invalidations"][0]
        self.assertEqual(invalidation["reason"], "vary-changed")
        self.assertEqual(invalidation["old_vary"], ("accept-encoding",))
        self.assertEqual(
            invalidation["new_vary"], ("accept-encoding", "user-agent"))
        self.assertEqual(invalidation["scope"], [URL])

    def test_invalid_vary_reported(self):
        validator = CacheKeyValidator()
        bad = Response(200, {"Vary": "Accept-Encoding, Bad Header"})
        report = validator.process(URL, {}, bad)
        self.assertEqual(len(report.vary_errors), 1)
        self.assertEqual(len(validator.summary()["vary_errors"]), 1)

    def test_vary_star_uncacheable(self):
        validator = CacheKeyValidator()
        report = validator.process(URL, {}, Response(200, {"Vary": "*"}))
        self.assertTrue(report.uncacheable)
        self.assertTrue(report.wrong_hit_risk)

    def test_case_variant_requests_share_key(self):
        # 同一变体的不同大小写写法应命中同一键，不应误拆分。
        validator = CacheKeyValidator()
        validator.process(URL, {"Accept-Encoding": "gzip"}, gzip_response())
        validator.process(URL, {"ACCEPT-ENCODING": "gzip"}, gzip_response())
        summary = validator.summary()
        self.assertEqual(summary["wrong_hits"], [])
        self.assertNotIn(URL, summary["split_keys"])


if __name__ == "__main__":
    unittest.main()

"""Offline tests for research_helper.py (web_search / research_brief / fetch_webpage).

Everything is mocked — no real network. TavilyClient is patched (the
tavily-python package is not installed on this Linux box), and
urllib.request.urlopen is faked per URL.
"""
import json
import os
import sys
import unittest
import urllib.request
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.automation.research_helper as rh  # noqa: E402


DDG_HTML = """<html><body>
<a class="result__a" href="https://example.com/one">First Result</a>
<a class="result__snippet" href="#">First snippet text</a>
<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Ftwo">Second Result</a>
<a class="result__snippet" href="#">Second snippet</a>
</body></html>"""

WIKI_OPENSEARCH = json.dumps(
    ["query", ["Python"], ["desc"], ["https://en.wikipedia.org/wiki/Python"]]
)
WIKI_SUMMARY = json.dumps({"extract": "Python is a programming language."})

GEMINI_JSON = json.dumps(
    {
        "candidates": [
            {
                "content": {"parts": [{"text": "Answer text here"}]},
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"title": "Src One", "uri": "https://src.example/x"}},
                        {"web": {"title": "Src Two", "uri": "https://src.example/y"}},
                    ]
                },
            }
        ]
    }
)

LONG_HTML = (
    "<html><head><style>.x{color:red}</style>"
    "<script>var bad = 1;</script></head><body>"
    "<h1>Readable Title</h1><p>" + "Lorem ipsum dolor sit amet. " * 20 + "</p>"
    "</body></html>"
)


class _FakeResp:
    def __init__(self, body, content_type="text/html"):
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = {"Content-Type": content_type}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _url_of(req):
    return req.full_url if hasattr(req, "full_url") else str(req)


def _fake_urlopen_ddg_wiki(req, timeout=None):
    url = _url_of(req)
    if "duckduckgo.com" in url:
        return _FakeResp(DDG_HTML)
    if "opensearch" in url:
        return _FakeResp(WIKI_OPENSEARCH, "application/json")
    if "page/summary" in url:
        return _FakeResp(WIKI_SUMMARY, "application/json")
    raise AssertionError(f"unexpected urlopen: {url}")


def _fake_urlopen_gemini(req, timeout=None):
    return _FakeResp(GEMINI_JSON, "application/json")


def _tavily_client(search_resp=None, extract_resp=None, search_exc=None):
    client = MagicMock()
    if search_exc is not None:
        client.search.side_effect = search_exc
    else:
        client.search.return_value = search_resp or {
            "query": "q",
            "answer": "tavily answer",
            "results": [
                {"title": "T1", "url": "https://t.example/1", "content": "c1", "score": 0.9},
                {"title": "T2", "url": "https://t.example/2", "content": "c2", "score": 0.8},
            ],
        }
    client.extract.return_value = extract_resp or {"results": []}
    return client


class TestWebSearch(unittest.TestCase):
    def test_empty_query_rejected(self):
        for bad in ("", "   ", None):
            res = rh.web_search(bad)
            self.assertFalse(res["ok"])
            self.assertIn("required", res["error"])

    def test_tavily_mode_needs_key(self):
        res = rh.web_search("hello", mode="tavily")
        self.assertFalse(res["ok"])
        self.assertIn("Tavily API key", res["error"])

    def test_gemini_mode_needs_key(self):
        res = rh.web_search("hello", mode="gemini_grounding")
        self.assertFalse(res["ok"])
        self.assertIn("Gemini API key", res["error"])

    def test_tavily_missing_package_reports_error_not_crash(self):
        with patch.object(rh, "TavilyClient", None):
            res = rh.web_search("hello", mode="tavily", tavily_api_key="k")
        self.assertFalse(res["ok"])
        self.assertEqual(res["provider"], "tavily")
        self.assertIn("not installed", res["error"])

    def test_tavily_success_maps_results(self):
        client = _tavily_client()
        with patch.object(rh, "TavilyClient", return_value=client):
            res = rh.web_search("hello", mode="tavily", tavily_api_key="k", depth="basic")
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "tavily")
        self.assertEqual(res["answer"], "tavily answer")
        self.assertEqual(len(res["results"]), 2)
        self.assertEqual(res["results"][0]["url"], "https://t.example/1")
        _, kwargs = client.search.call_args
        self.assertEqual(kwargs["search_depth"], "basic")
        self.assertEqual(kwargs["max_results"], 6)
        self.assertTrue(kwargs["include_answer"])

    def test_tavily_exception_becomes_error_dict(self):
        client = _tavily_client(search_exc=RuntimeError("boom"))
        with patch.object(rh, "TavilyClient", return_value=client):
            res = rh.web_search("hello", mode="tavily", tavily_api_key="k")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "boom")

    def test_gemini_grounding_parses_answer_and_sources(self):
        with patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen_gemini):
            res = rh.web_search("hello", mode="gemini_grounding", gemini_api_key="k")
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "gemini_grounding")
        self.assertEqual(res["answer"], "Answer text here")
        self.assertEqual(len(res["results"]), 2)
        self.assertEqual(res["results"][0]["url"], "https://src.example/x")

    def test_gemini_no_candidates_is_error(self):
        empty = _FakeResp(json.dumps({"candidates": []}), "application/json")
        with patch.object(urllib.request, "urlopen", return_value=empty):
            res = rh.web_search("hello", mode="gemini_grounding", gemini_api_key="k")
        self.assertFalse(res["ok"])
        self.assertIn("No candidates", res["error"])

    def test_auto_mode_tavily_success_short_circuits(self):
        client = _tavily_client()

        def _no_network(req, timeout=None):
            raise AssertionError("network should not be touched after Tavily success")

        with patch.object(rh, "TavilyClient", return_value=client), patch.object(
            urllib.request, "urlopen", side_effect=_no_network
        ):
            res = rh.web_search("hello", tavily_api_key="k", gemini_api_key="g")
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "tavily")

    def test_auto_mode_falls_through_to_gemini(self):
        client = _tavily_client(search_exc=RuntimeError("tavily down"))
        with patch.object(rh, "TavilyClient", return_value=client), patch.object(
            urllib.request, "urlopen", side_effect=_fake_urlopen_gemini
        ):
            res = rh.web_search("hello", tavily_api_key="k", gemini_api_key="g")
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "gemini_grounding")

    def test_auto_mode_no_keys_uses_free_fallback(self):
        with patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen_ddg_wiki):
            res = rh.web_search("hello")
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "duckduckgo_wikipedia_free")
        self.assertEqual(res["answer"], "Python is a programming language.")
        urls = [r["url"] for r in res["results"]]
        self.assertIn("https://example.com/one", urls)
        self.assertIn("https://example.com/two", urls)  # uddg unwrapped
        self.assertIn("https://en.wikipedia.org/wiki/Python", urls)

    def test_free_fallback_both_sources_fail_is_error(self):
        def _always_fail(req, timeout=None):
            raise urllib.error.URLError("offline")

        with patch.object(urllib.request, "urlopen", side_effect=_always_fail):
            res = rh.web_search("hello", mode="free_fallback")
        self.assertFalse(res["ok"])
        self.assertEqual(res["provider"], "free_fallback")
        self.assertIn("No search results", res["error"])

    def test_max_results_clamped_and_garbage_defaults(self):
        client = _tavily_client()
        with patch.object(rh, "TavilyClient", return_value=client):
            rh.web_search("hello", mode="tavily", tavily_api_key="k", max_results=99)
            self.assertEqual(client.search.call_args[1]["max_results"], 10)
            rh.web_search("hello", mode="tavily", tavily_api_key="k", max_results=0)
            self.assertEqual(client.search.call_args[1]["max_results"], 1)
            # Garbage from an LLM arg must not raise — defaults to 6.
            res = rh.web_search("hello", mode="tavily", tavily_api_key="k", max_results="abc")
            self.assertTrue(res["ok"])
            self.assertEqual(client.search.call_args[1]["max_results"], 6)
            res = rh.web_search("hello", mode="tavily", tavily_api_key="k", max_results=None)
            self.assertTrue(res["ok"])
            self.assertEqual(client.search.call_args[1]["max_results"], 6)

    def test_unknown_mode_falls_back_to_auto_chain(self):
        # Pinned behaviour: an unknown mode is treated as auto, not an error.
        with patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen_ddg_wiki):
            res = rh.web_search("hello", mode="bogus")
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "duckduckgo_wikipedia_free")


class TestResearchBrief(unittest.TestCase):
    def _canned(self, mapping):
        def _search(query, max_results=4, tavily_api_key="", gemini_api_key=""):
            return mapping.get(query, {"ok": False, "results": []})

        return _search

    def test_invalid_questions_rejected(self):
        self.assertFalse(rh.research_brief("not a list")["ok"])
        self.assertFalse(rh.research_brief([])["ok"])
        self.assertFalse(rh.research_brief(["a", "b", "c", "d"])["ok"])
        self.assertFalse(rh.research_brief(["x" * 401])["ok"])
        self.assertFalse(rh.research_brief([""])["ok"])

    def test_duplicate_questions_searched_once(self):
        calls = []

        def _search(query, max_results=4, tavily_api_key="", gemini_api_key=""):
            calls.append(query)
            return {"ok": True, "results": [{"url": "https://a.example/1", "title": "A", "content": "x"}]}

        with patch.object(rh, "web_search", side_effect=_search):
            res = rh.research_brief(["same q", "same q"])
        self.assertEqual(calls, ["same q"])
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["findings"]), 1)
        self.assertEqual(len(res["sources"]), 1)

    def test_same_url_across_questions_deduped_to_one_source(self):
        mapping = {
            "q1": {"ok": True, "results": [{"url": "https://shared.example/x", "title": "S", "content": "c"}]},
            "q2": {
                "ok": True,
                "results": [
                    {"url": "https://shared.example/x", "title": "S", "content": "c"},
                    {"url": "https://other.example/y", "title": "O", "content": "c"},
                ],
            },
        }
        with patch.object(rh, "web_search", side_effect=self._canned(mapping)):
            res = rh.research_brief(["q1", "q2"])
        self.assertTrue(res["ok"])
        self.assertFalse(res["partial"])
        self.assertEqual(len(res["sources"]), 2)
        self.assertEqual(res["findings"][0]["sourceIds"], [1])
        self.assertEqual(res["findings"][1]["sourceIds"], [1, 2])

    def test_partial_when_one_question_finds_nothing(self):
        mapping = {
            "q1": {"ok": True, "results": [{"url": "https://a.example/1", "title": "A", "content": "c"}]},
            "q2": {"ok": False, "results": []},
        }
        with patch.object(rh, "web_search", side_effect=self._canned(mapping)):
            res = rh.research_brief(["q1", "q2"])
        self.assertTrue(res["ok"])  # at least one source
        self.assertTrue(res["partial"])
        self.assertEqual(res["findings"][1]["status"], "no_sources")

    def test_all_fail_is_not_ok(self):
        with patch.object(rh, "web_search", side_effect=self._canned({})):
            res = rh.research_brief(["q1", "q2"])
        self.assertFalse(res["ok"])
        self.assertTrue(res["partial"])
        self.assertEqual(res["sources"], [])

    def test_non_http_urls_skipped(self):
        mapping = {
            "q1": {
                "ok": True,
                "results": [
                    {"url": "ftp://files.example/x", "title": "F", "content": "c"},
                    {"url": "https://ok.example/y", "title": "O", "content": "c"},
                    {"url": "", "title": "E", "content": "c"},
                ],
            }
        }
        with patch.object(rh, "web_search", side_effect=self._canned(mapping)):
            res = rh.research_brief(["q1"])
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["sources"]), 1)
        self.assertEqual(res["sources"][0]["url"], "https://ok.example/y")


class TestFetchWebpage(unittest.TestCase):
    def test_invalid_url_rejected(self):
        for bad in ("", "ftp://x.example", "notaurl", None):
            res = rh.fetch_webpage(bad)
            self.assertFalse(res["ok"])
            self.assertIn("Valid http/https URL", res["error"])

    def test_tavily_extract_success_and_truncation(self):
        client = _tavily_client(
            extract_resp={"results": [{"raw_content": "T" * 500}]}
        )
        with patch.object(rh, "TavilyClient", return_value=client):
            res = rh.fetch_webpage("https://example.com/p", tavily_api_key="k", max_chars=50)
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "tavily_extract")
        self.assertEqual(len(res["content"]), 50)

    def test_tavily_short_content_falls_through_to_direct_http(self):
        client = _tavily_client(extract_resp={"results": [{"raw_content": "tiny"}]})
        with patch.object(rh, "TavilyClient", return_value=client), patch.object(
            urllib.request, "urlopen", return_value=_FakeResp(LONG_HTML)
        ):
            res = rh.fetch_webpage("https://example.com/p", tavily_api_key="k")
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "direct_http")
        self.assertIn("Readable Title", res["content"])
        self.assertNotIn("var bad", res["content"])  # script stripped
        self.assertNotIn("color:red", res["content"])  # style stripped

    def test_direct_http_short_body_falls_through_to_jina(self):
        def _dispatch(req, timeout=None):
            url = _url_of(req)
            if "r.jina.ai" in url:
                return _FakeResp("Jina reader body " * 10, "text/plain")
            return _FakeResp("<html><body><p>short</p></body></html>")

        with patch.object(urllib.request, "urlopen", side_effect=_dispatch):
            res = rh.fetch_webpage("https://example.com/p")
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "jina_reader_free")
        self.assertIn("Jina reader body", res["content"])

    def test_all_paths_fail_is_error(self):
        def _always_fail(req, timeout=None):
            raise urllib.error.URLError("offline")

        with patch.object(urllib.request, "urlopen", side_effect=_always_fail):
            res = rh.fetch_webpage("https://example.com/p")
        self.assertFalse(res["ok"])
        # Jina is the last resort: its own failure surfaces the real cause.
        self.assertIn("offline", res["error"])

    def test_jina_empty_body_is_could_not_extract(self):
        def _dispatch(req, timeout=None):
            url = _url_of(req)
            if "r.jina.ai" in url:
                return _FakeResp("", "text/plain")
            return _FakeResp("<html><body><p>short</p></body></html>")

        with patch.object(urllib.request, "urlopen", side_effect=_dispatch):
            res = rh.fetch_webpage("https://example.com/p")
        self.assertFalse(res["ok"])
        self.assertIn("Could not extract", res["error"])

    def test_max_chars_garbage_defaults_no_raise(self):
        client = _tavily_client(extract_resp={"results": [{"raw_content": "T" * 500}]})
        with patch.object(rh, "TavilyClient", return_value=client):
            res = rh.fetch_webpage("https://example.com/p", tavily_api_key="k", max_chars="abc")
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["content"]), 500)  # default 12000 > content length


class TestHtmlHelpers(unittest.TestCase):
    def test_strip_html_unescapes_entities_and_collapses_space(self):
        self.assertEqual(rh._strip_html("<b>Hello</b> &amp; <i>world</i>"), "Hello & world")
        self.assertEqual(rh._strip_html("a   b\tc"), "a b c")

    def test_extract_readable_html_removes_script_style_and_svg(self):
        raw = (
            "<html><head><style>.a{}</style><script>alert(1)</script>"
            "<noscript>no</noscript><svg><circle/></svg></head>"
            "<body><h1>Title</h1><p>Body text</p></body></html>"
        )
        txt = rh._extract_readable_html(raw)
        self.assertIn("Title", txt)
        self.assertIn("Body text", txt)
        self.assertNotIn("alert", txt)
        self.assertNotIn(".a{}", txt)


if __name__ == "__main__":
    unittest.main()

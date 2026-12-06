import html
import ipaddress
import json
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List

try:
    from tavily import TavilyClient
except Exception:
    TavilyClient = None


def _safe_int(value, default):
    """Parse an int arg that may come from LLM tool args (str/float/garbage).

    Anything unparseable falls back to `default` instead of raising —
    a bad `maxResults` must never turn a search into a crash.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# Hard cap on bytes pulled from any single remote response. Callers only
# ever keep the first `max_chars` of *text*, so reading a whole unbounded
# body into memory first was pure waste — and a trivial OOM/DoS lever for
# a hostile or broken page.
_MAX_FETCH_BYTES = 2_000_000


def _read_capped(resp, limit=_MAX_FETCH_BYTES):
    """Read at most `limit` bytes from a urllib response."""
    try:
        data = resp.read(limit)
    except TypeError:
        # Minimal response doubles (tests) implement read() with no size arg.
        data = resp.read()
    return data or b""


def _is_unsafe_fetch_url(target) -> bool:
    """True when `target` must not be fetched directly (SSRF guard).

    Rejects non-http(s) schemes, URLs with embedded credentials,
    localhost / *.local / *.internal hosts, and IP literals that are not
    globally routable (loopback, RFC1918, link-local incl. the cloud
    metadata address 169.254.169.254, etc.). DNS *names* are accepted
    without resolving them here: resolving + pinning the validated IP
    (and re-validating every redirect hop, which urllib's default opener
    follows silently) is the tracked follow-up in
    ARCHITECTURE_REVIEW.md — the direct-literal cases are the realistic
    LLM prompt-injection payloads (`http://127.0.0.1:<port>/...`).
    """
    try:
        parsed = urllib.parse.urlparse(str(target or ""))
    except Exception:
        return True
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return True
    if parsed.username or parsed.password:
        return True
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return True
    # Obfuscated numeric hosts (decimal 2130706433, shorthand 127.1,
    # octal 0177.0.0.1, hex 0x7f000001) are rejected by ipaddress but
    # still interpreted as loopback by inet_aton/browser stacks.
    if re.fullmatch(r"[0-9.]+", host) or host.startswith("0x"):
        # Dotted-quad literals get the is_global verdict; numeric forms
        # ipaddress rejects (127.1, 2130706433, 0177.0.0.1) are unsafe.
        try:
            return not ipaddress.ip_address(host).is_global
        except ValueError:
            return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return not ip.is_global


def web_search(
    query: str,
    mode: str = "auto",
    depth: str = "advanced",
    tavily_api_key: str = "",
    gemini_api_key: str = "",
    max_results: int = 6,
) -> Dict[str, Any]:
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "Search query is required"}

    norm_mode = (mode or "auto").strip().lower()
    tv_key = (tavily_api_key or "").strip()
    gem_key = (gemini_api_key or "").strip()
    max_res = max(1, min(10, _safe_int(max_results, 6)))

    if norm_mode == "tavily":
        if not tv_key:
            return {"ok": False, "error": "Tavily API key not configured in Settings"}
        return _search_tavily(q, tv_key, depth=depth, max_results=max_res)

    if norm_mode == "gemini_grounding":
        if not gem_key:
            return {"ok": False, "error": "Gemini API key not configured in Settings"}
        return _search_gemini_grounding(q, gem_key)

    if norm_mode == "free_fallback":
        return _search_free_fallback(q, max_results=max_res)

    # Auto mode: Tavily (official tavily-python) -> Gemini Grounding -> Free DuckDuckGo + Wikipedia
    if tv_key:
        res = _search_tavily(q, tv_key, depth=depth, max_results=max_res)
        if res.get("ok"):
            return res

    if gem_key:
        res = _search_gemini_grounding(q, gem_key)
        if res.get("ok"):
            return res

    return _search_free_fallback(q, max_results=max_res)


def research_brief(questions, tavily_api_key="", gemini_api_key=""):
    """Gather attributable evidence across up to three focused questions."""
    if not isinstance(questions, list) or not 1 <= len(questions) <= 3:
        return {"ok": False, "error": "Provide one to three focused questions."}
    if any(not isinstance(q, str) or not 1 <= len(q.strip()) <= 400 for q in questions):
        return {"ok": False, "error": "Each question must be 1–400 characters."}
    queries = list(dict.fromkeys(q.strip() for q in questions))

    def gather(query):
        return web_search(query, max_results=4, tavily_api_key=tavily_api_key,
                          gemini_api_key=gemini_api_key)

    sources = {}
    findings = []
    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        searches = [(query, pool.submit(gather, query)) for query in queries]
        for query, search in searches:
            try:
                result = search.result()
            except Exception:
                result = {"ok": False}
            ids = []
            for item in (result.get("results") or [])[:4]:
                url = str(item.get("url") or "").strip().split("#", 1)[0]
                if not url.startswith(("https://", "http://")):
                    continue
                if url not in sources:
                    sources[url] = {"id": len(sources) + 1, "url": url,
                                    "title": str(item.get("title") or "")[:180],
                                    "excerpt": str(item.get("content") or "")[:420]}
                if sources[url]["id"] not in ids:
                    ids.append(sources[url]["id"])
            findings.append({"question": query, "sourceIds": ids,
                             "status": "found" if ids else "no_sources"})
    return {"ok": bool(sources), "partial": any(not f["sourceIds"] for f in findings),
            "findings": findings, "sources": list(sources.values())}


def _search_tavily(
    query: str,
    api_key: str,
    depth: str = "advanced",
    max_results: int = 6,
) -> Dict[str, Any]:
    if TavilyClient is None:
        return {"ok": False, "provider": "tavily", "error": "tavily-python package not installed"}
    try:
        client = TavilyClient(api_key=api_key)
        resp = client.search(
            query=query,
            search_depth="basic" if str(depth).lower() == "basic" else "advanced",
            max_results=max_results,
            include_answer=True,
        )
        return {
            "ok": True,
            "provider": "tavily",
            "query": resp.get("query", query),
            "answer": resp.get("answer"),
            "results": [
                {
                    "title": r.get("title", ""),
                    "url": r.get("url", ""),
                    "content": r.get("content", ""),
                    "score": r.get("score"),
                }
                for r in resp.get("results", [])
            ],
        }
    except Exception as e:
        return {"ok": False, "provider": "tavily", "error": str(e)}


def _search_gemini_grounding(
    query: str,
    gemini_api_key: str,
    model: str = "gemini-2.5-flash",
) -> Dict[str, Any]:
    try:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={urllib.parse.quote(gemini_api_key)}"
        )
        payload = json.dumps(
            {
                "contents": [
                    {
                        "parts": [
                            {
                                "text": (
                                    "Search Google and provide an accurate, up-to-date, fact-checked "
                                    f"summary with key details and dates for: {query}"
                                )
                            }
                        ]
                    }
                ],
                "tools": [{"google_search": {}}],
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1024},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        candidates = data.get("candidates") or []
        if not candidates:
            return {"ok": False, "provider": "gemini_grounding", "error": "No candidates returned"}
        first = candidates[0]
        parts = (first.get("content") or {}).get("parts") or []
        answer = "\n".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()

        chunks = ((first.get("groundingMetadata") or {}).get("groundingChunks")) or []
        sources = []
        for c in chunks:
            w = c.get("web") if isinstance(c, dict) else None
            if isinstance(w, dict):
                sources.append({"title": w.get("title", ""), "url": w.get("uri", "")})

        return {
            "ok": True,
            "provider": "gemini_grounding",
            "query": query,
            "answer": answer,
            "results": sources,
        }
    except Exception as e:
        return {"ok": False, "provider": "gemini_grounding", "error": str(e)}


def _search_free_fallback(query: str, max_results: int = 6) -> Dict[str, Any]:
    results: List[Dict[str, Any]] = []
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"

    # 1. DuckDuckGo HTML search
    try:
        ddg_url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}"
        req = urllib.request.Request(ddg_url, headers={"User-Agent": ua}, method="GET")
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = _read_capped(resp).decode("utf-8", errors="ignore")

        links = re.findall(
            r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>([\s\S]*?)</a>',
            raw,
            flags=re.IGNORECASE,
        )
        snips = re.findall(
            r'class="result__snippet"[^>]*>([\s\S]*?)</a>',
            raw,
            flags=re.IGNORECASE,
        )
        for idx, (href, raw_title) in enumerate(links):
            if len(results) >= max_results:
                break
            clean_href = html.unescape(href)
            parsed = urllib.parse.urlparse("https:" + clean_href if clean_href.startswith("//") else clean_href)
            qs = urllib.parse.parse_qs(parsed.query)
            if "uddg" in qs and qs["uddg"]:
                clean_href = qs["uddg"][0]
            title = _strip_html(raw_title)
            snippet = _strip_html(snips[idx]) if idx < len(snips) else ""
            if title and clean_href.startswith("http"):
                results.append({"title": title, "url": clean_href, "content": snippet})
    except Exception:
        pass

    # 2. Wikipedia open search + summary
    wiki_summary = None
    try:
        w_url = (
            "https://en.wikipedia.org/w/api.php?action=opensearch&search="
            f"{urllib.parse.quote(query)}&limit=2&namespace=0&format=json"
        )
        with urllib.request.urlopen(urllib.request.Request(w_url, headers={"User-Agent": ua}), timeout=8) as resp:
            arr = json.loads(_read_capped(resp).decode("utf-8"))
        if isinstance(arr, list) and len(arr) >= 4 and arr[1]:
            title = str(arr[1][0])
            page_url = str(arr[3][0]) if arr[3] else ""
            sum_url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title.replace(' ', '_'))}"
            with urllib.request.urlopen(urllib.request.Request(sum_url, headers={"User-Agent": ua}), timeout=8) as sresp:
                sjson = json.loads(_read_capped(sresp).decode("utf-8"))
            wiki_summary = sjson.get("extract")
            if wiki_summary:
                results.append({"title": f"Wikipedia: {title}", "url": page_url, "content": wiki_summary})
    except Exception:
        pass

    if not results:
        return {
            "ok": False,
            "provider": "free_fallback",
            "error": "No search results retrieved from DuckDuckGo or Wikipedia.",
        }

    return {
        "ok": True,
        "provider": "duckduckgo_wikipedia_free",
        "query": query,
        "answer": wiki_summary,
        "results": results,
    }


def fetch_webpage(
    url: str,
    tavily_api_key: str = "",
    max_chars: int = 12000,
) -> Dict[str, Any]:
    target = (url or "").strip()
    if _is_unsafe_fetch_url(target):
        return {"ok": False, "url": target, "error": "Valid http/https URL required (public hosts only; loopback/private addresses are not fetched)"}
    max_chars = max(1, _safe_int(max_chars, 12000))

    tv_key = (tavily_api_key or "").strip()
    if tv_key and TavilyClient is not None:
        try:
            client = TavilyClient(api_key=tv_key)
            resp = client.extract(urls=[target])
            items = resp.get("results") or []
            if items and items[0].get("raw_content"):
                txt = str(items[0]["raw_content"]).strip()
                if len(txt) > 80:
                    return {
                        "ok": True,
                        "provider": "tavily_extract",
                        "url": target,
                        "content": txt[:max_chars],
                    }
        except Exception:
            pass

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
    try:
        req = urllib.request.Request(target, headers={"User-Agent": ua}, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            ctype = resp.headers.get("Content-Type", "")
            raw = _read_capped(resp).decode("utf-8", errors="ignore")
        txt = _extract_readable_html(raw) if "html" in ctype.lower() else raw.strip()
        if len(txt) >= 250:
            return {"ok": True, "provider": "direct_http", "url": target, "content": txt[:max_chars]}
    except Exception:
        pass

    try:
        jina_req = urllib.request.Request(f"https://r.jina.ai/{target}", headers={"User-Agent": ua})
        with urllib.request.urlopen(jina_req, timeout=18) as jresp:
            body = _read_capped(jresp).decode("utf-8", errors="ignore").strip()
        if body:
            return {"ok": True, "provider": "jina_reader_free", "url": target, "content": body[:max_chars]}
    except Exception as e:
        return {"ok": False, "url": target, "error": str(e)}

    return {"ok": False, "url": target, "error": "Could not extract readable text from URL"}


def _extract_readable_html(raw: str) -> str:
    cleaned = re.sub(r"<(script|style|noscript|svg)[\s\S]*?</\1>", " ", raw, flags=re.IGNORECASE)
    cleaned = re.sub(r"</(p|div|li|h[1-6]|tr|br|article|section)>", "\n", cleaned, flags=re.IGNORECASE)
    txt = _strip_html(cleaned)
    return re.sub(r"\n{3,}", "\n\n", txt).strip()


def _strip_html(s: str) -> str:
    txt = html.unescape(re.sub(r"<[^>]+>", " ", s))
    txt = re.sub(r"[ \t\r]+", " ", txt)
    return re.sub(r" *\n *", "\n", txt).strip()

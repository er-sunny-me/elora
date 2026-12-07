---
name: research-topic
description: Use when the user asks to research a topic, find out about something, learn how something works, tell me about a subject, or get an overview of what is known about a subject.
---

# Deep Multi-Source Research (Minimum 5 Websites + Multi-Agent)

Never research a topic from just 1 website or 1 snippet. Gather as many credible sources as possible — **minimum 5 distinct websites** — using parallel multi-agent research, then produce a thorough, structured, honest synthesis. Never invent a source, URL, number, or date.

## Workflow

1. **Check User Context First**: Call `search_memory` / `inspect_user_intelligence` briefly when the topic touches what the user builds or uses (their PC stack, creator workflow, n8n, YouTube, coding tools) so findings are tailored to them.
2. **Spawn Multi-Agent Research**: For deep research questions, dispatch `run_multi_agent(objective=..., mode="multi_agent")` (or parallel `research_brief` + `web_search` + `fetch_webpage` across sub-queries) so dedicated Research, Review, and Judge agents verify facts across independent sources.
3. **Gather sources first — Inspect At Least 5 Distinct Websites (Never Just 1)**:
   - Collect search results across multiple query angles (official docs, technical/engineering blogs, benchmarks, GitHub/community discussions, news).
   - Call `fetch_webpage` on **at least 5 distinct domains/URLs** (and more if available) to read full primary content rather than relying on short search snippets.
   - Keep every extracted fact, number, and date bound to its verified source URL.
4. **Cross-Check & Write Detailed Synthesis**:
   - Structure clearly: **Overview → Key Findings & Facts (with numbers/dates) → Trade-offs / Source Disagreements → Relevance to Your Workflow → Verified Source URLs**.
   - If two sources disagree, explicitly report both positions and their URLs.
5. **Strict Honesty**: If fewer than 5 reachable websites contain substantive answers, report the exact count and URLs inspected — never pad or fabricate missing sources.

## What this skill does not do

- It never writes files to disk unless explicitly asked to save a report.
- It never replaces side-by-side `compare-two-things` when the goal is purely comparing two named items (though multi-source verification still applies).


"""End-of-session Memory Summarizer & Compressor Agent maintaining SOUL.md, IDENTITY.md, and MEMORY.md."""
import json
import logging
import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from src.core.workspace_manager import (
    DEFAULT_IDENTITY_MD,
    DEFAULT_MEMORY_MD,
    DEFAULT_SOUL_MD,
    get_workspace_paths,
)

logger = logging.getLogger("rose.consolidator")

IDENTITY_MAX_CHARS = 1500
MEMORY_MAX_CHARS = 2800
SOUL_MAX_CHARS = 1200
MAX_DIGESTS = 8
MAX_DURABLE_FACTS = 14

_TRIVIAL_UTTERANCE_RE = re.compile(
    r"^(hi+|hello+|hey+|ok+|okay|thanks|thank you|bye|goodbye|yes|no|haan|nahi|theek hai|sahi hai|volume\s+\w+|pause|play|stop)[.!?]*$",
    re.IGNORECASE,
)

_MASCULINE_RE = re.compile(
    r"\b(kar\s+raha|bol\s+chuka|bana\s+raha|likh\s+raha|karta\s+hoon|karta\s+hu|bhai|ladka|male|he/him)\b",
    re.IGNORECASE,
)
_FEMININE_RE = re.compile(
    r"\b(kar\s+rahi|bol\s+chuki|bana\s+rahi|likh\s+rahi|karti\s+hoon|karti\s+hu|behen|ladki|female|she/her)\b",
    re.IGNORECASE,
)


def _atomic_write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp, path)


def _norm_bullet(s: str) -> str:
    clean = re.sub(r"\s+", " ", str(s or "").strip().lstrip("-*• ")).strip()
    return clean


def _dedup_bullets(items: List[str], limit: int) -> List[str]:
    out: List[str] = []
    seen = set()
    for raw in items:
        clean = _norm_bullet(raw)
        if not clean or clean.startswith("(") and clean.endswith(")"):
            continue
        key = re.sub(r"[^a-z0-9]+", "", clean.lower())[:64]
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(clean[:180])
        if len(out) >= limit:
            break
    return out


def extract_preferences_and_reasons(text: str) -> Dict[str, Any]:
    """Deterministically extract identity, work, likes+why, dislikes+why, and grammar from chat text."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    out: Dict[str, Any] = {
        "name": "",
        "grammar": "",
        "work": [],
        "workflows": [],
        "likes": [],
        "dislikes": [],
        "active_focus": [],
        "facts": [],
    }
    if not raw or _TRIVIAL_UTTERANCE_RE.match(raw):
        return out

    if _MASCULINE_RE.search(raw):
        out["grammar"] = "Masculine Hindi/Hinglish (use 'kar rahe hain / aapka / bhai' — NEVER 'kar rahi hain')"
    elif _FEMININE_RE.search(raw):
        out["grammar"] = "Feminine Hindi/Hinglish ('kar rahi hain')"

    # Name patterns
    for pat in (
        r"(?:mera\s+naam|my\s+name\s+is|call\s+me)\s+([A-Za-z][A-Za-z0-9_ ]{1,24}?)(?:\s+hai|\.|,|$)",
    ):
        m = re.search(pat, raw, re.IGNORECASE)
        if m:
            cand = m.group(1).strip()
            if cand and cand.lower() not in ("kya", "rose", "elora"):
                out["name"] = cand
                break

    # Profession / What I do
    for pat in (
        r"(?:i\s+am\s+a[n]?|i'm\s+a[n]?|main\s+ek|mai\s+ek|mera\s+kaam)\s+([^.,;!\n]{4,70})",
        r"(?:main|mai)\s+([a-zA-Z0-9 /+&-]{3,50}?)\s+(?:ka\s+kaam\s+karta|developer\s+hoon|creator\s+hoon|youtuber\s+hoon)",
    ):
        for m in re.finditer(pat, raw, re.IGNORECASE):
            val = m.group(1).strip(" .,:;")
            if val and len(val) >= 4:
                out["work"].append(val[:110])

    # Likes + Reason (Why)
    like_reason_pats = [
        r"(?:mujhe|mjhe|i)\s+([^.,;\n]{2,65}?)\s+(?:pasand\s+hai[n]?|acha\s+lagta\s+hai|accha\s+lagta\s+hai|prefer|like|love)\s+(?:kyunki|kyoki|qki|because|since)\s+([^.;\n]{3,110})",
        r"([^.,;\n]{2,55}?)\s+(?:best\s+hai|pasand\s+hai)\s+(?:kyunki|kyoki|because|for)\s+([^.;\n]{3,110})",
    ]
    for pat in like_reason_pats:
        for m in re.finditer(pat, raw, re.IGNORECASE):
            what = re.sub(r"^(?:mujhe|mjhe|i)\s+", "", m.group(1).strip(" .,:;"), flags=re.IGNORECASE)
            why = m.group(2).strip(" .,:;")
            if what and why:
                out["likes"].append({"what": what[:75], "why": why[:110]})

    if not out["likes"]:
        for m in re.finditer(
            r"(?:mujhe|i)\s+([^.,;\n]{2,65}?)\s+(?:pasand\s+hai[n]?|zyada\s+pasand|prefer\s+karta)",
            raw,
            re.IGNORECASE,
        ):
            what = m.group(1).strip(" .,:;")
            if what and "nahi" not in what.lower():
                out["likes"].append({"what": what[:75], "why": "explicitly preferred"})

    # Dislikes + Reason (Why)
    dislike_pats = [
        r"(?:mujhe|i)\s+([^.,;\n]{2,65}?)\s+(?:nahi\s+pasand|pasand\s+nahi|hate|dislike|avoid)\s*(?:(?:kyunki|kyoki|because)\s+([^.;\n]{3,110}))?",
    ]
    for pat in dislike_pats:
        for m in re.finditer(pat, raw, re.IGNORECASE):
            what = m.group(1).strip(" .,:;")
            why = (m.group(2) or "explicitly disliked").strip(" .,:;")
            if what:
                out["dislikes"].append({"what": what[:75], "why": why[:110]})

    # Active focus / Video / Project context
    for pat in (
        r"(?:youtube\s+video|yt\s+video|video|project)\s+(?:about|par|ke\s+liye|on)\s+([^.,;\n]{4,80})",
        r"([^.,;\n]{4,60}?)\s+(?:ka|ke\s+liye)\s+(?:video|project)\s+(?:bana\s+raha|kar\s+raha)",
    ):
        for m in re.finditer(pat, raw, re.IGNORECASE):
            val = m.group(1).strip(" .,:;")
            if val:
                out["active_focus"].append(val[:100])

    # Workflows & Personal Habits ("what I do & how I work")
    low_raw = raw.lower()
    if any(k in low_raw for k in ("google keep", "keep.google")) and any(k in low_raw for k in ("youtube", "studio", "video", "title", "description", "note")):
        out["workflows"].append("Stores YouTube video paths/titles/descriptions in Google Keep notes and uploads/drafts in YouTube Studio")
    if any(k in low_raw for k in ("youtube studio", "yt studio")) and any(k in low_raw for k in ("draft", "check", "schedule mat", "post karunga")):
        out["workflows"].append("Prefers YouTube videos saved as drafts first so user can review before scheduling/publishing")
    if "n8n" in low_raw:
        out["workflows"].append("Builds/creates automation content around n8n workflows and PC remote control")
    for pat in (
        r"(?:i\s+usually|i\s+always|my\s+workflow\s+is|mera\s+workflow|mera\s+kaam\s+karne\s+ka\s+tarika|main\s+hamesha|mai\s+hamesha)\s+([^.;\n]{6,120})",
        r"(?:note\s+mein|not\s+mein|notes\s+mein)\s+([^.;\n]{5,100}?)\s+(?:rakha|likha|save)",
    ):
        for m in re.finditer(pat, raw, re.IGNORECASE):
            wf = m.group(1).strip(" .,:;")
            if wf and len(wf) >= 5:
                out["workflows"].append(wf[:130])

    return out


def _parse_markdown_sections(md_text: str) -> Dict[str, List[str]]:
    sections: Dict[str, List[str]] = {}
    cur = "_header"
    for line in (md_text or "").splitlines():
        s = line.strip()
        if s.startswith("## "):
            cur = s[3:].strip()
            sections.setdefault(cur, [])
        elif s.startswith("# "):
            continue
        elif s:
            sections.setdefault(cur, []).append(_norm_bullet(s) if s.startswith(("-", "*", "•")) else s)
    return sections


def _render_identity_md(sections: Dict[str, List[str]]) -> str:
    order = [
        "Basic Info",
        "What I Do (Work & Stack)",
        "Likes & Reasons (Why)",
        "Dislikes & Reasons (Why)",
        "Active Focus",
    ]
    lines = ["# IDENTITY.md — Who You Are & Preferences"]
    for sec in order:
        lines.append(f"## {sec}")
        bullets = _dedup_bullets(sections.get(sec) or [], limit=6)
        if not bullets:
            lines.append("- (None yet)")
        else:
            for b in bullets:
                lines.append(f"- {b}")
    txt = "\n".join(lines).strip() + "\n"
    if len(txt) > IDENTITY_MAX_CHARS:
        txt = txt[: IDENTITY_MAX_CHARS - 4].rstrip() + "\n...\n"
    return txt


def _render_memory_md(facts: List[str], digests: List[str]) -> str:
    clean_facts = _dedup_bullets(facts, limit=MAX_DURABLE_FACTS)
    clean_digests = _dedup_bullets(digests, limit=MAX_DIGESTS)
    lines = ["# MEMORY.md — Compressed Long-Term Memory", "## Durable Facts"]
    if not clean_facts:
        lines.append("- (No consolidated facts yet)")
    else:
        for b in clean_facts:
            lines.append(f"- {b}")
    lines.append("## Recent Session Digests")
    if not clean_digests:
        lines.append("- (No sessions summarized yet)")
    else:
        for d in clean_digests:
            lines.append(f"- {d}")
    txt = "\n".join(lines).strip() + "\n"
    while len(txt) > MEMORY_MAX_CHARS and len(clean_digests) > 2:
        clean_digests.pop()
        txt = _render_memory_md(clean_facts, clean_digests)
    if len(txt) > MEMORY_MAX_CHARS:
        txt = txt[: MEMORY_MAX_CHARS - 4].rstrip() + "\n...\n"
    return txt


class MemoryConsolidatorAgent:
    """Summarizes & compresses conversation turns at session end into SOUL.md / IDENTITY.md / MEMORY.md."""

    def __init__(
        self,
        memory_store: Any,
        workspace_root: Optional[str] = None,
        orchestrator: Any = None,
        intelligence_engine: Any = None,
        on_change: Optional[Callable[[], None]] = None,
    ):
        self.memory_store = memory_store
        self.workspace_root = workspace_root
        self.orchestrator = orchestrator
        self.intelligence = intelligence_engine
        self.on_change = on_change
        self._lock = threading.RLock()
        self._turns: List[Dict[str, Any]] = []
        self._stats = {
            "consolidationsCount": 0,
            "lastConsolidatedAt": None,
            "lastReason": "",
            "lastSkipped": False,
        }
        self.ensure_files()

    def _paths(self) -> Dict[str, str]:
        return get_workspace_paths(self.workspace_root)

    def ensure_files(self) -> None:
        paths = self._paths()
        for key, tmpl in (
            ("soul_path", DEFAULT_SOUL_MD),
            ("identity_path", DEFAULT_IDENTITY_MD),
            ("memory_md_path", DEFAULT_MEMORY_MD),
        ):
            p = paths[key]
            if not os.path.isfile(p):
                _atomic_write(p, tmpl)

    def read_files(self) -> Dict[str, Any]:
        self.ensure_files()
        paths = self._paths()

        def _read(p: str) -> str:
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return f.read()
            except OSError:
                return ""

        soul = _read(paths["soul_path"])
        identity = _read(paths["identity_path"])
        memory_md = _read(paths["memory_md_path"])
        total_chars = len(soul) + len(identity) + len(memory_md)
        return {
            "ok": True,
            "paths": {
                "soul": paths["soul_path"],
                "identity": paths["identity_path"],
                "memory": paths["memory_md_path"],
            },
            "soul": soul,
            "identity": identity,
            "memory": memory_md,
            "estTokens": max(1, total_chars // 4),
            "pendingTurns": len(self._turns),
            "stats": dict(self._stats),
        }

    def write_files(
        self,
        soul: Optional[str] = None,
        identity: Optional[str] = None,
        memory: Optional[str] = None,
    ) -> Dict[str, Any]:
        paths = self._paths()
        with self._lock:
            if soul is not None:
                _atomic_write(paths["soul_path"], str(soul).strip()[:SOUL_MAX_CHARS] + "\n")
            if identity is not None:
                _atomic_write(paths["identity_path"], str(identity).strip()[:IDENTITY_MAX_CHARS] + "\n")
            if memory is not None:
                _atomic_write(paths["memory_md_path"], str(memory).strip()[:MEMORY_MAX_CHARS] + "\n")
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass
        return self.read_files()

    def record_turn(self, speaker: str, text: str, source: str = "chat") -> None:
        clean = re.sub(r"\s+", " ", str(text or "")).strip()
        if not clean:
            return
        with self._lock:
            self._turns.append(
                {"speaker": str(speaker or "User"), "text": clean[:600], "source": source, "ts": int(time.time() * 1000)}
            )
            self._turns = self._turns[-40:]

        # Instant 0-token real-time capture if user states explicit personal preference+reason, grammar, or workflow
        if str(speaker).lower() in ("you", "user", "telegram"):
            ext = extract_preferences_and_reasons(clean)
            if (
                ext["name"]
                or ext["grammar"]
                or ext["likes"]
                or ext["dislikes"]
                or ext["work"]
                or ext.get("workflows")
                or ext["active_focus"]
            ):
                self._apply_extracted_to_identity_and_db(ext, source=source)

    def pending_turn_count(self) -> int:
        with self._lock:
            return len(self._turns)

    @staticmethod
    def has_durable_signal(turns: List[Dict[str, Any]]) -> bool:
        user_texts = [
            t.get("text", "")
            for t in turns
            if str(t.get("speaker", "")).lower() in ("you", "user", "telegram")
        ]
        if not user_texts:
            return False
        non_trivial = [u for u in user_texts if not _TRIVIAL_UTTERANCE_RE.match(u.strip())]
        if not non_trivial:
            return False
        joined = " ".join(non_trivial)
        if len(joined) >= 60 or len(non_trivial) >= 2:
            return True
        ext = extract_preferences_and_reasons(joined)
        return bool(ext["name"] or ext["grammar"] or ext["work"] or ext.get("workflows") or ext["likes"] or ext["dislikes"] or ext["active_focus"])

    def _apply_extracted_to_identity_and_db(self, data: Dict[str, Any], source: str = "consolidator") -> None:
        paths = self._paths()
        with self._lock:
            self.ensure_files()
            try:
                with open(paths["identity_path"], "r", encoding="utf-8") as f:
                    cur_id_txt = f.read()
            except OSError:
                cur_id_txt = DEFAULT_IDENTITY_MD
            secs = _parse_markdown_sections(cur_id_txt)

            basic = list(secs.get("Basic Info") or [])
            if data.get("name"):
                basic = [b for b in basic if not b.lower().startswith("name / calling")]
                basic.insert(0, f"Name / Calling Style: {data['name']}")
                try:
                    self.memory_store.set_profile("name", str(data["name"]))
                except Exception:
                    pass
            if data.get("grammar"):
                basic = [b for b in basic if not b.lower().startswith("addressing / grammar")]
                basic.append(f"Addressing / Grammar: {data['grammar']}")
                try:
                    self.memory_store.set_profile("addressing", str(data["grammar"]))
                except Exception:
                    pass
            secs["Basic Info"] = basic

            work = list(secs.get("What I Do (Work & Stack)") or [])
            for w in data.get("work") or []:
                work.insert(0, str(w))
                try:
                    self.memory_store.save_memory(f"User work/role: {w}", category="identity", importance=5)
                except Exception:
                    pass
            for wf in data.get("workflows") or []:
                wf_str = str(wf).strip()
                if wf_str:
                    work.insert(0, f"Workflow: {wf_str}")
                    try:
                        self.memory_store.save_memory(f"User workflow: {wf_str}", category="workflow", importance=5)
                    except Exception:
                        pass
                    if self.intelligence is not None and hasattr(self.intelligence, "user_model"):
                        try:
                            self.intelligence.user_model.upsert_entry(
                                "confirmed_preferences",
                                f"wf_{re.sub(r'[^a-z0-9]+', '_', wf_str.lower())[:36]}",
                                wf_str,
                                epistemic_level="explicit_fact",
                                confidence=0.9,
                                evidence={"source": source},
                            )
                        except Exception:
                            pass
            secs["What I Do (Work & Stack)"] = work

            likes = list(secs.get("Likes & Reasons (Why)") or [])
            for lk in data.get("likes") or []:
                if isinstance(lk, dict):
                    what = str(lk.get("what") or "").strip()
                    why = str(lk.get("why") or "").strip()
                    bullet = f"{what} — Why: {why}" if why else what
                else:
                    bullet = str(lk)
                if bullet:
                    likes.insert(0, bullet)
                    try:
                        self.memory_store.save_memory(f"Likes: {bullet}", category="preference", importance=5)
                    except Exception:
                        pass
                    if self.intelligence is not None and isinstance(lk, dict) and lk.get("what"):
                        try:
                            self.intelligence.user_model.upsert_entry(
                                "confirmed_preferences",
                                f"like_{re.sub(r'[^a-z0-9]+', '_', lk['what'].lower())[:36]}",
                                bullet,
                                epistemic_level="explicit_fact",
                                confidence=0.9,
                                evidence={"source": source, "why": lk.get("why", "")},
                            )
                        except Exception:
                            pass
            secs["Likes & Reasons (Why)"] = likes

            dislikes = list(secs.get("Dislikes & Reasons (Why)") or [])
            for dk in data.get("dislikes") or []:
                if isinstance(dk, dict):
                    what = str(dk.get("what") or "").strip()
                    why = str(dk.get("why") or "").strip()
                    bullet = f"{what} — Why: {why}" if why else what
                else:
                    bullet = str(dk)
                if bullet:
                    dislikes.insert(0, bullet)
                    try:
                        self.memory_store.save_memory(f"Dislikes: {bullet}", category="preference", importance=4)
                    except Exception:
                        pass
            secs["Dislikes & Reasons (Why)"] = dislikes

            focus = list(secs.get("Active Focus") or [])
            for af in data.get("active_focus") or []:
                focus.insert(0, str(af))
            secs["Active Focus"] = focus

            _atomic_write(paths["identity_path"], _render_identity_md(secs))

    def _llm_compress(self, transcript: str, cur_identity: str, cur_memory: str) -> Optional[Dict[str, Any]]:
        if self.orchestrator is None:
            return None
        prompt = (
            "Compress this conversation into compact structured JSON so future sessions save tokens AND accurately know "
            "who the user is, what they do, HOW they work (daily tools, step-by-step workflows, review habits), "
            "what they like/dislike WITH reasons ('why'), and a 1-line session digest.\n\n"
            f"Current IDENTITY.md:\n{cur_identity[:600]}\n\n"
            f"Transcript:\n{transcript[:2200]}\n\n"
            "Return ONLY valid JSON matching:\n"
            '{"name": "", "grammar": "", "work": [], "workflows": [], '
            '"likes": [{"what": "...", "why": "..."}], '
            '"dislikes": [{"what": "...", "why": "..."}], '
            '"active_focus": [], "durable_facts": [], "session_digest": ""}'
        )
        try:
            res = self.orchestrator.run_subtask(
                "summarization",
                prompt,
                lambda _txt: {},
                use_llm=True,
                retries=0,
                escalate_below=None,
                system_msg="You are a Memory Compression Agent. Output compact JSON only. Never invent facts not in the transcript.",
            )
            txt = str(((res.get("result") or {}).get("text")) or "").strip()
            s, e = txt.find("{"), txt.rfind("}")
            if s != -1 and e > s:
                parsed = json.loads(txt[s : e + 1])
                if isinstance(parsed, dict):
                    return parsed
        except Exception as exc:
            logger.debug("LLM consolidation skipped/fallback: %s", exc)
        return None

    def consolidate(
        self,
        turns: Optional[List[Dict[str, Any]]] = None,
        reason: str = "session_end",
        force: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            target_turns = list(turns if turns is not None else self._turns)
            if turns is None:
                self._turns = []

        if not force and not self.has_durable_signal(target_turns):
            with self._lock:
                self._stats["lastReason"] = reason
                self._stats["lastSkipped"] = True
            return {"ok": True, "skipped": True, "reason": "No durable signal to compress."}

        files = self.read_files()
        transcript_lines = [f"{t.get('speaker', 'User')}: {t.get('text', '')}" for t in target_turns[-24:]]
        transcript = "\n".join(transcript_lines)

        merged_ext: Dict[str, Any] = {
            "name": "",
            "grammar": "",
            "work": [],
            "workflows": [],
            "likes": [],
            "dislikes": [],
            "active_focus": [],
            "durable_facts": [],
            "session_digest": "",
        }

        llm_data = self._llm_compress(transcript, files["identity"], files["memory"]) if transcript.strip() else None
        if llm_data:
            for k in ("name", "grammar", "session_digest"):
                if llm_data.get(k):
                    merged_ext[k] = str(llm_data[k]).strip()
            for k in ("work", "workflows", "likes", "dislikes", "active_focus", "durable_facts"):
                if isinstance(llm_data.get(k), list):
                    merged_ext[k].extend(llm_data[k])

        # Also run deterministic extractor over user utterances as reliable safety net
        for t in target_turns:
            if str(t.get("speaker", "")).lower() in ("you", "user", "telegram"):
                det = extract_preferences_and_reasons(t.get("text", ""))
                if det["name"] and not merged_ext["name"]:
                    merged_ext["name"] = det["name"]
                if det["grammar"] and not merged_ext["grammar"]:
                    merged_ext["grammar"] = det["grammar"]
                merged_ext["work"].extend(det["work"])
                merged_ext["workflows"].extend(det.get("workflows") or [])
                merged_ext["likes"].extend(det["likes"])
                merged_ext["dislikes"].extend(det["dislikes"])
                merged_ext["active_focus"].extend(det["active_focus"])

        if not merged_ext["session_digest"] and target_turns:
            user_only = [t["text"] for t in target_turns if str(t.get("speaker", "")).lower() in ("you", "user", "telegram")]
            stamp = time.strftime("%m-%d %H:%M")
            sample = " / ".join(u[:75] for u in user_only[:2]) if user_only else target_turns[-1]["text"][:100]
            merged_ext["session_digest"] = f"[{stamp}] {sample}"

        self._apply_extracted_to_identity_and_db(merged_ext, source=reason)

        # Update MEMORY.md (durable facts + compressed rolling session digests)
        paths = self._paths()
        with self._lock:
            mem_secs = _parse_markdown_sections(files["memory"])
            facts = list(mem_secs.get("Durable Facts") or [])
            for f_item in merged_ext.get("durable_facts") or []:
                s_item = str(f_item or "").strip()
                if s_item:
                    facts.insert(0, s_item)
                    try:
                        self.memory_store.save_memory(s_item, category="fact", importance=4)
                    except Exception:
                        pass
            digests = list(mem_secs.get("Recent Session Digests") or [])
            if merged_ext["session_digest"]:
                digests.insert(0, merged_ext["session_digest"])
            _atomic_write(paths["memory_md_path"], _render_memory_md(facts, digests))

            try:
                self.memory_store.merge_duplicate_memories()
            except Exception:
                pass

            self._stats["consolidationsCount"] = int(self._stats["consolidationsCount"]) + 1
            self._stats["lastConsolidatedAt"] = int(time.time() * 1000)
            self._stats["lastReason"] = reason
            self._stats["lastSkipped"] = False

        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass
        return {"ok": True, "skipped": False, "extracted": merged_ext, "files": self.read_files()}

    def build_compact_prompt_context(self, query: str = "", max_chars: int = 3400) -> str:
        """Assemble SOUL.md + IDENTITY.md + MEMORY.md + user profile/workflows + relevant recall."""
        files = self.read_files()
        parts: List[str] = []

        soul = files["soul"].strip()
        if soul:
            parts.append(soul[:600])
        ident = files["identity"].strip()
        if ident:
            parts.append(ident[:1050])
        mem = files["memory"].strip()
        if mem:
            parts.append(mem[:850])

        # Always attach saved profile & high-value personal/workflow memories even on voice-session connect (query="")
        if self.memory_store is not None:
            try:
                prof = self.memory_store.get_profile() or {}
                prof_items = [f"{k}: {v}" for k, v in prof.items() if str(v or "").strip()]
                if prof_items:
                    parts.append("Saved User Profile:\n" + "\n".join(f"- {item[:120]}" for item in prof_items[:6]))
            except Exception:
                pass
            try:
                recent = self.memory_store.list_recent_memories(limit=15) or []
                personal = [
                    m
                    for m in recent
                    if str(m.get("category") or "").lower() in ("identity", "workflow", "preference", "fact")
                    or int(m.get("importance") or 0) >= 4
                ]
                personal.sort(key=lambda m: (-int(m.get("importance") or 0), -int(m.get("id") or 0)))
                if personal:
                    lines = ["User Work, Habits & Key Memories:"] + [
                        f"- [{m.get('category', 'fact')}] {str(m.get('content') or '')[:150]}"
                        for m in personal[:6]
                    ]
                    parts.append("\n".join(lines))
            except Exception:
                pass

        if self.intelligence is not None and hasattr(self.intelligence, "goals"):
            try:
                active_goals = self.intelligence.goals.list_goals(status="active") or []
                if active_goals:
                    g_lines = ["Active User Goals:"] + [
                        f"- {str(g.get('title') or g.get('description') or '')[:120]}"
                        for g in active_goals[:3]
                    ]
                    parts.append("\n".join(g_lines))
            except Exception:
                pass

        # Append top 3 query-specific SQLite recall hits when a query is active
        if query.strip() and self.memory_store is not None:
            try:
                hits = self.memory_store.search_memories(query.strip(), limit=3, use_api_embedding=False)
                if hits:
                    hit_lines = ["Relevant Recall:"] + [f"- [{h['category']}] {h['content'][:140]}" for h in hits]
                    parts.append("\n".join(hit_lines))
            except Exception:
                pass

        combined = "\n\n".join(parts).strip()
        if len(combined) > max_chars:
            combined = combined[: max_chars - 4].rstrip() + "\n..."
        return combined

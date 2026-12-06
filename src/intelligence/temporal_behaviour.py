"""Temporal Intelligence and Behaviour Change Detection (timezone-aware, evidence-thresholded)."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Any, Dict, List, Optional

from src.intelligence.schema import now_utc_ms, sanitize_intelligence_text


DAYS_OF_WEEK = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _time_bucket(hour: int) -> str:
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 22:
        return "evening"
    return "night"


class TemporalBehaviourAnalyzer:
    def __init__(self, store, user_id: str = "local_user"):
        self.store = store
        self.user_id = user_id

    def record_observation(
        self,
        source: str,
        activity: str,
        domain: str = "general",
        project: str = "",
        tool_name: str = "",
        duration_ms: int = 0,
        success: bool = True,
        metadata: Optional[Dict[str, Any]] = None,
        observed_at_ms: Optional[int] = None,
        event_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        ts_ms = int(observed_at_ms if observed_at_ms is not None else now_utc_ms())
        dt_local = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone()
        tz_name = str(dt_local.tzname() or "local")
        clean_act = sanitize_intelligence_text(activity, 240)
        clean_dom = (domain or "general").strip().lower()[:40]
        clean_proj = sanitize_intelligence_text(project, 100)
        clean_tool = sanitize_intelligence_text(tool_name, 80)

        h_input = event_hash or f"{self.user_id}|{source}|{clean_dom}|{clean_act}|{clean_tool}|{ts_ms}"
        eh = hashlib.sha256(h_input.encode("utf-8")).hexdigest()[:32]

        with self.store._lock, self.store._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO temporal_observations(
                        user_id, event_hash, source, domain, activity, project, tool_name,
                        timezone_name, local_iso, hour_of_day, day_of_week, duration_ms,
                        success, metadata_json, observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.user_id,
                        eh,
                        sanitize_intelligence_text(source, 60),
                        clean_dom,
                        clean_act,
                        clean_proj,
                        clean_tool,
                        tz_name,
                        dt_local.isoformat(),
                        int(dt_local.hour),
                        int(dt_local.weekday()),
                        max(0, int(duration_ms)),
                        1 if success else 0,
                        json.dumps(metadata or {}),
                        ts_ms,
                    ),
                )
                return {"ok": True, "id": int(cur.lastrowid), "duplicate": False, "hour": dt_local.hour}
            except sqlite3.IntegrityError:
                return {"ok": True, "duplicate": True}

    def analyze_temporal_patterns(self, lookback_days: int = 30) -> Dict[str, Any]:
        cutoff = now_utc_ms() - max(1, lookback_days) * 86400 * 1000
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM temporal_observations WHERE user_id=? AND observed_at >= ? ORDER BY observed_at ASC",
                (self.user_id, cutoff),
            ).fetchall()

        total = len(rows)
        hourly = [0] * 24
        weekday = [0] * 7
        bucket_domains: Dict[str, Counter] = defaultdict(Counter)
        tool_timestamps: Dict[str, List[int]] = defaultdict(list)
        domain_counts: Counter = Counter()
        tool_counts: Counter = Counter()
        active_days = set()

        for r in rows:
            hr = int(r["hour_of_day"])
            dw = int(r["day_of_week"])
            dom = r["domain"] or "general"
            tool = r["tool_name"] or ""
            hourly[hr % 24] += 1
            weekday[dw % 7] += 1
            domain_counts[dom] += 1
            bucket = _time_bucket(hr)
            bucket_domains[bucket][dom] += 1
            if tool:
                tool_counts[tool] += 1
                tool_timestamps[tool].append(int(r["observed_at"]))
            active_days.add(str(r["local_iso"])[:10])

        peak_hours = sorted(
            [{"hour": h, "count": c} for h, c in enumerate(hourly) if c > 0],
            key=lambda x: x["count"],
            reverse=True,
        )[:4]

        # Recurring intervals only reported with >=3 distinct observations
        recurring: List[Dict[str, Any]] = []
        for name, ts_list in tool_timestamps.items():
            if len(ts_list) >= 3:
                deltas_h = [(ts_list[i] - ts_list[i - 1]) / 3600000.0 for i in range(1, len(ts_list))]
                deltas_h.sort()
                median_h = deltas_h[len(deltas_h) // 2]
                recurring.append(
                    {
                        "subject": name,
                        "count": len(ts_list),
                        "medianIntervalHours": round(median_h, 2),
                        "cadence": "daily_habit" if 16 <= median_h <= 32 else ("frequent" if median_h < 16 else "multi_day"),
                    }
                )
        recurring.sort(key=lambda x: x["count"], reverse=True)

        time_prefs: Dict[str, Any] = {}
        for bucket, cnt in bucket_domains.items():
            top_dom, top_cnt = cnt.most_common(1)[0]
            total_b = sum(cnt.values())
            if total_b >= 3:
                time_prefs[bucket] = {
                    "topDomain": top_dom,
                    "share": round(top_cnt / total_b, 3),
                    "observations": total_b,
                }

        consistency = round(min(1.0, len(active_days) / float(max(1, min(lookback_days, 14)))), 3)
        return {
            "totalObservations": total,
            "activeDays": len(active_days),
            "consistencyScore": consistency,
            "sufficientEvidence": total >= 5,
            "hourlyDistribution": hourly,
            "weekdayDistribution": [{"day": DAYS_OF_WEEK[i], "count": weekday[i]} for i in range(7)],
            "peakHours": peak_hours,
            "topDomains": [{"domain": k, "count": v} for k, v in domain_counts.most_common(6)],
            "topTools": [{"tool": k, "count": v} for k, v in tool_counts.most_common(8)],
            "timeDependentPreferences": time_prefs,
            "recurringActivities": recurring[:8],
        }

    def detect_behaviour_changes(self, lookback_days: int = 28, recent_days: int = 5) -> List[Dict[str, Any]]:
        """Compare baseline window vs recent window and separate temporary deviations from meaningful trends."""
        now = now_utc_ms()
        split_ms = now - max(1, recent_days) * 86400 * 1000
        start_ms = now - max(recent_days + 2, lookback_days) * 86400 * 1000

        with self.store._lock, self.store._connect() as conn:
            base_rows = conn.execute(
                "SELECT * FROM temporal_observations WHERE user_id=? AND observed_at >= ? AND observed_at < ?",
                (self.user_id, start_ms, split_ms),
            ).fetchall()
            rec_rows = conn.execute(
                "SELECT * FROM temporal_observations WHERE user_id=? AND observed_at >= ?",
                (self.user_id, split_ms),
            ).fetchall()

        if len(rec_rows) < 2:
            return self.list_behaviour_changes()

        base_tools = Counter(r["tool_name"] for r in base_rows if r["tool_name"])
        rec_tools = Counter(r["tool_name"] for r in rec_rows if r["tool_name"])
        base_doms = Counter(r["domain"] for r in base_rows if r["domain"])
        rec_doms = Counter(r["domain"] for r in rec_rows if r["domain"])

        detected_now: List[Dict[str, Any]] = []

        # 1. Emerging tool / workflow patterns
        for tool, r_cnt in rec_tools.items():
            b_cnt = base_tools.get(tool, 0)
            if b_cnt == 0 and r_cnt >= 2:
                classification = "emerging_pattern" if r_cnt >= 4 else "temporary_deviation"
                conf = round(min(0.92, 0.35 + r_cnt * 0.1), 3)
                detected_now.append(
                    {
                        "changeType": "emerging_tool_usage",
                        "domain": "workflow",
                        "subject": tool,
                        "summary": f"Recent repeated use of '{tool}' ({r_cnt}x in last {recent_days}d; 0x in baseline).",
                        "classification": classification,
                        "confidence": conf,
                        "supportCount": r_cnt,
                        "baseline": {"count": b_cnt},
                        "recent": {"count": r_cnt},
                    }
                )

        # 2. Routine timing shift (requires >=4 observations in both windows to call meaningful shift)
        if len(base_rows) >= 4 and len(rec_rows) >= 4:
            avg_base_hr = sum(int(r["hour_of_day"]) for r in base_rows) / len(base_rows)
            avg_rec_hr = sum(int(r["hour_of_day"]) for r in rec_rows) / len(rec_rows)
            diff_hr = abs(avg_rec_hr - avg_base_hr)
            if diff_hr >= 3.0:
                detected_now.append(
                    {
                        "changeType": "routine_timing_shift",
                        "domain": "schedule",
                        "subject": "active_hours",
                        "summary": f"Average activity hour shifted from {avg_base_hr:.1f}h to {avg_rec_hr:.1f}h.",
                        "classification": "long_term_trend" if len(rec_rows) >= 8 else "monitoring_shift",
                        "confidence": round(min(0.88, 0.45 + min(len(rec_rows), 10) * 0.04), 3),
                        "supportCount": len(rec_rows),
                        "baseline": {"avgHour": round(avg_base_hr, 2), "n": len(base_rows)},
                        "recent": {"avgHour": round(avg_rec_hr, 2), "n": len(rec_rows)},
                    }
                )

        # 3. Domain focus shift
        if base_doms and rec_doms:
            top_base, tb_cnt = base_doms.most_common(1)[0]
            top_rec, tr_cnt = rec_doms.most_common(1)[0]
            if top_base != top_rec and tr_cnt >= 2:
                cls = "confirmed_preference_shift" if tr_cnt >= 5 else "temporary_deviation"
                detected_now.append(
                    {
                        "changeType": "domain_focus_shift",
                        "domain": top_rec,
                        "subject": f"{top_base} -> {top_rec}",
                        "summary": f"Primary focus shifted from '{top_base}' ({tb_cnt}x) to '{top_rec}' ({tr_cnt}x).",
                        "classification": cls,
                        "confidence": round(min(0.9, 0.35 + tr_cnt * 0.08), 3),
                        "supportCount": tr_cnt,
                        "baseline": {"topDomain": top_base, "count": tb_cnt},
                        "recent": {"topDomain": top_rec, "count": tr_cnt},
                    }
                )

        with self.store._lock, self.store._connect() as conn:
            for item in detected_now:
                existing = conn.execute(
                    "SELECT id FROM behaviour_changes WHERE user_id=? AND change_type=? AND subject=? AND status != 'dismissed'",
                    (self.user_id, item["changeType"], item["subject"]),
                ).fetchone()
                status = "confirmed" if item["classification"] in ("emerging_pattern", "long_term_trend", "confirmed_preference_shift") else "monitoring"
                if existing:
                    conn.execute(
                        """
                        UPDATE behaviour_changes
                        SET summary=?, classification=?, confidence=?, support_count=?,
                            baseline_json=?, recent_json=?, status=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            item["summary"],
                            item["classification"],
                            item["confidence"],
                            item["supportCount"],
                            json.dumps(item["baseline"]),
                            json.dumps(item["recent"]),
                            status,
                            now,
                            existing["id"],
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO behaviour_changes(
                            user_id, change_type, domain, subject, summary, classification,
                            confidence, support_count, baseline_json, recent_json, status, detected_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            self.user_id,
                            item["changeType"],
                            item["domain"],
                            item["subject"],
                            item["summary"],
                            item["classification"],
                            item["confidence"],
                            item["supportCount"],
                            json.dumps(item["baseline"]),
                            json.dumps(item["recent"]),
                            status,
                            now,
                            now,
                        ),
                    )

        return self.list_behaviour_changes()

    def list_behaviour_changes(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM behaviour_changes WHERE user_id=? ORDER BY updated_at DESC LIMIT ?",
                (self.user_id, int(limit)),
            ).fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "id": r["id"],
                    "changeType": r["change_type"],
                    "domain": r["domain"],
                    "subject": r["subject"],
                    "summary": r["summary"],
                    "classification": r["classification"],
                    "confidence": round(float(r["confidence"]), 3),
                    "supportCount": r["support_count"],
                    "baseline": json.loads(r["baseline_json"] or "{}"),
                    "recent": json.loads(r["recent_json"] or "{}"),
                    "status": r["status"],
                    "detectedAt": r["detected_at"],
                    "updatedAt": r["updated_at"],
                }
            )
        return out

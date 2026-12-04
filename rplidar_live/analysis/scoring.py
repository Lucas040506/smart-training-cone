"""Time score per group, target-ring hit rate and rhythm stability.

All functions are pure: the same rounds/events always give the same report, which is
what makes post-hoc corrections and re-scoring possible without the original session.
"""
import statistics

STAMP_NAMES = ("start", "clockwise_end", "counterclockwise_start", "end")
STATUSES = ("correct", "incorrect", "unassessed", "unfinished")


def time_score(seconds, target):
    return max(0.0, min(100.0, 100 - (seconds - target) / target * 100))


def summarize(rounds, config):
    """Durations, per-group scores and the overall summary for a list of rounds."""
    target, groups = config["target_seconds"], config["groups"]
    normalized, scores = [], []

    def elapsed(row, first, last):
        return (row[last]["time_ms"] - row[first]["time_ms"]) / 1000 if row.get(first) and row.get(last) else None
    for row in rounds:
        total = elapsed(row, "start", "end")
        score = time_score(total, target) if row["status"] == "correct" and total and total > 0 else None
        if score is not None:
            scores.append(score)
        normalized.append({**row, "total_seconds": total, "clockwise_seconds": elapsed(row, "start", "clockwise_end"),
                           "turning_seconds": elapsed(row, "clockwise_end", "counterclockwise_start"),
                           "counterclockwise_seconds": elapsed(row, "counterclockwise_start", "end"), "score": score})
    assessed = sum(row["status"] != "unassessed" for row in normalized)
    summary = {"planned": groups, "attempted": len(normalized), "correct": len(scores), "assessed": assessed,
               "unassessed": len(normalized) - assessed, "unstarted": max(0, groups - len(normalized)),
               "average_score": sum(scores) / len(scores) if scores else None,
               "correctness": len(scores) / assessed * 100 if assessed else None,
               "coverage": assessed / len(normalized) * 100 if normalized else None,
               "total_seconds": sum(row["total_seconds"] or 0 for row in normalized)}
    return normalized, summary


def _hit(events, p):
    valid = [event for event in events if event["valid"]]
    hits = sum(p["inner_m"] <= event["distance_m"] <= p["outer_m"] for event in valid)
    return {"score": hits / len(valid) * 100 if valid else None, "hit": hits, "miss": len(valid) - hits,
            "unknown": len(events) - len(valid), "valid": len(valid), "candidates": len(events),
            "candidate_validity_pct": len(valid) / len(events) * 100 if events else None}


def _rhythm(events, gaps, p):
    intervals, unknown = [], []
    # Never bridge an uncertain event, a same-frame pair, or an unobserved alternation.
    for previous, current in zip(events, events[1:]):
        duration = current["time_ms"] - previous["time_ms"]
        reason = None
        if not previous["valid"] or not current["valid"]:
            reason = "相邻事件包含未评估候选"
        elif previous["track_id"] == current["track_id"]:
            reason = "未观察到双脚交替"
        elif duration <= max(previous["scan_period_ms"], current["scan_period_ms"]) * .5:
            reason = "事件过近，当前扫描时间分辨率不足"
        elif any(gap["start_ms"] < current["time_ms"] and gap["end_ms"] > previous["time_ms"] for gap in gaps):
            reason = "间隔跨越采集或跟踪中断"
        row = {"from_event": previous["id"], "to_event": current["id"], "interval_ms": duration}
        if reason:
            unknown.append({**row, "reason": reason})
        else:
            intervals.append({**row, "period_ms": max(previous["scan_period_ms"], current["scan_period_ms"])})
    reference = statistics.median(row["interval_ms"] for row in intervals) if intervals else None
    for row in intervals:
        row["tolerance_ms"] = max(reference * p["tolerance_pct"] / 100, row["period_ms"])
        row["stable"] = abs(row["interval_ms"] - reference) <= row["tolerance_ms"] + 1e-9
    enough = len(intervals) >= p["min_intervals"]
    stable = sum(row["stable"] for row in intervals)
    return {"status": "scored" if enough else "insufficient", "score": stable / len(intervals) * 100 if enough else None,
            "reference_ms": reference, "stable": stable, "valid": len(intervals), "unknown": len(unknown),
            "minimum_intervals": p["min_intervals"], "intervals": intervals, "excluded_intervals": unknown}


def evaluate_feet(events, gaps, rounds, p, algorithm):
    """Score each direction of each group separately; turns and rests are excluded."""
    segments, selected = [], {}
    for row in rounds:
        for name, first, last in (("clockwise", "start", "clockwise_end"), ("counterclockwise", "counterclockwise_start", "end")):
            endpoint = row.get(last) or (row.get("end") if name == "clockwise" else None)
            if not row.get(first) or not endpoint:
                continue
            start, end = row[first]["time_ms"], endpoint["time_ms"]
            if end <= start:
                continue
            # (start, end] includes the final step without double-counting a shared boundary.
            contained = sorted((e for e in events if start < e["time_ms"] <= end), key=lambda e: (e["time_ms"], e["id"]))
            for event in contained:
                selected[event["id"]] = {**event, "round": row["number"], "direction": name,
                                         "hit": p["inner_m"] <= event["distance_m"] <= p["outer_m"] if event["valid"] else None}
            segments.append({"round": row["number"], "direction": name, "start_ms": start, "end_ms": end,
                             "hit": _hit(contained, p), "rhythm": _rhythm(contained, gaps, p)})
    scored = [part["rhythm"] for part in segments if part["rhythm"]["status"] == "scored"]
    stable = sum(part["stable"] for part in scored)
    count = sum(part["valid"] for part in scored)
    return {"algorithm": algorithm, "method": "radar_candidate_estimate", "status": "complete",
            "config": {k: p[k] for k in ("inner_m", "outer_m", "detect_m", "tolerance_pct", "min_intervals")},
            "hit": _hit(list(selected.values()), p),
            "rhythm": {"score": stable / count * 100 if count else None, "stable": stable, "valid": count,
                       "minimum_intervals": p["min_intervals"], "scored_segments": len(scored),
                       "insufficient_segments": len(segments) - len(scored),
                       "unknown": sum(part["rhythm"]["unknown"] for part in segments)},
            "segments": segments, "events": sorted(selected.values(), key=lambda e: (e["time_ms"], e["id"])),
            "notice": "位置与换步均为雷达候选估计，尚未通过视频/压力传感器验证；轨迹编号不是左右脚标签。"}

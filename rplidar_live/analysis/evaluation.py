"""Compare automatic detections with coach annotations (ground truth) on a recording.

Steps are matched one-to-one by time (greedy, nearest first) within a tolerance;
lap boundaries are matched per boundary type. The result reports precision, recall,
F1 and timing / position errors so thresholds can be tuned on real data.
"""
import math
import statistics

from .laps import LapDetector
from .perception import Perception
from .scoring import STAMP_NAMES

BOUNDARY_KINDS = STAMP_NAMES


def run(frames, params, groups=100):
    """frames: iterable of (index, frame). Returns detected step events and rounds."""
    perception = Perception(params)
    laps = LapDetector(params, groups)
    events, count = [], 0
    for index, frame in frames:
        observation = perception.feed(frame, index)
        if observation is None:
            continue
        count += 1
        events.extend(observation["events"])
        laps.feed(observation)
    laps.finish()
    return {"events": events, "rounds": laps.rounds, "frames": count}


def _match(truth, detected, tolerance_ms):
    pairs = sorted(((abs(t["time_ms"] - d["time_ms"]), i, j) for i, t in enumerate(truth) for j, d in enumerate(detected)
                    if abs(t["time_ms"] - d["time_ms"]) <= tolerance_ms))
    used_t, used_d, matched = set(), set(), []
    for _, i, j in pairs:
        if i in used_t or j in used_d:
            continue
        used_t.add(i)
        used_d.add(j)
        matched.append((truth[i], detected[j]))
    return matched


def _stats(values):
    if not values:
        return {"mean": None, "median": None, "max": None}
    return {"mean": sum(values) / len(values), "median": statistics.median(values), "max": max(values)}


def compare(annotations, detected, step_tolerance_ms=300, boundary_tolerance_ms=2000):
    truth_steps = [a for a in annotations if a["kind"] == "step"]
    steps = [e for e in detected["events"] if e["valid"]]
    matched = _match(truth_steps, steps, step_tolerance_ms)
    tp = len(matched)
    precision = tp / len(steps) if steps else None
    recall = tp / len(truth_steps) if truth_steps else None
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else None
    time_errors = [abs(t["time_ms"] - d["time_ms"]) for t, d in matched]
    position_errors = [math.dist((t["x"], t["y"]), (d["x"], d["y"])) for t, d in matched
                       if t.get("x") is not None and t.get("y") is not None]
    boundaries = {}
    for kind in BOUNDARY_KINDS:
        truth = [a for a in annotations if a["kind"] == kind]
        found = [r[kind] for r in detected["rounds"] if r.get(kind)]
        pairs = _match(truth, found, boundary_tolerance_ms)
        boundaries[kind] = {"truth": len(truth), "detected": len(found), "matched": len(pairs),
                            "error_ms": _stats([abs(t["time_ms"] - d["time_ms"]) for t, d in pairs])}
    return {"steps": {"truth": len(truth_steps), "detected": len(steps), "matched": tp, "precision": precision,
                      "recall": recall, "f1": f1, "time_error_ms": _stats(time_errors),
                      "position_error_m": _stats(position_errors), "tolerance_ms": step_tolerance_ms},
            "boundaries": boundaries, "boundary_tolerance_ms": boundary_tolerance_ms,
            "rounds": [{k: r.get(k) for k in ("number", "status", "reason", *STAMP_NAMES)} for r in detected["rounds"]],
            "frames": detected["frames"]}

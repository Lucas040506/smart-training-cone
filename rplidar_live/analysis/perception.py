"""Frame -> observation: adaptive background, clustering, one trainee and feet.

Nothing here decides laps or scores; it only reports what each scan shows. The same
class runs for live scans and for historical recordings, frame by frame in time order.
"""
from collections import defaultdict
import math
import statistics

from .feet import FeetTracker
from .params import validate


def points_xy(frame, max_radius_m, min_radius_m=.15):
    """Raw [angle°, distance mm, quality] -> metric (x, y); zero quality / NaN dropped."""
    points = []
    for item in frame.get("points", []):
        if len(item) < 3:
            continue
        angle, distance, quality = item[:3]
        if not all(isinstance(n, (int, float)) and math.isfinite(n) for n in (angle, distance, quality)):
            continue
        if quality <= 0 or not min_radius_m * 1000 <= distance <= max_radius_m * 1000:
            continue
        theta = math.radians(angle)
        points.append((math.cos(theta) * distance / 1000, math.sin(theta) * distance / 1000))
    return points


def bearing_bin(point):
    return int(math.degrees(math.atan2(point[1], point[0])) % 360)


class BackgroundModel:
    """Per-cell occupancy probability with evidence-based forgetting.

    A cell only loses probability when a beam on its bearing returned from *beyond*
    it (the laser saw through it). Sparse scans or occlusion by the trainee therefore
    never erase walls. Cells near the tracked trainee are never learned, so a person
    who stands still is not absorbed into the background.
    """

    def __init__(self, params):
        self.p = params
        self.cell = params["bg_cell_m"]
        self.cells = {}
        self.first_ms = self.last_ms = None
        self.frames = 0

    @property
    def ready(self):
        return self.frames >= 5 and self.last_ms - self.first_ms >= self.p["bg_warmup_s"] * 1000

    def key(self, point):
        return (math.floor(point[0] / self.cell), math.floor(point[1] / self.cell))

    def update(self, points, at, protect=()):
        dt = min(500, at - self.last_ms) if self.last_ms is not None else 100
        warm = not self.ready
        tau_up = self.p["bg_warmup_s"] * 1000 / 3 if warm else self.p["bg_learn_s"] * 1000
        a_up = 1 - math.exp(-dt / tau_up)
        a_down = 1 - math.exp(-dt / (self.p["bg_forget_s"] * 1000))
        hits = defaultdict(list)
        nearest = {}
        for point in points:
            hits[self.key(point)].append(point)
            b, r = bearing_bin(point), math.hypot(*point)
            nearest[b] = min(nearest.get(b, math.inf), r)
        match = self.p["bg_match_m"]
        for key, cell in list(self.cells.items()):
            if key in hits:
                continue
            r = math.hypot(cell[1], cell[2])
            seen = nearest.get(bearing_bin((cell[1], cell[2])))
            # No return on this bearing, or something closer: no evidence either way.
            if seen is None or seen <= r + match:
                continue
            cell[0] -= a_down * cell[0]
            if cell[0] < .02:
                del self.cells[key]
        for key, values in hits.items():
            cx = sum(p[0] for p in values) / len(values)
            cy = sum(p[1] for p in values) / len(values)
            protected = any(math.dist((cx, cy), q) <= .6 for q in protect)
            cell = self.cells.get(key)
            if cell is None:
                if protected:
                    continue
                cell = self.cells[key] = [0.0, cx, cy, 0]
            if not protected:
                cell[0] += a_up * (1 - cell[0])
                weight = min(cell[3], 30)
                cell[1] = (cell[1] * weight + cx) / (weight + 1)
                cell[2] = (cell[2] * weight + cy) / (weight + 1)
                cell[3] += 1
        if self.first_ms is None:
            self.first_ms = at
        self.last_ms = at
        self.frames += 1

    def is_background(self, point):
        gx, gy = self.key(point)
        reach = math.ceil(self.p["bg_match_m"] / self.cell)
        threshold, match = self.p["bg_threshold"], self.p["bg_match_m"]
        for dx in range(-reach, reach + 1):
            for dy in range(-reach, reach + 1):
                cell = self.cells.get((gx + dx, gy + dy))
                if cell and cell[0] >= threshold and math.dist(point, (cell[1], cell[2])) <= match:
                    return True
        return False

    def snapshot(self):
        threshold = self.p["bg_threshold"]
        return {"ready": self.ready, "frames": self.frames, "first_time_ms": self.first_ms, "last_time_ms": self.last_ms,
                "cells": sum(cell[0] >= threshold for cell in self.cells.values())}


def clusters(points, params):
    """Euclidean connected components; each cluster flagged foot-shaped or not."""
    link = params["cluster_link_m"]
    grid = defaultdict(list)
    for index, point in enumerate(points):
        grid[(math.floor(point[0] / link), math.floor(point[1] / link))].append(index)
    visited, result = set(), []
    for seed in range(len(points)):
        if seed in visited:
            continue
        pending, members = [seed], []
        visited.add(seed)
        while pending:
            index = pending.pop()
            members.append(points[index])
            gx, gy = (math.floor(v / link) for v in points[index])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for neighbor in grid.get((gx + dx, gy + dy), ()):
                        if neighbor not in visited and math.dist(points[index], points[neighbor]) <= link:
                            visited.add(neighbor)
                            pending.append(neighbor)
        if len(members) < params["cluster_min_points"]:
            continue
        center = (statistics.median(p[0] for p in members), statistics.median(p[1] for p in members))
        extent = max(math.dist(center, p) for p in members) * 2
        foot = params["cluster_min_extent_m"] <= extent <= params["cluster_max_extent_m"] and len(members) <= 200
        result.append({"x": center[0], "y": center[1], "extent_m": extent, "points": len(members), "foot": foot})
    return result


class PersonTracker:
    """Picks the single trainee: nearby clusters merged, nearest to the last position."""

    def __init__(self, params):
        self.p = params
        self.position = None
        self.last_ms = None

    def update(self, items, at):
        parent = list(range(len(items)))

        def root(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                if math.dist((items[i]["x"], items[i]["y"]), (items[j]["x"], items[j]["y"])) <= self.p["person_link_m"]:
                    parent[root(i)] = root(j)
        groups = defaultdict(list)
        for i, item in enumerate(items):
            groups[root(i)].append(item)
        candidates = []
        for members in groups.values():
            weight = sum(m["points"] for m in members)
            x = sum(m["x"] for m in members) / len(members)
            y = sum(m["y"] for m in members) / len(members)
            r = math.hypot(x, y)
            if self.p["person_min_r_m"] <= r <= self.p["detect_m"]:
                candidates.append({"x": x, "y": y, "r": r, "points": weight, "clusters": members})
        recent = self.position is not None and at - self.last_ms <= self.p["person_lost_ms"]
        chosen = None
        if recent and candidates:
            elapsed = (at - self.last_ms) / 1000
            gate = self.p["person_gate_m"] + 3.0 * elapsed
            near = min(candidates, key=lambda c: math.dist((c["x"], c["y"]), self.position))
            if math.dist((near["x"], near["y"]), self.position) <= gate:
                chosen = near
        elif candidates:
            chosen = max(candidates, key=lambda c: c["points"])
        if chosen:
            self.position = (chosen["x"], chosen["y"])
            self.last_ms = at
            chosen["angle_deg"] = math.degrees(math.atan2(chosen["y"], chosen["x"]))
        return chosen


class Perception:
    def __init__(self, params=None):
        self.params = validate(params)
        self.background = BackgroundModel(self.params)
        self.person = PersonTracker(self.params)
        self.feet = FeetTracker(self.params)
        self.last_time = None
        self.processed = 0
        self.latest = None
        self.last_person = None

    def feed(self, frame, index=None):
        """Process one raw frame; frames not newer than the previous one are skipped."""
        at = frame.get("received_at_ms")
        if isinstance(at, bool) or not isinstance(at, int):
            raise ValueError("原始帧时间无效")
        if self.last_time is not None and at <= self.last_time:
            return None
        before = len(self.feet.events), len(self.feet.gaps)
        gap = None
        if self.last_time is not None and at - self.last_time > self.params["frame_gap_ms"]:
            gap = {"start_ms": self.last_time, "end_ms": at, "reason": "采集帧时间中断"}
            self.feet.interrupt(at, index, frame.get("id"), gap)
        else:
            self.feet.arrival(at - self.last_time if self.last_time is not None else None)
        self.last_time = at
        self.processed += 1
        points = points_xy(frame, self.params["detect_m"])
        stamp = {"time_ms": at, "frame_id": frame.get("id"), "frame_index": index}
        if not self.background.ready:
            self.background.update(points, at)
            self.latest = {**stamp, "status": "warming", "person": None, "tracks": [], "ambiguous": [], "events": self.feet.events[before[0]:],
                           "gaps": self.feet.gaps[before[1]:], "message": "正在学习场地背景，请保持雷达不动",
                           "scan_period_ms": self.feet.period_ms()}
            return self.latest
        foreground = [p for p in points if not self.background.is_background(p)]
        protect = [self.last_person] if self.last_person else []
        self.background.update(points, at, protect)
        found = clusters(foreground, self.params)
        person = self.person.update(found, at)
        self.last_person = (person["x"], person["y"]) if person else None
        members = person["clusters"] if person else []
        tracks, ambiguous, message = self.feet.update([c for c in members if c["foot"]], [c for c in members if not c["foot"]],
                                                      at, index, frame.get("id"))
        new_gaps = self.feet.gaps[before[1]:]
        self.latest = {**stamp, "status": "ready",
                       "person": {k: person[k] for k in ("x", "y", "r", "angle_deg", "points")} if person else None,
                       "tracks": tracks, "ambiguous": ambiguous[:5], "events": self.feet.events[before[0]:],
                       "gaps": new_gaps, "message": message if person else "检测范围内未发现训练者",
                       "scan_period_ms": self.feet.period_ms()}
        return self.latest

    def snapshot(self):
        return {"params": self.params, "processed": self.processed, "background": self.background.snapshot(),
                "last_time_ms": self.last_time}

"""Experimental 2-D leg/foot candidates; no anatomical identity or contact sensing.

All event times come from original scan reception times. Background calibration is
explicit, tracking covers a larger area than the scoring ring, and uncertain
associations never generate a confident footfall. Only the standard library is used.
"""
from collections import Counter, defaultdict, deque
from copy import deepcopy
import itertools
import json
import math
import secrets
import statistics
import threading
import time

VERSION = "foot-candidates-v1"
DEFAULTS = {"inner_m": .6, "outer_m": 1.0, "detect_m": 2.5, "tolerance_pct": 20.0}
BACKGROUND_MS = 2000
MAX_GAP_MS = 500
MIN_INTERVALS = 10
MAX_FRAMES = 20000


def config(value=None):
    if value is None:
        value = DEFAULTS
    if not isinstance(value, dict):
        raise ValueError("脚步评估参数需要 JSON 对象")
    result = {}
    for name, default in DEFAULTS.items():
        number = value.get(name, default)
        if isinstance(number, bool) or not isinstance(number, (float, int)) or not math.isfinite(number):
            raise ValueError("脚步评估参数必须为有限数字")
        result[name] = float(number)
    if not .15 <= result["inner_m"] < result["outer_m"] <= 5.5:
        raise ValueError("目标环带需满足 0.15 ≤ 内半径 < 外半径 ≤ 5.5 米")
    if not result["outer_m"] + .3 <= result["detect_m"] <= 6:
        raise ValueError("检测半径需比目标外半径至少大 0.3 米，且不超过 6 米")
    if not 5 <= result["tolerance_pct"] <= 100:
        raise ValueError("节奏允许波动应为 5%–100%")
    return result


def cartesian(frame, radius):
    points = []
    for item in frame.get("points", []):
        if len(item) < 3:
            continue
        angle, distance, quality = item[:3]
        if not all(isinstance(n, (int, float)) and math.isfinite(n) for n in (angle, distance, quality)):
            continue
        if not 150 <= distance <= radius * 1000 or quality <= 0:
            continue
        theta = math.radians(angle)
        points.append((math.cos(theta) * distance / 1000, math.sin(theta) * distance / 1000))
    return points


class Background:
    def __init__(self):
        self.grid = defaultdict(list)
        self.frames = 0
        self.first_time = self.last_time = None
        self.first_index = self.last_index = None
        self.occupied = Counter()
        self.cell = .08

    def key(self, point):
        return tuple(math.floor(n / self.cell) for n in point)

    def add(self, points, at, index):
        if self.first_time is None:
            self.first_time, self.first_index = at, index
        self.frames += 1
        self.last_time, self.last_index = at, index
        cells = defaultdict(list)
        for point in points:
            cells[self.key(point)].append(point)
        for key, values in cells.items():
            self.occupied[key] += 1
            self.grid[key].append((statistics.median(p[0] for p in values), statistics.median(p[1] for p in values)))

    def finish(self):
        # Keep repeatedly observed static cells; a single transient/noisy return is not a wall.
        threshold = max(2, math.ceil(self.frames * .3))
        self.grid = {key: [(statistics.median(p[0] for p in values), statistics.median(p[1] for p in values))]
                     for key, values in self.grid.items() if self.occupied[key] >= threshold}
        if len(self.grid) < 3:
            raise ValueError("背景有效点过少，请扩大检测范围并在无人时重新采样")

    def foreground(self, point):
        cell = self.key(point)
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                for other in self.grid.get((cell[0] + dx, cell[1] + dy), ()):
                    if math.dist(point, other) <= .10:
                        return False
        return True

    def snapshot(self):
        return {"frames": self.frames, "first_time_ms": self.first_time, "last_time_ms": self.last_time,
                "first_index": self.first_index, "last_index": self.last_index,
                "span_ms": (self.last_time - self.first_time) if self.first_time is not None else 0}


def clusters(points):
    """Euclidean connected components in a spatial hash, with shape/size rejection."""
    grid = defaultdict(list)
    cell = .12
    for index, point in enumerate(points):
        grid[(math.floor(point[0] / cell), math.floor(point[1] / cell))].append(index)
    visited, result, ambiguous = set(), [], []
    for seed in range(len(points)):
        if seed in visited:
            continue
        pending, members = [seed], []
        visited.add(seed)
        while pending:
            index = pending.pop()
            members.append(points[index])
            gx, gy = (math.floor(v / cell) for v in points[index])
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for neighbor in grid.get((gx + dx, gy + dy), ()):
                        if neighbor not in visited and math.dist(points[index], points[neighbor]) <= cell:
                            visited.add(neighbor)
                            pending.append(neighbor)
        if len(members) < 3:
            continue
        center = (statistics.median(p[0] for p in members), statistics.median(p[1] for p in members))
        extent = max(math.dist(center, p) for p in members) * 2
        item = {"x": center[0], "y": center[1], "extent_m": extent, "points": len(members)}
        if .025 <= extent <= .42 and len(members) <= 200:
            result.append(item)
        else:
            ambiguous.append(item)
    return result, ambiguous


class FootTracker:
    def __init__(self, settings=None):
        self.config = config(settings)
        self.background = Background()
        self.status = "calibrating"
        self.error = None
        self.tracks = {}
        self.next_track = 1
        self.events = []
        self.gaps = []
        self.arrivals = deque(maxlen=60)
        self.last_time = None
        self.processed = 0
        self.latest = None
        self.awaiting_separation = False

    def period_ms(self):
        return statistics.median(self.arrivals) if self.arrivals else 120.0

    def _event(self, track, at, index, frame_id, valid, reason, point=None):
        p = point or track["position"]
        self.events.append({"id": len(self.events) + 1, "track_id": track["id"], "time_ms": at,
                            "frame_index": index, "frame_id": frame_id, "x": p[0], "y": p[1],
                            "distance_m": math.hypot(*p), "valid": valid, "reason": reason,
                            "scan_period_ms": self.period_ms(), "origin": "radar_estimate"})

    def _lose(self, track, at, index, frame_id, reason):
        self.gaps.append({"start_ms": track["last_ms"], "end_ms": at, "reason": reason})
        if track["moving"] or "合并" in reason or "关联不确定" in reason:
            self._event(track, at, index, frame_id, False, reason)
        track["moving"] = False
        track["stable"] = []

    def feed(self, frame, index=None):
        at = frame["received_at_ms"]
        if not isinstance(at, int):
            raise ValueError("原始帧时间无效")
        if self.last_time is not None and at <= self.last_time:
            raise ValueError("脚步分析需要按原始时间顺序处理，不能倒序或重复帧")
        if self.processed >= MAX_FRAMES:
            raise ValueError("本次脚步分析达到 20000 帧上限，请新建分析")
        if self.last_time is not None:
            delta = at - self.last_time
            if delta > MAX_GAP_MS:
                self.gaps.append({"start_ms": self.last_time, "end_ms": at, "reason": "采集帧时间中断"})
                for track in self.tracks.values():
                    self._lose(track, at, index, frame["id"], "采集帧中断，无法确认换步")
                self.tracks.clear()
                self.awaiting_separation = True
            else:
                self.arrivals.append(delta)
        self.last_time = at
        self.processed += 1
        points = cartesian(frame, self.config["detect_m"])
        if self.status == "calibrating":
            self.background.add(points, at, index)
            if self.background.snapshot()["span_ms"] >= BACKGROUND_MS and self.background.frames >= 5:
                self.background.finish()
                self.status = "ready"
            self.latest = self._model(frame, index, [], [], "背景采样完成，请让训练者进入" if self.status == "ready" else "正在采样无人背景")
            return self.latest
        foreground = [p for p in points if self.background.foreground(p)]
        candidates, ambiguous = clusters(foreground)
        # An oversized blob that overlaps both predictions cannot be split into two feet safely.
        if len(candidates) > 2:
            ambiguous.extend(candidates)
            candidates = []
        if self.awaiting_separation:
            if len(candidates) == 2:
                self.awaiting_separation = False
            else:
                ambiguous.extend(candidates)
                candidates = []
        blocked = set()
        for item in candidates + ambiguous:
            near = [tid for tid, track in self.tracks.items()
                    if math.dist(track["position"], (item["x"], item["y"])) <= max(.18, item["extent_m"] / 2 + .08)]
            if len(near) >= 2:
                blocked.update(near)
        if len(candidates) == 1 and len(self.tracks) == 2:
            center = (candidates[0]["x"], candidates[0]["y"])
            distances = [math.dist(track["position"], center) for track in self.tracks.values()]
            if max(distances) <= .50 and abs(distances[0] - distances[1]) < .10:
                blocked.update(self.tracks)
        if blocked:
            candidates = [item for item in candidates if not any(math.dist(self.tracks[tid]["position"], (item["x"], item["y"])) < .4 for tid in blocked)]
            self.awaiting_separation = True
        for tid in blocked:
            track = self.tracks.pop(tid)
            self._lose(track, at, index, frame["id"], "双脚候选合并，身份关联不确定")
        tracks = list(self.tracks.values())
        # Exhaustive assignment is tiny (at most two tracks), with one-to-one matching.
        choices = []
        for assignment in itertools.product(range(-1, len(candidates)), repeat=len(tracks)):
            used = [x for x in assignment if x >= 0]
            if len(set(used)) != len(used):
                continue
            cost = 0.0
            for track, selected in zip(tracks, assignment):
                if selected == -1:
                    cost += .55
                    continue
                item = candidates[selected]
                elapsed = (at - track["last_ms"]) / 1000
                predicted = tuple(track["position"][i] + track["velocity"][i] * min(elapsed, .2) for i in (0, 1))
                distance = math.dist(predicted, (item["x"], item["y"]))
                # Limit angular/position jumps instead of relabeling an implausible foot.
                gate = min(.50, .10 + 3.0 * elapsed)
                cost += distance if distance <= gate else 100
            choices.append((cost, assignment))
        choices.sort()
        assignment = choices[0][1] if choices else ()
        uncertain = len(choices) > 1 and choices[1][0] - choices[0][0] < .035 and len(tracks) == 2 and len(candidates) == 2
        if uncertain:
            for track in tracks:
                self._lose(track, at, index, frame["id"], "双脚交叉，轨迹关联不确定")
            self.tracks.clear()
            self.awaiting_separation = True
            tracks, assignment, candidates = [], (), []
        used = set()
        for track, selected in zip(tracks, assignment):
            if selected < 0 or choices[0][0] >= 100:
                if at - track["last_ms"] >= MAX_GAP_MS:
                    self._lose(track, at, index, frame["id"], "候选被遮挡或离开检测区域")
                    self.tracks.pop(track["id"], None)
                continue
            used.add(selected)
            item = candidates[selected]
            position = (item["x"], item["y"])
            elapsed = (at - track["last_ms"]) / 1000
            velocity = tuple((position[i] - track["position"][i]) / elapsed for i in (0, 1))
            speed = math.hypot(*velocity)
            if math.dist(position, track["anchor"]) >= .08:
                track["moving"] = True
            if track["moving"] and speed <= .25:
                track["stable"].append({"point": position, "time_ms": at, "index": index, "frame_id": frame["id"]})
                if len(track["stable"]) >= 2:
                    stable = track["stable"][-2:]
                    first = stable[0]
                    center = tuple(statistics.median(s["point"][i] for s in stable) for i in (0, 1))
                    if first["time_ms"] - track["last_event"] >= 180:
                        self._event(track, first["time_ms"], first["index"], first["frame_id"], True, "移动后连续两帧相对稳定", center)
                        track["last_event"] = first["time_ms"]
                    track["anchor"] = center
                    track["moving"] = False
                    track["stable"] = []
            else:
                track["stable"] = []
            track.update(position=position, velocity=velocity, last_ms=at, points=item["points"], extent_m=item["extent_m"])
        for selected, item in enumerate(candidates):
            if selected in used or len(self.tracks) >= 2:
                continue
            tid = self.next_track
            self.next_track += 1
            point = (item["x"], item["y"])
            self.tracks[tid] = {"id": tid, "position": point, "anchor": point, "velocity": (0, 0),
                                "last_ms": at, "last_event": 0, "moving": False, "stable": [],
                                "points": item["points"], "extent_m": item["extent_m"]}
        visible = [{"id": tr["id"], "x": tr["position"][0], "y": tr["position"][1],
                    "distance_m": math.hypot(*tr["position"]), "moving": tr["moving"], "points": tr["points"]}
                   for tr in self.tracks.values() if tr["last_ms"] == at]
        message = "候选合并或过多，暂停可靠判定" if ambiguous or blocked or uncertain else "正在跟踪脚部候选" if visible else "未检测到可用脚部候选"
        self.latest = self._model(frame, index, visible, ambiguous, message)
        return self.latest

    def _model(self, frame, index, tracks, ambiguous, message):
        return {"frame_id": frame["id"], "frame_index": index, "time_ms": frame["received_at_ms"],
                "tracks": tracks, "ambiguous": ambiguous[:5], "message": message,
                "event_count": sum(e["valid"] for e in self.events), "unknown_count": sum(not e["valid"] for e in self.events),
                "scan_period_ms": self.period_ms()}


def _hit(events, settings):
    valid = [event for event in events if event["valid"]]
    hits = sum(settings["inner_m"] <= event["distance_m"] <= settings["outer_m"] for event in valid)
    return {"score": hits / len(valid) * 100 if valid else None, "hit": hits, "miss": len(valid) - hits,
            "unknown": len(events) - len(valid), "valid": len(valid), "candidates": len(events),
            "candidate_validity_pct": len(valid) / len(events) * 100 if events else None}


def _rhythm(events, gaps, settings):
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
        row["tolerance_ms"] = max(reference * settings["tolerance_pct"] / 100, row["period_ms"])
        row["stable"] = abs(row["interval_ms"] - reference) <= row["tolerance_ms"] + 1e-9
    enough = len(intervals) >= MIN_INTERVALS
    stable = sum(row["stable"] for row in intervals)
    return {"status": "scored" if enough else "insufficient", "score": stable / len(intervals) * 100 if enough else None,
            "reference_ms": reference, "stable": stable, "valid": len(intervals), "unknown": len(unknown),
            "minimum_intervals": MIN_INTERVALS, "intervals": intervals, "excluded_intervals": unknown}


def evaluate(events, gaps, rounds, settings):
    """Score each direction separately; exclude turn/rest and preserve genuine pauses."""
    settings = config(settings)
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
            contained = sorted((event for event in events if start < event["time_ms"] <= end), key=lambda e: (e["time_ms"], e["id"]))
            for event in contained:
                selected[event["id"]] = {**event, "round": row["number"], "direction": name,
                                          "hit": settings["inner_m"] <= event["distance_m"] <= settings["outer_m"] if event["valid"] else None}
            segments.append({"round": row["number"], "direction": name, "start_ms": start, "end_ms": end,
                             "hit": _hit(contained, settings), "rhythm": _rhythm(contained, gaps, settings)})
    scored = [part["rhythm"] for part in segments if part["rhythm"]["status"] == "scored"]
    stable = sum(part["stable"] for part in scored)
    count = sum(part["valid"] for part in scored)
    return {"algorithm": VERSION, "method": "radar_candidate_estimate", "status": "complete",
            "config": settings, "hit": _hit(list(selected.values()), settings),
            "rhythm": {"score": stable / count * 100 if count else None, "stable": stable, "valid": count,
                       "minimum_intervals": MIN_INTERVALS, "scored_segments": len(scored),
                       "insufficient_segments": len(segments) - len(scored),
                       "unknown": sum(part["rhythm"]["unknown"] for part in segments)},
            "segments": segments, "events": sorted(selected.values(), key=lambda e: (e["time_ms"], e["id"])),
            "gaps": gaps, "notice": "位置与换步均为雷达候选估计，尚未通过视频/压力传感器验证；轨迹编号不是左右脚标签。"}


class Analysis:
    def __init__(self, source, settings, background_index=None):
        self.id = "feet_" + secrets.token_hex(12)
        self.source = source
        self.config = config(settings)
        self.background_index = background_index
        self.tracker = FootTracker(self.config)
        self.lock = threading.RLock()
        self.models = {}
        self.processing = source["kind"] == "recording"
        self.error = None
        self.total = None
        self.closed = False
        self.created = time.monotonic()

    def feed(self, frame, index=None):
        with self.lock:
            try:
                model = self.tracker.feed(frame, index)
                key = index if index is not None else frame["id"]
                self.models[key] = model
            except Exception as exc:
                self.error = str(exc)
                self.closed = True

    def snapshot(self):
        with self.lock:
            return {"id": self.id, "source": self.source, "config": self.config,
                    "status": "error" if self.error else "processing" if self.processing else self.tracker.status,
                    "error": self.error, "processed": self.tracker.processed, "total": self.total,
                    "background": self.tracker.background.snapshot(), "latest": deepcopy(self.tracker.latest),
                    "closed": self.closed, "algorithm": VERSION}

    def result(self, rounds):
        with self.lock:
            if self.processing or self.tracker.status != "ready":
                raise ValueError(self.error or "脚步分析尚未完成背景采样或历史处理")
            value = evaluate(self.tracker.events, self.tracker.gaps, rounds, self.config)
            value["background"] = self.tracker.background.snapshot()
            value["analyzed_frames"] = self.tracker.processed
            value["analyzed_until_ms"] = self.tracker.last_time
            if self.error:
                value["status"] = "partial"
                value["reason"] = self.error
            return value


class FootAnalysisManager:
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.items = {}
        self.closed = threading.Event()

    def create(self, source, settings, background_index=None):
        if not isinstance(source, dict) or source.get("kind") not in ("live", "recording"):
            raise ValueError("脚步分析数据来源无效")
        item = Analysis(dict(source), settings, background_index)
        if source["kind"] == "recording":
            metadata = self.store.get(source.get("recording_id"))
            if not isinstance(background_index, int) or isinstance(background_index, bool) or not 0 <= background_index < metadata["frame_count"]:
                raise ValueError("请选择有效的无人背景起始帧")
            item.total = metadata["frame_count"] - background_index
        with self.lock:
            if len(self.items) >= 8:
                candidates = [value for value in self.items.values() if value.closed or value.source["kind"] == "recording" and not value.processing]
                if not candidates:
                    raise ValueError("已有多个脚步分析，请先结束已有分析")
                self.items.pop(min(candidates, key=lambda value: value.created).id)
            if source["kind"] == "live" and sum(not value.closed and value.source["kind"] == "live" for value in self.items.values()) >= 3:
                raise ValueError("实时脚步分析最多同时开启三份，请先结束之前的分析")
            self.items[item.id] = item
        if source["kind"] == "recording":
            threading.Thread(target=self._historical, args=(item,), daemon=True).start()
        return item.snapshot()

    def _historical(self, item):
        try:
            for line in self.store.export(item.source["recording_id"]):
                if self.closed.is_set() or item.closed:
                    break
                event = json.loads(line)
                if event.get("type") != "saved_frame" or event["index"] < item.background_index:
                    continue
                item.feed(event["frame"], event["index"])
                if item.error:
                    break
            with item.lock:
                if item.tracker.status != "ready" and not item.error:
                    item.error = "剩余数据不足以采样两秒背景，请选择更早的无人帧"
        except Exception as exc:
            with item.lock:
                item.error = str(exc)
        finally:
            with item.lock:
                item.processing = False

    def get(self, identifier):
        with self.lock:
            if identifier not in self.items:
                raise KeyError("脚步分析已失效，请重新采样背景")
            return self.items[identifier]

    def feed_live(self, frame):
        with self.lock:
            targets = [item for item in self.items.values() if item.source["kind"] == "live" and not item.closed]
        for item in targets:
            item.feed(frame)

    def interrupt_live(self, reason):
        with self.lock:
            targets = [item for item in self.items.values() if item.source["kind"] == "live" and not item.closed]
        for item in targets:
            with item.lock:
                item.error = reason
                item.closed = True

    def finalize(self, reference, report):
        if not isinstance(reference, dict):
            raise ValueError("脚步分析引用无效")
        try:
            item = self.get(reference.get("id"))
        except KeyError:
            return {"status": "unavailable", "reference": reference, "reason": "分析会话已失效；已保留分圈结果，脚步指标无法恢复"}
        if item.source["kind"] != report["source"]["kind"] or (item.source["kind"] == "recording" and item.source.get("recording_id") != report["source"].get("recording_id")):
            raise ValueError("脚步分析与本次训练的数据来源不一致")
        try:
            result = item.result(report["rounds"])
        except ValueError as exc:
            return {"status": "unavailable", "reference": reference, "reason": str(exc)}
        result["reference"] = {"id": item.id}
        if item.source["kind"] == "live":
            with item.lock:
                item.closed = True
        return result

    def close(self):
        self.closed.set()
        with self.lock:
            for item in self.items.values():
                item.closed = True

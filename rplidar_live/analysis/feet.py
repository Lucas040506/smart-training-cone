"""Anonymous foot tracks and candidate step events (move -> stable state machine).

Input is the trainee's clusters for one frame. Uncertain associations (merged feet,
crossing, too many candidates, gaps) never produce a confident step; they are logged
as unassessed candidates with a reason. Track numbers are not anatomical left/right.
"""
from collections import deque
import itertools
import math
import statistics


class FeetTracker:
    def __init__(self, params):
        self.p = params
        self.tracks = {}
        self.next_track = 1
        self.events = []
        self.gaps = []
        self.arrivals = deque(maxlen=60)
        self.awaiting_separation = False

    def period_ms(self):
        return statistics.median(self.arrivals) if self.arrivals else 120.0

    def arrival(self, delta):
        if delta is not None:
            self.arrivals.append(delta)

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

    @staticmethod
    def _shadowed(track, item):
        """True when the track lies behind the candidate as seen from the radar."""
        tx, ty = track["position"]
        r_item, r_track = math.hypot(item["x"], item["y"]), math.hypot(tx, ty)
        if r_track <= r_item + .03:
            return False
        half = math.degrees(math.atan2(item["extent_m"] / 2 + .06, r_item))
        diff = abs((math.degrees(math.atan2(ty, tx) - math.atan2(item["y"], item["x"])) + 180) % 360 - 180)
        return diff <= half

    def interrupt(self, at, index, frame_id, gap):
        self.gaps.append(gap)
        for track in self.tracks.values():
            self._lose(track, at, index, frame_id, "采集帧中断，无法确认换步")
        self.tracks.clear()
        self.awaiting_separation = True

    def update(self, candidates, ambiguous, at, index, frame_id):
        candidates, ambiguous = list(candidates), list(ambiguous)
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
        # A merged (non-foot-shaped) blob touching both tracks cannot be split safely.
        # Two separate foot-shaped candidates are left to the cost-margin check below.
        for item in ambiguous:
            near = [tid for tid, track in self.tracks.items()
                    if math.dist(track["position"], (item["x"], item["y"])) <= max(.18, item["extent_m"] / 2 + .08)]
            if len(near) >= 2:
                blocked.update(near)
        if len(candidates) == 1 and len(self.tracks) == 2:
            center = (candidates[0]["x"], candidates[0]["y"])
            distances = [math.dist(track["position"], center) for track in self.tracks.values()]
            hidden = [tid for tid, track in self.tracks.items() if self._shadowed(track, candidates[0])]
            # One foot standing in the laser shadow of the other is expected occlusion, not a merge.
            if len(hidden) != 1 and max(distances) <= .50 and abs(distances[0] - distances[1]) < .10:
                blocked.update(self.tracks)
        if blocked:
            candidates = [item for item in candidates
                          if not any(math.dist(self.tracks[tid]["position"], (item["x"], item["y"])) < .4 for tid in blocked)]
            self.awaiting_separation = True
        for tid in blocked:
            self._lose(self.tracks.pop(tid), at, index, frame_id, "双脚候选合并，身份关联不确定")
        tracks = list(self.tracks.values())
        # A track standing in the laser shadow of a candidate is expected to be invisible,
        # and is unlikely to be that candidate itself.
        shadows = {(track["id"], j) for track in tracks for j, item in enumerate(candidates) if self._shadowed(track, item)}
        hidden = {tid for tid, _ in shadows}
        choices = []
        for assignment in itertools.product(range(-1, len(candidates)), repeat=len(tracks)):
            used = [x for x in assignment if x >= 0]
            if len(set(used)) != len(used):
                continue
            cost = 0.0
            for track, selected in zip(tracks, assignment):
                if selected == -1:
                    cost += .1 if track["id"] in hidden else self.p["track_gate_m"] + .05
                    continue
                item = candidates[selected]
                elapsed = (at - track["last_ms"]) / 1000
                predicted = tuple(track["position"][i] + track["velocity"][i] * min(elapsed, .2) for i in (0, 1))
                distance = math.dist(predicted, (item["x"], item["y"]))
                gate = min(self.p["track_gate_m"], .10 + 3.0 * elapsed)
                cost += (distance + (.15 if (track["id"], selected) in shadows else 0)) if distance <= gate else 100
            choices.append((cost, assignment))
        choices.sort()
        assignment = choices[0][1] if choices else ()
        # Crossing ambiguity is about swapping identities: compare the best full
        # assignment with its swap, not with options that leave a foot unmatched.
        uncertain = False
        if len(tracks) == 2 and len(candidates) == 2 and choices and -1 not in choices[0][1] and choices[0][0] < 100:
            swapped = tuple(reversed(choices[0][1]))
            swap_cost = next(cost for cost, option in choices if option == swapped)
            uncertain = swap_cost - choices[0][0] < self.p["assoc_margin_m"]
        if uncertain:
            for track in tracks:
                self._lose(track, at, index, frame_id, "双脚交叉，轨迹关联不确定")
            self.tracks.clear()
            self.awaiting_separation = True
            tracks, assignment, candidates = [], (), []
        used = set()
        for track, selected in zip(tracks, assignment):
            if selected < 0 or choices[0][0] >= 100:
                if at - track["last_ms"] >= self.p["track_lost_ms"]:
                    self._lose(track, at, index, frame_id, "候选被遮挡或离开检测区域")
                    self.tracks.pop(track["id"], None)
                continue
            used.add(selected)
            self._advance(track, candidates[selected], at, index, frame_id)
        # One trainee has at most two feet: a single leftover candidate and a single
        # recently-seen leftover track (e.g. a foot that swung through a laser shadow)
        # belong together if the jump is physically plausible.
        left_tracks = [t for t in tracks if t["last_ms"] != at and t["id"] in self.tracks]
        left_items = [j for j in range(len(candidates)) if j not in used]
        if not uncertain and len(left_tracks) == 1 and len(left_items) == 1:
            track, j = left_tracks[0], left_items[0]
            if math.dist(track["position"], (candidates[j]["x"], candidates[j]["y"])) <= self.p["reacquire_m"]:
                used.add(j)
                self._advance(track, candidates[j], at, index, frame_id)
        for selected, item in enumerate(candidates):
            if selected in used or len(self.tracks) >= 2:
                continue
            tid = self.next_track
            self.next_track += 1
            point = (item["x"], item["y"])
            self.tracks[tid] = {"id": tid, "position": point, "anchor": point, "velocity": (0, 0),
                                "last_ms": at, "last_event": -math.inf, "moving": False, "stable": [],
                                "points": item["points"], "extent_m": item["extent_m"]}
        visible = [{"id": tr["id"], "x": tr["position"][0], "y": tr["position"][1],
                    "distance_m": math.hypot(*tr["position"]), "moving": tr["moving"], "points": tr["points"]}
                   for tr in self.tracks.values() if tr["last_ms"] == at]
        message = ("候选合并或过多，暂停可靠判定" if ambiguous or blocked or uncertain
                   else "正在跟踪脚部候选" if visible else "未检测到可用脚部候选")
        return visible, ambiguous, message

    def _advance(self, track, item, at, index, frame_id):
        position = (item["x"], item["y"])
        elapsed = (at - track["last_ms"]) / 1000
        velocity = tuple((position[i] - track["position"][i]) / elapsed for i in (0, 1))
        speed = math.hypot(*velocity)
        if math.dist(position, track["anchor"]) >= self.p["step_move_m"]:
            track["moving"] = True
        if track["moving"] and speed <= self.p["step_still_mps"]:
            track["stable"].append({"point": position, "time_ms": at, "index": index, "frame_id": frame_id})
            if len(track["stable"]) >= self.p["step_still_frames"]:
                stable = track["stable"][-self.p["step_still_frames"]:]
                first = stable[0]
                center = tuple(statistics.median(s["point"][i] for s in stable) for i in (0, 1))
                if first["time_ms"] - track["last_event"] >= self.p["step_refractory_ms"]:
                    self._event(track, first["time_ms"], first["index"], first["frame_id"], True,
                                f"移动后连续 {len(stable)} 帧相对稳定", center)
                    track["last_event"] = first["time_ms"]
                track["anchor"] = center
                track["moving"] = False
                track["stable"] = []
        else:
            track["stable"] = []
        track.update(position=position, velocity=velocity, last_ms=at, points=item["points"], extent_m=item["extent_m"])

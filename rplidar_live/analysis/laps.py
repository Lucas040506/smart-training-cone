"""Automatic lap segmentation from the trainee's polar angle around the cone (radar).

One group = clockwise lap -> turn -> counterclockwise lap. The trainee's angle is
unwrapped into a continuous value (clockwise positive), then a small state machine
finds departures, lap completions, reversals, stalls and data gaps. Each decision
keeps its evidence (angles, durations) so a coach can review and correct it later.

Angle convention: RPLIDAR reports angles clockwise seen from above when mounted
upright, and the pipeline maps them with x=cos, y=sin, so a real clockwise walk
increases atan2(y, x). An inverted mount flips the sign ("mount" parameter).
"""
from collections import deque


class LapDetector:
    def __init__(self, params, groups):
        self.p = params
        self.groups = groups
        self.sign = 1 if params["mount"] == "upright" else -1
        self.rounds = []
        self.current = None
        self.finished = False
        self.theta = None
        self.raw_last = None
        self.last_seen = None
        self.history = deque()
        self.speed = None
        self.still_since = None
        self.armed = False
        self.anchor = None
        self.last_stamp = None
        self.radius = None
        self.retries = 0
        self.retry_reason = None

    # ----- helpers -------------------------------------------------------------
    def _window_speed(self, now):
        """Angular speed over ~0.5 s; robust to per-frame centre jitter."""
        if len(self.history) < 2:
            return None
        for t, theta, _ in self.history:
            if now - t <= 600:
                if now - t < 250:
                    return None
                return abs(self.theta - theta) / ((now - t) / 1000)
        return None

    def _start_stamp(self, rest_theta):
        latest = None
        for t, theta, stamp in self.history:
            if abs(theta - rest_theta) <= 3:
                latest = stamp
        return latest or self.anchor[1]

    def _end(self, status, end, reason):
        c = self.current
        if end["time_ms"] < c["start"]["time_ms"]:
            end = c["start"]
        runs = [{"direction": "clockwise" if r["dir"] > 0 else "counterclockwise",
                 "span_deg": round((r["ext"] - r["base"]) * r["dir"], 1)} for r in c["runs"]]
        self.rounds.append({"number": len(self.rounds) + 1, "status": status, "reason": reason,
                            "start": c["start"], "clockwise_end": c.get("clockwise_end"),
                            "counterclockwise_start": c.get("counterclockwise_start"), "end": end,
                            "evidence": {"runs": runs, "longest_gap_ms": c["longest_gap_ms"], "detector": "auto"}})
        self.current = None
        self.armed = False
        self.anchor = None
        self.still_since = None
        self.retries = 0
        self.retry_reason = None
        if len(self.rounds) >= self.groups:
            self.finished = True

    def _reset_tracking(self, reason):
        if self.current:
            self.retries += 1
            self.retry_reason = reason
            self.current = None
        self.theta = None
        self.last_seen = None
        self.history.clear()
        self.speed = None
        self.still_since = None
        self.armed = False
        self.anchor = None

    # ----- feeding -------------------------------------------------------------
    def feed(self, obs):
        """Consume one perception observation; returns the list of rounds closed now."""
        if self.finished or obs is None or obs.get("status") != "ready":
            return []
        before = len(self.rounds)
        stamp = {"time_ms": obs["time_ms"], "frame_id": obs["frame_id"], "frame_index": obs["frame_index"]}
        now = stamp["time_ms"]
        frame_gap = now - self.last_stamp["time_ms"] if self.last_stamp else 0
        self.last_stamp = stamp
        max_gap = self.p["max_gap_ms"]
        if frame_gap > max_gap:
            self._reset_tracking(f"点云采集中断约 {frame_gap / 1000:.1f} 秒")
        elif self.last_seen and now - self.last_seen["time_ms"] > max_gap:
            self._reset_tracking("训练者位置暂时丢失")
        person = obs.get("person")
        if person is None:
            return self.rounds[before:]
        raw = self.sign * person["angle_deg"]
        self.radius = person["r"]
        if self.theta is None:
            self.theta = raw
        else:
            gap_ms = now - self.last_seen["time_ms"]
            if self.current:
                self.current["longest_gap_ms"] = max(self.current["longest_gap_ms"], gap_ms)
            self.theta += (raw - self.raw_last + 180) % 360 - 180
        self.raw_last = raw
        self.last_seen = stamp
        self.history.append((now, self.theta, stamp))
        while self.history and now - self.history[0][0] > 3000:
            self.history.popleft()
        self.speed = self._window_speed(now)
        still = self.speed is not None and self.speed < self.p["still_dps"]
        if still:
            if self.still_since is None:
                self.still_since = stamp
        else:
            self.still_since = None
        if self.current:
            self._in_group(stamp, still)
        else:
            self._waiting(stamp, still)
        return self.rounds[before:]

    def _waiting(self, stamp, still):
        near_ring = self.radius <= self.p["outer_m"] + .6
        if still and near_ring and stamp["time_ms"] - self.still_since["time_ms"] >= self.p["still_ms"]:
            self.armed = True
        if not self.armed:
            return
        if still or self.anchor is None:
            self.anchor = (self.theta, stamp)
        delta = self.theta - self.anchor[0]
        if abs(delta) >= self.p["start_deg"]:
            direction = 1 if delta > 0 else -1
            start = self._start_stamp(self.anchor[0])
            self.current = {"start": start, "longest_gap_ms": 0,
                            "runs": [{"dir": direction, "base": self.anchor[0], "ext": self.theta, "ext_stamp": stamp, "full": None}]}
            self._in_group(stamp, still)

    def _in_group(self, stamp, still):
        c = self.current
        run = c["runs"][-1]
        d = run["dir"]
        if (self.theta - run["ext"]) * d > 0:
            run["ext"], run["ext_stamp"] = self.theta, stamp
        span = (run["ext"] - run["base"]) * d
        if run["full"] is None and (self.theta - run["base"]) * d >= self.p["lap_full_deg"]:
            run["full"] = stamp
        lap_min, full = self.p["lap_min_deg"], self.p["lap_full_deg"]
        if (run["ext"] - self.theta) * d >= self.p["reverse_deg"]:
            turn = run["ext_stamp"]
            if len(c["runs"]) == 1:
                if d < 0:
                    self._end("incorrect", turn, f"先逆时针出发（约 {span:.0f}°）后换向，顺序错误")
                elif span < lap_min:
                    self._end("incorrect", turn, f"顺时针仅转过约 {span:.0f}° 即换向（漏圈）")
                elif span > full + self.p["lap_overrun_deg"]:
                    self._end("incorrect", turn, f"顺时针转过约 {span:.0f}°，超过一圈较多后才换向")
                else:
                    c["clockwise_end"] = run["full"] or turn
                    c["counterclockwise_start"] = turn
                    c["runs"].append({"dir": -d, "base": run["ext"], "ext": self.theta, "ext_stamp": stamp, "full": None})
                    if (self.theta - run["ext"]) * -d >= full:
                        c["runs"][-1]["full"] = stamp
                return
            if span >= lap_min:
                self._end("correct", run["full"] or turn, f"自动识别：顺时针一圈 → 逆时针一圈（逆时针约 {span:.0f}°）")
            else:
                self._end("incorrect", turn, f"逆时针仅转过约 {span:.0f}° 即换向（漏圈）")
            return
        if len(c["runs"]) == 2 and run["full"]:
            self._end("correct", run["full"], "自动识别：顺时针一圈 → 逆时针一圈")
            return
        if still:
            held = stamp["time_ms"] - self.still_since["time_ms"]
            if len(c["runs"]) == 2 and span >= lap_min and held >= self.p["still_ms"]:
                self._end("correct", run["ext_stamp"], f"逆时针停在约 {span:.0f}°，达到一圈最小角度，按完成计")
            elif held >= self.p["abandon_ms"]:
                if len(c["runs"]) == 1 and d > 0 and span >= lap_min:
                    reason = "完成顺时针后停止，未进行逆时针一圈"
                elif d < 0 and len(c["runs"]) == 1:
                    reason = "先逆时针出发后停止，顺序错误"
                else:
                    reason = f"组内静止超过 {self.p['abandon_ms'] / 1000:.0f} 秒，判为中途停止（当前方向约 {span:.0f}°）"
                self._end("incorrect", self.still_since, reason)

    def finish(self, stamp=None):
        """End early; an open group becomes 'unfinished'."""
        if self.current:
            end = stamp or self.last_stamp or self.current["start"]
            if end["time_ms"] < self.current["start"]["time_ms"]:
                end = self.current["start"]
            self._end("unfinished", end, "提前结束，未完成本组")
        self.finished = True

    def progress(self):
        """Compact live state for the UI."""
        c = self.current
        result = {"rounds_done": len(self.rounds), "groups": self.groups, "finished": self.finished,
                  "armed": self.armed, "speed_dps": None if self.speed is None else round(self.speed, 1),
                  "retries": self.retries,
                  "visible": self.last_seen is not None and self.last_stamp is not None and self.last_seen["time_ms"] == self.last_stamp["time_ms"]}
        if self.finished:
            return {**result, "phase": "finished"}
        if not c:
            phase = "armed" if self.armed else ("retrying" if self.retry_reason else "waiting")
            return {**result, "phase": phase, "retry_reason": self.retry_reason}
        run = c["runs"][-1]
        span = (self.theta - run["base"]) * run["dir"]
        if len(c["runs"]) == 1:
            phase = "wrong_direction" if run["dir"] < 0 else ("turning" if run["full"] else "clockwise")
        else:
            phase = "counterclockwise"
        return {**result, "phase": phase, "lap_deg": round(max(0.0, span), 1), "start": c["start"],
                "clockwise_end": c.get("clockwise_end"), "counterclockwise_start": c.get("counterclockwise_start")}

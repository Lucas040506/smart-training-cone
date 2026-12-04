"""Automatic training sessions: one click to start, laps and steps detected by the radar.

A live session consumes observations from the controller's always-running perception.
A recording session replays a stored recording through a fresh perception in a
background thread. Both end by writing a finished report; the in-progress state is
persisted so a service restart keeps the groups already completed.
"""
import json
import secrets
import threading
import time

from analysis.laps import LapDetector
from analysis.params import VERSION
from analysis.perception import Perception
from analysis.scoring import evaluate_feet, summarize
from recordings import now_ms
from training import training_config

MAX_RECORDING_SESSIONS = 4
PERSIST_EVERY_MS = 5000


def compact(observation):
    """Overlay-sized view of one perception observation."""
    if observation is None:
        return None
    person = observation.get("person")
    return {"time_ms": observation["time_ms"], "frame_index": observation["frame_index"], "status": observation["status"],
            "person": {k: round(person[k], 4) for k in ("x", "y", "r", "angle_deg")} if person else None,
            "tracks": [{"id": t["id"], "x": round(t["x"], 4), "y": round(t["y"], 4), "moving": t["moving"],
                        "distance_m": round(t["distance_m"], 4)} for t in observation["tracks"]],
            "message": observation["message"]}


class TrainingSession:
    def __init__(self, manager, kind, config, params, athlete, source, created_at_ms=None, identifier=None):
        self.manager = manager
        self.id = identifier or "training_" + secrets.token_hex(12)
        self.kind = kind
        self.config = config
        self.params = params
        self.athlete = athlete
        self.source = source
        self.created_at_ms = created_at_ms or now_ms()
        self.laps = LapDetector(params, config["groups"])
        self.events, self.gaps = [], []
        self.lock = threading.RLock()
        self.status = "running" if kind == "live" else "processing"
        self.error = None
        self.report_id = None
        self.begin_ms = None
        self.processed = 0
        self.total = None
        self.models = {}
        self.preview = None
        self.preview_at = 0
        self.persisted_at = 0
        self.early = False
        self.finish_note = None
        self.latest = None
        self.started_recording = False

    # ----- feeding -------------------------------------------------------------
    def observe(self, obs):
        with self.lock:
            if self.status not in ("running", "processing") or obs is None:
                return
            if self.begin_ms is None:
                self.begin_ms = obs["time_ms"]
            self.processed += 1
            self.latest = compact(obs)
            self.events.extend(dict(e, id=len(self.events) + n + 1) for n, e in enumerate(obs["events"]))
            self.gaps.extend(obs["gaps"])
            closed = self.laps.feed(obs)
            if self.kind == "live" and (closed or obs["time_ms"] - self.persisted_at >= PERSIST_EVERY_MS):
                self.persist(obs["time_ms"])
            if self.laps.finished:
                self.finalize()

    def persist(self, at=None):
        self.persisted_at = at or now_ms()
        self.manager.reports.save_session(self.id, self.kind, self.status, self.state())

    def state(self):
        return {"config": self.config, "params": self.params, "athlete": self.athlete, "source": self.source,
                "created_at_ms": self.created_at_ms, "rounds": self.laps.rounds, "events": self.events, "gaps": self.gaps,
                "started_recording": self.started_recording}

    # ----- ending --------------------------------------------------------------
    def finish(self, note=None):
        with self.lock:
            if self.status not in ("running", "processing"):
                return self.snapshot()
            self.early = True
            self.finish_note = note
            self.laps.finish()
            self.finalize()
            return self.snapshot()

    def finalize(self):
        """Build and store the report; idempotent."""
        if self.report_id:
            return
        report = build_report(self.id, self.config, self.params, self.athlete, self.source, self.created_at_ms,
                              self.laps.rounds, self.events, self.gaps, self.finish_reason())
        self.manager.reports.insert_report(report)
        self.report_id = self.id
        self.status = "finished"
        self.manager.reports.drop_session(self.id)
        self.manager.session_finished(self)

    def finish_reason(self):
        if self.finish_note:
            return self.finish_note
        done = len(self.laps.rounds) == self.config["groups"] and not any(r["status"] == "unfinished" for r in self.laps.rounds)
        return "达到计划组数" if done else "提前结束"

    def snapshot(self, with_rounds=True):
        with self.lock:
            progress = self.laps.progress()
            clock = None
            if progress.get("start") and self.latest:
                clock = max(0, self.latest["time_ms"] - progress["start"]["time_ms"]) / 1000
            value = {"id": self.id, "kind": self.kind, "status": self.status, "error": self.error, "config": self.config,
                     "athlete": self.athlete, "source": self.source, "created_at_ms": self.created_at_ms,
                     "progress": progress, "clock_seconds": clock, "processed": self.processed, "total": self.total,
                     "report_id": self.report_id, "latest": self.latest, "params_version": VERSION,
                     "inner_m": self.params["inner_m"], "outer_m": self.params["outer_m"], "detect_m": self.params["detect_m"]}
            if with_rounds:
                rows, _ = summarize(self.laps.rounds, self.config)
                value["rounds"] = [{k: r.get(k) for k in ("number", "status", "reason", "score", "total_seconds")} for r in rows]
                value["preview"] = self._preview()
            return value

    def _preview(self):
        if self.kind != "live" or not self.latest:
            return self.preview
        if self.latest["time_ms"] - self.preview_at < 1000:
            return self.preview
        self.preview_at = self.latest["time_ms"]
        rows = list(self.laps.rounds)
        progress = self.laps.progress()
        if progress.get("start"):
            rows.append({"number": len(rows) + 1, "status": "preview", "start": progress["start"],
                         "clockwise_end": progress.get("clockwise_end"), "counterclockwise_start": progress.get("counterclockwise_start"),
                         "end": {"time_ms": self.latest["time_ms"]}})
        result = evaluate_feet(self.events, self.gaps, rows, self.params, VERSION)
        self.preview = {"hit": result["hit"]["score"], "rhythm": result["rhythm"]["score"],
                        "valid": result["hit"]["valid"], "unknown": result["hit"]["unknown"]}
        return self.preview


def build_report(identifier, config, params, athlete, source, created_at_ms, rounds, events, gaps, finish_reason):
    normalized, summary = summarize(rounds, config)
    feet = evaluate_feet(events, gaps, normalized, params, VERSION)
    feet.update(raw_events=events, raw_gaps=gaps)
    return {"version": 2, "method": "auto", "finished": True, "id": identifier, "created_at_ms": created_at_ms,
            "config": config, "params": params, "algorithm": VERSION, "athlete": athlete, "source": source,
            "finish_reason": finish_reason, "rounds": normalized, "summary": summary, "foot_metrics": feet,
            "detection": {"method": "训练者人体中心相对标志碟的累计极角", "notice":
                          "绕圈由雷达自动识别；如与实际不符，可在报告中修正，修正会保留原自动结果。"}}


class SessionManager:
    def __init__(self, store, reports, recording_hooks=None):
        self.store = store
        self.reports = reports
        self.hooks = recording_hooks
        self.lock = threading.RLock()
        self.items = {}
        self.live = None
        self.closed = threading.Event()

    def _athlete(self, athlete_id):
        if not athlete_id:
            return None
        athlete = self.reports.athlete(athlete_id)
        if athlete["archived"]:
            raise ValueError("该训练者已归档")
        return {"id": athlete["id"], "name": athlete["name"]}

    def create_live(self, config, athlete_id=None, record=True, ready=True):
        config = training_config(config)
        athlete = self._athlete(athlete_id)
        if not ready:
            raise ValueError("请先开始扫描，并等待场地背景学习完成")
        with self.lock:
            if self.live and self.live.status == "running":
                raise ValueError("已有进行中的实时训练，请先结束")
            source = {"kind": "live", "recording_id": None, "label": ""}
            item = TrainingSession(self, "live", config, self.reports.params(), athlete, source)
            if record and self.hooks:
                recording_id, started = self.hooks.start()
                source["recording_id"] = recording_id
                item.started_recording = started
            self.live = item
            self.items[item.id] = item
            item.persist()
            return item.snapshot()

    def feed_live(self, observation):
        item = self.live
        if item and item.status == "running":
            item.observe(observation)

    def create_recording(self, recording_id, config, start_index=0, athlete_id=None, identifier=None):
        config = training_config(config)
        athlete = self._athlete(athlete_id)
        metadata = self.store.get(recording_id)
        if isinstance(start_index, bool) or not isinstance(start_index, int) or not 0 <= start_index < max(1, metadata["frame_count"]):
            raise ValueError("起始帧无效")
        if not metadata["frame_count"]:
            raise ValueError("这段录制没有帧数据")
        with self.lock:
            running = [i for i in self.items.values() if i.kind == "recording" and i.status == "processing"]
            if len(running) >= MAX_RECORDING_SESSIONS:
                raise ValueError("后台分析任务过多，请稍后再试")
            source = {"kind": "recording", "recording_id": recording_id, "label": metadata["label"], "start_index": start_index}
            item = TrainingSession(self, "recording", config, self.reports.params(), athlete, source, identifier=identifier)
            item.total = metadata["frame_count"]
            self.items[item.id] = item
            self._prune()
        item.persist()
        threading.Thread(target=self._process, args=(item,), daemon=True).start()
        return item.snapshot()

    def _process(self, item):
        perception = Perception(item.params)
        start = item.source["start_index"]
        try:
            for line in self.store.export(item.source["recording_id"]):
                if self.closed.is_set() or item.status != "processing":
                    break
                event = json.loads(line)
                if event.get("type") != "saved_frame":
                    continue
                observation = perception.feed(event["frame"], event["index"])
                if observation is None:
                    continue
                with item.lock:
                    item.models[event["index"]] = compact(observation)
                if event["index"] >= start:
                    item.observe(observation)
                else:
                    with item.lock:
                        item.processed += 1
            with item.lock:
                if item.status == "processing" and not self.closed.is_set():
                    done = len(item.laps.rounds)
                    item.finish_note = None if item.laps.finished else f"录制结束，识别到 {done} 组"
                    item.laps.finish()
                    item.finalize()
        except Exception as exc:
            with item.lock:
                item.status = "error"
                item.error = str(exc)
            self.reports.drop_session(item.id)

    def _prune(self):
        finished = sorted((i for i in self.items.values() if i.status in ("finished", "error") and i is not self.live),
                          key=lambda i: i.created_at_ms)
        for item in finished[:-8]:
            self.items.pop(item.id, None)

    def get(self, identifier):
        with self.lock:
            if identifier not in self.items:
                raise KeyError("训练会话不存在或服务已重启；已完成的结果可在评分记录中查看")
            return self.items[identifier]

    def status(self, identifier):
        """Session snapshot; for a session that no longer runs but left a report (e.g. after a restart), point to it."""
        try:
            return self.get(identifier).snapshot()
        except KeyError:
            try:
                report = self.reports.get(identifier)
            except KeyError:
                raise KeyError("训练会话不存在或服务已重启；已完成的结果可在评分记录中查看") from None
            return {"id": identifier, "kind": report["source"].get("kind"), "status": "finished", "report_id": identifier,
                    "rounds": report["rounds"], "config": report["config"]}

    def model(self, identifier, index):
        item = self.get(identifier)
        with item.lock:
            if index not in item.models:
                raise KeyError("该帧尚未分析")
            return item.models[index]

    def live_snapshot(self):
        item = self.live
        return item.snapshot() if item else None

    def session_finished(self, item):
        if item.kind == "live" and item.started_recording and self.hooks:
            self.hooks.stop()

    def recover(self):
        """Finish sessions a previous process left behind (service restart / crash)."""
        recovered = []
        for row in self.reports.pending_sessions():
            state = row["state"]
            try:
                if row["kind"] == "live":
                    done = len(state["rounds"])
                    report = build_report(row["id"], state["config"], state["params"], state["athlete"], state["source"],
                                          state["created_at_ms"], state["rounds"], state["events"], state["gaps"],
                                          f"服务中断，已保存中断前自动识别的 {done} 组")
                    self.reports.insert_report(report)
                    self.reports.drop_session(row["id"])
                else:
                    # Re-run the analysis under the same id so a reopened page finds its session again.
                    source = state["source"]
                    self.reports.drop_session(row["id"])
                    self.create_recording(source["recording_id"], state["config"], source.get("start_index", 0),
                                          (state.get("athlete") or {}).get("id"), identifier=row["id"])
                recovered.append(row["id"])
            except Exception:
                self.reports.drop_session(row["id"])
        return recovered

    def close(self):
        self.closed.set()
        with self.lock:
            live = self.live
        if live and live.status == "running":
            live.persist()

    def wait_idle(self, timeout=10):
        """Test helper: wait for background analyses to finish."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if not any(i.status == "processing" for i in self.items.values()):
                    return True
            time.sleep(.02)
        return False

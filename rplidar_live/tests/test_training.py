import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import urlencode
from unittest.mock import patch

import sim
from annotations import AnnotationStore
from recordings import RecordingStore
from server import Handler, LidarController, ThreadingHTTPServer
from sessions import SessionManager, build_report
from training import TrainingStore

ENTER = [("away", 3), ("still", 2)]
CONFIG = {"mode": "custom", "groups": 2, "target_seconds": 15}


def record(store, plan, **options):
    store.start("test", 115200)
    frames = sim.frames(plan, **options)
    for frame in frames:
        store.append(frame)
    return store.finish()["id"], frames


class Hooks:
    def __init__(self):
        self.calls = []

    def start(self):
        self.calls.append("start")
        return "rec-live", True

    def stop(self):
        self.calls.append("stop")


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = RecordingStore(self.folder.name)
        self.reports = TrainingStore(self.store)
        self.hooks = Hooks()
        self.sessions = SessionManager(self.store, self.reports, self.hooks)

    def tearDown(self):
        self.sessions.close()
        self.store.close()
        self.folder.cleanup()

    def analyze(self, recording_id, config=CONFIG, **kwargs):
        snapshot = self.sessions.create_recording(recording_id, config, **kwargs)
        self.assertTrue(self.sessions.wait_idle(30))
        item = self.sessions.get(snapshot["id"])
        self.assertEqual(item.status, "finished", item.error)
        return self.reports.get(item.report_id)

    def test_recording_session_produces_scored_report(self):
        athlete = self.reports.create_athlete("测试队员")
        recording_id, _ = record(self.store, ENTER + sim.group(lap_seconds=6) + sim.group(lap_seconds=7))
        report = self.analyze(recording_id, athlete_id=athlete["id"])
        self.assertEqual(report["method"], "auto")
        self.assertEqual([r["status"] for r in report["rounds"]], ["correct", "correct"])
        self.assertEqual(report["finish_reason"], "达到计划组数")
        self.assertEqual(report["summary"]["average_score"], 100)
        self.assertEqual(report["athlete"]["name"], "测试队员")
        for row in report["rounds"]:
            frame = self.store.frame(recording_id, row["end"]["frame_index"])["frame"]
            self.assertEqual(frame["received_at_ms"], row["end"]["time_ms"])
        feet = report["foot_metrics"]
        self.assertEqual(feet["hit"]["score"], 100)
        self.assertTrue(feet["raw_events"])
        listing = self.reports.list(athlete_id=athlete["id"])
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["items"][0]["foot_summary"]["hit_score"], 100)
        trend = self.reports.trend(athlete["id"])
        self.assertEqual(len(trend["points"]), 1)

    def test_recording_shorter_than_plan_finishes_with_note(self):
        recording_id, _ = record(self.store, ENTER + sim.group(lap_seconds=6))
        report = self.analyze(recording_id, {"mode": "custom", "groups": 3, "target_seconds": 12})
        self.assertEqual(report["summary"]["attempted"], 1)
        self.assertEqual(report["summary"]["unstarted"], 2)
        self.assertIn("录制结束", report["finish_reason"])

    def test_correction_rescoring_keeps_original(self):
        recording_id, frames = record(self.store, ENTER + sim.group(cw=200, lap_seconds=6) + sim.group(lap_seconds=6))
        report = self.analyze(recording_id)
        self.assertEqual([r["status"] for r in report["rounds"]], ["incorrect", "correct"])
        hit_before = report["foot_metrics"]["hit"]["valid"]
        first = report["rounds"][0]
        corrected = [{"number": 1, "status": "correct", "start": {"frame_index": first["start"]["frame_index"]},
                      "clockwise_end": {"frame_index": first["start"]["frame_index"] + 10},
                      "counterclockwise_start": {"frame_index": first["start"]["frame_index"] + 15},
                      "end": {"frame_index": first["start"]["frame_index"] + 30}, "reason": "教练确认完成"},
                     {k: report["rounds"][1][k] for k in ("number", "status", "start", "clockwise_end", "counterclockwise_start", "end")}]
        result = self.reports.correct(report["id"], {"rounds": corrected, "note": "复核录像"})
        self.assertTrue(result["corrected"])
        self.assertEqual(result["rounds"][0]["status"], "correct")
        self.assertTrue(result["rounds"][0]["corrected"])
        self.assertNotIn("corrected", result["rounds"][1])
        self.assertEqual(result["auto_rounds"][0]["status"], "incorrect")
        self.assertEqual(result["summary"]["correct"], 2)
        self.assertEqual(result["corrections"][0]["groups"], [1])
        self.assertNotIn((1, "counterclockwise"), {(x["round"], x["direction"]) for x in report["foot_metrics"]["segments"]})
        self.assertIn((1, "counterclockwise"), {(x["round"], x["direction"]) for x in result["foot_metrics"]["segments"]})
        self.assertTrue(hit_before)
        self.assertEqual(result["rounds"][0]["clockwise_end"]["time_ms"], frames[first["start"]["frame_index"] + 10]["received_at_ms"])
        again = self.reports.correct(report["id"], {"rounds": corrected[:1], "note": "只保留第一组"})
        self.assertEqual(again["summary"]["attempted"], 1)
        self.assertEqual(again["auto_rounds"][0]["status"], "incorrect", "the first automatic result is kept")
        for bad in ([{**corrected[0], "status": "maybe"}],
                    [{**corrected[0], "end": {"frame_index": 0}}],
                    [{**corrected[0], "clockwise_end": None}],
                    corrected * 2):
            with self.assertRaises((ValueError, KeyError)):
                self.reports.correct(report["id"], {"rounds": bad})

    def test_live_session_auto_records_finishes_and_persists(self):
        from analysis.perception import Perception
        perception = Perception(self.reports.params())
        snapshot = self.sessions.create_live({"mode": "custom", "groups": 1, "target_seconds": 12}, record=True)
        self.assertEqual(snapshot["source"]["recording_id"], "rec-live")
        self.assertEqual(self.reports.pending_sessions()[0]["id"], snapshot["id"])
        with self.assertRaises(ValueError):
            self.sessions.create_live(CONFIG)
        for index, frame in enumerate(sim.frames(ENTER + sim.group(lap_seconds=6))):
            self.sessions.feed_live(perception.feed(frame, index))
        item = self.sessions.get(snapshot["id"])
        self.assertEqual(item.status, "finished")
        self.assertEqual(self.hooks.calls, ["start", "stop"])
        self.assertEqual(self.reports.pending_sessions(), [])
        self.assertEqual(self.reports.get(item.id)["rounds"][0]["status"], "correct")

    def test_restart_recovers_completed_groups_of_live_session(self):
        from analysis.perception import Perception
        perception = Perception(self.reports.params())
        snapshot = self.sessions.create_live(CONFIG, record=False)
        frames = sim.frames(ENTER + sim.group(lap_seconds=6) + [("cw", 120, 3)])
        for index, frame in enumerate(frames):
            self.sessions.feed_live(perception.feed(frame, index))
        self.sessions.close()  # simulated crash: nothing finalized
        restarted = SessionManager(self.store, self.reports)
        self.assertEqual(restarted.recover(), [snapshot["id"]])
        report = self.reports.get(snapshot["id"])
        self.assertEqual([r["status"] for r in report["rounds"]], ["correct"])
        self.assertIn("服务中断", report["finish_reason"])
        self.assertEqual(self.reports.pending_sessions(), [])
        # A page that still holds the old session id is pointed at the recovered report.
        self.assertEqual(restarted.status(snapshot["id"])["report_id"], snapshot["id"])
        with self.assertRaises(KeyError):
            restarted.status("training_" + "0" * 24)

    def test_restart_reruns_recording_analysis_under_same_id(self):
        recording_id, _ = record(self.store, ENTER + sim.group(lap_seconds=6))
        identifier = "training_" + "ab" * 12
        self.reports.save_session(identifier, "recording", "processing", {
            "config": CONFIG, "athlete": None, "source": {"kind": "recording", "recording_id": recording_id, "start_index": 0}})
        self.sessions.close()
        restarted = SessionManager(self.store, self.reports)
        self.assertEqual(restarted.recover(), [identifier])
        self.assertTrue(restarted.wait_idle(30))
        self.assertEqual(restarted.status(identifier)["status"], "finished")
        self.assertEqual([r["status"] for r in self.reports.get(identifier)["rounds"]], ["correct"])
        self.assertEqual(self.reports.pending_sessions(), [])
        restarted.close()

    def test_athletes_and_export(self):
        a = self.reports.create_athlete("甲", "左脚伤愈")
        with self.assertRaises(ValueError):
            self.reports.create_athlete("甲")
        with self.assertRaises(ValueError):
            self.reports.create_athlete("  ")
        self.reports.update_athlete(a["id"], {"name": "甲二", "archived": True})
        self.assertEqual(self.reports.athletes(), [])
        self.assertEqual(self.reports.athletes(True)[0]["name"], "甲二")
        with self.assertRaises(ValueError):
            self.sessions.create_live(CONFIG, a["id"], record=False)
        self.reports.update_athlete(a["id"], {"archived": False})
        recording_id, _ = record(self.store, ENTER + sim.group(lap_seconds=6))
        report = self.analyze(recording_id, {"mode": "custom", "groups": 1, "target_seconds": 12}, athlete_id=a["id"])
        with self.assertRaises(ValueError):
            self.reports.delete_athlete(a["id"])
        csv_text = self.reports.export(a["id"])
        self.assertIn("甲二", csv_text)
        self.assertEqual(len(csv_text.strip().splitlines()), 2)
        self.assertEqual(json.loads(self.reports.export(None, "json"))["reports"][0]["id"], report["id"])
        self.reports.assign_athlete(report["id"], None)
        self.reports.delete_athlete(a["id"])
        self.reports.delete(report["id"])
        self.assertEqual(self.reports.list()["total"], 0)

    def test_params_persist_and_old_keys_are_ignored(self):
        self.assertEqual(self.reports.set_params({"inner_m": .5})["inner_m"], .5)
        self.store.db.execute("UPDATE app_settings SET value_json=? WHERE key='analysis_params'", (json.dumps({"inner_m": .5, "retired_key": 1}),))
        self.assertEqual(self.reports.params()["inner_m"], .5)

    def test_annotation_evaluation(self):
        recording_id, _ = record(self.store, ENTER + sim.group(lap_seconds=6))
        annotations = AnnotationStore(self.store)
        report = self.analyze(recording_id, {"mode": "custom", "groups": 1, "target_seconds": 12})
        for event in report["foot_metrics"]["raw_events"][:6]:
            if event["valid"]:
                annotations.add(recording_id, {"kind": "step", "frame_index": event["frame_index"] + 1, "x": event["x"] + .02, "y": event["y"]})
        annotations.add(recording_id, {"kind": "start", "frame_index": report["rounds"][0]["start"]["frame_index"]})
        with self.assertRaises(ValueError):
            annotations.add(recording_id, {"kind": "step", "frame_index": 3})
        result = annotations.evaluate(recording_id)
        self.assertEqual(result["steps"]["truth"], 6)
        self.assertEqual(result["steps"]["matched"], 6)
        self.assertEqual(result["steps"]["recall"], 1)
        self.assertAlmostEqual(result["steps"]["position_error_m"]["mean"], .02, places=6)
        self.assertEqual(result["boundaries"]["start"]["matched"], 1)
        self.assertEqual(result["boundaries"]["start"]["error_ms"]["max"], 0)


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = RecordingStore(self.folder.name)
        self.controller = LidarController("test", 115200, self.store)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.controller = self.controller
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.controller.process = None
        self.controller.close()
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()
        self.store.close()
        self.folder.cleanup()

    def call(self, path, payload=None):
        request = urllib.request.Request(self.base + path, data=None if payload is None else json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"} if payload is not None else {})
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
            return json.loads(body) if response.headers.get_content_type() == "application/json" else body.decode()

    def test_live_training_over_http_with_auto_recording(self):
        athlete = self.call("/api/athletes", {"name": "乙"})
        self.controller.process = object()
        self.controller.state["status"] = "scanning"
        frames = sim.frames(ENTER + sim.group(lap_seconds=6))
        with self.assertRaises(urllib.error.HTTPError) as rejected:
            self.call("/api/training-sessions", {"source": "live", "config": CONFIG})
        self.assertEqual(rejected.exception.code, 400)  # background not learned yet
        for frame in frames[:25]:
            self.controller._accept_frame(frame)
        started = self.call("/api/training-sessions", {"source": "live", "config": CONFIG, "athlete_id": athlete["id"]})
        self.assertTrue(self.store.snapshot()["active"])
        for frame in frames[25:]:
            self.controller._accept_frame(frame)
        state = self.call("/api/state")
        self.assertEqual(state["training"]["progress"]["rounds_done"], 1)
        self.assertIsNotNone(state["perception"])
        with self.assertRaises(urllib.error.HTTPError):
            self.call("/api/params", {"values": {"inner_m": .5}})
        done = self.call(f"/api/training-sessions/{started['id']}/finish", {})
        self.assertEqual(done["status"], "finished")
        self.assertFalse(self.store.snapshot()["active"], "auto recording stops with the training")
        report = self.call(f"/api/training-reports/{started['id']}")
        self.assertEqual(report["rounds"][0]["status"], "correct")
        self.assertEqual(report["finish_reason"], "提前结束")
        recording_id = report["source"]["recording_id"]
        self.assertTrue(recording_id)
        self.assertEqual(report["rounds"][0]["start"]["time_ms"],
                         self.call(f"/api/recordings/{recording_id}/frames/{report['rounds'][0]['start']['frame_index']}")["frame"]["received_at_ms"])
        self.assertIn("乙", self.call(f"/api/training-reports/export.csv?athlete_id={athlete['id']}"))
        self.assertEqual(len(self.call(f"/api/athletes/{athlete['id']}/trend")["points"]), 1)

    def test_history_filters_combine_training_day_and_partial_athlete_name(self):
        athlete = self.call("/api/athletes", {"name": "林晓晨"})
        midnight = int(datetime.fromisoformat("2026-11-27T00:00:00+08:00").timestamp() * 1000)
        with patch("recordings.now_ms", return_value=midnight - 1):
            self.store.start("test", 115200)
            recording_id = self.store.finish()["id"]
        with patch("recordings.now_ms", return_value=midnight):
            self.store.start("test", 115200)
            other_recording = self.store.finish()["id"]
        reports = self.controller.reports
        for identifier, kind, rec, athlete_info in (
            ("recording-report", "recording", recording_id, athlete),
            ("next-day-report", "live", other_recording, athlete),
            ("unassigned-report", "recording", recording_id, None),
        ):
            report = build_report(identifier, CONFIG, reports.params(), athlete_info,
                                  {"kind": kind, "recording_id": rec}, midnight, [], [], [], "测试")
            reports.insert_report(report)
        self.call(f"/api/athletes/{athlete['id']}", {"archived": True})
        query = urlencode({"date": "2026-11-26", "athlete_name": "晓"})
        listing = self.call(f"/api/training-reports?{query}&limit=1")
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["items"][0]["id"], "recording-report")
        self.assertEqual(listing["items"][0]["training_at_ms"], midnight - 1)
        self.assertEqual(self.call(f"/api/training-reports?{query}&offset=1")["items"], [])
        self.assertEqual([r["id"] for r in self.call(f"/api/recordings?{query}")["items"]], [recording_id])
        self.assertEqual([r["id"] for r in self.call(f"/api/training-reports/export.json?{query}")["reports"]], ["recording-report"])
        self.assertEqual(self.call("/api/training-reports?date=2026-11-27")["total"], 1)
        self.assertEqual(self.call("/api/training-reports?date=2026-11-26")["total"], 2)
        for route in ("/api/training-reports", "/api/recordings", "/api/training-reports/export.json"):
            with self.assertRaises(urllib.error.HTTPError) as exc:
                self.call(f"{route}?date=2026-02-31")
            self.assertEqual(exc.exception.code, 400)

    def test_ai_review_uses_only_metrics_for_selected_athlete_and_caches_results(self):
        athlete = self.call("/api/athletes", {"name": "测试姓名", "note": "本机备注"})
        other = self.call("/api/athletes", {"name": "其他档案"})
        reports = self.controller.reports
        route = f"/api/athletes/{athlete['id']}/ai-review"
        with self.assertRaises(urllib.error.HTTPError) as exc:
            self.call(route, {})
        self.assertEqual(exc.exception.code, 400)
        for identifier, owner in (("first-report", athlete), ("other-report", other)):
            reports.insert_report(build_report(identifier, CONFIG, reports.params(), owner,
                                               {"kind": "live", "recording_id": None}, 1234, [], [], [], "测试"))
        review = {section: [{"text": "本次样本不足", "reports": [1]}] for section in ("findings", "limitations", "next_steps")}
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-key"}), patch("ai_review.request_review", return_value=review) as provider:
            first = self.call(route, {})
            self.assertFalse(first["cached"])
            self.assertEqual(first["reports"][0]["id"], "first-report")
            self.assertTrue(self.call(route, {})["cached"])
            provider.assert_called_once()
            _, metrics = provider.call_args.args
            self.assertEqual(len(metrics), 1)
            self.assertEqual(metrics[0]["report"], 1)
            self.assertEqual(metrics[0]["groups_planned"], CONFIG["groups"])
            self.assertIsNone(metrics[0]["average_time_score"])
            encoded = json.dumps(metrics, ensure_ascii=False)
            for private in (athlete["id"], athlete["name"], athlete["note"], "first-report", "saved_at_ms"):
                self.assertNotIn(private, encoded)
            reports.insert_report(build_report("second-report", CONFIG, reports.params(), athlete,
                                               {"kind": "live", "recording_id": None}, 1235, [], [], [], "测试"))
            self.assertFalse(self.call(route, {})["cached"])
            self.assertEqual(provider.call_count, 2)

    def test_recording_session_annotations_and_management_over_http(self):
        recording_id, _ = record(self.store, ENTER + sim.group(lap_seconds=6))
        started = self.call("/api/training-sessions", {"source": "recording", "recording_id": recording_id,
                                                       "config": {"mode": "custom", "groups": 1, "target_seconds": 12}})
        self.assertTrue(self.controller.sessions.wait_idle(30))
        snapshot = self.call(f"/api/training-sessions/{started['id']}")
        self.assertEqual(snapshot["status"], "finished")
        self.assertIn("person", self.call(f"/api/training-sessions/{started['id']}/frames/80"))
        params = self.call("/api/params")
        self.assertIn("schema", params)
        changed = self.call("/api/params", {"values": {**params["values"], "inner_m": .55}})
        self.assertEqual(changed["values"]["inner_m"], .55)
        self.assertEqual(self.call("/api/params/reset", {})["values"]["inner_m"], .6)
        note = self.call(f"/api/recordings/{recording_id}/annotations", {"kind": "end", "frame_index": 200})
        self.assertEqual(len(self.call(f"/api/recordings/{recording_id}/annotations")["items"]), 1)
        evaluation = self.call(f"/api/recordings/{recording_id}/evaluate", {})
        self.assertEqual(evaluation["boundaries"]["end"]["truth"], 1)
        self.call(f"/api/annotations/{note['id']}/delete", {})
        self.assertEqual(self.call(f"/api/recordings/{recording_id}", None)["label"], "")
        self.assertEqual(self.call(f"/api/recordings/{recording_id}/label", {"label": "第一次测试"})["label"], "第一次测试")
        self.call(f"/api/recordings/{recording_id}/delete", {})
        with self.assertRaises(urllib.error.HTTPError) as missing:
            self.call(f"/api/recordings/{recording_id}")
        self.assertEqual(missing.exception.code, 404)
        report = self.call(f"/api/training-reports/{started['id']}")
        self.assertTrue(report["source"]["recording_deleted"])
        self.call(f"/api/training-reports/{started['id']}/delete", {})
        self.assertEqual(self.call("/api/training-reports")["total"], 0)


if __name__ == "__main__":
    unittest.main()

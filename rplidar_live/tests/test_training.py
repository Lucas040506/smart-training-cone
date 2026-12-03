import copy
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from recordings import RecordingStore
from server import Handler, LidarController, ThreadingHTTPServer
from training import TrainingReports

BASE = 1793683800000


def marker(index, offset=0):
    return {"time_ms": BASE + index * 1000 + offset, "frame_id": index, "frame_index": index}


def report(recording_id, identifier="training_test_000001"):
    return {"version": 1, "method": "manual", "finished": True, "client_id": identifier,
            "config": {"mode": "custom", "groups": 2, "target_seconds": 5},
            "source": {"kind": "recording", "recording_id": recording_id}, "created_at_ms": BASE,
            "rounds": [{"number": 1, "status": "correct", "start": marker(0), "clockwise_end": marker(2),
                        "counterclockwise_start": marker(3), "end": marker(6), "score": 100, "reason": "测试人工标记"},
                       {"number": 2, "status": "unassessed", "start": marker(7), "end": marker(8)}]}


class TrainingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = RecordingStore(self.folder.name)
        item = self.store.start("test", 115200)
        self.recording_id = item["id"]
        for index in range(12):
            self.store.append({"id": index, "received_at_ms": BASE + index * 1000, "points": [[90, 500, 100]]})
        self.store.finish()
        self.reports = TrainingReports(self.store)

    def tearDown(self):
        self.store.close()
        self.folder.cleanup()

    def test_server_recomputes_scores_and_retries_are_idempotent(self):
        payload = report(self.recording_id)
        result = self.reports.save(payload)
        self.assertAlmostEqual(result["summary"]["average_score"], 80)
        self.assertEqual(result["rounds"][0]["score"], 80)
        self.assertEqual(result["summary"]["correctness"], 100)
        self.assertEqual(result["summary"]["coverage"], 50)
        self.assertEqual(self.reports.save(payload), result)
        self.assertEqual(self.reports.list()["total"], 1)
        self.assertEqual(self.reports.list(recording_id="missing")["total"], 0)
        self.assertEqual(self.store.get(self.recording_id)["frame_count"], 12)
        payload["config"]["target_seconds"] = 4
        with self.assertRaises(ValueError):
            self.reports.save(payload)

    def test_rejects_false_historical_times_order_and_missing_laps(self):
        payload = report(self.recording_id)
        for mutate in [lambda p: p["rounds"][0]["end"].update(time_ms=BASE+9999),
                       lambda p: p["rounds"][0].update(clockwise_end=marker(4)),
                       lambda p: p["rounds"][0].update(counterclockwise_start=None),
                       lambda p: p["config"].update(groups=0),
                       lambda p: p["config"].update(target_seconds=0),
                       lambda p: p["config"].update(target_seconds=float("nan")),
                       lambda p: p["config"].update(mode="default")]:
            candidate = copy.deepcopy(payload)
            mutate(candidate)
            with self.assertRaises(ValueError):
                self.reports.save(candidate)
        self.assertEqual(self.reports.list()["total"], 0)

    def test_zero_correct_groups_is_unscored_and_early_stop_retains_unstarted(self):
        payload=report(self.recording_id)
        payload["rounds"] = [payload["rounds"][1]]
        payload["rounds"][0]["number"] = 1
        result=self.reports.save(payload)
        self.assertIsNone(result["summary"]["average_score"])
        self.assertIsNone(result["summary"]["correctness"])
        self.assertEqual(result["summary"]["unstarted"],1)
        self.assertEqual(result["summary"]["coverage"],0)
        self.assertEqual(result["finish_reason"],"提前结束")

    def test_reports_survive_store_restart_without_changing_scan_data(self):
        saved=self.reports.save(report(self.recording_id))
        self.store.close()
        self.store=RecordingStore(self.folder.name)
        self.reports=TrainingReports(self.store)
        self.assertEqual(self.reports.get(saved["id"]),saved)
        self.assertEqual(self.store.frame(self.recording_id,6)["frame"]["received_at_ms"],BASE+6000)

    def test_http_save_list_read_and_validation(self):
        controller=LidarController("test",115200,self.store)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        server.daemon_threads=True
        server.controller=controller
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        base=f"http://127.0.0.1:{server.server_port}"
        def request(path, payload=None):
            body=json.dumps(payload).encode() if payload is not None else None
            req=urllib.request.Request(base+path,data=body,headers={"Content-Type":"application/json"})
            with urllib.request.urlopen(req, timeout=3) as response:
                return json.load(response)
        try:
            saved=request("/api/training-reports",report(self.recording_id))
            self.assertEqual(request("/api/training-reports")["total"],1)
            self.assertEqual(request(f"/api/training-reports/{saved['id']}"),saved)
            with self.assertRaises(urllib.error.HTTPError) as failure:
                request("/api/training-reports",{})
            self.assertEqual(failure.exception.code,400)
            with self.assertRaises(urllib.error.HTTPError) as missing:
                request("/api/training-reports/training_missing")
            self.assertEqual(missing.exception.code,404)
            for name in ("training.js","training-core.js","training.css"):
                with urllib.request.urlopen(base+"/"+name,timeout=3) as response:
                    self.assertEqual(response.status,200)
        finally:
            controller.close()
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()

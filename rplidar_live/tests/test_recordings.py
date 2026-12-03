import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock
import urllib.error
import urllib.request
from pathlib import Path

from recordings import RecordingStore
from server import Handler, LidarController, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]


def frame(number):
    return {"type": "frame", "id": number, "received_at_ms": 1793683800000 + number * 120,
            "estimated_scan_start_us": number * 120000, "raw_count": 3, "zero_count": 1,
            "points": [[45, 500 + number, 188], [90, 600, 188]]}


class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = RecordingStore(self.folder.name)

    def tearDown(self):
        self.store.close()
        self.folder.cleanup()

    def test_opt_in_boundaries_and_independent_sessions(self):
        self.store.append(frame(1))
        self.assertEqual(self.store.list()["total"], 0)
        first = self.store.start("test-port", 115200)
        self.store.append(frame(2))
        self.store.append(frame(3))
        completed = self.store.finish()
        self.store.append(frame(4))
        self.assertEqual(completed["frame_count"], 2)
        self.assertEqual(self.store.frame(first["id"], 0)["frame"], frame(2))
        self.assertEqual(self.store.frame(first["id"], 1)["frame"], frame(3))
        second = self.store.start("test-port", 115200)
        self.assertNotEqual(first["id"], second["id"])
        self.store.append(frame(5))
        self.store.finish()
        self.assertEqual(self.store.frame(second["id"], 0)["frame"]["id"], 5)
        self.assertEqual(self.store.get(first["id"])["frame_count"], 2)
        self.assertEqual(self.store.list(limit=1, offset=1)["items"][0]["id"], first["id"])

    def test_reopen_and_consistent_export(self):
        item = self.store.start("test-port", 115200)
        for index in range(4):
            self.store.append(frame(index))
        self.store.finish()
        self.store.close()
        self.store = RecordingStore(self.folder.name)
        exported = [json.loads(line) for line in self.store.export(item["id"])]
        self.assertEqual(exported[0]["frame_count"], 4)
        self.assertEqual(exported[0]["point_count"], 8)
        self.assertEqual([event["index"] for event in exported[1:]], list(range(4)))
        self.assertEqual([event["frame"] for event in exported[1:]], [frame(index) for index in range(4)])
        with self.assertRaises(KeyError):
            self.store.frame(item["id"], 4)
        with self.assertRaises(KeyError):
            self.store.get("missing")

    def test_crash_recovery_preserves_committed_frames(self):
        with tempfile.TemporaryDirectory() as crashed:
            program = """import os,sys
from recordings import RecordingStore
store=RecordingStore(sys.argv[1])
store.start('test-port',115200)
store.append({'id':7,'received_at_ms':1793683800000,'points':[[0,500,188]]})
os._exit(0)
"""
            subprocess.run([sys.executable, "-c", program, crashed], cwd=ROOT, check=True)
            recovered = RecordingStore(crashed)
            try:
                item = recovered.list()["items"][0]
                self.assertEqual(item["status"], "interrupted")
                self.assertEqual(item["frame_count"], 1)
                self.assertEqual(recovered.frame(item["id"], 0)["frame"]["id"], 7)
                self.assertFalse(recovered.snapshot()["active"])
            finally:
                recovered.close()

    def test_directory_excludes_a_second_writer(self):
        with self.assertRaises(RuntimeError):
            RecordingStore(self.folder.name)

    def test_concurrent_stop_keeps_a_complete_prefix(self):
        item = self.store.start("test-port", 115200)
        self.store.append(frame(0))
        thread = threading.Thread(target=lambda: [self.store.append(frame(index)) for index in range(1, 70)])
        thread.start()
        self.store.finish()
        thread.join()
        result = [json.loads(line) for line in self.store.export(item["id"])]
        self.assertEqual(len(result) - 1, result[0]["frame_count"])
        self.assertEqual(result[0]["point_count"], result[0]["frame_count"] * 2)
        self.assertEqual([row["frame"]["id"] for row in result[1:]], list(range(result[0]["frame_count"])))

    def test_storage_error_stops_recording_but_keeps_live_frames(self):
        controller = LidarController("test-port", 115200, self.store)
        controller.process = object()  # No hardware or subprocess is used by this test.
        controller.state["status"] = "scanning"
        try:
            controller.start_recording()
            controller._accept_frame(frame(1))
            with self.store.db:
                self.store.db.execute("CREATE TRIGGER fail_insert BEFORE INSERT ON frames BEGIN SELECT RAISE(ABORT,'test disk write failure'); END")
            controller._accept_frame(frame(2))
            result = controller.snapshot()
            self.assertFalse(result["recording"]["active"])
            self.assertIn("写入失败", result["recording_error"])
            self.assertEqual(result["frame"]["id"], 2)
            self.assertEqual(result["status"], "scanning")
            self.assertEqual(self.store.list()["items"][0]["frame_count"], 1)
            self.assertEqual(self.store.list()["items"][0]["status"], "interrupted")
        finally:
            controller.process = None
            controller.close()

    def test_recording_keeps_running_without_viewers(self):
        controller = LidarController("test-port", 115200, self.store)
        controller.process = object()
        controller.state["status"] = "scanning"
        controller.no_viewer_since = time.monotonic() - 30
        controller.stop = Mock()
        try:
            controller.start_recording()
            time.sleep(1.2)
            controller.stop.assert_not_called()
            controller.stop_recording()
            deadline = time.monotonic() + 2
            while not controller.stop.called and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(controller.stop.called)
        finally:
            controller.process = None
            controller.close()

    def test_http_recording_lifecycle_and_playback(self):
        controller = LidarController("test-port", 115200, self.store)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        server.controller = controller
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"

        def request(path, post=False):
            req = urllib.request.Request(base + path, data=b"{}" if post else None,
                                         headers={"Content-Type": "application/json"} if post else {})
            with urllib.request.urlopen(req, timeout=3) as response:
                return json.load(response)

        try:
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                request("/api/recordings/start", True)
            self.assertEqual(rejected.exception.code, 400)
            controller.process = object()
            controller.state["status"] = "scanning"
            first = request("/api/recordings/start", True)["recording"]["session"]
            self.assertEqual(request("/api/recordings/start", True)["recording"]["session"]["id"], first["id"])
            for number in range(3):
                controller._accept_frame(frame(number))
            stopped = request("/api/recordings/stop", True)
            self.assertFalse(stopped["recording"]["active"])
            self.assertEqual(stopped["status"], "scanning")
            self.assertEqual(request("/api/recordings")["total"], 1)
            identifier = first["id"]
            self.assertEqual(request(f"/api/recordings/{identifier}")["frame_count"], 3)
            self.assertEqual(request(f"/api/recordings/{identifier}/frames/2")["frame"], frame(2))
            with urllib.request.urlopen(base + f"/api/recordings/{identifier}/download", timeout=3) as response:
                self.assertEqual(len(response.read().splitlines()), 4)
            with self.assertRaises(urllib.error.HTTPError) as missing:
                request(f"/api/recordings/{identifier}/frames/3")
            self.assertEqual(missing.exception.code, 404)
        finally:
            controller.process = None
            controller.close()
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()

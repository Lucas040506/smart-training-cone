#!/usr/bin/env python3
"""Local RPLIDAR viewer: official C++ SDK -> JSON lines -> browser SSE."""

import argparse
import csv
import glob
import io
import json
import math
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ai_review import AIReview, ReviewError
from analysis import params as analysis_params
from analysis.perception import Perception
from annotations import AnnotationStore
from recordings import RecordingStore, history_day_bounds
from sessions import SessionManager, compact
from training import TrainingStore
from wifi_stream import WifiDiscovery, endpoint as wifi_endpoint

ROOT = Path(__file__).resolve().parent
AUTO_STOP_SECONDS = 10
RECONNECT_ATTEMPTS = 5
RECONNECT_DELAY_SECONDS = 2
WIFI_RECORDING_GRACE_SECONDS = 30
STATIC = {"/": "index.html"} | {f"/{name}": name for name in (
    "app.js", "recordings.js", "training.js", "training-core.js", "overlay.js", "profiles.js", "annotate.js",
    "style.css", "responsive.css", "recordings.css", "training.css", "foot.css", "profiles.css")}


def serial_ports():
    patterns = ("/dev/cu.usb*", "/dev/cu.SLAB*", "/dev/cu.wch*", "/dev/ttyUSB*", "/dev/ttyACM*")
    return sorted({port for pattern in patterns for port in glob.glob(pattern)})


class LidarController:
    def __init__(self, port, baudrate, recordings):
        self.recordings = recordings
        self.reports = TrainingStore(recordings)
        self.ai_review = AIReview(self.reports)
        self.annotations = AnnotationStore(recordings)
        self.sessions = SessionManager(recordings, self.reports, RecordingHooks(self))
        self.perception = Perception(self.reports.params())
        self.stop_requested = False
        self.reconnect_attempt = 0
        self.disconnected_since = None
        self.condition = threading.Condition()
        self.operations = threading.Lock()
        self.process = None
        self.discovery = None
        self.reader = None
        self.version = 0
        self.viewers = 0
        self.no_viewer_since = time.monotonic()
        self.closed = threading.Event()
        self.arrivals = deque(maxlen=50)
        self.state = {
            "status": "stopped", "message": "设备就绪，点击开始扫描", "error": None,
            "port": port, "baudrate": baudrate, "device": None, "mode": None,
            "frame": None, "scan_hz": 0, "frame_count": 0, "stop_confirmed": None,
            "recording_error": None, "perception": None, "perception_error": None, "training": None,
        }
        threading.Thread(target=self._watchdog, daemon=True).start()

    def _update(self, **changes):
        # Call under self.condition. Previous frame objects are never mutated.
        self.state.update(changes)
        self.version += 1
        self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            return dict(self.state, version=self.version, viewers=self.viewers,
                        recording=self.recordings.snapshot(), training=self.sessions.live_snapshot(),
                        background=self.perception.background.snapshot())

    def set_params(self, values):
        with self.condition:
            if self.sessions.live and self.sessions.live.status == "running":
                raise ValueError("实时训练进行中，结束后再修改算法参数")
            checked = self.reports.set_params(values)
            self.perception = Perception(checked)
            self._update(perception=None)
            return checked

    def reset_background(self):
        with self.condition:
            if self.sessions.live and self.sessions.live.status == "running":
                raise ValueError("实时训练进行中，不能重新学习背景")
            self.perception = Perception(self.reports.params())
            self._update(perception=None)
            return self.snapshot()

    def start_training(self, payload):
        with self.condition:
            ready = self.process is not None and self.state["status"] == "scanning" and self.perception.background.ready
            result = self.sessions.create_live(payload.get("config"), payload.get("athlete_id"),
                                               payload.get("record", True) is not False, ready)
            self._update()
            return result

    def start_recording(self):
        with self.operations, self.condition:
            if self.closed.is_set() or self.process is None or self.state["status"] != "scanning":
                raise ValueError("请先开始扫描，收到实时帧后再开始录制")
            self.recordings.start(self.state["port"], self.state["baudrate"],
                                  self.state["device"], self.state["mode"])
            self._update(recording_error=None)
            return self.snapshot()

    def _finish_recording(self, reason, interrupted=False):
        try:
            completed = self.recordings.finish(reason, interrupted=interrupted)
            if completed:
                self._update()
        except Exception as exc:
            self._update(recording_error=f"录制保存异常：{exc}；已提交的帧会保留在历史列表")

    def stop_recording(self):
        with self.operations, self.condition:
            self._finish_recording("手动结束录制")
            return self.snapshot()

    def _accept_frame(self, event):
        with self.condition:
            index = None
            try:
                self.recordings.append(event)
                active = self.recordings.active
                index = active["frame_count"] - 1 if active else None
            except Exception as exc:
                self._finish_recording("写入失败，已停止录制", interrupted=True)
                self._update(recording_error=f"帧数据写入失败：{exc}；录制已停止，实时查看仍可继续")
            perception_error = None
            observation = None
            try:
                observation = self.perception.feed(event, index)
                self.sessions.feed_live(observation)
            except Exception as exc:
                # Analysis faults never stop the raw capture or the recording.
                perception_error = f"实时分析异常：{exc}"
            self.reconnect_attempt = 0
            self.disconnected_since = None
            now = time.monotonic()
            self.arrivals.append(now)
            elapsed = self.arrivals[-1] - self.arrivals[0]
            hz = (len(self.arrivals) - 1) / elapsed if elapsed > 0 else 0
            changes = dict(frame=event, frame_count=self.state["frame_count"] + 1, scan_hz=round(hz, 2),
                           perception=compact(observation) if observation else self.state["perception"],
                           perception_error=perception_error)
            if self.state["status"] not in ("stopping", "error"):
                changes.update(status="scanning", message="正在接收实时扫描数据")
            self._update(**changes)

    def start(self, port=None, baudrate=None, reconnect=False):
        with self.operations:
            with self.condition:
                if self.closed.is_set():
                    raise ValueError("服务正在关闭")
                if self.process is not None:
                    return self.snapshot()
                if not reconnect:
                    # A new scan may come from a moved radar: learn the background again.
                    self.reconnect_attempt = 0
                    self.perception = Perception(self.reports.params())
                self.stop_requested = False
                selected_port = port or self.state["port"]
                selected_baudrate = int(baudrate or self.state["baudrate"])
                network = selected_port.startswith(("wifi://", "tcp://"))
                if network:
                    wifi_endpoint(selected_port)
                elif selected_port not in serial_ports():
                    raise ValueError("未找到所选串口，请检查 USB 连接并刷新串口列表")
                if selected_baudrate not in (115200, 256000, 460800, 1000000):
                    raise ValueError("不支持的波特率")
                self.arrivals.clear()
                self.no_viewer_since = time.monotonic()
                message = "正在连接 ESP32 Wi-Fi 雷达…" if network else "正在连接雷达并启动电机…"
                if reconnect:
                    message = f"设备连接中断，正在第 {self.reconnect_attempt} 次自动重连…"
                self._update(status="starting", message=message, error=None,
                             port=selected_port, baudrate=selected_baudrate, device=None,
                             mode=None, frame=None, scan_hz=0, stop_confirmed=None,
                             frame_count=self.state["frame_count"] if reconnect else 0,
                             transport="wifi" if network else "serial", wifi_endpoint=None, perception=None)
                try:
                    command = ([sys.executable, str(ROOT / "wifi_stream.py"), selected_port] if network else
                               [str(ROOT / "bin/lidar_stream"), selected_port, str(selected_baudrate)])
                    process = subprocess.Popen(
                        command,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, encoding="utf-8", errors="replace", bufsize=1,
                    )
                except OSError as exc:
                    self._update(status="error", message="采集程序启动失败", error=str(exc))
                    raise ValueError(str(exc)) from exc
                self.process = process
                self.reader = threading.Thread(target=self._read, args=(process,), daemon=True)
                self.reader.start()
                return self.snapshot()

    def _read(self, process):
        failure = None
        cleanup = None
        try:
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    # The SDK's macOS serial backend prints one diagnostic line.
                    print("[SDK]", line.rstrip(), flush=True)
                    continue
                with self.condition:
                    if self.process is not process:
                        continue
                    kind = event.get("type")
                    if kind == "connection":
                        self.arrivals.clear()
                        if not event.get("connected"):
                            # Keep the recording and the training open for a short reconnect;
                            # the watchdog closes the recording if Wi-Fi stays down.
                            self.disconnected_since = self.disconnected_since or time.monotonic()
                        else:
                            self.disconnected_since = None
                        if self.state["status"] != "stopping":
                            self._update(status="starting", message=event.get("message", "正在连接 ESP32…"),
                                         error=None, scan_hz=0, frame=None,
                                         wifi_endpoint=event.get("endpoint"))
                    elif kind == "device":
                        self._update(device=event)
                    elif kind == "mode":
                        self._update(mode=event)
                    elif kind == "frame":
                        self._accept_frame(event)
                    elif kind == "error":
                        failure = event.get("message", "SDK 采集失败")
                        self._update(status="error", message="采集失败，请检查连接与波特率", error=failure)
                    elif kind == "stopped":
                        cleanup = event
        except Exception as exc:
            failure = str(exc)
            # An unexpected reader failure must not leave a driver with a full stdout pipe.
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
        finally:
            try:
                code = process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()
                code = process.wait()
                failure = failure or "采集进程未响应停止，请检查雷达供电状态"
            process.stdout.close()
            with self.condition:
                if self.process is process:
                    self.process = None
                    confirmed = bool(cleanup and cleanup.get("stop_ok") and cleanup.get("motor_stop_ok"))
                    unexpected = failure or code != 0 or not confirmed
                    if (unexpected and not self.stop_requested and not self.closed.is_set()
                            and self.reconnect_attempt < RECONNECT_ATTEMPTS):
                        self.reconnect_attempt += 1
                        self._update(status="starting", scan_hz=0, error=None,
                                     message=f"设备连接中断（{failure or '采集进程退出'}），{RECONNECT_DELAY_SECONDS} 秒后第 {self.reconnect_attempt} 次自动重连…")
                        timer = threading.Timer(RECONNECT_DELAY_SECONDS, self._reconnect,
                                                args=(self.state["port"], self.state["baudrate"]))
                        timer.daemon = True
                        timer.start()
                        return
                    self._end_live_training("扫描已结束，训练提前结束")
                    self._finish_recording("扫描异常结束，自动保存" if failure or code != 0 else "扫描结束，自动保存",
                                           interrupted=bool(failure or code != 0 or not confirmed))
                    if failure or code != 0 or not confirmed:
                        self._update(status="error", error=failure or "未收到正常停止确认，请检查设备连接",
                                     message="采集已结束，需要检查设备", scan_hz=0, stop_confirmed=confirmed)
                    else:
                        self._update(status="stopped", message="扫描已停止，已发送停止电机指令",
                                     scan_hz=0, stop_confirmed=True)

    def _reconnect(self, port, baudrate):
        if self.closed.is_set() or self.stop_requested:
            return
        try:
            self.start(port, baudrate, reconnect=True)
        except ValueError as exc:
            with self.condition:
                self._finish_recording("设备重连失败，自动保存", interrupted=True)
                self._end_live_training("设备重连失败，训练提前结束")
                self._update(status="error", message="自动重连失败，请检查设备后重新开始", error=str(exc))

    def _end_live_training(self, note):
        live = self.sessions.live
        if live and live.status == "running":
            live.finish(note)

    def stop(self, reason="正在停止扫描与电机…"):
        with self.operations:
            with self.condition:
                self.stop_requested = True
                process = self.process
                reader = self.reader
                self._end_live_training("停止扫描，训练提前结束")
                self._finish_recording("停止扫描，自动保存")
                if process is None:
                    return self.snapshot()
                self._update(status="stopping", message=reason)
            if process.poll() is None:
                try:
                    process.send_signal(signal.SIGINT)
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=7)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if reader is not threading.current_thread():
                reader.join(timeout=2)
            return self.snapshot()

    def viewer_joined(self):
        with self.condition:
            self.viewers += 1

    def viewer_left(self):
        with self.condition:
            self.viewers = max(0, self.viewers - 1)
            if self.viewers == 0:
                self.no_viewer_since = time.monotonic()

    def _watchdog(self):
        while not self.closed.wait(1):
            with self.condition:
                if (self.disconnected_since and time.monotonic() - self.disconnected_since >= WIFI_RECORDING_GRACE_SECONDS
                        and self.recordings.snapshot()["active"]):
                    self._finish_recording("Wi-Fi 断开超过 30 秒，自动保存", interrupted=True)
                training = self.sessions.live is not None and self.sessions.live.status == "running"
                unattended = (self.process is not None and self.viewers == 0
                              and not self.recordings.snapshot()["active"] and not training
                              and time.monotonic() - self.no_viewer_since >= AUTO_STOP_SECONDS)
            if unattended:
                self.stop("查看页面已关闭，正在自动停止雷达…")

    def close(self):
        self.closed.set()
        self.sessions.close()
        self.stop()
        if self.discovery:
            self.discovery.close()
        with self.condition:
            self.condition.notify_all()


class RecordingHooks:
    """Lets a live training open/close a recording so coaches can review it later."""

    def __init__(self, controller):
        self.controller = controller

    def start(self):
        c = self.controller
        with c.condition:
            active = c.recordings.active
            if active:
                return active["id"], False
            if c.process is None or c.state["status"] != "scanning":
                return None, False
            item = c.recordings.start(c.state["port"], c.state["baudrate"], c.state["device"], c.state["mode"], "训练自动录制")
            c._update(recording_error=None)
            return item["id"], True

    def stop(self):
        c = self.controller
        with c.condition:
            c._finish_recording("训练结束，自动保存")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def controller(self):
        return self.server.controller

    def log_message(self, format_string, *args):
        if args and str(args[1]) not in ("200", "304"):
            super().log_message(format_string, *args)

    def reply(self, status, body, content_type="application/json; charset=utf-8", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def local_request(self):
        allowed_hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if host not in allowed_hosts or (origin and origin not in {f"http://{value}" for value in allowed_hosts}):
            self.reply(403, {"error": "仅接受本机查看页面的请求"})
            return False
        return True

    def query(self):
        return {key: values[0] for key, values in parse_qs(urlparse(self.path).query).items()}

    def do_GET(self):
        if not self.local_request():
            return
        path = urlparse(self.path).path
        if path in STATIC:
            filename = STATIC[path]
            mime = "text/html" if filename.endswith(".html") else "text/javascript" if filename.endswith(".js") else "text/css"
            self.reply(200, (ROOT / "web" / filename).read_bytes(), mime + "; charset=utf-8")
            return
        if path == "/favicon.ico":
            self.reply(204, b"", "image/x-icon")
            return
        if path == "/events":
            self.stream()
            return
        if path == "/api/frame.csv":
            self.download_csv()
            return
        match = re.fullmatch(r"/api/recordings/([A-Za-z0-9_-]{1,80})/download", path)
        if match:
            self.download_recording(match[1])
            return
        match = re.fullmatch(r"/api/training-reports/export\.(csv|json)", path)
        if match:
            self.export_reports(match[1])
            return
        self.dispatch(self.get_route, path)

    def do_POST(self):
        if not self.local_request():
            return
        path = urlparse(self.path).path
        if self.headers.get_content_type() != "application/json":
            self.reply(415, {"error": "需要 JSON 请求"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length < 0 or length > 262144:
                raise ValueError("请求过大")
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("请求需要 JSON 对象")
        except (ValueError, json.JSONDecodeError) as exc:
            self.reply(400, {"error": str(exc)})
            return
        self.dispatch(lambda value: self.post_route(value, payload), path)

    def dispatch(self, route, path):
        try:
            result = route(path)
            if result is None:
                self.reply(404, {"error": "接口不存在"})
            else:
                self.reply(200, result)
        except KeyError as exc:
            self.reply(404, {"error": exc.args[0] if exc.args else "未找到"})
        except ReviewError as exc:
            self.reply(exc.status, {"error": str(exc)})
        except (ValueError, TypeError) as exc:
            self.reply(400, {"error": str(exc)})
        except Exception as exc:
            self.reply(500, {"error": f"操作失败：{exc}"})

    def get_route(self, path):
        c = self.controller
        q = self.query()
        if path == "/api/state":
            return c.snapshot()
        if path == "/api/config":
            return {"ports": serial_ports(), "auto_stop_seconds": AUTO_STOP_SECONDS,
                    "wifi_devices": c.discovery.snapshot() if c.discovery else [], "wifi_auto_source": "wifi://auto"}
        if path == "/api/params":
            return {**analysis_params.describe(), "values": c.reports.params()}
        if path == "/api/athletes":
            return {"items": c.reports.athletes(q.get("archived") == "1")}
        match = re.fullmatch(r"/api/athletes/(athlete_[a-f0-9]{16})/trend", path)
        if match:
            return c.reports.trend(match[1])
        match = re.fullmatch(r"/api/training-sessions/(training_[a-f0-9]{24})(?:/frames/(\d+))?", path)
        if match:
            if match[2] is not None:
                return c.sessions.model(match[1], int(match[2]))
            return c.sessions.status(match[1])
        if path == "/api/training-reports":
            return c.reports.list(q.get("recording_id"), int(q.get("limit", 20)), int(q.get("offset", 0)), q.get("athlete_id"),
                                  day_bounds=history_day_bounds(q.get("date")), athlete_name=q.get("athlete_name", "").strip())
        match = re.fullmatch(r"/api/training-reports/([A-Za-z0-9_-]{10,80})", path)
        if match:
            return c.reports.get(match[1])
        if path == "/api/recordings":
            return c.recordings.list(int(q.get("limit", 20)), int(q.get("offset", 0)),
                                     day_bounds=history_day_bounds(q.get("date")), athlete_name=q.get("athlete_name", "").strip())
        match = re.fullmatch(r"/api/recordings/([A-Za-z0-9_-]{1,80})(?:/frames/(\d+)|/(annotations))?", path)
        if match:
            identifier, index, annotations = match.groups()
            if index is not None:
                return c.recordings.frame(identifier, int(index))
            if annotations:
                return {"items": c.annotations.list(identifier)}
            return c.recordings.get(identifier)
        return None

    def post_route(self, path, payload):
        c = self.controller
        simple = {
            "/api/start": lambda: c.start(payload.get("port"), payload.get("baudrate")),
            "/api/stop": c.stop,
            "/api/recordings/start": c.start_recording,
            "/api/recordings/stop": c.stop_recording,
            "/api/params": lambda: {**analysis_params.describe(), "values": c.set_params(payload.get("values"))},
            "/api/params/reset": lambda: {**analysis_params.describe(), "values": c.set_params({})},
            "/api/perception/reset": c.reset_background,
            "/api/athletes": lambda: c.reports.create_athlete(payload.get("name"), payload.get("note", "")),
            "/api/training-sessions": lambda: self.create_session(payload),
        }
        if path in simple:
            return simple[path]()
        match = re.fullmatch(r"/api/athletes/(athlete_[a-f0-9]{16})/ai-review", path)
        if match:
            return c.ai_review.generate(match[1])
        match = re.fullmatch(r"/api/athletes/(athlete_[a-f0-9]{16})(/delete)?", path)
        if match:
            return c.reports.delete_athlete(match[1]) if match[2] else c.reports.update_athlete(match[1], payload)
        match = re.fullmatch(r"/api/training-sessions/(training_[a-f0-9]{24})/finish", path)
        if match:
            with c.condition:
                result = c.sessions.get(match[1]).finish()
                c._update()
            return result
        match = re.fullmatch(r"/api/training-reports/([A-Za-z0-9_-]{10,80})/(corrections|delete|athlete)", path)
        if match:
            if match[2] == "corrections":
                return c.reports.correct(match[1], payload)
            if match[2] == "athlete":
                return c.reports.assign_athlete(match[1], payload.get("athlete_id"))
            return c.reports.delete(match[1])
        match = re.fullmatch(r"/api/recordings/([A-Za-z0-9_-]{1,80})/(label|delete|annotations|evaluate)", path)
        if match:
            identifier, action = match.groups()
            if action == "label":
                return c.recordings.set_label(identifier, payload.get("label", ""))
            if action == "annotations":
                return c.annotations.add(identifier, payload)
            if action == "evaluate":
                tolerance = payload.get("step_tolerance_ms", 300)
                if isinstance(tolerance, bool) or not isinstance(tolerance, int) or not 50 <= tolerance <= 2000:
                    raise ValueError("落脚匹配容差应为 50–2000 ms")
                return c.annotations.evaluate(identifier, payload.get("params") or c.reports.params(), tolerance)
            c.annotations.delete_recording(identifier)
            c.reports.detach_recording(identifier)
            return c.recordings.delete(identifier)
        match = re.fullmatch(r"/api/annotations/(\d+)/delete", path)
        if match:
            return c.annotations.delete(int(match[1]))
        return None

    def create_session(self, payload):
        c = self.controller
        source = payload.get("source")
        if source == "live":
            return c.start_training(payload)
        if source == "recording":
            return c.sessions.create_recording(payload.get("recording_id"), payload.get("config"),
                                               payload.get("start_index", 0), payload.get("athlete_id"))
        raise ValueError("数据来源无效")

    def download_recording(self, identifier):
        store = self.controller.recordings
        try:
            store.get(identifier)
        except KeyError as exc:
            self.reply(404, {"error": exc.args[0]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="rplidar_{identifier}.jsonl"')
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.close_connection = True
        try:
            for line in store.export(identifier):
                self.wfile.write(line.encode())
        except (BrokenPipeError, ConnectionResetError):
            pass

    def export_reports(self, kind):
        q = self.query()
        athlete = q.get("athlete_id")
        try:
            if athlete:
                self.controller.reports.athlete(athlete)
            body = self.controller.reports.export(athlete, kind, recording_id=q.get("recording_id"),
                                                  day_bounds=history_day_bounds(q.get("date")), athlete_name=q.get("athlete_name", "").strip())
        except KeyError as exc:
            self.reply(404, {"error": exc.args[0]})
            return
        except ValueError as exc:
            self.reply(400, {"error": str(exc)})
            return
        name = f"training_reports_{time.strftime('%Y%m%d_%H%M%S')}.{kind}"
        self.reply(200, body, "text/csv; charset=utf-8" if kind == "csv" else "application/json; charset=utf-8",
                   {"Content-Disposition": f'attachment; filename="{name}"'})

    def stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.controller.viewer_joined()
        last_version = -1
        try:
            while not self.controller.closed.is_set():
                with self.controller.condition:
                    self.controller.condition.wait_for(
                        lambda: self.controller.version != last_version or self.controller.closed.is_set(),
                        timeout=2,
                    )
                    state = self.controller.snapshot()
                if state["version"] != last_version:
                    last_version = state["version"]
                    data = json.dumps(state, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                    self.wfile.write(f"event: snapshot\ndata: {data}\n\n".encode())
                else:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.controller.viewer_left()
            self.close_connection = True

    def download_csv(self):
        state = self.controller.snapshot()
        frame = state.get("frame")
        if not frame:
            self.reply(409, {"error": "尚未收到扫描数据"})
            return
        text = io.StringIO()
        writer = csv.writer(text)
        writer.writerow(["frame_id", "host_received_at_ms", "estimated_scan_start_us", "angle_deg",
                         "distance_mm", "quality_raw", "x_m", "y_m", "within_nominal_range"])
        for angle, distance, quality in frame["points"]:
            radians = math.radians(angle)
            writer.writerow([frame["id"], frame["received_at_ms"], frame["estimated_scan_start_us"], angle,
                             distance, quality, round(distance / 1000 * math.cos(radians), 6),
                             round(distance / 1000 * math.sin(radians), 6), int(150 <= distance <= 12000)])
        self.reply(200, text.getvalue(), "text/csv; charset=utf-8", {
            "Content-Disposition": f'attachment; filename="rplidar_scan_{frame["id"]}.csv"',
        })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP port")
    parser.add_argument("--serial", default="/dev/cu.usbserial-120")
    parser.add_argument("--baudrate", type=int, default=115200)
    parser.add_argument("--autostart", action="store_true")
    parser.add_argument("--recordings-dir", type=Path, default=ROOT / "recordings")
    args = parser.parse_args()
    binary = ROOT / "bin/lidar_stream"
    if not binary.exists() or (ROOT / "src/lidar_stream.cpp").stat().st_mtime > binary.stat().st_mtime:
        subprocess.run(["make"], cwd=ROOT, check=True)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    recordings = RecordingStore(args.recordings_dir)
    controller = LidarController(args.serial, args.baudrate, recordings)
    controller.discovery = WifiDiscovery()
    recovered = controller.sessions.recover()
    if recovered:
        print(f"Recovered {len(recovered)} interrupted training session(s) into reports.", flush=True)
    server.daemon_threads = True
    server.controller = controller

    def shutdown(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    print(f"Local: http://127.0.0.1:{args.port}/", flush=True)
    print("Recording is opt-in. Active recording continues without viewer pages; Ctrl+C saves and exits.", flush=True)
    try:
        if args.autostart:
            controller.start()
        server.serve_forever(poll_interval=0.3)
    finally:
        controller.close()
        server.server_close()
        recordings.close()


if __name__ == "__main__":
    main()

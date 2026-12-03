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
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from recordings import RecordingStore
from training import TrainingReports
from foot_metrics import FootAnalysisManager
from wifi_stream import WifiDiscovery, endpoint as wifi_endpoint

ROOT = Path(__file__).resolve().parent
AUTO_STOP_SECONDS = 10


def serial_ports():
    patterns = ("/dev/cu.usb*", "/dev/cu.SLAB*", "/dev/cu.wch*", "/dev/ttyUSB*", "/dev/ttyACM*")
    return sorted({port for pattern in patterns for port in glob.glob(pattern)})


class LidarController:
    def __init__(self, port, baudrate, recordings):
        self.recordings = recordings
        self.foot_analyses = FootAnalysisManager(recordings)
        self.training_reports = TrainingReports(recordings, self.foot_analyses)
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
            "recording_error": None,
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
                        recording=self.recordings.snapshot())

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
            self.foot_analyses.feed_live(event)
            try:
                self.recordings.append(event)
            except Exception as exc:
                self._finish_recording("写入失败，已停止录制", interrupted=True)
                self._update(recording_error=f"帧数据写入失败：{exc}；录制已停止，实时查看仍可继续")
            now = time.monotonic()
            self.arrivals.append(now)
            elapsed = self.arrivals[-1] - self.arrivals[0]
            hz = (len(self.arrivals) - 1) / elapsed if elapsed > 0 else 0
            changes = dict(frame=event, frame_count=self.state["frame_count"] + 1, scan_hz=round(hz, 2))
            if self.state["status"] not in ("stopping", "error"):
                changes.update(status="scanning", message="正在接收实时扫描数据")
            self._update(**changes)

    def start(self, port=None, baudrate=None):
        with self.operations:
            with self.condition:
                if self.closed.is_set():
                    raise ValueError("服务正在关闭")
                if self.process is not None:
                    return self.snapshot()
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
                self._update(status="starting", message="正在连接 ESP32 Wi-Fi 雷达…" if network else "正在连接雷达并启动电机…", error=None,
                             port=selected_port, baudrate=selected_baudrate, device=None,
                             mode=None, frame=None, scan_hz=0, frame_count=0, stop_confirmed=None,
                             transport="wifi" if network else "serial", wifi_endpoint=None)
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
                            self._finish_recording("Wi-Fi 连接断开，自动保存", interrupted=True)
                            self.foot_analyses.interrupt_live("Wi-Fi 连接中断，请重连后重新采样背景")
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
                    self.foot_analyses.interrupt_live("实时扫描已结束，请重新采样后开启下一次脚步评估")
                    confirmed = bool(cleanup and cleanup.get("stop_ok") and cleanup.get("motor_stop_ok"))
                    self._finish_recording("扫描异常结束，自动保存" if failure or code != 0 else "扫描结束，自动保存",
                                           interrupted=bool(failure or code != 0 or not confirmed))
                    if failure or code != 0 or not confirmed:
                        self._update(status="error", error=failure or "未收到正常停止确认，请检查设备连接",
                                     message="采集已结束，需要检查设备", scan_hz=0, stop_confirmed=confirmed)
                    else:
                        self._update(status="stopped", message="扫描已停止，已发送停止电机指令",
                                     scan_hz=0, stop_confirmed=True)

    def stop(self, reason="正在停止扫描与电机…"):
        with self.operations:
            with self.condition:
                process = self.process
                reader = self.reader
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
                unattended = (self.process is not None and self.viewers == 0
                              and not self.recordings.snapshot()["active"]
                              and time.monotonic() - self.no_viewer_since >= AUTO_STOP_SECONDS)
            if unattended:
                self.stop("查看页面已关闭，正在自动停止雷达…")

    def close(self):
        self.closed.set()
        self.stop()
        self.foot_analyses.close()
        if self.discovery:
            self.discovery.close()
        with self.condition:
            self.condition.notify_all()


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

    def do_GET(self):
        if not self.local_request():
            return
        path = urlparse(self.path).path
        if self.foot_get(path):
            return
        if self.training_get(path):
            return
        if self.history_get(path):
            return
        if path == "/api/state":
            self.reply(200, self.controller.snapshot())
        elif path == "/api/config":
            self.reply(200, {"ports": serial_ports(), "auto_stop_seconds": AUTO_STOP_SECONDS,
                             "wifi_devices": self.controller.discovery.snapshot() if self.controller.discovery else [],
                             "wifi_auto_source": "wifi://auto"})
        elif path == "/events":
            self.stream()
        elif path == "/api/frame.csv":
            self.download_csv()
        elif path in ("/", "/app.js", "/recordings.js", "/training.js", "/training-core.js", "/foot.js", "/style.css", "/responsive.css", "/recordings.css", "/training.css", "/foot.css"):
            filename = "index.html" if path == "/" else path[1:]
            mime = "text/html" if filename.endswith(".html") else "text/javascript" if filename.endswith(".js") else "text/css"
            self.reply(200, (ROOT / "web" / filename).read_bytes(), mime + "; charset=utf-8")
        elif path == "/favicon.ico":
            self.reply(204, b"", "image/x-icon")
        else:
            self.reply(404, {"error": "页面不存在"})

    def do_POST(self):
        if not self.local_request():
            return
        path = urlparse(self.path).path
        foot_action = re.fullmatch(r"/api/foot-analyses/(feet_[a-f0-9]{24})/(evaluate|close)", path)
        if path not in ("/api/start", "/api/stop", "/api/recordings/start", "/api/recordings/stop", "/api/training-reports", "/api/foot-analyses") and not foot_action:
            self.reply(404, {"error": "接口不存在"})
            return
        if self.headers.get_content_type() != "application/json":
            self.reply(415, {"error": "需要 JSON 请求"})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length < 0 or length > (262144 if path == "/api/training-reports" or foot_action else 4096):
                raise ValueError("请求过大")
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("请求需要 JSON 对象")
            if path == "/api/foot-analyses":
                source = payload.get("source", {})
                if not isinstance(source, dict):
                    raise ValueError("数据来源无效")
                if source.get("kind") == "live" and self.controller.snapshot()["status"] != "scanning":
                    raise ValueError("请先开始实时扫描，再采样无人背景")
                result = self.controller.foot_analyses.create(source, payload.get("config"), payload.get("background_index"))
            elif foot_action:
                item = self.controller.foot_analyses.get(foot_action[1])
                if foot_action[2] == "close":
                    with item.lock:
                        item.closed = True
                    result = item.snapshot()
                else:
                    windows = payload.get("rounds", [])
                    if not isinstance(windows, list) or len(windows) > 100:
                        raise ValueError("训练时间片段无效")
                    for row in windows:
                        if not isinstance(row, dict) or not isinstance(row.get("number"), int):
                            raise ValueError("组次无效")
                        for name in ("start", "clockwise_end", "counterclockwise_start", "end"):
                            stamp = row.get(name)
                            if stamp is not None and (not isinstance(stamp, dict) or not isinstance(stamp.get("time_ms"), int) or isinstance(stamp.get("time_ms"), bool)):
                                raise ValueError("训练片段时间无效")
                    result = item.result(windows)
            elif path == "/api/training-reports":
                result = self.controller.training_reports.save(payload)
            elif path == "/api/start":
                result = self.controller.start(payload.get("port"), payload.get("baudrate"))
            elif path == "/api/stop":
                result = self.controller.stop()
            elif path == "/api/recordings/start":
                result = self.controller.start_recording()
            else:
                result = self.controller.stop_recording()
            self.reply(200, result)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.reply(400, {"error": str(exc)})
        except KeyError as exc:
            self.reply(404, {"error": exc.args[0]})
        except Exception as exc:
            self.reply(500, {"error": f"操作失败：{exc}"})

    def foot_get(self, path):
        match = re.fullmatch(r"/api/foot-analyses/(feet_[a-f0-9]{24})(?:/frames/(\d+))?", path)
        if not match:
            return False
        try:
            item = self.controller.foot_analyses.get(match[1])
            if match[2] is None:
                result = item.snapshot()
            else:
                with item.lock:
                    model = item.models.get(int(match[2]))
                    if model is None:
                        raise KeyError("此帧位于背景采样之前或尚未完成分析")
                    result = deepcopy(model)
            self.reply(200, result)
        except KeyError as exc:
            self.reply(404, {"error": exc.args[0]})
        return True

    def training_get(self, path):
        try:
            if path == "/api/training-reports":
                query = parse_qs(urlparse(self.path).query)
                self.reply(200, self.controller.training_reports.list(
                    query.get("recording_id", [None])[0], int(query.get("limit", [20])[0]), int(query.get("offset", [0])[0])))
                return True
            match = re.fullmatch(r"/api/training-reports/([A-Za-z0-9_-]{10,80})", path)
            if not match:
                return False
            self.reply(200, self.controller.training_reports.get(match[1]))
        except KeyError as exc:
            self.reply(404, {"error": exc.args[0]})
        except (ValueError, TypeError) as exc:
            self.reply(400, {"error": str(exc)})
        except Exception as exc:
            self.reply(500, {"error": f"读取训练评分失败：{exc}"})
        return True

    def history_get(self, path):
        store = self.controller.recordings
        try:
            if path == "/api/recordings":
                query = parse_qs(urlparse(self.path).query)
                self.reply(200, store.list(int(query.get("limit", [20])[0]), int(query.get("offset", [0])[0])))
                return True
            match = re.fullmatch(r"/api/recordings/([A-Za-z0-9_-]{1,80})(?:/(frames)/(\d+)|/(download))?", path)
            if not match:
                return False
            identifier, frames, index, download = match.groups()
            if frames:
                self.reply(200, store.frame(identifier, int(index)))
            elif download:
                store.get(identifier)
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
            else:
                self.reply(200, store.get(identifier))
            return True
        except KeyError as exc:
            self.reply(404, {"error": exc.args[0]})
        except ValueError as exc:
            self.reply(400, {"error": str(exc)})
        except Exception as exc:
            self.reply(500, {"error": f"读取历史记录失败：{exc}"})
        return True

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

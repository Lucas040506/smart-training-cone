"""ESP32 Wi-Fi discovery and a reconnecting JSON-lines source for the viewer."""
import argparse
import ipaddress
import json
import math
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

DISCOVERY_FILE = Path(__file__).resolve().parent / '.wifi_devices.json'
PROTOCOL = 'rplidar_wifi_v1'


def endpoint(source):
    if source == 'wifi://auto':
        return None
    parsed = urlparse(source)
    if parsed.scheme != 'tcp' or not parsed.hostname or parsed.path not in ('', '/') or parsed.username or parsed.password:
        raise ValueError('Wi-Fi 地址应为 tcp://设备IP:8888，或使用自动发现')
    port = parsed.port or 8888
    if not 1 <= port <= 65535:
        raise ValueError('网络端口无效')
    return parsed.hostname, port


class WifiDiscovery:
    def __init__(self, path=DISCOVERY_FILE, port=8889):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.devices = {}
        self.error = None
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(('', port))
            self.sock.settimeout(.5)
        except OSError as exc:
            self.error = str(exc)
            self.sock.close()
            self.thread = None
            return
        self.thread = threading.Thread(target=self._listen, daemon=True)
        self.thread.start()

    def _listen(self):
        while not self.closed.is_set():
            try:
                data, address = self.sock.recvfrom(2048)
                item = json.loads(data)
                if item.get('type') != 'rplidar_esp32' or item.get('protocol') != 1 or item.get('port') != 8888:
                    continue
                ipaddress.IPv4Address(address[0])
                device_id = item.get('device_id')
                if not isinstance(device_id, str) or not 1 <= len(device_id) <= 80:
                    continue
                row = {'device_id': device_id, 'host': address[0], 'port': 8888,
                       'source': f'tcp://{address[0]}:8888', 'seen_at': time.time()}
                with self.lock:
                    self.devices[address[0]] = row
                    rows = sorted(self.devices.values(), key=lambda x: x['seen_at'], reverse=True)[:16]
                    self.devices = {r['host']: r for r in rows}
                    temporary = self.path.with_suffix('.tmp')
                    temporary.write_text(json.dumps({'devices': rows}) + '\n')
                    temporary.replace(self.path)
            except socket.timeout:
                continue
            except (OSError, ValueError, TypeError, AttributeError):
                continue

    def snapshot(self):
        with self.lock:
            return [dict(item) for item in self.devices.values() if time.time() - item['seen_at'] < 15]

    def close(self):
        self.closed.set()
        self.sock.close()
        if self.thread:
            self.thread.join(timeout=1)


def normalize_frame(event, received_at_ms=None):
    if event.get('type') != 'frame':
        raise ValueError('不是扫描帧')
    for name in ('id', 'raw_count', 'zero_count', 'estimated_scan_start_us'):
        value = event.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f'无效帧字段：{name}')
    points = event.get('points')
    if not isinstance(points, list) or len(points) > 1024 or event['raw_count'] > 65536:
        raise ValueError('点云数量无效')
    if event['raw_count'] != len(points) + event['zero_count']:
        raise ValueError('扫描节点计数不一致')
    for point in points:
        if not isinstance(point, list) or len(point) != 3:
            raise ValueError('测距点格式无效')
        if not all(not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) for v in point):
            raise ValueError('测距点含无效数值')
        angle, distance, quality = point
        if not (0 <= angle < 360 and 0 < distance <= 16383.75 and 0 <= quality <= 255):
            raise ValueError('测距点超出协议范围')
    result = dict(event)
    result['points'] = sorted(points, key=lambda point: point[0])
    result['received_at_ms'] = received_at_ms if received_at_ms is not None else time.time_ns() // 1_000_000
    result['transport'] = 'esp32_wifi'
    return result


def emit(event):
    print(json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(',', ':')), flush=True)


def candidates(source, path):
    fixed = endpoint(source)
    if fixed:
        return [fixed]
    try:
        rows = json.loads(Path(path).read_text()).get('devices', [])
        return [(r['host'], int(r['port'])) for r in rows if time.time() - r['seen_at'] < 600][:16]
    except (OSError, ValueError, TypeError, KeyError):
        return []


def stream(source, discovery_file, stopped):
    endpoint(source)
    while not stopped.is_set():
        targets = candidates(source, discovery_file)
        if not targets:
            emit({'type': 'connection', 'connected': False, 'message': '正在热点中发现 ESP32，请保持 Mac 与雷达连接同一热点…'})
            stopped.wait(2)
            continue
        for host, port in targets:
            if stopped.is_set():
                break
            conn = None
            confirmed = False
            stop_sent_at = None
            try:
                conn = socket.create_connection((host, port), timeout=1.5)
                conn.settimeout(.3)
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                pending = bytearray()
                hello = False
                last_rx = time.monotonic()
                while True:
                    if stopped.is_set() and stop_sent_at is None:
                        conn.sendall(b'STOP\n')
                        stop_sent_at = time.monotonic()
                    if stop_sent_at is not None and time.monotonic() - stop_sent_at > 4:
                        break
                    try:
                        data = conn.recv(16384)
                    except socket.timeout:
                        if time.monotonic() - last_rx > 7:
                            raise ConnectionError('ESP32 数据连接超时')
                        continue
                    if not data:
                        raise ConnectionError('ESP32 连接断开')
                    last_rx = time.monotonic()
                    pending.extend(data)
                    if len(pending) > 131072:
                        raise ValueError('ESP32 帧超过允许长度')
                    while b'\n' in pending:
                        line, _, remaining = pending.partition(b'\n')
                        pending = bytearray(remaining)
                        event = json.loads(line)
                        kind = event.get('type')
                        if not hello:
                            if kind != 'hello' or event.get('protocol') != PROTOCOL:
                                raise ValueError('设备不是兼容的 ESP32 雷达固件')
                            hello = True
                            if not stopped.is_set():
                                conn.sendall(b'START\n')
                                emit({'type': 'connection', 'connected': True, 'endpoint': f'tcp://{host}:{port}',
                                      'message': f'已连接 ESP32 {host}，正在等待完整扫描帧…'})
                        elif kind == 'frame' and stop_sent_at is None:
                            emit(normalize_frame(event))
                        elif kind in ('device', 'mode'):
                            emit(event)
                        elif kind == 'stopped':
                            if stop_sent_at is not None:
                                emit(event)
                                confirmed = True
                                return
                            if not event.get('stop_ok'):
                                raise ConnectionError('ESP32 的雷达 USB 已断开')
                    if stopped.is_set() and confirmed:
                        return
            except (OSError, ValueError, TypeError) as exc:
                if not stopped.is_set():
                    emit({'type': 'connection', 'connected': False, 'message': f'Wi-Fi 暂时断开，正在重连 ESP32：{exc}'})
            finally:
                if conn:
                    conn.close()
        stopped.wait(.8)
    emit({'type': 'stopped', 'stop_ok': False, 'motor_stop_ok': False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('--discovery-file', type=Path, default=DISCOVERY_FILE)
    args = parser.parse_args()
    stopped = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    try:
        stream(args.source, args.discovery_file, stopped)
    except BrokenPipeError:
        pass


if __name__ == '__main__':
    main()

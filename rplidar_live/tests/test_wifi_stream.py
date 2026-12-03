import copy
import json
import socket
import tempfile
import time
import unittest
from pathlib import Path

from wifi_stream import WifiDiscovery, endpoint, normalize_frame


class WifiFrameTests(unittest.TestCase):
    def setUp(self):
        self.frame = {'type': 'frame', 'id': 4, 'raw_count': 3, 'zero_count': 1,
                      'estimated_scan_start_us': 120000, 'points': [[270, 800.25, 60], [10, 450, 188]]}

    def test_network_frames_keep_device_time_and_match_viewer_and_recording_schema(self):
        result = normalize_frame(self.frame, received_at_ms=1794384000000)
        self.assertEqual(result['received_at_ms'], 1794384000000)
        self.assertEqual(result['estimated_scan_start_us'], 120000)
        self.assertEqual(result['points'], [[10, 450, 188], [270, 800.25, 60]])
        self.assertEqual(self.frame['points'][0][0], 270)
        self.assertEqual(result['transport'], 'esp32_wifi')

    def test_corrupt_points_and_incomplete_frame_counts_are_rejected(self):
        for point in [[float('nan'), 500, 60], [360, 500, 60], [1, 0, 60], [1, 500, 256], [True, 500, 60]]:
            with self.subTest(point=point):
                item = copy.deepcopy(self.frame); item['points'][0] = point
                with self.assertRaises(ValueError): normalize_frame(item)
        item = copy.deepcopy(self.frame); item['raw_count'] = 4
        with self.assertRaises(ValueError): normalize_frame(item)

    def test_source_addresses_are_validated_before_starting_receiver(self):
        self.assertIsNone(endpoint('wifi://auto'))
        self.assertEqual(endpoint('tcp://192.0.2.10'), ('192.0.2.10', 8888))
        for source in ['http://example.com', 'tcp://user:password@192.0.2.10', 'tcp://192.0.2.10:99999', 'wifi://other']:
            with self.subTest(source=source):
                with self.assertRaises(ValueError): endpoint(source)

    def test_discovery_uses_packet_source_and_ignores_other_protocols(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'devices.json'
            discovery = WifiDiscovery(path, port=0)
            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                target = ('127.0.0.1', discovery.sock.getsockname()[1])
                sender.sendto(b'{"type":"other"}', target)
                packet = {'type': 'rplidar_esp32', 'protocol': 1, 'port': 8888,
                          'device_id': 'test-device', 'ip': '192.0.2.1'}
                sender.sendto(json.dumps(packet).encode(), target)
                deadline = time.monotonic() + 2
                while not path.exists() and time.monotonic() < deadline: time.sleep(.02)
                rows = json.loads(path.read_text())['devices']
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['source'], 'tcp://127.0.0.1:8888')
                self.assertEqual(discovery.snapshot()[0]['device_id'], 'test-device')
            finally:
                sender.close(); discovery.close()

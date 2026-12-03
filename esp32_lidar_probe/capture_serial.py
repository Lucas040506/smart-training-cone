#!/usr/bin/env python3
"""Capture diagnostic UART output; optional board reset, never send UART bytes."""
import argparse
import datetime
import json
import time
from pathlib import Path
import serial

parser = argparse.ArgumentParser()
parser.add_argument('--port', default='/dev/cu.usbserial-110')
parser.add_argument('--seconds', type=float, default=30)
parser.add_argument('--reset', action='store_true')
args = parser.parse_args()
root = Path(__file__).resolve().parent
(root / 'logs').mkdir(parents=True, exist_ok=True)
stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
log = root / 'logs' / f'serial_{stamp}.log'
summary = {'port': args.port, 'baud': 115200, 'duration_seconds': args.seconds,
           'log': str(log), 'device_info': None, 'health': None,
           'last_scan_stats': None, 'point_samples': [], 'usb_events': []}
connection = serial.Serial(port=None, baudrate=115200, timeout=.2, exclusive=True)
connection.dtr = False
connection.rts = False
connection.port = args.port
pending = b''
try:
    connection.open()
    if args.reset:
        connection.rts = True
        time.sleep(.15)
        connection.rts = False
    deadline = time.monotonic() + args.seconds
    with log.open('wb') as output:
        while time.monotonic() < deadline:
            data = connection.read(4096)
            if not data:
                continue
            output.write(data)
            output.flush()
            pending += data
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                text = line.decode('utf-8', errors='replace').rstrip('\r')
                print(text, flush=True)
                if 'USB_ENUMERATED' in text or 'USB_SERIAL_' in text or 'WAITING_USB_DEVICE' in text:
                    summary['usb_events'].append(text)
                try:
                    event = json.loads(text)
                except (ValueError, TypeError):
                    continue
                kind = event.get('event')
                if kind in ('device_info', 'health'):
                    summary[kind] = event
                elif kind == 'scan_stats':
                    summary['last_scan_stats'] = event
                elif kind == 'point':
                    summary['point_samples'].append(event)
finally:
    if connection.is_open:
        connection.close()
    summary_path = root / 'logs' / f'summary_{stamp}.json'
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    print('Saved summary:', summary_path, flush=True)

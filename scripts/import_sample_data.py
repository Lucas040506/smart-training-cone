#!/usr/bin/env python3
"""Import explicitly published sample recordings/reports into a NEW local database."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'rplidar_live'))
from recordings import RecordingStore
from training import TrainingStore


def checked_path(entry):
    base = (ROOT / 'examples').resolve()
    path = (base / entry['path']).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise ValueError('示例路径无效')
    content = path.read_bytes()
    if len(content) != entry['bytes'] or hashlib.sha256(content).hexdigest() != entry['sha256']:
        raise ValueError(f'示例文件校验失败：{entry["path"]}')
    return path


def import_samples(destination):
    destination = Path(destination).resolve()
    target = destination / 'recordings.sqlite3'
    if target.exists() or Path(str(target) + '-wal').exists():
        raise ValueError('目标已存在数据库，拒绝覆盖。请指定新的 --destination。')
    manifest = json.loads((ROOT / 'examples' / 'manifest.json').read_text())
    if manifest.get('schema_version') != 1:
        raise ValueError('示例清单版本不支持')
    destination.mkdir(parents=True, exist_ok=True)
    # Prepare and validate a complete database before publishing it at the destination.
    with tempfile.TemporaryDirectory(prefix='.sample-import-', dir=destination) as temporary:
        store = RecordingStore(temporary)
        try:
            TrainingStore(store)
            with store.db:
                for item in manifest['recordings']:
                    path = checked_path(item)
                    with path.open() as source:
                        metadata = json.loads(next(source))
                        if metadata.get('type') != 'recording' or metadata['id'] != item['id']:
                            raise ValueError('录制元数据不匹配')
                        identifier = metadata['id']
                        fields = ('id','started_at_ms','ended_at_ms','status','stop_reason','port','baudrate','label',
                                  'frame_count','point_count','first_frame_at_ms','last_frame_at_ms')
                        values = [metadata.get(key) for key in fields]
                        store.db.execute('INSERT INTO recordings ('+','.join(fields)+',device_json,mode_json) VALUES ('+','.join('?' for _ in range(len(fields)+2))+')',
                                         [*values,json.dumps(metadata.get('device')),json.dumps(metadata.get('mode'))])
                        frames, points = 0, 0
                        for line in source:
                            event = json.loads(line)
                            frame = event.get('frame', {})
                            if event.get('type') != 'saved_frame' or event.get('index') != frames:
                                raise ValueError('录制帧顺序无效')
                            if not isinstance(frame.get('received_at_ms'), int) or not isinstance(frame.get('points'), list):
                                raise ValueError('原始帧格式无效')
                            store.db.execute('INSERT INTO frames VALUES (?,?,?,?)',
                                             (identifier, frames, frame['received_at_ms'], json.dumps(frame,ensure_ascii=False,allow_nan=False,separators=(',',':'))))
                            frames += 1
                            points += len(frame['points'])
                        if frames != item['frame_count'] or points != item['point_count']:
                            raise ValueError('帧数或点数与清单不一致')
                for item in manifest['reports']:
                    report = json.loads(checked_path(item).read_text())
                    if report['id'] != item['id']:
                        raise ValueError('评分标识不一致')
                    store.db.execute('INSERT INTO training_reports (id,saved_at_ms,recording_id,report_json) VALUES (?,?,?,?)',
                                     (report['id'],report['saved_at_ms'],report['source'].get('recording_id'),json.dumps(report,ensure_ascii=False,allow_nan=False)))
            count = store.db.execute('SELECT COUNT(*) FROM frames').fetchone()[0]
        finally:
            store.close()
        # The scratch folder is on the destination filesystem; link is atomic and refuses overwrite.
        os.link(Path(temporary) / 'recordings.sqlite3', target)
    return {'database':str(target),'recordings':len(manifest['recordings']),'frames':count,'reports':len(manifest['reports'])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--destination',type=Path,default=ROOT/'rplidar_live'/'recordings')
    args = parser.parse_args()
    try:
        print(json.dumps(import_samples(args.destination),ensure_ascii=False))
    except (ValueError,OSError,KeyError,json.JSONDecodeError) as exc:
        parser.exit(1,f'导入失败：{exc}\n')


if __name__ == '__main__':
    main()

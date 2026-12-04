"""Opt-in, durable scan recordings. No dependency outside the Python standard library."""

import fcntl
import json
import secrets
import sqlite3
import threading
import time
from datetime import date, datetime, time as day_time, timedelta
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

LOCAL_TIME = ZoneInfo("Asia/Shanghai")


def now_ms():
    return time.time_ns() // 1_000_000


def history_day_bounds(value):
    if not value:
        return None
    try:
        day = date.fromisoformat(value)
        next_day = day + timedelta(days=1)
    except (ValueError, OverflowError) as exc:
        raise ValueError("训练日期无效") from exc
    return tuple(int(datetime.combine(d, day_time.min, LOCAL_TIME).timestamp() * 1000) for d in (day, next_day))


class RecordingStore:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "recordings.sqlite3"
        self.lock = threading.RLock()
        self.active = None
        self.last = None
        self.lockfile = (self.directory / ".writer.lock").open("ab")
        try:
            fcntl.flock(self.lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.lockfile.close()
            raise RuntimeError("录制目录已由另一个服务使用，请指定不同的 --recordings-dir") from exc
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS recordings (
                id TEXT PRIMARY KEY, started_at_ms INTEGER NOT NULL, ended_at_ms INTEGER,
                status TEXT NOT NULL, stop_reason TEXT, port TEXT, baudrate INTEGER,
                device_json TEXT, mode_json TEXT, label TEXT NOT NULL DEFAULT '',
                frame_count INTEGER NOT NULL DEFAULT 0, point_count INTEGER NOT NULL DEFAULT 0,
                first_frame_at_ms INTEGER, last_frame_at_ms INTEGER
            );
            CREATE TABLE IF NOT EXISTS frames (
                recording_id TEXT NOT NULL REFERENCES recordings(id),
                frame_index INTEGER NOT NULL, received_at_ms INTEGER NOT NULL,
                frame_json TEXT NOT NULL, PRIMARY KEY (recording_id, frame_index)
            );
        """)
        # Only the lock owner can recover recordings interrupted by a process exit.
        with self.db:
            self.db.execute("""UPDATE recordings SET status='interrupted',
                ended_at_ms=COALESCE(last_frame_at_ms, started_at_ms),
                stop_reason='服务意外退出，已恢复已保存的帧' WHERE status='recording'""")
        row = self.db.execute("SELECT * FROM recordings ORDER BY started_at_ms DESC LIMIT 1").fetchone()
        if row:
            self.last = self._metadata(row)

    def _metadata(self, row):
        if row is None:
            raise KeyError("未找到这段录制")
        value = dict(row)
        value["device"] = json.loads(value.pop("device_json") or "null")
        value["mode"] = json.loads(value.pop("mode_json") or "null")
        value["started_at"] = datetime.fromtimestamp(value["started_at_ms"] / 1000, LOCAL_TIME).isoformat(timespec="milliseconds")
        end = value["ended_at_ms"] or now_ms()
        value["duration_ms"] = max(0, end - value["started_at_ms"])
        span = (value["last_frame_at_ms"] or 0) - (value["first_frame_at_ms"] or 0)
        value["average_hz"] = round((value["frame_count"] - 1) * 1000 / span, 2) if span > 0 else None
        if value["status"] == "recording" and (not self.active or self.active["id"] != value["id"]):
            value["status"] = "interrupted"
            value["stop_reason"] = "写入中断，已提交的帧仍然保留"
        return value

    def snapshot(self):
        with self.lock:
            return {"active": bool(self.active), "session": dict(self.active) if self.active else None,
                    "last": dict(self.last) if self.last else None}

    def start(self, port, baudrate, device=None, mode=None, label=""):
        with self.lock:
            if self.active:
                return dict(self.active)
            timestamp = now_ms()
            prefix = datetime.fromtimestamp(timestamp / 1000, LOCAL_TIME).strftime("%Y%m%d_%H%M%S_%f")[:-3]
            identifier = prefix + "_" + secrets.token_hex(3)
            with self.db:
                self.db.execute("""INSERT INTO recordings
                    (id,started_at_ms,status,port,baudrate,device_json,mode_json,label)
                    VALUES (?,?, 'recording', ?,?,?,?,?)""",
                    (identifier, timestamp, port, baudrate, json.dumps(device), json.dumps(mode), label))
            self.active = {"id": identifier}
            self.active = self._metadata(self.db.execute("SELECT * FROM recordings WHERE id=?", (identifier,)).fetchone())
            return dict(self.active)

    def append(self, frame):
        with self.lock:
            if not self.active:
                return
            identifier = self.active["id"]
            index = self.active["frame_count"]
            received = frame["received_at_ms"]
            encoded = json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            points = len(frame["points"])
            # Frame contents and counters commit together before the UI is notified.
            with self.db:
                self.db.execute("INSERT INTO frames VALUES (?,?,?,?)", (identifier, index, received, encoded))
                self.db.execute("""UPDATE recordings SET frame_count=frame_count+1,
                    point_count=point_count+?,first_frame_at_ms=COALESCE(first_frame_at_ms,?),
                    last_frame_at_ms=? WHERE id=?""", (points, received, received, identifier))
            self.active.update(frame_count=index + 1, point_count=self.active["point_count"] + points,
                               first_frame_at_ms=self.active["first_frame_at_ms"] or received,
                               last_frame_at_ms=received)

    def finish(self, reason="手动结束录制", interrupted=False):
        with self.lock:
            if not self.active:
                return None
            session = dict(self.active)
            self.active = None
            session.update(ended_at_ms=now_ms(), status="interrupted" if interrupted else "complete", stop_reason=reason)
            self.last = session
            with self.db:
                self.db.execute("UPDATE recordings SET ended_at_ms=?,status=?,stop_reason=? WHERE id=?",
                                (session["ended_at_ms"], session["status"], reason, session["id"]))
            self.last = self.get(session["id"])
            return dict(self.last)

    def list(self, limit=20, offset=0, *, day_bounds=None, athlete_name=""):
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("无效的分页范围")
        clauses, values = [], []
        if day_bounds:
            clauses.append("r.started_at_ms >= ? AND r.started_at_ms < ?")
            values.extend(day_bounds)
        if athlete_name:
            clauses.append("""EXISTS (SELECT 1 FROM training_reports t LEFT JOIN athletes a ON a.id=t.athlete_id
                            WHERE t.recording_id=r.id AND
                            instr(lower(COALESCE(a.name, json_extract(t.report_json, '$.athlete.name'), '')), lower(?)) > 0)""")
            values.append(athlete_name)
        source = " FROM recordings r" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        with self.lock:
            rows = self.db.execute("SELECT r.*" + source + " ORDER BY r.started_at_ms DESC,r.id DESC LIMIT ? OFFSET ?",
                                   (*values, limit, offset)).fetchall()
            total = self.db.execute("SELECT COUNT(*)" + source, values).fetchone()[0]
            return {"items": [self._metadata(row) for row in rows], "total": total, "offset": offset, "limit": limit}

    def get(self, identifier):
        with self.lock:
            return self._metadata(self.db.execute("SELECT * FROM recordings WHERE id=?", (identifier,)).fetchone())

    def frame(self, identifier, index):
        if index < 0:
            raise KeyError("帧序号超出范围")
        with self.lock:
            metadata = self.get(identifier)
            row = self.db.execute("SELECT frame_json FROM frames WHERE recording_id=? AND frame_index=?",
                                  (identifier, index)).fetchone()
            if row is None:
                raise KeyError("帧序号超出范围")
            return {"recording": metadata, "index": index, "frame": json.loads(row[0])}

    def export(self, identifier):
        # A separate read snapshot lets large downloads coexist with live recording.
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            with self.lock:
                metadata = self._metadata(connection.execute("SELECT * FROM recordings WHERE id=?", (identifier,)).fetchone())
            yield json.dumps({"type": "recording", **metadata}, ensure_ascii=False) + "\n"
            cursor = connection.execute("SELECT frame_index,frame_json FROM frames WHERE recording_id=? ORDER BY frame_index",
                                        (identifier,))
            for row in cursor:
                yield '{"type":"saved_frame","index":' + str(row[0]) + ',"frame":' + row[1] + '}\n'

    def set_label(self, identifier, label):
        if not isinstance(label, str) or len(label.strip()) > 80:
            raise ValueError("录制名称最多 80 个字符")
        with self.lock:
            self.get(identifier)
            with self.db:
                self.db.execute("UPDATE recordings SET label=? WHERE id=?", (label.strip(), identifier))
            if self.active and self.active["id"] == identifier:
                self.active["label"] = label.strip()
            return self.get(identifier)

    def delete(self, identifier):
        """Remove a finished recording and its frames. Callers detach dependent rows first."""
        with self.lock:
            metadata = self.get(identifier)
            if self.active and self.active["id"] == identifier:
                raise ValueError("正在录制的片段不能删除，请先结束录制")
            with self.db:
                self.db.execute("DELETE FROM frames WHERE recording_id=?", (identifier,))
                self.db.execute("DELETE FROM recordings WHERE id=?", (identifier,))
            if self.last and self.last["id"] == identifier:
                row = self.db.execute("SELECT * FROM recordings ORDER BY started_at_ms DESC LIMIT 1").fetchone()
                self.last = self._metadata(row) if row else None
            return {"deleted": identifier, "frame_count": metadata["frame_count"]}

    def close(self):
        with self.lock:
            try:
                self.finish("服务退出，自动保存")
            finally:
                self.db.close()
                fcntl.flock(self.lockfile, fcntl.LOCK_UN)
                self.lockfile.close()

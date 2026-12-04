"""Ground-truth annotations on recordings, used only to evaluate and tune the algorithms."""
import json

from analysis import evaluation
from analysis.params import validate
from recordings import now_ms

KINDS = ("step",) + evaluation.BOUNDARY_KINDS


class AnnotationStore:
    def __init__(self, store):
        self.store = store
        with store.lock, store.db:
            store.db.execute("""CREATE TABLE IF NOT EXISTS annotations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, recording_id TEXT NOT NULL REFERENCES recordings(id),
                kind TEXT NOT NULL, frame_index INTEGER NOT NULL, time_ms INTEGER NOT NULL,
                x REAL, y REAL, note TEXT NOT NULL DEFAULT '', created_at_ms INTEGER NOT NULL)""")

    def list(self, recording_id):
        self.store.get(recording_id)
        with self.store.lock:
            rows = self.store.db.execute("SELECT * FROM annotations WHERE recording_id=? ORDER BY time_ms, id",
                                         (recording_id,)).fetchall()
        return [dict(row) for row in rows]

    def add(self, recording_id, payload):
        kind = payload.get("kind")
        if kind not in KINDS:
            raise ValueError("标注类型无效")
        index = payload.get("frame_index")
        if isinstance(index, bool) or not isinstance(index, int):
            raise ValueError("帧位置无效")
        frame = self.store.frame(recording_id, index)["frame"]
        x, y = payload.get("x"), payload.get("y")
        if kind == "step":
            for value in (x, y):
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not -20 <= value <= 20:
                    raise ValueError("落脚标注需要点云上的位置")
        else:
            x = y = None
        note = payload.get("note", "")
        if not isinstance(note, str) or len(note) > 200:
            raise ValueError("备注过长")
        with self.store.lock, self.store.db:
            cursor = self.store.db.execute(
                "INSERT INTO annotations (recording_id,kind,frame_index,time_ms,x,y,note,created_at_ms) VALUES (?,?,?,?,?,?,?,?)",
                (recording_id, kind, index, frame["received_at_ms"], x, y, note, now_ms()))
            identifier = cursor.lastrowid
        return dict(self.store.db.execute("SELECT * FROM annotations WHERE id=?", (identifier,)).fetchone())

    def delete(self, identifier):
        with self.store.lock, self.store.db:
            if not self.store.db.execute("DELETE FROM annotations WHERE id=?", (identifier,)).rowcount:
                raise KeyError("标注不存在")
        return {"deleted": identifier}

    def delete_recording(self, recording_id):
        with self.store.lock, self.store.db:
            self.store.db.execute("DELETE FROM annotations WHERE recording_id=?", (recording_id,))

    def evaluate(self, recording_id, params=None, step_tolerance_ms=300):
        checked = validate(params)
        truth = self.list(recording_id)
        if not truth:
            raise ValueError("这段录制还没有标注，请先标注真实落脚或分圈时刻")
        def frames():
            for line in self.store.export(recording_id):
                if line.startswith('{"type":"saved_frame"'):
                    event = json.loads(line)
                    yield event["index"], event["frame"]
        detected = evaluation.run(frames(), checked)
        result = evaluation.compare(truth, detected, step_tolerance_ms)
        result["params"] = checked
        return result

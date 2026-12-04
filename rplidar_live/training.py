"""Training reports, trainee profiles, analysis parameters and session persistence.

Reports are immutable apart from explicit coach corrections, which keep the original
automatic result (`auto_rounds`) and a log of every change. Everything lives in the
same SQLite file as the raw recordings, in separate tables.
"""
import csv
import io
import json
import secrets
from datetime import datetime

from analysis import params as analysis_params
from analysis.scoring import STAMP_NAMES, STATUSES, evaluate_feet, summarize
from recordings import LOCAL_TIME, now_ms

TRAINING_TIME = """COALESCE(CASE WHEN json_extract(t.report_json, '$.source.kind') = 'recording'
                                THEN COALESCE(r.started_at_ms, json_extract(t.report_json, '$.rounds[0].start.time_ms')) END,
                            json_extract(t.report_json, '$.created_at_ms'), t.saved_at_ms)"""


def integer(value, name, minimum=0, maximum=2**53 - 1):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{name}无效")
    return value


def training_config(value):
    if not isinstance(value, dict):
        raise ValueError("训练配置无效")
    groups = integer(value.get("groups"), "训练组数", 1, 100)
    target = value.get("target_seconds")
    if isinstance(target, bool) or not isinstance(target, (int, float)) or not .1 <= target <= 3600:
        raise ValueError("目标时间应为 0.1–3600 秒")
    mode = value.get("mode", "custom")
    if mode not in ("default", "custom") or (mode == "default" and (groups != 3 or target != 30)):
        raise ValueError("配置模式无效")
    return {"mode": mode, "groups": groups, "target_seconds": float(target) if not float(target).is_integer() else int(target)}


def clean_text(value, name, limit):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{name}过长或无效")
    return value.strip()


class TrainingStore:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        with store.lock, store.db:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS training_reports (
                    id TEXT PRIMARY KEY, saved_at_ms INTEGER NOT NULL,
                    recording_id TEXT REFERENCES recordings(id), report_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS athletes (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, note TEXT NOT NULL DEFAULT '',
                    created_at_ms INTEGER NOT NULL, archived INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS training_sessions (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,
                    updated_at_ms INTEGER NOT NULL, state_json TEXT NOT NULL
                );
            """)
            columns = {row[1] for row in store.db.execute("PRAGMA table_info(training_reports)")}
            if "athlete_id" not in columns:
                store.db.execute("ALTER TABLE training_reports ADD COLUMN athlete_id TEXT")

    # ----- analysis parameters ------------------------------------------------
    def params(self):
        with self.store.lock:
            row = self.db.execute("SELECT value_json FROM app_settings WHERE key='analysis_params'").fetchone()
        saved = json.loads(row[0]) if row else {}
        # Keys from an older version are dropped instead of blocking start-up.
        known = {k: v for k, v in saved.items() if k in analysis_params.DEFAULTS}
        try:
            return analysis_params.validate(known)
        except ValueError:
            return analysis_params.validate()

    def set_params(self, values):
        checked = analysis_params.validate(values)
        with self.store.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO app_settings VALUES ('analysis_params', ?)", (json.dumps(checked),))
        return checked

    # ----- trainees -----------------------------------------------------------
    def athletes(self, include_archived=False):
        with self.store.lock:
            rows = self.db.execute("""SELECT a.*, (SELECT COUNT(*) FROM training_reports r WHERE r.athlete_id=a.id) AS reports
                                      FROM athletes a""" + ("" if include_archived else " WHERE archived=0") +
                                   " ORDER BY archived, name").fetchall()
        return [{**dict(row), "archived": bool(row["archived"])} for row in rows]

    def athlete(self, identifier):
        with self.store.lock:
            row = self.db.execute("SELECT * FROM athletes WHERE id=?", (identifier,)).fetchone()
        if not row:
            raise KeyError("未找到该训练者")
        return {**dict(row), "archived": bool(row["archived"])}

    def create_athlete(self, name, note=""):
        name = clean_text(name, "姓名", 40)
        if not name:
            raise ValueError("请填写训练者姓名")
        identifier = "athlete_" + secrets.token_hex(8)
        with self.store.lock, self.db:
            if self.db.execute("SELECT 1 FROM athletes WHERE name=?", (name,)).fetchone():
                raise ValueError("已有同名训练者")
            self.db.execute("INSERT INTO athletes (id,name,note,created_at_ms) VALUES (?,?,?,?)",
                            (identifier, name, clean_text(note, "备注", 300), now_ms()))
        return self.athlete(identifier)

    def update_athlete(self, identifier, payload):
        current = self.athlete(identifier)
        name = clean_text(payload.get("name", current["name"]), "姓名", 40)
        if not name:
            raise ValueError("请填写训练者姓名")
        note = clean_text(payload.get("note", current["note"]), "备注", 300)
        archived = payload.get("archived", current["archived"])
        if not isinstance(archived, bool):
            raise ValueError("归档状态无效")
        with self.store.lock, self.db:
            if self.db.execute("SELECT 1 FROM athletes WHERE name=? AND id<>?", (name, identifier)).fetchone():
                raise ValueError("已有同名训练者")
            self.db.execute("UPDATE athletes SET name=?, note=?, archived=? WHERE id=?", (name, note, int(archived), identifier))
        return self.athlete(identifier)

    def delete_athlete(self, identifier):
        self.athlete(identifier)
        with self.store.lock, self.db:
            count = self.db.execute("SELECT COUNT(*) FROM training_reports WHERE athlete_id=?", (identifier,)).fetchone()[0]
            if count:
                raise ValueError(f"该训练者已有 {count} 份评分，不能删除；可以改为归档")
            self.db.execute("DELETE FROM athletes WHERE id=?", (identifier,))
        return {"deleted": identifier}

    def trend(self, identifier):
        athlete = self.athlete(identifier)
        with self.store.lock:
            rows = self.db.execute("SELECT report_json FROM training_reports WHERE athlete_id=? ORDER BY saved_at_ms",
                                   (identifier,)).fetchall()
        points = []
        for (text,) in rows:
            report = json.loads(text)
            feet = report.get("foot_metrics") or {}
            summary = report["summary"]
            points.append({"report_id": report["id"], "saved_at_ms": report["saved_at_ms"],
                           "average_score": summary["average_score"], "correctness": summary["correctness"],
                           "correct": summary["correct"], "planned": summary["planned"],
                           "best_seconds": min((r["total_seconds"] for r in report["rounds"] if r["status"] == "correct"), default=None),
                           "hit_score": (feet.get("hit") or {}).get("score"), "rhythm_score": (feet.get("rhythm") or {}).get("score"),
                           "target_seconds": report["config"]["target_seconds"], "corrected": bool(report.get("corrected"))})
        return {"athlete": athlete, "points": points}

    # ----- reports -------------------------------------------------------------
    def recent_reports(self, athlete_id, limit):
        with self.store.lock:
            self.athlete(athlete_id)
            rows = self.db.execute("""SELECT report_json FROM training_reports WHERE athlete_id=?
                                    ORDER BY saved_at_ms DESC,id DESC LIMIT ?""", (athlete_id, limit)).fetchall()
        return [json.loads(row[0]) for row in reversed(rows)]

    def insert_report(self, report):
        timestamp = now_ms()
        report = dict(report, saved_at_ms=timestamp,
                      saved_at=datetime.fromtimestamp(timestamp / 1000, LOCAL_TIME).isoformat(timespec="milliseconds"))
        athlete_id = (report.get("athlete") or {}).get("id")
        with self.store.lock, self.db:
            if self.db.execute("SELECT 1 FROM training_reports WHERE id=?", (report["id"],)).fetchone():
                return self.get(report["id"])
            recording_id = report["source"].get("recording_id")
            if recording_id and not self.db.execute("SELECT 1 FROM recordings WHERE id=?", (recording_id,)).fetchone():
                recording_id = None
            self.db.execute("INSERT INTO training_reports (id,saved_at_ms,recording_id,report_json,athlete_id) VALUES (?,?,?,?,?)",
                            (report["id"], timestamp, recording_id, json.dumps(report, ensure_ascii=False, allow_nan=False), athlete_id))
        return report

    def get(self, identifier):
        with self.store.lock:
            row = self.db.execute("SELECT report_json FROM training_reports WHERE id=?", (identifier,)).fetchone()
        if not row:
            raise KeyError("未找到训练评分记录")
        return json.loads(row[0])

    def _write(self, report):
        with self.store.lock, self.db:
            self.db.execute("UPDATE training_reports SET report_json=?, athlete_id=? WHERE id=?",
                            (json.dumps(report, ensure_ascii=False, allow_nan=False), (report.get("athlete") or {}).get("id"), report["id"]))

    @staticmethod
    def list_item(report):
        item = {key: report.get(key) for key in ("id", "saved_at_ms", "saved_at", "source", "config", "summary", "method", "athlete", "corrected")}
        feet = report.get("foot_metrics")
        if feet:
            item["foot_summary"] = {"status": feet["status"], "hit_score": (feet.get("hit") or {}).get("score"),
                                    "rhythm_score": (feet.get("rhythm") or {}).get("score")}
        return item

    @staticmethod
    def _history_query(recording_id, athlete_id, day_bounds, athlete_name):
        clauses, values = [], []
        if recording_id:
            clauses.append("t.recording_id=?")
            values.append(recording_id)
        if athlete_id:
            clauses.append("t.athlete_id=?")
            values.append(athlete_id)
        if day_bounds:
            clauses.append(f"{TRAINING_TIME} >= ? AND {TRAINING_TIME} < ?")
            values.extend(day_bounds)
        if athlete_name:
            clauses.append("instr(lower(COALESCE(a.name, json_extract(t.report_json, '$.athlete.name'), '')), lower(?)) > 0")
            values.append(athlete_name)
        source = " FROM training_reports t LEFT JOIN recordings r ON r.id=t.recording_id LEFT JOIN athletes a ON a.id=t.athlete_id"
        return source + (" WHERE " + " AND ".join(clauses) if clauses else ""), values

    def list(self, recording_id=None, limit=20, offset=0, athlete_id=None, *, day_bounds=None, athlete_name=""):
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("分页范围无效")
        source, values = self._history_query(recording_id, athlete_id, day_bounds, athlete_name)
        with self.store.lock:
            rows = self.db.execute(f"SELECT t.report_json, {TRAINING_TIME} AS training_at_ms, a.name" + source +
                                   " ORDER BY t.saved_at_ms DESC,t.id DESC LIMIT ? OFFSET ?", (*values, limit, offset)).fetchall()
            count = self.db.execute("SELECT COUNT(*)" + source, values).fetchone()[0]
        items = []
        for report, training_at_ms, name in rows:
            item = self.list_item(json.loads(report))
            item["training_at_ms"] = training_at_ms
            if name and item["athlete"]:
                item["athlete"]["name"] = name
            items.append(item)
        return {"items": items, "total": count, "offset": offset, "limit": limit}

    def delete(self, identifier):
        self.get(identifier)
        with self.store.lock, self.db:
            self.db.execute("DELETE FROM training_reports WHERE id=?", (identifier,))
        return {"deleted": identifier}

    def assign_athlete(self, identifier, athlete_id):
        report = self.get(identifier)
        report["athlete"] = None
        if athlete_id:
            athlete = self.athlete(athlete_id)
            report["athlete"] = {"id": athlete["id"], "name": athlete["name"]}
        self._write(report)
        return report

    def detach_recording(self, recording_id):
        """Keep reports when their recording is deleted; mark the source as gone."""
        with self.store.lock:
            rows = self.db.execute("SELECT report_json FROM training_reports WHERE recording_id=?", (recording_id,)).fetchall()
        for (text,) in rows:
            report = json.loads(text)
            report["source"]["recording_deleted"] = True
            self._write(report)
        with self.store.lock, self.db:
            self.db.execute("UPDATE training_reports SET recording_id=NULL WHERE recording_id=?", (recording_id,))

    def _stamp(self, value, report, name):
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError(f"{name}标记无效")
        recording_id = report["source"].get("recording_id") if not report["source"].get("recording_deleted") else None
        index = value.get("frame_index")
        if index is not None and recording_id:
            index = integer(index, "帧位置")
            frame = self.store.frame(recording_id, index)["frame"]
            return {"time_ms": frame["received_at_ms"], "frame_id": frame["id"], "frame_index": index}
        timestamp = integer(value.get("time_ms"), "标记时间")
        frame_id = value.get("frame_id")
        if frame_id is not None:
            frame_id = integer(frame_id, "帧号")
        return {"time_ms": timestamp, "frame_id": frame_id, "frame_index": None}

    def correct(self, identifier, payload):
        """Coach correction: replace rounds, re-score time and foot metrics, keep history."""
        report = self.get(identifier)
        if report.get("method") != "auto":
            raise ValueError("旧版人工分圈记录不支持修正")
        rows = payload.get("rounds") if isinstance(payload, dict) else None
        groups = report["config"]["groups"]
        if not isinstance(rows, list) or len(rows) > groups:
            raise ValueError(f"修正后的组数应为 0–{groups}")
        note = clean_text(payload.get("note"), "修正说明", 300)
        rounds, previous = [], 0
        for number, row in enumerate(rows, 1):
            if not isinstance(row, dict) or row.get("status") not in STATUSES:
                raise ValueError(f"第 {number} 组状态无效")
            stamps = {name: self._stamp(row.get(name), report, name) for name in STAMP_NAMES}
            for name in STAMP_NAMES:
                if stamps[name]:
                    if stamps[name]["time_ms"] < previous:
                        raise ValueError(f"第 {number} 组的标记必须按时间先后排列，且不早于上一组")
                    previous = stamps[name]["time_ms"]
            if not stamps["start"] or not stamps["end"]:
                raise ValueError(f"第 {number} 组缺少起止标记")
            if bool(stamps["clockwise_end"]) != bool(stamps["counterclockwise_start"]) and row["status"] == "correct":
                raise ValueError(f"第 {number} 组需要同时给出顺时针完成与逆时针开始")
            if row["status"] == "correct":
                if not all(stamps.values()):
                    raise ValueError(f"第 {number} 组判为正确时需要两圈的完整计时标记")
                if not (stamps["start"]["time_ms"] < stamps["clockwise_end"]["time_ms"] and
                        stamps["counterclockwise_start"]["time_ms"] < stamps["end"]["time_ms"]):
                    raise ValueError(f"第 {number} 组每一圈的耗时都应大于零")
            original = next((r for r in report["rounds"] if r["number"] == number), None)
            reason = clean_text(row.get("reason"), "备注", 300) or (original or {}).get("reason") or "教练修正"
            evidence = (original or {}).get("evidence", {"detector": "manual"})
            rounds.append({"number": number, "status": row["status"], "reason": reason, **stamps, "evidence": evidence})
        changed = []
        for row in rounds:
            original = next((r for r in report["rounds"] if r["number"] == row["number"]), None)
            if not original or original["status"] != row["status"] or any(
                    (original.get(n) or {}).get("time_ms") != (row.get(n) or {}).get("time_ms") for n in STAMP_NAMES):
                changed.append(row["number"])
                row["corrected"] = True
            elif original.get("corrected"):
                row["corrected"] = True
        if len(rounds) < len(report["rounds"]):
            changed.extend(r["number"] for r in report["rounds"][len(rounds):])
        if not changed and not note:
            raise ValueError("没有需要保存的修改")
        normalized, summary = summarize(rounds, report["config"])
        report.setdefault("auto_rounds", report["rounds"])
        report.setdefault("auto_summary", report["summary"])
        report["rounds"], report["summary"] = normalized, summary
        feet = report.get("foot_metrics")
        if feet and feet.get("raw_events") is not None:
            recomputed = evaluate_feet(feet["raw_events"], feet.get("raw_gaps", []), normalized, report["params"], feet["algorithm"])
            recomputed.update(raw_events=feet["raw_events"], raw_gaps=feet.get("raw_gaps", []))
            report["foot_metrics"] = recomputed
        report["corrected"] = True
        report.setdefault("corrections", []).append({"at_ms": now_ms(), "groups": sorted(set(changed)), "note": note})
        planned_done = len(normalized) == groups and not any(r["status"] == "unfinished" for r in normalized)
        report["finish_reason"] = "达到计划组数" if planned_done else report.get("finish_reason", "提前结束")
        self._write(report)
        return report

    def export(self, athlete_id=None, kind="csv", *, recording_id=None, day_bounds=None, athlete_name=""):
        source, values = self._history_query(recording_id, athlete_id, day_bounds, athlete_name)
        with self.store.lock:
            rows = self.db.execute("SELECT t.report_json" + source + " ORDER BY t.saved_at_ms", values).fetchall()
        reports = [json.loads(row[0]) for row in rows]
        if kind == "json":
            return json.dumps({"exported_at_ms": now_ms(), "reports": reports}, ensure_ascii=False, indent=1)
        text = io.StringIO()
        writer = csv.writer(text)
        writer.writerow(["report_id", "saved_at", "athlete", "method", "corrected", "source", "recording_id", "group",
                         "status", "reason", "clockwise_s", "turning_s", "counterclockwise_s", "total_s", "time_score",
                         "target_s", "report_average_score", "hit_rate_pct", "rhythm_score"])
        for report in reports:
            feet = report.get("foot_metrics") or {}
            base = [report["id"], report["saved_at"], (report.get("athlete") or {}).get("name", ""), report.get("method"),
                    int(bool(report.get("corrected"))), report["source"]["kind"], report["source"].get("recording_id") or ""]
            tail = [report["config"]["target_seconds"], report["summary"]["average_score"],
                    (feet.get("hit") or {}).get("score"), (feet.get("rhythm") or {}).get("score")]
            if not report["rounds"]:
                writer.writerow(base + [""] * 8 + tail)
            for row in report["rounds"]:
                writer.writerow(base + [row["number"], row["status"], row.get("reason", ""), row.get("clockwise_seconds"),
                                        row.get("turning_seconds"), row.get("counterclockwise_seconds"),
                                        row.get("total_seconds"), row.get("score")] + tail)
        return "﻿" + text.getvalue()

    # ----- in-progress session persistence ----------------------------------
    def save_session(self, identifier, kind, status, state):
        with self.store.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO training_sessions VALUES (?,?,?,?,?)",
                            (identifier, kind, status, now_ms(), json.dumps(state, ensure_ascii=False, allow_nan=False)))

    def drop_session(self, identifier):
        with self.store.lock, self.db:
            self.db.execute("DELETE FROM training_sessions WHERE id=?", (identifier,))

    def pending_sessions(self):
        with self.store.lock:
            rows = self.db.execute("SELECT id, kind, status, state_json FROM training_sessions").fetchall()
        return [{"id": row[0], "kind": row[1], "status": row[2], "state": json.loads(row[3])} for row in rows]

"""Validate and persist manually confirmed training reports, separate from raw scans."""
import json
import math
from datetime import datetime

from recordings import LOCAL_TIME, now_ms


def integer(value, name, minimum=0, maximum=2**53 - 1):
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"{name}无效")
    return value


def validate_report(payload, store):
    if not isinstance(payload, dict) or payload.get("version") != 1 or payload.get("method") != "manual" or payload.get("finished") is not True:
        raise ValueError("需要已结束的人工确认训练记录")
    config = payload.get("config", {})
    if not isinstance(config, dict):
        raise ValueError("训练配置无效")
    groups = integer(config.get("groups"), "训练组数", 1, 100)
    target = config.get("target_seconds")
    if isinstance(target, bool) or not isinstance(target, (int, float)) or not math.isfinite(target) or not .1 <= target <= 3600:
        raise ValueError("目标时间应为 0.1–3600 秒")
    mode = config.get("mode")
    if mode not in ("default", "custom") or (mode == "default" and (groups != 3 or target != 30)):
        raise ValueError("配置模式无效")
    source = payload.get("source", {})
    if not isinstance(source, dict) or source.get("kind") not in ("live", "recording"):
        raise ValueError("数据来源无效")
    recording_id = source.get("recording_id")
    if source["kind"] == "recording" and not recording_id:
        raise ValueError("缺少历史录制标识")
    if recording_id is not None and not isinstance(recording_id, str):
        raise ValueError("历史录制标识无效")
    recording = store.get(recording_id) if recording_id else None
    rows = payload.get("rounds")
    if not isinstance(rows, list) or not 0 <= len(rows) <= groups:
        raise ValueError("训练组记录无效")
    previous = 0
    normalized, scores = [], []
    for number, row in enumerate(rows, 1):
        if not isinstance(row, dict) or row.get("number") != number or row.get("status") not in ("correct", "incorrect", "unassessed", "unfinished"):
            raise ValueError("训练组状态无效")
        stamps = {}
        for name in ("start", "clockwise_end", "counterclockwise_start", "end"):
            event = row.get(name)
            if event is None:
                stamps[name] = None
                continue
            if not isinstance(event, dict):
                raise ValueError("帧标记无效")
            timestamp = integer(event.get("time_ms"), "帧时间")
            frame_id = integer(event.get("frame_id"), "帧号")
            index = event.get("frame_index")
            if source["kind"] == "recording":
                index = integer(index, "历史帧位置")
                actual = store.frame(recording_id, index)["frame"]
                if timestamp != actual["received_at_ms"] or frame_id != actual["id"]:
                    raise ValueError("标记与原始历史帧不一致")
            elif index is not None:
                raise ValueError("实时标记不应包含历史帧位置")
            if timestamp < previous:
                raise ValueError("分圈标记必须按原始时间先后排列")
            previous = timestamp
            stamps[name] = {"time_ms": timestamp, "frame_id": frame_id, "frame_index": index}
        if not stamps["start"] or not stamps["end"]:
            raise ValueError("缺少本组起止标记")
        if stamps["counterclockwise_start"] and not stamps["clockwise_end"]:
            raise ValueError("缺少顺时针完成标记")
        if stamps["clockwise_end"] and stamps["clockwise_end"]["time_ms"] <= stamps["start"]["time_ms"]:
            raise ValueError("顺时针耗时应大于零")
        if row["status"] == "correct":
            if not all(stamps.values()) or stamps["end"]["time_ms"] <= stamps["counterclockwise_start"]["time_ms"]:
                raise ValueError("正确完成的组需要两圈的完整计时标记")
        duration = (stamps["end"]["time_ms"] - stamps["start"]["time_ms"]) / 1000
        score = max(0, min(100, 100 - (duration - target) / target * 100)) if row["status"] == "correct" else None
        if score is not None:
            scores.append(score)
        def elapsed(first, last):
            return (stamps[last]["time_ms"] - stamps[first]["time_ms"]) / 1000 if stamps[first] and stamps[last] else None
        reason = row.get("reason", "")
        if not isinstance(reason, str) or len(reason) > 300:
            raise ValueError("训练备注过长")
        normalized.append({"number": number, "status": row["status"], "reason": reason, **stamps,
                           "total_seconds": duration, "clockwise_seconds": elapsed("start", "clockwise_end"),
                           "turning_seconds": elapsed("clockwise_end", "counterclockwise_start"),
                           "counterclockwise_seconds": elapsed("counterclockwise_start", "end"), "score": score})
    assessed = sum(row["status"] != "unassessed" for row in normalized)
    return {"version": 1, "method": "manual", "finished": True,
            "created_at_ms": integer(payload.get("created_at_ms"), "创建时间"),
            "config": {"mode": mode, "groups": groups, "target_seconds": target},
            "source": {"kind": source["kind"], "recording_id": recording_id, "label": recording["label"] if recording else ""},
            "finish_reason": "达到计划组数" if len(rows) == groups and not any(row["status"] == "unfinished" for row in rows) else "提前结束",
            "rounds": normalized,
            "summary": {"planned": groups, "attempted": len(rows), "correct": len(scores), "assessed": assessed,
                        "unassessed": len(rows) - assessed, "unstarted": groups - len(rows),
                        "average_score": sum(scores) / len(scores) if scores else None,
                        "correctness": len(scores) / assessed * 100 if assessed else None,
                        "coverage": assessed / len(rows) * 100 if rows else None,
                        "total_seconds": sum(row["total_seconds"] for row in normalized)}}


class TrainingReports:
    def __init__(self, store, foot_analyses=None):
        self.store = store
        self.foot_analyses = foot_analyses
        with store.lock, store.db:
            store.db.execute("""CREATE TABLE IF NOT EXISTS training_reports (
                id TEXT PRIMARY KEY, saved_at_ms INTEGER NOT NULL,
                recording_id TEXT REFERENCES recordings(id), report_json TEXT NOT NULL
            )""")

    def save(self, payload):
        with self.store.lock:
            report = validate_report(payload, self.store)
            timestamp = now_ms()
            # Retrying the same report after a lost response must not create duplicates.
            client_id = payload.get("client_id")
            if not isinstance(client_id, str) or not 10 <= len(client_id) <= 80 or not all(c.isalnum() or c in "_-" for c in client_id):
                raise ValueError("训练记录标识无效")
            existing = self.store.db.execute("SELECT report_json FROM training_reports WHERE id=?", (client_id,)).fetchone()
            if existing:
                prior = json.loads(existing[0])
                comparable = {key: value for key, value in prior.items() if key not in ("id", "saved_at_ms", "saved_at", "foot_metrics")}
                if comparable != report:
                    raise ValueError("该训练记录已保存，请为新训练使用新的标识")
                if payload.get("foot_analysis") != prior.get("foot_metrics", {}).get("reference"):
                    raise ValueError("不能修改已保存记录的脚步分析来源")
                return prior
            if payload.get("foot_analysis") is not None:
                if self.foot_analyses is None:
                    raise ValueError("脚步分析服务不可用")
                report["foot_metrics"] = self.foot_analyses.finalize(payload["foot_analysis"], report)
            report.update(id=client_id, saved_at_ms=timestamp, saved_at=datetime.fromtimestamp(timestamp / 1000, LOCAL_TIME).isoformat(timespec="milliseconds"))
            with self.store.db:
                self.store.db.execute("INSERT INTO training_reports VALUES (?,?,?,?)", (client_id, timestamp, report["source"]["recording_id"], json.dumps(report, ensure_ascii=False, allow_nan=False)))
            return report

    def get(self, identifier):
        with self.store.lock:
            row = self.store.db.execute("SELECT report_json FROM training_reports WHERE id=?", (identifier,)).fetchone()
            if not row:
                raise KeyError("未找到训练评分记录")
            return json.loads(row[0])

    def list(self, recording_id=None, limit=20, offset=0):
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("分页范围无效")
        with self.store.lock:
            where = " WHERE recording_id=?" if recording_id else ""
            values = (recording_id,) if recording_id else ()
            rows = self.store.db.execute("SELECT report_json FROM training_reports" + where + " ORDER BY saved_at_ms DESC,id DESC LIMIT ? OFFSET ?", (*values, limit, offset)).fetchall()
            count = self.store.db.execute("SELECT COUNT(*) FROM training_reports" + where, values).fetchone()[0]
            items = []
            for row in rows:
                report = json.loads(row[0])
                item = {key: report[key] for key in ("id", "saved_at_ms", "saved_at", "source", "config", "summary", "method")}
                if "foot_metrics" in report:
                    feet = report["foot_metrics"]
                    item["foot_summary"] = {"status": feet["status"], "hit_score": feet.get("hit", {}).get("score"),
                                            "rhythm_score": feet.get("rhythm", {}).get("score")}
                items.append(item)
            return {"items": items, "total": count, "offset": offset, "limit": limit}

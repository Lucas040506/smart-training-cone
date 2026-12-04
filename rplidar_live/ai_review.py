"""Generate coach-facing summaries from de-identified training metrics."""

import json
import os
import ssl
import threading
from collections import Counter, OrderedDict
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from recordings import now_ms

REPORT_LIMIT = 6
ENDPOINT = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-flash"
KEY_FILE = Path.home() / ".config" / "smart-training-disk" / "deepseek.key"
SECTIONS = ("findings", "limitations", "next_steps")
PROMPT = """你是 Smart Training Disk 的教练助手。输入是某一位训练者最近几份报告的去标识化 JSON，按旧到新排列。
根据数据写面向教练的简体中文点评，只输出如下结构的 JSON：
{"findings":[{"text":"表现与具体数值","reports":[1]}],"limitations":[{"text":"数据限制","reports":[1]}],"next_steps":[{"text":"下一次训练的具体做法","reports":[1]}]}
每栏写一到三条，每条不超过 160 字，reports 必须引用输入中存在的报告序号；每条至少引用一份。
目标秒数、计划组数、环带范围或评分算法不同的报告需要说明差异，避免直接比较分数或命中率。只在可比且有足够样本时描述变化。
null 表示无可用数据；命中率要结合有效换步数量，节奏要结合有效间隔和可评分方向数量。失败组和未评估组不得当成零分，不能把跟踪丢失归因于训练者，也不要推断伤病、疲劳或未被测量的能力。只使用提供的数据，不虚构数值。"""


class ReviewError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def training_metrics(report, number):
    summary = report["summary"]
    feet = report.get("foot_metrics") or {}
    hit, rhythm, ring = (feet.get(key) or {} for key in ("hit", "rhythm", "config"))
    rounds = report["rounds"]
    statuses = Counter(row["status"] for row in rounds)
    return {
        "report": number,
        "method": "auto" if report.get("method") == "auto" else "manual",
        "corrected": bool(report.get("corrected")),
        "groups_planned": summary["planned"], "groups_attempted": summary["attempted"],
        "groups_correct": summary["correct"], "groups_unassessed": summary["unassessed"],
        "groups_incorrect": statuses["incorrect"], "groups_unfinished": statuses["unfinished"],
        "groups_marked_missed_lap": sum(row["status"] == "incorrect" and "漏圈" in (row.get("reason") or "") for row in rounds),
        "recorded_frame_gaps": (sum(gap.get("reason") == "采集帧时间中断" for gap in feet["raw_gaps"])
                                if "raw_gaps" in feet else None),
        "target_seconds": report["config"]["target_seconds"],
        "correct_group_seconds": [row["total_seconds"] for row in rounds
                                  if row["status"] == "correct" and row.get("total_seconds") is not None],
        "average_time_score": summary["average_score"], "movement_correctness_pct": summary["correctness"],
        "assessment_coverage_pct": summary.get("coverage"),
        "ring_inner_m": ring.get("inner_m"), "ring_outer_m": ring.get("outer_m"),
        "hit_rate_pct": hit.get("score"), "hits": hit.get("hit"), "valid_steps": hit.get("valid"),
        "unknown_steps": hit.get("unknown"), "rhythm_score": rhythm.get("score"),
        "valid_intervals": rhythm.get("valid"), "rhythm_scored_directions": rhythm.get("scored_segments"),
        "rhythm_tolerance_pct": ring.get("tolerance_pct"),
        "rhythm_min_intervals_per_direction": ring.get("min_intervals"),
    }


def request_review(api_key, metrics):
    payload = {
        "model": MODEL, "thinking": {"type": "disabled"}, "max_tokens": 1600,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": PROMPT},
                     {"role": "user", "content": json.dumps(metrics, ensure_ascii=False, allow_nan=False)}],
    }
    request = Request(ENDPOINT, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        context = ssl.create_default_context()
        system_certificates = Path("/etc/ssl/cert.pem")
        if not context.get_ca_certs() and system_certificates.is_file():
            context.load_verify_locations(cafile=str(system_certificates))
        with urlopen(request, timeout=40, context=context) as response:
            choice = json.loads(response.read(262144))["choices"][0]
    except HTTPError as exc:
        messages = {
            401: "DeepSeek 拒绝了 API 密钥，请检查账户配置。",
            402: "DeepSeek 账户余额不足，暂时无法生成分析。",
            403: "DeepSeek 拒绝了此请求，请检查账户权限。",
            429: "DeepSeek 请求过多，请稍后重试。",
        }
        raise ReviewError(502, messages.get(exc.code, f"DeepSeek 请求失败（HTTP {exc.code}），请稍后重试。")) from None
    except OSError:
        raise ReviewError(502, "无法连接 DeepSeek 或请求超时，请稍后重试。") from None
    except (KeyError, IndexError, TypeError, ValueError):
        raise ReviewError(502, "DeepSeek 返回了无法读取的响应，请重试。") from None

    try:
        if choice.get("finish_reason") != "stop":
            raise ValueError
        document = json.loads(choice["message"]["content"])
        review = {}
        for section in SECTIONS:
            entries = document[section]
            if not isinstance(entries, list) or not 1 <= len(entries) <= 3:
                raise ValueError
            review[section] = []
            for entry in entries:
                text, references = entry["text"], entry["reports"]
                if not isinstance(text, str) or not 0 < len(text.strip()) <= 300:
                    raise ValueError
                if not isinstance(references, list) or not references or any(
                    type(number) is not int or not 1 <= number <= len(metrics) for number in references
                ):
                    raise ValueError
                review[section].append({"text": text.strip(), "reports": list(dict.fromkeys(references))})
        return review
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ReviewError(502, "DeepSeek 返回的分析或报告引用不完整，请重试。") from None


class AIReview:
    def __init__(self, reports):
        self.reports = reports
        self.cache = OrderedDict()
        self.pending = set()
        self.lock = threading.Lock()

    def generate(self, athlete_id):
        reports = self.reports.recent_reports(athlete_id, REPORT_LIMIT)
        if not reports:
            raise ReviewError(400, "该训练者还没有训练报告。")
        references = [{"id": report["id"], "saved_at_ms": report["saved_at_ms"]} for report in reports]
        metrics = [training_metrics(report, number) for number, report in enumerate(reports, start=1)]
        cache_key = json.dumps([athlete_id, references, metrics], sort_keys=True)
        with self.lock:
            if cache_key in self.cache:
                self.cache.move_to_end(cache_key)
                return {**self.cache[cache_key], "cached": True}
            if cache_key in self.pending:
                raise ReviewError(409, "此训练者的分析正在生成，请稍候。")
            self.pending.add(cache_key)
        try:
            key = os.getenv("DEEPSEEK_API_KEY", "").strip()
            if not key:
                try:
                    key = KEY_FILE.read_text(encoding="utf-8").strip()
                except OSError:
                    raise ReviewError(503, "本机尚未配置 DeepSeek API 密钥。") from None
            if not key:
                raise ReviewError(503, "本机尚未配置 DeepSeek API 密钥。")
            result = {"review": request_review(key, metrics), "reports": references, "generated_at_ms": now_ms()}
            with self.lock:
                self.cache[cache_key] = result
                if len(self.cache) > 32:
                    self.cache.popitem(last=False)
            return {**result, "cached": False}
        finally:
            with self.lock:
                self.pending.remove(cache_key)

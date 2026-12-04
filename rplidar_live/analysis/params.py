"""Every tunable threshold of the analysis pipeline, in one versioned schema.

The schema drives validation, the web parameter editor and the tuning script, so a
threshold never hides as a literal inside the algorithm modules.
"""
import math

VERSION = "auto-laps-v2"

# key, group, label, default, minimum, maximum, step, unit, help
_SCHEMA = [
    ("inner_m", "field", "目标内半径", .6, .15, 5.49, .01, "m", "候选落脚距雷达不小于此值才算命中"),
    ("outer_m", "field", "目标外半径", 1.0, .16, 5.5, .01, "m", "候选落脚距雷达不大于此值才算命中"),
    ("detect_m", "field", "检测半径", 2.5, .5, 6.0, .1, "m", "超出此半径的点不参与人体与脚步检测"),
    ("mount", "field", "雷达安装方向", "upright", None, None, None, "", "upright：正装（顶面朝上）；inverted：倒装。决定顺／逆时针的符号"),
    ("bg_cell_m", "background", "背景格子边长", .08, .03, .3, .01, "m", "背景占用统计的空间分辨率"),
    ("bg_match_m", "background", "背景匹配距离", .10, .03, .3, .01, "m", "与背景代表点不超过此距离视为静态背景"),
    ("bg_warmup_s", "background", "背景预热时间", 2.0, .5, 30, .1, "s", "开始扫描后先学习这么久的背景才输出检测"),
    ("bg_learn_s", "background", "背景学习时间常数", 6.0, 1, 120, .5, "s", "持续出现的物体约经过此时间被视为背景；训练者附近不学习"),
    ("bg_forget_s", "background", "背景遗忘时间常数", 1.5, .2, 60, .1, "s", "激光穿过原背景位置后，约经过此时间不再视为背景"),
    ("bg_threshold", "background", "背景占用阈值", .5, .1, .95, .05, "", "格子占用概率达到此值才算背景"),
    ("cluster_link_m", "cluster", "聚类连接距离", .12, .03, .4, .01, "m", "相邻前景点距离不超过此值归为一簇"),
    ("cluster_min_points", "cluster", "最少点数", 2, 1, 20, 1, "点", "少于此点数的簇视为噪声；ESP32 链路点云较稀疏"),
    ("cluster_min_extent_m", "cluster", "脚部最小尺寸", .02, 0, .3, .005, "m", "簇直径小于此值不当作脚部候选"),
    ("cluster_max_extent_m", "cluster", "脚部最大尺寸", .42, .1, 1.0, .01, "m", "簇直径大于此值视为模糊轮廓（如双脚合并）"),
    ("person_link_m", "person", "同一人簇间距", .8, .1, 1.5, .01, "m", "簇中心相距不超过此值时合为同一训练者"),
    ("person_gate_m", "person", "人体跟踪门限", .6, .1, 2.0, .05, "m", "相邻帧人体中心允许的基础位移"),
    ("person_lost_ms", "person", "人体丢失时限", 1000, 100, 5000, 50, "ms", "超过此时长未见即重新选择训练者"),
    ("person_min_r_m", "person", "离雷达最近距离", .2, .15, 1.0, .01, "m", "距离雷达更近的簇不当作训练者"),
    ("track_gate_m", "feet", "脚部关联门限", .5, .1, 1.5, .01, "m", "相邻帧同一脚轨迹允许的最大位移"),
    ("track_lost_ms", "feet", "脚部轨迹中断", 500, 100, 3000, 50, "ms", "超过此时长未见即中断轨迹"),
    ("reacquire_m", "feet", "遮挡后重新关联距离", 1.0, .2, 2.0, .05, "m", "只剩一只脚未匹配时，允许的最大跳变距离（如摆动脚穿过另一脚的激光阴影）"),
    ("assoc_margin_m", "feet", "关联歧义裕量", .035, 0, .3, .005, "m", "两种关联代价差小于此值视为不确定"),
    ("step_move_m", "feet", "换步移动阈值", .08, .02, .5, .01, "m", "相对上次稳定位置移动至少此距离才进入移动状态"),
    ("step_still_mps", "feet", "稳定速度上限", .25, .05, 2, .01, "m/s", "低于此速度视为脚部相对稳定"),
    ("step_still_frames", "feet", "稳定帧数", 2, 1, 10, 1, "帧", "连续稳定这么多帧才形成候选换步"),
    ("step_refractory_ms", "feet", "同脚最短间隔", 180, 0, 2000, 10, "ms", "同一轨迹两次换步的最短间隔"),
    ("lap_full_deg", "laps", "一圈角度", 360, 270, 450, 1, "°", "累计转过此角度记为完成一圈的时刻"),
    ("lap_min_deg", "laps", "一圈最小角度", 330, 180, 360, 1, "°", "停下或换向时至少转过此角度才算完整一圈"),
    ("lap_overrun_deg", "laps", "允许多转角度", 90, 10, 360, 1, "°", "顺时针多转超过此角度才换向，判为多跑"),
    ("reverse_deg", "laps", "换向确认角度", 45, 10, 180, 1, "°", "从极值点反向转过此角度才确认换向"),
    ("start_deg", "laps", "起跑确认角度", 20, 5, 90, 1, "°", "相对静止位置转过此角度才确认开始新的一组"),
    ("still_dps", "laps", "静止角速度", 12, 2, 180, 1, "°/s", "角速度低于此值视为静止"),
    ("still_ms", "laps", "静止确认时间", 600, 100, 5000, 50, "ms", "组间需静止或离场这么久，才允许开始下一组"),
    ("abandon_ms", "laps", "中途停止时限", 8000, 1000, 60000, 500, "ms", "组内静止超过此时长判为中途停止"),
    ("max_gap_ms", "laps", "最大可桥接中断", 3000, 200, 10000, 50, "ms", "组内训练者丢失或数据中断超过此时长，保留组次并等待重新起跑"),
    ("frame_gap_ms", "frames", "帧中断阈值", 500, 150, 5000, 10, "ms", "相邻原始帧间隔超过此值视为采集中断"),
    ("tolerance_pct", "rhythm", "节奏允许波动", 20.0, 5, 100, 1, "%", "间隔与参考间隔相差不超过此比例为稳定"),
    ("min_intervals", "rhythm", "节奏最少间隔数", 10, 2, 100, 1, "个", "每个方向至少这么多有效间隔才给节奏得分"),
]

SCHEMA = [dict(zip(("key", "group", "label", "default", "minimum", "maximum", "step", "unit", "help"), row)) for row in _SCHEMA]
DEFAULTS = {row["key"]: row["default"] for row in SCHEMA}
GROUPS = {"field": "场地与目标", "background": "自动背景", "cluster": "点云聚类", "person": "训练者跟踪",
          "feet": "脚步与换步", "laps": "自动分圈", "frames": "采集连续性", "rhythm": "节奏评分"}
CHOICES = {"mount": ("upright", "inverted")}
INTEGER = {"cluster_min_points", "step_still_frames", "min_intervals"}


def validate(value=None):
    """Return a complete, checked parameter dict; unknown keys are rejected."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("算法参数需要 JSON 对象")
    unknown = set(value) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"未知算法参数：{', '.join(sorted(unknown))}")
    result = {}
    for row in SCHEMA:
        key = row["key"]
        number = value.get(key, row["default"])
        if key in CHOICES:
            if number not in CHOICES[key]:
                raise ValueError(f"{row['label']}无效")
            result[key] = number
            continue
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number):
            raise ValueError(f"{row['label']}必须为有限数字")
        if not row["minimum"] <= number <= row["maximum"]:
            raise ValueError(f"{row['label']}应在 {row['minimum']}–{row['maximum']} {row['unit']} 之间")
        if key in INTEGER:
            if int(number) != number:
                raise ValueError(f"{row['label']}应为整数")
            number = int(number)
        result[key] = int(number) if key in INTEGER else float(number)
    if not result["inner_m"] < result["outer_m"]:
        raise ValueError("目标环带需满足内半径 < 外半径")
    if not result["outer_m"] + .3 <= result["detect_m"] + 1e-9:
        raise ValueError("检测半径需比目标外半径至少大 0.3 米")
    if not result["lap_min_deg"] <= result["lap_full_deg"]:
        raise ValueError("一圈最小角度不能大于一圈角度")
    if not result["start_deg"] < result["lap_min_deg"]:
        raise ValueError("起跑确认角度应小于一圈最小角度")
    return result


def describe():
    return {"version": VERSION, "groups": GROUPS, "schema": SCHEMA, "defaults": DEFAULTS, "choices": {k: list(v) for k, v in CHOICES.items()}}

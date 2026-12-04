/* Shared, DOM-free training helpers (config check, score formula, phase copy). */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.TrainingCore = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";
  const DEFAULTS = Object.freeze({ mode: "default", groups: 3, target_seconds: 30 });
  const VOICE_REST_SECONDS = 10;
  const STATUS = Object.freeze({ correct: "正确完成", incorrect: "顺序错误／漏圈", unfinished: "未完成", unassessed: "数据不足", unstarted: "未开始" });
  const PHASES = Object.freeze({
    waiting: ["等待站定", "请训练者在起点附近站稳约 1 秒；系统确认静止后才会识别起跑。"],
    retrying: ["等待重试本组", "请在起点附近重新站定，再从顺时针开始。本组重新计时。"],
    armed: ["准备起跑", "已就位。顺时针出发即自动开始计时。"],
    clockwise: ["顺时针一圈", "正在累计顺时针角度，回到起点即完成第一圈。"],
    turning: ["换向", "顺时针一圈已完成，换向期间继续计时。"],
    wrong_direction: ["逆时针出发", "检测到先逆时针移动，本组将被判为顺序错误。"],
    counterclockwise: ["逆时针一圈", "正在累计逆时针角度，回到换向点即完成本组。"],
    finished: ["训练结束", "正在生成最终评分…"],
  });
  function config(input) {
    const value = { mode: input.mode, groups: Number(input.groups), target_seconds: Number(input.target_seconds) };
    if (!["default", "custom"].includes(value.mode)) throw new Error("请选择默认或自定义配置");
    if (!Number.isInteger(value.groups) || value.groups < 1 || value.groups > 100) throw new Error("训练组数应为 1–100 的整数");
    if (!Number.isFinite(value.target_seconds) || value.target_seconds < 0.1 || value.target_seconds > 3600) throw new Error("目标时间应为 0.1–3600 秒");
    if (value.mode === "default" && (value.groups !== DEFAULTS.groups || value.target_seconds !== DEFAULTS.target_seconds)) throw new Error("默认配置为 3 组、每组 30 秒");
    return value;
  }
  function score(seconds, target) {
    if (!Number.isFinite(seconds) || seconds <= 0 || !Number.isFinite(target) || target <= 0) throw new Error("评分需要有效的耗时与目标时间");
    return Math.max(0, Math.min(100, 100 - (seconds - target) / target * 100));
  }
  function stepState(phase) {
    const order = ["clockwise", "turning", "counterclockwise", "done"];
    const current = phase === "wrong_direction" ? "clockwise" : phase;
    const index = order.indexOf(current);
    return order.map((name, i) => ({ name, current: i === index, done: index >= 0 && i < index }));
  }
  function formatSeconds(value) { return value === null || value === undefined ? "—" : `${value.toFixed(2)} s`; }

  function createVoiceCues({ groups, target_seconds }) {
    let completed = 0;
    let retries = 0;
    let spoken = new Set();
    const opening = `本次训练共 ${groups} 组。每组先顺时针跑一圈，再逆时针跑一圈。每组目标用时 ${target_seconds} 秒。第一组，开始训练。`;

    function update({ status, progress, rounds }) {
      const done = progress.rounds_done;
      if (done < completed) return [];
      if (status !== "running") {
        const last = rounds?.[groups - 1];
        if (status !== "finished" || done !== groups || completed === groups || !last || last.status === "unfinished") return [];
        completed = groups;
        return [last.status === "correct" ? "最后一组完成，训练结束。" : "最后一组结束，训练结束。"];
      }

      const cues = [];
      const group = done + 1;
      if (done > completed) {
        completed = done;
        retries = 0;
        spoken = new Set();
        const outcome = rounds?.[done - 1]?.status === "correct" ? "完成" : "结束";
        if (!progress.start) cues.push(`第 ${done} 组${outcome}，请休息 ${VOICE_REST_SECONDS} 秒。`);
      }
      if ((progress.retries ?? 0) > retries) {
        retries = progress.retries;
        spoken = new Set();
      }
      if ((group > 1 || retries > 0) && progress.start && !spoken.has("start")) {
        spoken.add("start");
        cues.push(`第 ${group} 组，开始。`);
      }

      const direction = { clockwise: "顺时针", turning: "顺时针", counterclockwise: "逆时针" }[progress.phase];
      if (progress.start && direction && progress.lap_deg >= 180 && !spoken.has(direction)) {
        spoken.add(direction);
        cues.push(`${direction}已过半圈。`);
      }
      return cues;
    }

    return { opening, update };
  }

  return { DEFAULTS, STATUS, PHASES, VOICE_REST_SECONDS, config, score, stepState, formatSeconds, createVoiceCues };
});

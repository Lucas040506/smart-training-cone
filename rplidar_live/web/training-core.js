/* Shared, DOM-free training state and scoring. Times are source-frame timestamps. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.TrainingCore = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";
  const DEFAULTS = Object.freeze({ mode: "default", groups: 3, target_seconds: 30 });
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
  function stamp(value) {
    if (!value || !Number.isSafeInteger(value.time_ms) || value.time_ms < 0 || !Number.isSafeInteger(value.frame_id) || value.frame_id < 0) throw new Error("需要有效的原始帧时间与帧号");
    if (value.frame_index !== null && (!Number.isInteger(value.frame_index) || value.frame_index < 0)) throw new Error("历史帧位置无效");
    return { time_ms: value.time_ms, frame_id: value.frame_id, frame_index: value.frame_index };
  }
  function create(configuration, source, createdAt = Date.now()) {
    return { version: 1, method: "manual", config: config(configuration), source: { ...source }, created_at_ms: createdAt, rounds: [], current: null, phase: "ready", finished: false, finish_reason: null };
  }
  function transition(session, action, input, reason = "") {
    if (session.finished) throw new Error("本次训练已结束");
    if (action === "finish") {
      if (session.current) {
        const end = input ? stamp(input) : session.current.start;
        if (end.time_ms < latestTime(session)) throw new Error("结束位置不能早于已有标记");
        session.rounds.push({ ...session.current, status: "unfinished", end, reason: "提前结束，未完成本组" });
        session.current = null;
      }
      session.finished = true;
      session.phase = "finished";
      session.finish_reason = "提前结束";
      return session;
    }
    const at = stamp(input);
    if (at.time_ms < latestTime(session)) throw new Error("当前帧早于已有标记，请向后定位或撤销上一步");
    if (action === "start") {
      if (session.phase !== "ready" || session.rounds.length >= session.config.groups) throw new Error("当前不能开始新的一组");
      session.current = { number: session.rounds.length + 1, start: at, clockwise_end: null, counterclockwise_start: null, end: null };
      session.phase = "clockwise";
    } else if (action === "clockwise_end") {
      if (session.phase !== "clockwise" || at.time_ms <= session.current.start.time_ms) throw new Error("请在顺时针一圈完成后的帧上确认");
      session.current.clockwise_end = at;
      session.phase = "turning";
    } else if (action === "counterclockwise_start") {
      if (session.phase !== "turning") throw new Error("请先确认顺时针完成");
      session.current.counterclockwise_start = at;
      session.phase = "counterclockwise";
    } else if (["correct", "incorrect", "unassessed"].includes(action)) {
      if (!session.current) throw new Error("请先开始本组");
      if (action === "correct" && (session.phase !== "counterclockwise" || at.time_ms <= session.current.counterclockwise_start.time_ms)) throw new Error("请在逆时针一圈完成后的帧上确认");
      session.rounds.push({ ...session.current, end: at, status: action, reason: reason || { correct: "人工确认顺时针一圈 → 逆时针一圈", incorrect: "人工确认顺序错误或漏圈", unassessed: "数据不足，未评估" }[action] });
      session.current = null;
      session.phase = "ready";
      if (session.rounds.length === session.config.groups) {
        session.finished = true;
        session.phase = "finished";
        session.finish_reason = "达到计划组数";
      }
    } else throw new Error("未知训练操作");
    return session;
  }
  function latestTime(session) {
    const round = session.current || session.rounds[session.rounds.length - 1];
    if (!round) return 0;
    return (round.end || round.counterclockwise_start || round.clockwise_end || round.start).time_ms;
  }
  function seconds(a, b) { return a && b ? (b.time_ms - a.time_ms) / 1000 : null; }
  function summarize(session) {
    const rounds = session.rounds.map((round) => {
      const total = seconds(round.start, round.end);
      return { ...round, total_seconds: total, clockwise_seconds: seconds(round.start, round.clockwise_end), turning_seconds: seconds(round.clockwise_end, round.counterclockwise_start), counterclockwise_seconds: seconds(round.counterclockwise_start, round.end), score: round.status === "correct" ? score(total, session.config.target_seconds) : null };
    });
    const correct = rounds.filter((round) => round.status === "correct");
    const assessed = rounds.filter((round) => round.status !== "unassessed");
    return { rounds, planned: session.config.groups, attempted: rounds.length, correct: correct.length, assessed: assessed.length, unassessed: rounds.length - assessed.length, unstarted: session.config.groups - rounds.length, average_score: correct.length ? correct.reduce((sum, round) => sum + round.score, 0) / correct.length : null, correctness: assessed.length ? correct.length / assessed.length * 100 : null, coverage: rounds.length ? assessed.length / rounds.length * 100 : null, total_seconds: rounds.reduce((sum, round) => sum + (round.total_seconds || 0), 0) };
  }
  return { DEFAULTS, config, score, create, transition, latestTime, summarize };
});

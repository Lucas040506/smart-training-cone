"use strict";

/* One-click automatic training: setup, live progress, report, corrections and history. */
(() => {
  const core = window.TrainingCore;
  const reportParam = new URLSearchParams(location.search).get("training_report");
  const sessionKey = `rplidar-training-session-v2:${playbackID || "live"}`;
  const directionName = { clockwise: "顺时针", counterclockwise: "逆时针" };
  const stampNames = ["start", "clockwise_end", "counterclockwise_start", "end"];
  const views = ["observe", "training", "history", "assessment"];
  const requestedView = location.hash.slice(1);
  let currentView = views.includes(requestedView) ? requestedView : (reportParam ? "history" : "observe");
  let params = null;
  let session = null;          // latest session snapshot (live: from SSE; replay: polled)
  let sessionID = readStorage(sessionKey, null);
  let shownReportFor = null;
  let displayedReport = null;
  let editRows = null;
  let historyItems = [];
  let historyGeneration = 0;
  let polling = false;
  let voiceSession = null;
  const speech = window.SpeechSynthesisUtterance ? window.speechSynthesis : null;
  const modelCache = new Map();

  function readStorage(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch (_) { return fallback; }
  }
  function writeStorage(key, value) {
    try { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* optional */ }
  }
  async function post(path, payload) {
    return historyJSON(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  }
  function feedback(message, id = "training-feedback") {
    $(id).textContent = message || "";
    $(id).hidden = !message;
  }
  function number(value, digits = 1) { return value === null || value === undefined ? "—" : value.toFixed(digits); }
  function percent(value) { return value === null || value === undefined ? "—" : `${value.toFixed(1)}%`; }

  // ----- view ------------------------------------------------------------------
  function setView(view, reportOpen = false) {
    currentView = view;
    const trainingView = view === "training";
    const archiveView = view === "history" || view === "assessment";
    document.body.classList.toggle("training-view", trainingView);
    document.body.classList.toggle("archive-view", archiveView);
    document.body.classList.toggle("report-view", reportOpen);
    document.body.classList.toggle("replay-correct", reportOpen && sameRecording(displayedReport));
    for (const name of views) {
      const tab = $(`view-${name}`);
      tab.classList.toggle("active", view === name);
      tab.setAttribute("aria-pressed", String(view === name));
    }
    $("training-panel").hidden = !trainingView || reportOpen;
    $("training-report").hidden = !reportOpen;
    $("report-back").hidden = !archiveView;
    $("report-back").textContent = view === "assessment" ? "← 返回训练评估" : "← 返回历史数据";
    $("history-view").hidden = view !== "history" || reportOpen;
    $("history-card").hidden = Boolean(playbackID);
    $("profiles-panel").hidden = view !== "assessment" || reportOpen;
    $("params-panel").hidden = reportOpen || !(trainingView || (view === "observe" && playbackID));
    $("annotate-panel").hidden = !playbackID || view !== "observe" || reportOpen;
    const url = new URL(location.href);
    url.hash = view === "observe" ? "" : view;
    if (reportOpen) url.searchParams.set("training_report", displayedReport.id);
    else url.searchParams.delete("training_report");
    history.replaceState(null, "", url);
    schedulePaint();
  }

  // ----- setup -----------------------------------------------------------------
  const ringInputs = { inner_m: "foot-inner", outer_m: "foot-outer", detect_m: "foot-detect", tolerance_pct: "foot-tolerance" };
  function ringValues() { return Object.fromEntries(Object.entries(ringInputs).map(([key, id]) => [key, Number($(id).value)])); }
  function ringChanged() {
    const value = ringValues();
    $("ring-summary").textContent = `${value.inner_m}–${value.outer_m} m · 检测 ${value.detect_m} m · 允许波动 ±${value.tolerance_pct}%`;
    if (!session || session.status !== "running") window.Overlay.setRing(value);
  }
  function applyParams(values) {
    params = values;
    for (const [key, id] of Object.entries(ringInputs)) $(id).value = values[key];
    ringChanged();
  }
  function configure() {
    const defaults = document.querySelector('input[name="training-mode"]:checked').value === "default";
    $("training-groups").disabled = defaults;
    $("training-target").disabled = defaults;
    if (defaults) { $("training-groups").value = core.DEFAULTS.groups; $("training-target").value = core.DEFAULTS.target_seconds; }
    feedback("");
  }
  function readiness() {
    if (playbackID) return snapshot.frame ? { ok: true } : { ok: false, message: "正在等待可用的历史帧。" };
    if (!serviceConnected || snapshot.status !== "scanning" || !snapshot.frame) return { ok: false, message: "请先开始扫描。训练开始后会自动录制原始点云（可取消勾选）。" };
    if (!snapshot.background?.ready) return { ok: false, message: "正在学习场地背景（约 2 秒），请保持雷达不动；此时训练者最好不在场内。" };
    return { ok: true };
  }
  function speak(text) {
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = "zh-CN";
    utterance.rate = 0.95;
    speech.speak(utterance);
  }
  function updateVoice(current) {
    if (!voiceSession || current?.id !== voiceSession.id) return;
    const cues = voiceSession.cues.update(current);
    if (current.status !== "running") {
      voiceSession = null;
      speech.cancel();
    }
    cues.forEach(speak);
  }
  async function begin() {
    try {
      const ready = readiness();
      if (!ready.ok) throw new Error(ready.message);
      const config = core.config({ mode: document.querySelector('input[name="training-mode"]:checked').value, groups: $("training-groups").value, target_seconds: $("training-target").value });
      const ring = ringValues();
      if (params && Object.entries(ring).some(([key, value]) => params[key] !== value)) {
        const saved = await post("/api/params", { values: { ...params, ...ring } });
        applyParams(saved.values);
        window.ParamsEditor?.load(saved);
      }
      $("training-begin").disabled = true;
      const payload = { config, athlete_id: $("training-athlete").value || null };
      const result = playbackID
        ? await post("/api/training-sessions", { ...payload, source: "recording", recording_id: playbackID, start_index: snapshot.recording_index || 0 })
        : await post("/api/training-sessions", { ...payload, source: "live", record: $("training-record").checked });
      sessionID = result.id; writeStorage(sessionKey, sessionID);
      session = result; shownReportFor = null; displayedReport = null; modelCache.clear();
      if (result.kind === "live" && speech && $("training-voice").checked) {
        speech.cancel();
        voiceSession = { id: result.id, cues: core.createVoiceCues(result.config) };
        speak(voiceSession.cues.opening);
      }
      feedback("");
      setView("training"); render(); poll();
    } catch (error) { feedback(error.message); }
    finally { render(); }
  }
  async function finish() {
    if (!session) return;
    try { session = await post(`/api/training-sessions/${session.id}/finish`, {}); updateVoice(session); render(); }
    catch (error) { feedback(error.message); }
  }

  // ----- live / processing state -------------------------------------------------
  function currentSession() {
    if (playbackID) return session;
    const live = snapshot.training;
    if (live && (live.id === sessionID || live.status === "running")) return live;
    return session && session.id === sessionID ? session : null;
  }
  function render() {
    const current = currentSession();
    if (current) session = current;
    updateVoice(current);
    const running = Boolean(current && ["running", "processing"].includes(current.status));
    $("training-setup").hidden = running;
    $("training-active").hidden = !running;
    $("training-panel").classList.toggle("is-active", running);
    const ready = readiness();
    $("training-begin").disabled = running || !ready.ok;
    $("training-begin").textContent = playbackID ? "自动分析本段录制" : "开始训练";
    $("training-record-row").hidden = Boolean(playbackID);
    $("training-source-hint").textContent = ready.ok
      ? (playbackID ? `从当前第 ${(snapshot.recording_index || 0) + 1} 帧开始识别（背景从第 1 帧学习），后台处理，不需要连接雷达。` : "点一次即可。训练者在起点站稳后出发，系统会自动识别每一组。")
      : ready.message;
    if (current?.status === "error") feedback(`分析失败：${current.error}`);
    if (current && current.status === "finished" && current.report_id && shownReportFor !== current.id && current.id === sessionID) {
      shownReportFor = current.id;
      writeStorage(sessionKey, null);
      if (currentView === "training") openReport(current.report_id);
      else if (currentView === "history") refreshHistory();
      else if (currentView === "assessment") window.Profiles.reload();
    }
    if (running) renderActive(current);
  }
  function renderActive(s) {
    const p = s.progress;
    window.Overlay.setRing({ inner_m: s.inner_m, outer_m: s.outer_m, detect_m: s.detect_m });
    const done = p.rounds_done;
    $("training-plan").textContent = `${s.config.groups} 组 · 目标 ${s.config.target_seconds} 秒 / 组${s.athlete ? " · " + s.athlete.name : ""}${s.source.recording_id && s.kind === "live" ? " · 正在自动录制" : ""}`;
    $("training-finish").textContent = s.kind === "recording" ? "停止分析并查看已识别的结果" : "提前结束并查看结果";
    $("training-progress-fill").style.width = `${done / s.config.groups * 100}%`;
    const groupNumber = Math.min(done + 1, s.config.groups);
    $("training-round-label").textContent = `第 ${groupNumber} / ${s.config.groups} 组 · 已结束 ${done} 组`;
    if (s.kind === "recording") {
      const share = s.total ? Math.min(100, s.processed / s.total * 100) : 0;
      $("training-phase").textContent = "正在分析录制";
      $("training-phase-help").textContent = `已处理 ${s.processed} / ${s.total || "—"} 帧（${share.toFixed(0)}%）。完成后自动打开评分。`;
    } else {
      const [title, help] = core.PHASES[p.phase] || ["—", ""];
      $("training-phase").textContent = title;
      $("training-phase-help").textContent = help;
    }
    $("training-clock").textContent = number(s.clock_seconds ?? 0);
    const latest = s.latest;
    $("training-clock-source").textContent = latest ? (latest.frame_index !== null && latest.frame_index !== undefined ? `原始第 ${latest.frame_index + 1} 帧` : "实时帧") : "等待数据";
    const lap = p.lap_deg ?? 0;
    $("lap-meter-fill").style.width = `${Math.min(100, lap / 3.6)}%`;
    $("lap-meter-label").textContent = p.lap_deg === undefined ? "等待起跑" : `${directionName[p.phase === "counterclockwise" ? "counterclockwise" : "clockwise"]}已转 ${lap.toFixed(0)}° / 360°`;
    document.querySelectorAll(".training-steps li").forEach((node, i) => {
      const state = core.stepState(p.phase)[i];
      node.classList.toggle("current", state.current);
      node.classList.toggle("done", state.done);
    });
    $("live-person").textContent = latest?.person ? `${latest.person.r.toFixed(2)} m` : (latest ? "未检测到" : "—");
    const preview = s.preview;
    $("foot-hit-live").textContent = percent(preview?.hit);
    $("foot-rhythm-live").textContent = preview?.rhythm === null || preview?.rhythm === undefined ? "—" : `${preview.rhythm.toFixed(1)} 分`;
    $("foot-count-live").textContent = preview ? `${preview.valid} / ${preview.unknown}` : "—";
    $("training-rounds").replaceChildren(...(s.rounds || []).map((round) => {
      const chip = document.createElement("span");
      chip.className = `training-round-chip ${round.status}`;
      chip.title = round.reason || "";
      chip.textContent = `第 ${round.number} 组 · ${round.score === null ? core.STATUS[round.status] : round.score.toFixed(1) + " 分"}${round.total_seconds ? " · " + round.total_seconds.toFixed(1) + " s" : ""}`;
      return chip;
    }));
    if (s.kind === "live" && snapshot.status !== "scanning") feedback("实时数据中断，正在等待设备重连…");
    else if (s.kind === "live" && p.retry_reason) feedback(`${p.retry_reason}。已保留第 ${groupNumber} 组，请重新起跑。`);
    else if (s.kind === "live" && latest && !latest.person && p.start) feedback("当前帧未检测到训练者，正在等待恢复…");
    else if (!$("training-feedback").textContent.startsWith("分析失败")) feedback("");
  }
  async function poll() {
    if (!playbackID || polling || !sessionID) return;
    polling = true;
    try {
      session = await historyJSON(`/api/training-sessions/${sessionID}`);
      if (session.status === "error") writeStorage(sessionKey, null);
    } catch (_) { writeStorage(sessionKey, null); sessionID = null; session = null; }
    finally { polling = false; render(); loadModel(); }
  }
  async function loadModel() {
    if (!playbackID || !sessionID || !snapshot.frame) return;
    const index = snapshot.recording_index;
    const key = `${sessionID}:${index}`;
    if (modelCache.has(key)) { window.Overlay.setModel(modelCache.get(key)); return; }
    try {
      const model = await historyJSON(`/api/training-sessions/${sessionID}/frames/${index}`);
      modelCache.set(key, model);
      if (modelCache.size > 2000) modelCache.delete(modelCache.keys().next().value);
      if (snapshot.recording_index === index) window.Overlay.setModel(model);
    } catch (_) { window.Overlay.setModel(null); }
  }

  // ----- report ----------------------------------------------------------------
  function sec(value) { return core.formatSeconds(value); }
  function row(cells) {
    const tr = document.createElement("tr");
    cells.forEach((text) => { const td = document.createElement("td"); td.textContent = text; tr.appendChild(td); });
    return tr;
  }
  function clock(ms) {
    return new Date(ms).toLocaleTimeString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 1 });
  }
  function drawReport(report) {
    displayedReport = report;
    const summary = report.summary;
    const auto = report.method === "auto";
    $("report-title").textContent = summary.attempted === summary.planned && !summary.unstarted ? "本次训练已结束" : "本次训练提前结束";
    const source = report.source.kind === "recording" ? "历史录制分析" : "实时训练";
    const created = new Date(report.created_at_ms).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });
    $("report-subtitle").textContent = `${created} · ${source} · ${auto ? "雷达自动分圈" : "人工确认分圈（旧版记录）"} · ${report.finish_reason}`;
    $("report-average").textContent = number(summary.average_score);
    $("report-average-detail").textContent = summary.correct ? `${summary.correct} / ${summary.planned} 组参与时间评分；平均分只反映已正确完成组的速度。` : "暂无可评分的正确完成组。未开始或数据不足不会获得满分。";
    $("report-completed").textContent = `${summary.correct} / ${summary.planned}`;
    $("report-correctness").textContent = percent(summary.correctness);
    $("report-correctness-detail").textContent = `${summary.correct} 个正确组 / ${summary.assessed} 个可评估组`;
    $("report-coverage").textContent = percent(summary.coverage);
    $("report-coverage-detail").textContent = `${summary.assessed} / ${summary.attempted} 个已尝试组可评估`;
    $("report-total").textContent = sec(summary.total_seconds);
    $("report-target").textContent = `单组目标 ${report.config.target_seconds} 秒 · 计划 ${summary.planned} 组`;
    const rows = [...report.rounds];
    for (let i = rows.length; i < summary.planned; i++) rows.push({ number: i + 1, status: "unstarted", score: null });
    $("report-rows").replaceChildren(...rows.map((round) => {
      const tr = document.createElement("tr");
      const cells = [String(round.number).padStart(2, "0"), core.STATUS[round.status], sec(round.clockwise_seconds), sec(round.turning_seconds), sec(round.counterclockwise_seconds), sec(round.total_seconds), round.score === null || round.score === undefined ? "—" : number(round.score)];
      cells.forEach((value, index) => {
        const td = document.createElement("td");
        if (index === 1) {
          const badge = document.createElement("span"); badge.className = `round-status ${round.status}`; badge.textContent = value + (round.corrected ? " ✎" : "");
          const runs = round.evidence?.runs?.map((r) => `${directionName[r.direction]} ${r.span_deg}°`).join("，");
          badge.title = [round.reason, runs ? `识别依据：${runs}` : "", round.corrected ? "此组已人工修正" : ""].filter(Boolean).join("\n");
          td.appendChild(badge);
        } else td.textContent = value;
        tr.appendChild(td);
      });
      return tr;
    }));
    window.Profiles.fill($("report-athlete"), "未指定");
    $("report-athlete").value = report.athlete?.id || "";
    if (report.athlete && !$("report-athlete").value) {
      const option = document.createElement("option"); option.value = report.athlete.id; option.textContent = `${report.athlete.name}（已归档）`;
      $("report-athlete").appendChild(option); $("report-athlete").value = report.athlete.id;
    }
    $("report-corrected").hidden = !report.corrected;
    const recording = report.source.recording_deleted ? null : report.source.recording_id;
    $("report-replay").hidden = !recording || playbackID === recording;
    if (recording) $("report-replay").href = `/?recording=${encodeURIComponent(recording)}&training_report=${encodeURIComponent(report.id)}#training`;
    $("report-save-state").className = "";
    $("report-save-state").textContent = `已保存到本机 · ${recordingTime(report.saved_at_ms)}${report.corrected ? ` · 修正 ${report.corrections.length} 次` : ""}`;
    $("report-save-retry").hidden = true;
    renderFeet(report);
    startEditing(report);
    setView(currentView, true);
    window.dispatchEvent(new CustomEvent("training-show-report"));
  }
  function renderFeet(report) {
    const result = report.foot_metrics;
    $("foot-report-content").hidden = !result || !["complete", "partial"].includes(result.status);
    if (!result) { $("foot-report-notice").textContent = "该记录没有脚步指标（旧版记录或未启用）。"; return; }
    if (result.status === "unavailable") { $("foot-report-notice").textContent = `脚步指标未评估：${result.reason}。`; return; }
    $("foot-report-notice").textContent = `${result.status === "partial" ? "仅保留中断前可评估的候选。" + result.reason + "。" : ""}${result.notice}${result.events.length > 200 ? "界面列出前 200 个事件；导出 JSON 包含全部记录。" : ""}`;
    $("foot-report-hit").textContent = percent(result.hit.score);
    $("foot-report-hit-detail").textContent = `命中 ${result.hit.hit} / 有效 ${result.hit.valid} 次；未命中 ${result.hit.miss} 次`;
    $("foot-report-rhythm").textContent = result.rhythm.score === null ? "—" : `${result.rhythm.score.toFixed(1)} 分`;
    $("foot-report-rhythm-detail").textContent = result.rhythm.valid ? `${result.rhythm.stable} / ${result.rhythm.valid} 个间隔稳定；${result.rhythm.scored_segments} 个方向片段参与评分` : `样本不足；每个方向至少需要 ${result.rhythm.minimum_intervals} 个有效间隔`;
    $("foot-report-quality").textContent = percent(result.hit.candidate_validity_pct);
    $("foot-report-quality-detail").textContent = `未评估 ${result.hit.unknown} 个候选；不是实际脚步检出率`;
    const conf = result.config;
    $("foot-report-config").textContent = `目标 ${conf.inner_m}–${conf.outer_m} m · 检测半径 ${conf.detect_m} m · 节奏允许波动 ±${conf.tolerance_pct}%（至少一帧时间容差）· 排除换向与组间休息`;
    const ms = (value) => value === null || value === undefined ? "—" : `${(value / 1000).toFixed(3)} s`;
    $("foot-report-segments").replaceChildren(...result.segments.map((part) => row([`第 ${part.round} 组 / ${directionName[part.direction]}`, `${part.hit.hit} / ${part.hit.valid}`, percent(part.hit.score), ms(part.rhythm.reference_ms), `${part.rhythm.stable} / ${part.rhythm.valid}`, part.rhythm.score === null ? "样本不足" : `${part.rhythm.score.toFixed(1)} 分`])));
    $("foot-report-events").replaceChildren(...result.events.slice(0, 200).map((event) => row([`${event.id} / #${event.track_id}`, `${event.round} / ${directionName[event.direction]}`, clock(event.time_ms), `${event.distance_m.toFixed(3)} m`, event.valid ? (event.hit ? "命中" : "未命中") : `未评估：${event.reason}`])));
    const intervals = result.segments.flatMap((part) => [...part.rhythm.intervals, ...part.rhythm.excluded_intervals].map((value) => ({ ...value, round: part.round, direction: part.direction })));
    $("foot-report-intervals").replaceChildren(...intervals.slice(0, 200).map((value) => row([`${value.round} / ${directionName[value.direction]}`, `${value.from_event} → ${value.to_event}`, ms(value.interval_ms), ms(value.tolerance_ms), value.reason ? `未评估：${value.reason}` : value.stable ? "稳定" : "不稳定"])));
  }

  // ----- corrections ---------------------------------------------------------------
  function sameRecording(report) { return playbackID && report.source.recording_id === playbackID && !report.source.recording_deleted; }
  function baseTime(report) { return report.rounds[0]?.start?.time_ms ?? report.created_at_ms; }
  function startEditing(report) {
    const auto = report.method === "auto";
    $("report-correction").hidden = !auto;
    if (!auto) return;
    editRows = report.rounds.map((r) => ({ number: r.number, status: r.status, reason: r.reason, ...Object.fromEntries(stampNames.map((n) => [n, r[n] ? { ...r[n] } : null])) }));
    $("correction-note").value = "";
    feedback("", "correction-feedback");
    $("correction-mode-hint").textContent = sameRecording(report) ? "可在回放中定位后点「取当前帧」" : report.source.recording_id && !report.source.recording_deleted ? "打开回放可按帧精确修正" : "无录制：可修改结果与秒数";
    $("correction-history").replaceChildren(...(report.corrections || []).map((item) => {
      const li = document.createElement("li");
      li.textContent = `${recordingTime(item.at_ms).slice(0, 19)} · 修改第 ${item.groups.join("、")} 组${item.note ? " · " + item.note : ""}`;
      return li;
    }));
    renderEditor();
  }
  function renderEditor() {
    const report = displayedReport, base = baseTime(report), frameMode = sameRecording(report);
    $("correction-add").disabled = editRows.length >= report.config.groups;
    $("correction-rows").replaceChildren(...editRows.map((r, i) => {
      const tr = document.createElement("tr");
      const label = document.createElement("td"); label.textContent = String(r.number).padStart(2, "0"); tr.appendChild(label);
      const statusCell = document.createElement("td");
      const select = document.createElement("select");
      for (const value of ["correct", "incorrect", "unassessed", "unfinished"]) { const o = document.createElement("option"); o.value = value; o.textContent = core.STATUS[value]; select.appendChild(o); }
      select.value = r.status; select.addEventListener("change", () => { r.status = select.value; });
      statusCell.appendChild(select); tr.appendChild(statusCell);
      for (const name of stampNames) {
        const td = document.createElement("td"); td.className = "stamp-cell";
        const input = document.createElement("input"); input.type = "number"; input.step = "0.1"; input.placeholder = "—";
        input.title = "相对第 1 组出发的秒数"; input.value = r[name] ? ((r[name].time_ms - base) / 1000).toFixed(1) : "";
        input.addEventListener("change", () => {
          r[name] = input.value === "" ? null : { time_ms: Math.round(base + Number(input.value) * 1000), frame_index: null, frame_id: null };
        });
        td.appendChild(input);
        if (frameMode) {
          const go = document.createElement("button"); go.type = "button"; go.className = "text-button"; go.textContent = "跳转";
          go.disabled = r[name]?.frame_index === null || r[name]?.frame_index === undefined;
          go.addEventListener("click", () => window.dispatchEvent(new CustomEvent("lidar-seek-request", { detail: { recording_id: playbackID, index: r[name].frame_index } })));
          const take = document.createElement("button"); take.type = "button"; take.className = "text-button"; take.textContent = "取当前帧";
          take.addEventListener("click", () => {
            if (!snapshot.frame) return;
            r[name] = { time_ms: snapshot.frame.received_at_ms, frame_id: snapshot.frame.id, frame_index: snapshot.recording_index };
            renderEditor();
          });
          td.append(go, take);
        }
        tr.appendChild(td);
      }
      const remove = document.createElement("td");
      const button = document.createElement("button"); button.type = "button"; button.className = "text-button danger"; button.textContent = "删除";
      button.disabled = i !== editRows.length - 1; button.title = "只能从最后一组开始删除";
      button.addEventListener("click", () => { editRows.pop(); renderEditor(); });
      remove.appendChild(button); tr.appendChild(remove);
      return tr;
    }));
  }
  async function saveCorrection() {
    try {
      const rounds = editRows.map((r, i) => ({ ...r, number: i + 1 }));
      const saved = await post(`/api/training-reports/${displayedReport.id}/corrections`, { rounds, note: $("correction-note").value });
      drawReport(saved);
      feedback("已保存修正并重新评分。原自动识别结果保留在导出的 JSON 中（auto_rounds）。", "correction-feedback");
      loadReports(); window.Profiles.reload();
    } catch (error) { feedback(error.message, "correction-feedback"); }
  }

  // ----- history -------------------------------------------------------------------
  function refreshHistory() {
    loadReports();
    window.dispatchEvent(new Event("refresh-history-recordings"));
  }
  async function loadReports(append = false) {
    const generation = ++historyGeneration;
    const filters = new URLSearchParams(historyFilters);
    if (playbackID) filters.set("recording_id", playbackID);
    for (const kind of ["csv", "json"]) $(`training-export-${kind}`).href = `/api/training-reports/export.${kind}${filters.size ? "?" + filters : ""}`;
    const query = new URLSearchParams(filters);
    query.set("limit", "20");
    query.set("offset", String(append ? historyItems.length : 0));
    $("training-history-more").hidden = true;
    if (!append) {
      $("training-history-list").replaceChildren();
      $("training-history-caption").textContent = "正在读取训练评分…";
    }
    try {
      const data = await historyJSON(`/api/training-reports?${query}`);
      if (generation !== historyGeneration) return;
      historyItems = append ? [...historyItems, ...data.items] : data.items;
      $("training-history-caption").textContent = `${playbackID ? "本段录制 · " : ""}${data.total} 份评分 · 按保存时间排序`;
      renderHistory();
      $("training-history-more").hidden = historyItems.length >= data.total;
    } catch (error) {
      if (generation === historyGeneration) $("training-history-caption").textContent = `无法读取评分记录：${error.message}`;
    }
  }
  function renderHistory() {
    $("training-history-list").replaceChildren(...historyItems.map((item) => {
      const rowNode = document.createElement("div"); rowNode.className = "history-row";
      const copy = document.createElement("div");
      const title = document.createElement("div"); title.className = "history-time";
      title.textContent = `${recordingTime(item.training_at_ms ?? item.saved_at_ms)} · ${item.athlete?.name || "未指定训练者"}`;
      const meta = document.createElement("div"); meta.className = "history-meta";
      const s = item.summary;
      meta.textContent = `${item.source.kind === "recording" ? "录制分析" : "实时训练"}${item.method === "auto" ? "" : " · 人工分圈"}${item.corrected ? " · 已修正" : ""} · 正确 ${s.correct} / ${item.config.groups} 组 · 目标 ${item.config.target_seconds} 秒 · 平均 ${number(s.average_score)} 分`;
      if (item.foot_summary) meta.textContent += ` · 命中 ${percent(item.foot_summary.hit_score)} · 节奏 ${number(item.foot_summary.rhythm_score)} 分`;
      copy.append(title, meta);
      const actions = document.createElement("div"); actions.className = "history-row-actions";
      const view = document.createElement("button"); view.className = "button secondary"; view.textContent = "查看评分";
      view.addEventListener("click", () => openReport(item.id));
      const remove = document.createElement("button"); remove.className = "text-button danger"; remove.textContent = "删除";
      remove.addEventListener("click", () => deleteReport(item.id));
      actions.append(view, remove);
      rowNode.append(copy, actions);
      return rowNode;
    }));
    if (!historyItems.length) {
      const empty = document.createElement("p"); empty.className = "history-empty";
      empty.textContent = historyFilters.size ? "没有符合筛选条件的训练评分。" : "还没有保存的训练评分。";
      $("training-history-list").appendChild(empty);
    }
  }
  async function deleteReport(id) {
    if (!confirm("删除这份评分？原始录制不会被删除。")) return;
    try {
      await post(`/api/training-reports/${encodeURIComponent(id)}/delete`, {});
      if (displayedReport?.id === id) { displayedReport = null; setView(currentView); render(); }
      refreshHistory(); window.Profiles.refresh(); window.Profiles.reload();
    } catch (error) { alert(error.message); }
  }
  async function openReport(id) {
    const view = currentView;
    try {
      const report = await historyJSON(`/api/training-reports/${encodeURIComponent(id)}`);
      if (currentView !== view) return;
      drawReport(report);
      $("training-report").focus();
      $("training-report").scrollIntoView({ behavior: "smooth", block: "start" });
      loadReports(); window.Profiles.refresh();
    } catch (error) {
      if (currentView !== view) return;
      if (currentView === "history") feedback(`无法打开评分：${error.message}`, "history-feedback");
      else if (currentView === "assessment") $("trend-caption").textContent = `无法打开评分：${error.message}`;
      else feedback(`无法打开评分：${error.message}`);
    }
  }

  // ----- events ----------------------------------------------------------------------
  for (const view of views) {
    $(`view-${view}`).addEventListener("click", () => {
      setView(view);
      render();
      if (view === "history") refreshHistory();
      if (view === "assessment") { window.Profiles.refresh(); window.Profiles.reload(); }
    });
  }
  $("report-back").addEventListener("click", () => {
    const tab = $(`view-${currentView}`);
    tab.click();
    tab.focus();
  });
  document.querySelectorAll('input[name="training-mode"]').forEach((radio) => radio.addEventListener("change", configure));
  Object.values(ringInputs).forEach((id) => $(id).addEventListener("input", ringChanged));
  $("training-begin").addEventListener("click", begin);
  $("training-finish").addEventListener("click", finish);
  $("athlete-quick-add").addEventListener("click", async () => {
    const created = await window.Profiles.quickAdd();
    if (created) $("training-athlete").value = created.id;
  });
  $("report-new").addEventListener("click", () => {
    displayedReport = null; session = null;
    setView("training"); render();
    $("training-panel").scrollIntoView({ behavior: "smooth", block: "start" });
  });
  $("report-export").addEventListener("click", () => {
    if (!displayedReport) return;
    const blob = new Blob([JSON.stringify(displayedReport, null, 2) + "\n"], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob), link = document.createElement("a");
    link.href = url; link.download = `${displayedReport.id}.json`; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  $("report-delete").addEventListener("click", () => displayedReport && deleteReport(displayedReport.id));
  $("report-athlete").addEventListener("change", async () => {
    try { drawReport(await post(`/api/training-reports/${displayedReport.id}/athlete`, { athlete_id: $("report-athlete").value || null })); refreshHistory(); window.Profiles.refresh(); }
    catch (error) { alert(error.message); }
  });
  $("correction-add").addEventListener("click", () => {
    const last = editRows.at(-1);
    const at = snapshot.frame && sameRecording(displayedReport) ? { time_ms: snapshot.frame.received_at_ms, frame_id: snapshot.frame.id, frame_index: snapshot.recording_index } : null;
    editRows.push({ number: editRows.length + 1, status: "correct", reason: "教练补充", start: at || (last?.end ? { ...last.end } : null), clockwise_end: null, counterclockwise_start: null, end: null });
    renderEditor();
  });
  $("correction-reset").addEventListener("click", () => startEditing(displayedReport));
  $("correction-save").addEventListener("click", saveCorrection);
  $("training-history-refresh").addEventListener("click", () => loadReports());
  $("training-history-more").addEventListener("click", () => loadReports(true));
  $("history-filters").addEventListener("submit", (event) => {
    event.preventDefault();
    historyFilters = new URLSearchParams();
    for (const [key, value] of new FormData(event.currentTarget)) {
      if (value.trim()) historyFilters.set(key, value.trim());
    }
    feedback("", "history-feedback");
    refreshHistory();
  });
  $("history-filters").addEventListener("reset", () => {
    historyFilters = new URLSearchParams();
    feedback("", "history-feedback");
    refreshHistory();
  });
  window.addEventListener("athletes-changed", () => {
    window.Profiles.fill($("training-athlete"), "未指定训练者");
  });
  window.addEventListener("open-report", (event) => openReport(event.detail.id));
  window.addEventListener("params-loaded", (event) => applyParams(event.detail.values));
  window.addEventListener("lidar-state", () => { render(); loadModel(); });
  setInterval(() => { if (playbackID && session && session.status === "processing") poll(); else render(); }, 600);

  configure();
  $("training-voice-row").hidden = Boolean(playbackID);
  $("training-voice").disabled = !speech;
  $("training-voice-hint").textContent = speech
    ? `通过电脑扬声器播放 · 建议组间休息 ${core.VOICE_REST_SECONDS} 秒`
    : "当前浏览器不支持语音播报";
  setView(currentView);
  if (playbackID && sessionID) poll();
  if (reportParam) openReport(reportParam);
  if (currentView === "history") refreshHistory();
  render();
})();

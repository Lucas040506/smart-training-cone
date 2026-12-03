"use strict";

(() => {
  const core = window.TrainingCore;
  const draftKey = `rplidar-training-draft-v1:${playbackID || "live"}`;
  const pendingKey = "rplidar-training-pending-v1";
  const reportID = new URLSearchParams(location.search).get("training_report");
  const statusLabels = { correct: "正确完成", incorrect: "顺序错误／漏圈", unfinished: "未完成", unassessed: "数据不足", unstarted: "未开始" };
  const phaseCopy = {
    ready: ["准备开始", "站在起始区，实际出发时点击开始。本组休息时间尚未计入。", "开始本组"],
    clockwise: ["顺时针一圈", "顺时针完整一圈回到起始区后，点击确认。轻微回撤不单独判错。", "确认顺时针完成"],
    turning: ["换向准备", "换向期间继续计时；实际开始逆时针移动时，点击确认。", "开始逆时针"],
    counterclockwise: ["逆时针一圈", "逆时针完整一圈回到起始区后，确认本组正确完成。", "确认本组正确完成"],
  };
  let trainingView = location.hash === "#training" || Boolean(reportID);
  let session = null;
  let undo = [];
  let displayedReport = null;
  let savePending = false;
  let historyGeneration = 0;
  let reportGeneration = 0;
  let historyItems = [];
  let lastLiveStamp = null;
  let storageWarning = "";

  function readStorage(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) || fallback; }
    catch (_) { return fallback; }
  }
  function writeStorage(key, value) {
    try { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, JSON.stringify(value)); return true; }
    catch (_) { storageWarning = "浏览器暂存不可用，请在离开前确认结果已保存到本机服务。"; return false; }
  }
  function feedback(message) {
    $("training-feedback").textContent = message || "";
    $("training-feedback").hidden = !message;
  }
  function sourceStamp(requireFresh = true) {
    const frame = snapshot.frame;
    if (!frame || !serviceConnected) return null;
    if (!playbackID && requireFresh && (snapshot.status !== "scanning" || Date.now() - frame.received_at_ms > 1800 || frame.received_at_ms > Date.now() + 1000)) return null;
    return { time_ms: frame.received_at_ms, frame_id: frame.id, frame_index: playbackID ? snapshot.recording_index : null };
  }
  function setView(value) {
    trainingView = value;
    document.body.classList.toggle("training-view", value);
    document.body.classList.toggle("report-view", value && Boolean(displayedReport));
    $("view-training").classList.toggle("active", value);
    $("view-observe").classList.toggle("active", !value);
    $("view-training").setAttribute("aria-pressed", String(value));
    $("view-observe").setAttribute("aria-pressed", String(!value));
    $("training-panel").hidden = !value || Boolean(displayedReport);
    $("training-report").hidden = !value || !displayedReport;
    $("training-history").hidden = !value;
    const url = new URL(location.href);
    url.hash = value ? "training" : "";
    if (displayedReport?.id) url.searchParams.set("training_report", displayedReport.id);
    else url.searchParams.delete("training_report");
    history.replaceState(null, "", url);
    window.FootMetrics?.onView();
  }
  function configure() {
    const mode = document.querySelector('input[name="training-mode"]:checked').value;
    const defaults = mode === "default";
    $("training-groups").disabled = defaults;
    $("training-target").disabled = defaults;
    if (defaults) {
      $("training-groups").value = core.DEFAULTS.groups;
      $("training-target").value = core.DEFAULTS.target_seconds;
    }
    window.FootMetrics?.configure(defaults);
    feedback("");
  }
  function persistDraft() {
    writeStorage(draftKey, session ? { session, undo } : null);
  }
  function currentClock() {
    const time = snapshot.frame?.received_at_ms;
    if (!session?.current || !Number.isFinite(time)) return 0;
    return Math.max(0, (time - session.current.start.time_ms) / 1000);
  }
  function inspectLiveContinuity() {
    if (playbackID) return;
    if (!session?.current || session.finished) { lastLiveStamp = sourceStamp(false); return; }
    const at = sourceStamp(false);
    const lost = !sourceStamp() || (lastLiveStamp && at && (at.time_ms < lastLiveStamp.time_ms || at.time_ms - lastLiveStamp.time_ms > 1800));
    if (lost && !session.current.data_gap) {
      session.current.data_gap = true;
      persistDraft();
    }
    if (at) lastLiveStamp = at;
  }
  function renderTraining() {
    inspectLiveContinuity();
    const at = sourceStamp();
    const active = session && !session.finished;
    window.FootMetrics?.onSession(session);
    $("training-setup").hidden = Boolean(active);
    $("training-active").hidden = !active;
    $("training-panel").classList.toggle("is-active", Boolean(active));
    const footReady = window.FootMetrics?.canBegin() || {ok:true};
    $("training-begin").disabled = !at || !footReady.ok;
    $("training-begin").textContent = playbackID ? "开始回放标记" : "开始训练";
    $("training-source-hint").textContent = playbackID
      ? (at ? "历史标记：先定位出发帧，再按实际动作确认分圈。使用原始帧时间计时。" : "正在等待可用的历史帧。")
      : (at ? "实时训练：由教练／用户手动确认，按当前采集帧时间计时。" : "请先开始扫描并等待新帧，再开始训练。开始训练不会自动开启录制。");
    if (at && !footReady.ok) $("training-source-hint").textContent = footReady.message;
    if (!active) return;
    const count = session.rounds.length;
    $("training-reconfigure").hidden = count !== 0 || Boolean(session.current);
    const [title, help, mark] = phaseCopy[session.phase];
    $("training-plan").textContent = `${session.config.mode === "default" ? "默认" : "自定义"} · ${session.config.groups} 组 · 目标 ${session.config.target_seconds} 秒 / 组`;
    $("training-round-label").textContent = `第 ${count + 1} / ${session.config.groups} 组 · 已结束 ${count} 组`;
    $("training-phase").textContent = title;
    $("training-phase-help").textContent = help;
    $("training-mark").textContent = session.phase === "ready" ? `开始第 ${count + 1} 组` : mark;
    const gap = Boolean(session.current?.data_gap);
    const before = at && at.time_ms < core.latestTime(session);
    const sameTime = at && ((session.phase === "clockwise" && at.time_ms <= session.current.start.time_ms) || (session.phase === "counterclockwise" && at.time_ms <= session.current.counterclockwise_start.time_ms));
    $("training-mark").disabled = !at || gap || before || sameTime;
    $("training-wrong").disabled = !session.current || !at || before || gap;
    $("training-unassessed").disabled = !session.current;
    $("training-undo").disabled = !undo.length;
    $("training-clock").textContent = currentClock().toFixed(1);
    $("training-clock-source").textContent = at ? (playbackID ? `原始第 ${at.frame_index + 1} 帧` : `采集帧 ${at.frame_id}`) : "等待有效数据";
    $("training-progress-fill").style.width = `${count / session.config.groups * 100}%`;
    const phases = ["clockwise", "turning", "counterclockwise", "ready"];
    document.querySelectorAll(".training-steps li").forEach((node) => {
      const index = phases.indexOf(node.dataset.phase), current = phases.indexOf(session.phase);
      node.classList.toggle("current", session.phase !== "ready" && index === current);
      node.classList.toggle("done", session.phase !== "ready" && index < current);
    });
    $("training-rounds").replaceChildren(...core.summarize(session).rounds.map((round) => {
      const chip = document.createElement("span");
      chip.className = `training-round-chip ${round.status}`;
      chip.textContent = `第 ${round.number} 组 · ${round.score === null ? statusLabels[round.status] : round.score.toFixed(1) + " 分"}`;
      return chip;
    }));
    if (gap) feedback("本组期间采集出现中断，无法保证计时连续。请将本组标记为「数据不足」，重新开始下一组。");
    else if (before) feedback("当前帧早于已有标记。可回看动作，但请向后定位到标记之后再继续，或撤销上一步。");
    else if (!at) feedback(playbackID ? "暂时无法读取历史帧，请检查本机服务。" : "当前没有新扫描帧，计时显示停在最后一帧。请检查设备连接。");
    else if (!savePending) feedback(storageWarning);
  }
  function begin() {
    if (!sourceStamp()) return;
    try {
      const readiness = window.FootMetrics?.canBegin() || {ok:true};
      if (!readiness.ok) throw new Error(readiness.message);
      const config = core.config({ mode: document.querySelector('input[name="training-mode"]:checked').value, groups: Number($("training-groups").value), target_seconds: Number($("training-target").value) });
      session = core.create(config, { kind: playbackID ? "recording" : "live", recording_id: playbackID || snapshot.recording?.session?.id || null });
      session.client_id = `training_${crypto.randomUUID().replaceAll("-", "")}`;
      window.FootMetrics?.attach(session);
      undo = [];
      lastLiveStamp = sourceStamp();
      displayedReport = null;
      persistDraft();
      setView(true);
      feedback("");
      renderTraining();
    } catch (error) { feedback(error.message); }
  }
  function perform(action) {
    if (!session || session.finished) return;
    try {
      let at = sourceStamp();
      if (["finish", "unassessed"].includes(action) && (!at || at.time_ms < core.latestTime(session))) {
        const round = session.current || session.rounds.at(-1);
        at = round ? (round.end || round.counterclockwise_start || round.clockwise_end || round.start) : null;
      }
      if (action === "finish" && session.current?.data_gap) {
        const previous = structuredClone(session);
        core.transition(session, "unassessed", at, "采集中断，无法评估本组");
        undo.push(previous);
        if (!session.finished) core.transition(session, "finish");
      } else {
        const previous = structuredClone(session);
        core.transition(session, action, at);
        undo.push(previous);
      }
      if (undo.length > 20) undo.shift();
      persistDraft();
      if (session.finished) finishSession();
      else { feedback(""); renderTraining(); }
    } catch (error) { feedback(error.message); }
  }
  function sec(value) { return value === null || value === undefined ? "—" : `${value.toFixed(2)} s`; }
  function number(value) { return value === null || value === undefined ? "—" : value.toFixed(1); }
  function drawReport(report) {
    displayedReport = report;
    const summary = report.summary || core.summarize(report);
    const rows = summary.rounds || report.rounds;
    $("report-title").textContent = summary.attempted === summary.planned ? "本次训练已结束" : "本次训练提前结束";
    const source = report.source.kind === "recording" ? "历史回放标记" : "实时训练";
    const timestamp = new Date(report.created_at_ms).toLocaleString("zh-CN", { timeZone: "Asia/Hong_Kong", hour12: false });
    $("report-subtitle").textContent = `${timestamp} · ${source} · 人工确认分圈${report.source.label ? " · " + report.source.label : ""}`;
    $("report-average").textContent = number(summary.average_score);
    $("report-average-detail").textContent = summary.correct ? `${summary.correct} / ${summary.planned} 组参与时间评分；平均分只反映已正确完成组的速度。` : "暂无可评分的正确完成组。未开始或数据不足不会获得满分。";
    $("report-completed").textContent = `${summary.correct} / ${summary.planned}`;
    $("report-correctness").textContent = summary.correctness === null ? "—" : `${number(summary.correctness)}%`;
    $("report-correctness-detail").textContent = `${summary.correct} 个正确组 / ${summary.assessed} 个可评估组`;
    $("report-coverage").textContent = summary.coverage === null ? "—" : `${number(summary.coverage)}%`;
    $("report-coverage-detail").textContent = `${summary.assessed} / ${summary.attempted} 个已尝试组可评估`;
    $("report-total").textContent = sec(summary.total_seconds);
    $("report-target").textContent = `单组目标 ${report.config.target_seconds} 秒 · 计划 ${summary.planned} 组`;
    const allRows = [...rows];
    for (let i = rows.length; i < summary.planned; i++) allRows.push({ number: i + 1, status: "unstarted", score: null });
    $("report-rows").replaceChildren(...allRows.map((round) => {
      const tr = document.createElement("tr");
      const cells = [`${String(round.number).padStart(2, "0")}`, statusLabels[round.status], sec(round.clockwise_seconds), sec(round.turning_seconds), sec(round.counterclockwise_seconds), sec(round.total_seconds), round.score === null ? "—" : number(round.score)];
      cells.forEach((value, index) => {
        const td = document.createElement("td");
        if (index === 1) {
          const badge = document.createElement("span"); badge.className = `round-status ${round.status}`; badge.textContent = value;
          if (round.reason) badge.title = round.reason;
          td.appendChild(badge);
        } else td.textContent = value;
        tr.appendChild(td);
      });
      return tr;
    }));
    $("report-save-state").className = "";
    $("report-save-state").textContent = report.saved_at ? `已保存到本机 · ${recordingTime(report.saved_at_ms)} · 可在下方评分记录中再次查看。` : "正在保存到本机…";
    $("report-save-retry").hidden = Boolean(report.saved_at);
    window.FootMetrics?.renderReport(report);
    setView(true);
    window.dispatchEvent(new CustomEvent("training-show-report"));
  }
  function cachePending(report) {
    const pending = readStorage(pendingKey, []);
    const filtered = Array.isArray(pending) ? pending.filter((item) => item.client_id !== report.client_id) : [];
    writeStorage(pendingKey, [...filtered, report]);
  }
  async function saveReport(report) {
    if (savePending) return;
    savePending = true;
    $("report-new").disabled = true;
    $("report-save-retry").disabled = true;
    try {
      const saved = await historyJSON("/api/training-reports", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(report) });
      const pending = readStorage(pendingKey, []);
      writeStorage(pendingKey, pending.filter((item) => item.client_id !== report.client_id));
      if (session?.client_id === report.client_id) { session = null; undo = []; persistDraft(); }
      if (displayedReport?.client_id === report.client_id) drawReport(saved);
      await loadReports();
    } catch (error) {
      if (displayedReport?.client_id === report.client_id) {
        $("report-save-state").className = "save-error";
        $("report-save-state").textContent = `尚未保存到本机服务：${error.message}。${storageWarning || "已暂存到当前浏览器，可重试保存或导出结果。"}`;
        $("report-save-retry").hidden = false;
      }
    } finally { savePending = false; $("report-save-retry").disabled = false; $("report-new").disabled = false; }
  }
  function finishSession() {
    const report = structuredClone(session);
    cachePending(report);
    drawReport(report);
    $("training-report").focus();
    $("training-report").scrollIntoView({ behavior: "smooth", block: "start" });
    saveReport(report);
  }
  function pendingItems() {
    const values = readStorage(pendingKey, []);
    return Array.isArray(values) ? values.filter((item) => item.version === 1 && item.finished && (!playbackID || item.source?.recording_id === playbackID)) : [];
  }
  async function loadReports(append = false) {
    const generation = ++historyGeneration;
    const offset = append ? historyItems.length : 0;
    const query = new URLSearchParams({ limit: "20", offset: String(offset) });
    if (playbackID) query.set("recording_id", playbackID);
    try {
      const data = await historyJSON(`/api/training-reports?${query}`);
      if (generation !== historyGeneration) return;
      historyItems = append ? [...historyItems, ...data.items] : data.items;
      $("training-history-caption").textContent = `${playbackID ? "本段录制" : "全部训练"} · ${data.total} 份已保存评分 · 按保存时间区分`;
      renderHistory(historyItems);
      $("training-history-more").hidden = historyItems.length >= data.total;
    } catch (error) {
      if (generation !== historyGeneration) return;
      $("training-history-caption").textContent = `无法读取评分记录：${error.message}`;
      renderHistory([]);
    }
  }
  function renderHistory(items) {
    const unsaved = pendingItems().filter((item) => !items.some((saved) => saved.id === item.client_id));
    const entries = [...unsaved, ...items];
    $("training-history-list").replaceChildren(...entries.map((item) => {
      const row = document.createElement("div"); row.className = "history-row";
      const copy = document.createElement("div");
      const title = document.createElement("div"); title.className = "history-time";
      title.textContent = recordingTime(item.saved_at_ms || item.created_at_ms);
      const summary = item.summary || core.summarize(item);
      const meta = document.createElement("div"); meta.className = "history-meta";
      meta.textContent = `${item.source.kind === "recording" ? "历史标记" : "实时训练"} · 正确 ${summary.correct} / ${item.config.groups} 组 · 目标 ${item.config.target_seconds} 秒 · 平均 ${number(summary.average_score)} 分`;
      if (item.foot_summary) meta.textContent += ` · 命中 ${number(item.foot_summary.hit_score)}% · 节奏 ${number(item.foot_summary.rhythm_score)} 分`;
      copy.append(title, meta);
      if (!item.id) { const hint = document.createElement("div"); hint.className = "history-label"; hint.textContent = "仅浏览器暂存 · 等待保存到本机服务"; copy.appendChild(hint); }
      const view = document.createElement("button"); view.className = "button secondary"; view.textContent = "查看评分";
      view.addEventListener("click", () => openReport(item.id, item.id ? null : item));
      row.append(copy, view);
      return row;
    }));
    if (!entries.length) {
      const empty = document.createElement("p"); empty.className = "history-empty";
      empty.textContent = "还没有训练评分。完成训练或历史回放标记后，结果会保存在这里。";
      $("training-history-list").appendChild(empty);
    }
  }
  async function openReport(id, pending) {
    if (session && !session.finished) { feedback("本次训练尚未结束，请先完成训练或提前结束后再查看其他评分。"); return; }
    const generation = ++reportGeneration;
    try {
      const report = pending || await historyJSON(`/api/training-reports/${encodeURIComponent(id)}`);
      if (generation !== reportGeneration) return;
      drawReport(report);
      $("training-report").focus();
      $("training-report").scrollIntoView({ behavior: "smooth", block: "start" });
      if (pending) saveReport(pending);
    } catch (error) { feedback(`无法打开评分：${error.message}`); setView(true); }
  }

  $("view-observe").addEventListener("click", () => setView(false));
  $("view-training").addEventListener("click", () => { setView(true); renderTraining(); loadReports(); });
  document.querySelectorAll('input[name="training-mode"]').forEach((radio) => radio.addEventListener("change", configure));
  $("training-begin").addEventListener("click", begin);
  $("training-reconfigure").addEventListener("click", () => {
    if (!session || session.current || session.rounds.length) return;
    const previous = session.config;
    session = null; undo = []; persistDraft();
    document.querySelector(`input[name="training-mode"][value="${previous.mode}"]`).checked = true;
    configure();
    $("training-groups").value = previous.groups;
    $("training-target").value = previous.target_seconds;
    renderTraining();
  });
  $("training-mark").addEventListener("click", () => perform({ ready: "start", clockwise: "clockwise_end", turning: "counterclockwise_start", counterclockwise: "correct" }[session.phase]));
  $("training-wrong").addEventListener("click", () => perform("incorrect"));
  $("training-unassessed").addEventListener("click", () => perform("unassessed"));
  $("training-finish").addEventListener("click", () => perform("finish"));
  $("training-undo").addEventListener("click", () => {
    if (!undo.length) return;
    const hadGap = Boolean(session.current?.data_gap);
    session = undo.pop();
    if (hadGap && session.current) session.current.data_gap = true;
    persistDraft(); feedback(""); renderTraining();
  });
  $("report-new").addEventListener("click", () => {
    if (savePending) return;
    reportGeneration++;
    session = null; undo = []; displayedReport = null;
    persistDraft(); feedback(""); setView(true); renderTraining();
    $("training-panel").scrollIntoView({ behavior: "smooth", block: "start" });
  });
  $("report-save-retry").addEventListener("click", () => { if (displayedReport) saveReport(displayedReport); });
  $("report-export").addEventListener("click", () => {
    if (!displayedReport) return;
    const report = displayedReport.summary ? displayedReport : { ...displayedReport, summary: core.summarize(displayedReport) };
    const blob = new Blob([JSON.stringify(report, null, 2) + "\n"], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob), link = document.createElement("a");
    link.href = url; link.download = `${report.id || report.client_id}.json`; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  $("training-history-refresh").addEventListener("click", () => loadReports());
  $("training-history-more").addEventListener("click", () => loadReports(true));
  window.addEventListener("lidar-state", renderTraining);
  window.addEventListener("foot-readiness", renderTraining);
  window.addEventListener("pagehide", persistDraft);
  window.addEventListener("beforeunload", (event) => {
    if (session && !session.finished && session.current && !playbackID) { event.preventDefault(); event.returnValue = ""; }
  });
  setInterval(renderTraining, 250);

  configure();
  const draft = readStorage(draftKey, null);
  if (draft?.session?.version === 1 && draft.session.method === "manual") {
    try {
      core.config(draft.session.config);
      session = draft.session;
      undo = Array.isArray(draft.undo) ? draft.undo : [];
      if (!playbackID && session.current) session.current.data_gap = true;
      trainingView = true;
      if (session.finished && !reportID) {
        displayedReport = session;
        drawReport(session);
        saveReport(session);
      }
    } catch (_) { writeStorage(draftKey, null); session = null; undo = []; }
  }
  setView(trainingView);
  renderTraining();
  if (reportID) openReport(reportID);
  loadReports();
})();

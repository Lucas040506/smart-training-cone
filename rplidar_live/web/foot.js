"use strict";

window.FootMetrics = (() => {
  const defaults = {inner_m: 0.6, outer_m: 1, detect_m: 2.5, tolerance_pct: 20};
  const controls = {inner_m: "foot-inner", outer_m: "foot-outer", detect_m: "foot-detect", tolerance_pct: "foot-tolerance"};
  const storageKey = `rplidar-feet-v1:${location.origin}:${playbackID || "live"}`;
  const directionName = {clockwise: "顺时针", counterclockwise: "逆时针"};
  let analysis = null, model = null, session = null, preview = null;
  let busy = false, polling = false, frameGeneration = 0, evaluateGeneration = 0;
  let lastEvaluation = 0, lastSignature = "", evaluating = false;
  let requestedFrame = null, notice = "", wasProcessing = false;
  const frameCache = new Map();
  const invalidReferences = new Set();
  function enabled() { return $("foot-enabled").checked; }
  function settings() {
    return Object.fromEntries(Object.entries(controls).map(([key, id]) => [key, Number($(id).value)]));
  }
  function validate(value) {
    if (!Object.values(value).every(Number.isFinite)) throw new Error("请填写有效的脚步评估参数");
    if (!(value.inner_m >= .15 && value.inner_m < value.outer_m && value.outer_m <= 5.5)) throw new Error("目标环带需满足 0.15 ≤ 内半径 < 外半径 ≤ 5.5 米");
    if (!(value.detect_m >= value.outer_m + .3 - 1e-9 && value.detect_m <= 6)) throw new Error("检测半径至少比目标外半径大 0.3 米，且不超过 6 米");
    if (!(value.tolerance_pct >= 5 && value.tolerance_pct <= 100)) throw new Error("节奏允许波动应在 5%–100% 之间");
    return value;
  }
  function sameConfig(a, b) { return Object.keys(defaults).every(key => a?.[key] === b?.[key]); }
  function store() {
    try { if (analysis) localStorage.setItem(storageKey, analysis.id); else localStorage.removeItem(storageKey); } catch (_) { /* Server data remains independent of browser cache. */ }
  }
  function configure(useDefaults) {
    for (const [key, id] of Object.entries(controls)) {
      $(id).disabled = useDefaults;
      if (useDefaults) $(id).value = defaults[key];
    }
    changed();
  }
  function changed() {
    const value = settings();
    $("foot-config-summary").textContent = `${value.inner_m}–${value.outer_m} m · 允许波动 ±${value.tolerance_pct}%`;
    if (analysis && !sameConfig(value, analysis.config)) { preview = null; notice = "参数已改变，请重新采样背景后开始新训练。"; }
    else notice = "";
    schedulePaint(); render();
    window.dispatchEvent(new CustomEvent("foot-readiness"));
  }
  function canBegin() {
    if (!enabled()) return {ok: true};
    try { validate(settings()); } catch (error) { return {ok: false, message: error.message}; }
    if (!analysis || analysis.status !== "ready" || analysis.closed || analysis.error || !sameConfig(settings(), analysis.config)) return {ok: false, message: "脚步指标已开启：请先在下方采样无人背景，或取消勾选后仅进行分圈评分。"};
    if (!snapshot.frame || snapshot.frame.received_at_ms <= analysis.background.last_time_ms) return {ok: false, message: "背景采样已完成，请向后定位到训练开始的帧，再开始标记。"};
    if (playbackID && snapshot.frame.received_at_ms > (analysis.latest?.time_ms || 0)) return {ok:false,message:"当前录制的帧已超出上次分析范围，请重新采样并分析更新后的历史数据。"};
    return {ok: true};
  }
  function attach(target) {
    if (enabled()) target.foot_analysis = {id: analysis.id};
    session = target;
    preview = null; lastSignature = "";
    render();
  }
  function onSession(value) {
    session = value;
    if (session?.foot_analysis && (!analysis || analysis.id !== session.foot_analysis.id) && !invalidReferences.has(session.foot_analysis.id) && !busy && !polling) restore(session.foot_analysis.id);
    render();
    maybeEvaluate();
  }
  function active() { return session && !session.finished; }
  function render() {
    const visible = document.body.classList.contains("training-view") && !document.body.classList.contains("report-view");
    $("foot-live-panel").hidden = !visible || (!enabled() && !session?.foot_analysis);
    const locked = Boolean(active());
    $("foot-enabled").disabled = locked;
    const canCalibrate = playbackID ? Boolean(snapshot.frame) : serviceConnected && snapshot.status === "scanning";
    $("foot-calibrate").disabled = locked || busy || !canCalibrate;
    $("foot-close").hidden = !analysis || analysis.closed;
    $("foot-close").disabled = locked || busy;
    $("foot-calibrate").textContent = playbackID ? "从当前帧采样背景并分析" : "采样 2 秒无人背景";
    $("foot-calibration-hint").textContent = playbackID
      ? "先在回放中定位连续两秒无人的片段，再点击采样。系统按原始帧顺序分析整段，播放或拖动时显示对应帧的结果。"
      : "先开始扫描，让训练者离开检测范围；点击采样，等待约两秒，再进入训练区。雷达和周围物体应保持不动。";
    const mismatch = analysis && !sameConfig(settings(), analysis.config) && !locked;
    const state = busy ? "正在创建分析" : mismatch ? "参数已改变" : analysis?.error ? "分析已中断" : analysis?.closed ? "分析已结束" : ({processing:"正在分析历史",calibrating:"正在采样背景",ready:"背景已就绪"}[analysis?.status] || "尚未采样背景");
    $("foot-analysis-state").textContent = state;
    let message = notice;
    if (!message && analysis?.status === "processing") message = `已处理 ${analysis.processed} / ${analysis.total || "—"} 帧；后台处理不会操作雷达。`;
    else if (!message && analysis?.status === "calibrating") message = `已采样 ${analysis.background.frames} 帧 / ${(analysis.background.span_ms / 1000).toFixed(1)} 秒，请保持无人。`;
    else if (analysis?.error) message = analysis.error;
    else if (!message && model) message = model.message;
    if (locked && !session.foot_analysis) message = "本次训练未启用脚步指标；下一轮训练可采样背景并开启。";
    $("foot-analysis-message").textContent = message || "目标环带只用于判分；带外的候选脚步仍会被跟踪。";
    const matching = model && snapshot.frame && model.time_ms === snapshot.frame.received_at_ms;
    $("foot-visible").textContent = matching ? String(model.tracks.length) : "—";
    $("foot-track-detail").textContent = matching && model.tracks.length ? model.tracks.map(track => `轨迹 #${track.id} · ${track.distance_m.toFixed(3)} m · ${track.moving ? "移动中" : "相对稳定"} · ${track.points} 点`).join("　/　") : "匿名轨迹编号用于连续跟踪，不能直接视为左脚／右脚。";
    $("foot-hit-live").textContent = percent(preview?.hit?.score);
    $("foot-rhythm-live").textContent = points(preview?.rhythm?.score);
    $("foot-count-live").textContent = preview ? `${preview.hit.valid} / ${preview.hit.unknown}` : "—";
  }
  async function post(path, payload) {
    return historyJSON(path, {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
  }
  async function calibrate() {
    try {
      const value = validate(settings());
      busy = true; notice = ""; render();
      if (analysis && !analysis.closed) analysis = await post(`/api/foot-analyses/${analysis.id}/close`, {});
      const source = {kind: playbackID ? "recording" : "live", recording_id: playbackID || snapshot.recording?.session?.id || null};
      analysis = await post("/api/foot-analyses", {source,config:value,background_index:playbackID ? snapshot.recording_index : null});
      model = null; preview = null; requestedFrame = null; frameCache.clear(); lastSignature = "";
      wasProcessing = analysis.status === "processing";
      store();
    } catch (error) { notice = error.message; }
    finally { busy = false; render(); poll(); window.dispatchEvent(new CustomEvent("foot-readiness")); }
  }
  async function restore(id) {
    polling = true;
    try { analysis = await historyJSON(`/api/foot-analyses/${encodeURIComponent(id)}`); store(); notice = ""; }
    catch (error) { notice = error.message; invalidReferences.add(id); analysis = null; store(); }
    finally { polling = false; render(); loadFrame(); }
  }
  async function poll() {
    if (!analysis || analysis.closed || polling || busy || (analysis.source.kind === "recording" && !["processing","calibrating"].includes(analysis.status))) return;
    const id = analysis.id;
    polling = true;
    try {
      const next = await historyJSON(`/api/foot-analyses/${id}`);
      if (analysis?.id !== id) return;
      analysis = next;
      if (wasProcessing && next.status === "ready") {
        wasProcessing = false;
        if (snapshot.recording_index === next.background.first_index && !active()) window.dispatchEvent(new CustomEvent("lidar-seek-request", {detail:{recording_id:playbackID,index:next.background.last_index+1}}));
      }
      loadFrame();
    } catch (error) { notice = error.message; }
    finally { polling = false; render(); window.dispatchEvent(new CustomEvent("foot-readiness")); }
  }
  async function loadFrame() {
    if (!analysis || !snapshot.frame || document.body.classList.contains("report-view")) return;
    if (analysis.closed && snapshot.frame.received_at_ms > (analysis.latest?.time_ms || 0)) { model = null; schedulePaint(); return; }
    const key = playbackID ? snapshot.recording_index : snapshot.frame.id;
    const requestKey = `${analysis.id}:${key}`;
    if (requestedFrame === requestKey) return;
    requestedFrame = requestKey;
    const generation = ++frameGeneration;
    if (frameCache.has(key)) { model = frameCache.get(key); render(); schedulePaint(); return; }
    try {
      const value = await historyJSON(`/api/foot-analyses/${analysis.id}/frames/${key}`);
      if (generation !== frameGeneration) return;
      model = value;
      frameCache.set(key, value);
      if (frameCache.size > 500) frameCache.delete(frameCache.keys().next().value);
    } catch (_) { model = null; requestedFrame = null; }
    render(); schedulePaint();
  }
  function windows() {
    if (!session) return [];
    const rows = session.rounds.map(row => ({...row}));
    if (session.current && snapshot.frame) {
      const end = Math.max(snapshot.frame.received_at_ms, window.TrainingCore.latestTime(session));
      rows.push({...session.current,end:{time_ms:end},status:"preview"});
    }
    return rows;
  }
  async function maybeEvaluate() {
    if (!session?.foot_analysis || session.finished || !analysis || analysis.status !== "ready" || evaluating || Date.now() - lastEvaluation < 700) return;
    const rows = windows();
    const signature = JSON.stringify(rows);
    if (signature === lastSignature) return;
    const id = session.client_id, analysisID = session.foot_analysis.id;
    evaluating = true; lastEvaluation = Date.now();
    const generation = ++evaluateGeneration;
    try {
      const value = await post(`/api/foot-analyses/${analysisID}/evaluate`,{rounds:rows});
      if (generation !== evaluateGeneration || session?.client_id !== id) return;
      preview = value; lastSignature = signature;
    } catch (error) { notice = error.message; }
    finally { evaluating = false; render(); }
  }
  function onFrame() { render(); loadFrame(); maybeEvaluate(); }
  function percent(value) { return value === null || value === undefined ? "—" : `${value.toFixed(1)}%`; }
  function points(value) { return value === null || value === undefined ? "—" : `${value.toFixed(1)} 分`; }
  function ms(value) { return value === null || value === undefined ? "—" : `${(value/1000).toFixed(3)} s`; }
  function row(cells) {
    const tr = document.createElement("tr");
    cells.forEach(text => { const td = document.createElement("td"); td.textContent = text; tr.appendChild(td); });
    return tr;
  }
  function renderReport(report) {
    const result = report.foot_metrics;
    $("foot-report-content").hidden = !result || !["complete","partial"].includes(result.status);
    if (!result) { $("foot-report-notice").textContent = report.foot_analysis ? "正在计算并保存本次脚步指标…" : "本次未启用脚步评估，或该记录创建于脚步评估功能上线之前。"; return; }
    if (result.status === "unavailable") { $("foot-report-notice").textContent = `脚步指标未评估：${result.reason}。`; return; }
    $("foot-report-notice").textContent = `${result.status === "partial" ? "仅保留中断前可评估的候选。" + result.reason + "。" : ""}${result.notice}${result.events.length > 200 ? "界面列出前 200 个事件；导出 JSON 包含全部记录。" : ""}`;
    $("foot-report-hit").textContent = percent(result.hit.score);
    $("foot-report-hit-detail").textContent = `命中 ${result.hit.hit} / 有效 ${result.hit.valid} 次；未命中 ${result.hit.miss} 次`;
    $("foot-report-rhythm").textContent = points(result.rhythm.score);
    $("foot-report-rhythm-detail").textContent = result.rhythm.valid ? `${result.rhythm.stable} / ${result.rhythm.valid} 个间隔稳定；${result.rhythm.scored_segments} 个方向片段参与评分` : "样本不足；每个方向至少需要 10 个有效间隔";
    $("foot-report-quality").textContent = percent(result.hit.candidate_validity_pct);
    $("foot-report-quality-detail").textContent = `未评估 ${result.hit.unknown} 个候选；不是实际脚步检出率`;
    const conf = result.config;
    $("foot-report-config").textContent = `目标 ${conf.inner_m}–${conf.outer_m} m · 检测半径 ${conf.detect_m} m · 节奏允许波动 ±${conf.tolerance_pct}%（至少一帧时间容差）· 排除规定换向与组间休息`;
    $("foot-report-segments").replaceChildren(...result.segments.map(part => row([`第 ${part.round} 组 / ${directionName[part.direction]}`,`${part.hit.hit} / ${part.hit.valid}`,percent(part.hit.score),ms(part.rhythm.reference_ms),`${part.rhythm.stable} / ${part.rhythm.valid}`,part.rhythm.score === null ? "样本不足" : points(part.rhythm.score)])));
    $("foot-report-events").replaceChildren(...result.events.slice(0,200).map(event => row([`${event.id} / #${event.track_id}`,`${event.round} / ${directionName[event.direction]}`,new Date(event.time_ms).toLocaleTimeString("zh-CN",{timeZone:"Asia/Hong_Kong",hour12:false,hour:"2-digit",minute:"2-digit",second:"2-digit",fractionalSecondDigits:3}),`${event.distance_m.toFixed(3)} m`,event.valid ? (event.hit ? "命中" : "未命中") : `未评估：${event.reason}`])));
    const intervals = result.segments.flatMap(part => [...part.rhythm.intervals.map(value => ({...value,round:part.round,direction:part.direction})),...part.rhythm.excluded_intervals.map(value=>({...value,round:part.round,direction:part.direction}))]);
    $("foot-report-intervals").replaceChildren(...intervals.slice(0,200).map(value=>row([`${value.round} / ${directionName[value.direction]}`,`${value.from_event} → ${value.to_event}`,ms(value.interval_ms),ms(value.tolerance_ms),value.reason ? `未评估：${value.reason}` : value.stable ? "稳定" : "不稳定"])));
  }
  function drawing() {
    return $("foot-overlay").checked && document.body.classList.contains("training-view") && !document.body.classList.contains("report-view") && (enabled() || session?.foot_analysis);
  }
  function drawRing(ctx, view) {
    if (!drawing()) return;
    const conf = active() && analysis ? analysis.config : settings();
    if (!Object.values(conf).every(Number.isFinite)) return;
    const {cx,cy,scale,outer} = view;
    ctx.save();
    ctx.beginPath(); ctx.arc(cx,cy,outer,0,Math.PI*2); ctx.clip();
    ctx.beginPath(); ctx.arc(cx,cy,conf.outer_m*scale,0,Math.PI*2);ctx.arc(cx,cy,conf.inner_m*scale,0,Math.PI*2,true);
    ctx.fillStyle="#a9d3681c";ctx.fill("evenodd");
    ctx.strokeStyle="#b3d77c";ctx.lineWidth=1;ctx.setLineDash([5,5]);
    for (const r of [conf.inner_m,conf.outer_m]) {ctx.beginPath();ctx.arc(cx,cy,r*scale,0,Math.PI*2);ctx.stroke();}
    ctx.strokeStyle="#7da4b280";ctx.setLineDash([2,7]);ctx.beginPath();ctx.arc(cx,cy,conf.detect_m*scale,0,Math.PI*2);ctx.stroke();
    ctx.setLineDash([]);ctx.fillStyle="#c0d994";ctx.font="10px ui-monospace,monospace";ctx.textAlign="left";
    ctx.fillText(`目标 ${conf.inner_m}–${conf.outer_m} m`,cx+8,cy+Math.min(conf.outer_m*scale,outer)-10);
    ctx.restore();
  }
  function drawTracks(ctx, view) {
    if (!drawing() || !model || model.time_ms !== snapshot.frame?.received_at_ms) return;
    const {cx,cy,scale,outer,radius}=view;
    ctx.save();ctx.beginPath();ctx.arc(cx,cy,outer,0,Math.PI*2);ctx.clip();
    for (const track of model.tracks) {
      if(track.distance_m>radius) continue;
      const x=cx+track.x*scale,y=cy-track.y*scale;
      ctx.strokeStyle=track.id%2?"#f8c67f":"#b5a8ff";ctx.fillStyle=ctx.strokeStyle;ctx.lineWidth=2;
      ctx.beginPath();ctx.arc(x,y,9,0,Math.PI*2);ctx.stroke();ctx.beginPath();ctx.arc(x,y,3,0,Math.PI*2);ctx.fill();
      ctx.font="11px ui-monospace,monospace";ctx.textAlign="left";ctx.fillText(`#${track.id} ${track.distance_m.toFixed(2)}m`,x+13,y-12);
    }
    ctx.restore();
  }
  $("foot-calibrate").addEventListener("click",calibrate);
  $("foot-close").addEventListener("click",async()=>{try{analysis=await post(`/api/foot-analyses/${analysis.id}/close`,{});render();}catch(error){notice=error.message;render();}});
  $("foot-overlay").addEventListener("change",schedulePaint);
  $("foot-enabled").addEventListener("change",()=>{render();schedulePaint();window.dispatchEvent(new CustomEvent("foot-readiness"));});
  Object.values(controls).forEach(id=>$(id).addEventListener("input",changed));
  window.addEventListener("lidar-state",onFrame);
  window.addEventListener("training-show-report",render);
  setInterval(poll,600);
  let stored=null;try{stored=localStorage.getItem(storageKey);}catch(_){}
  if(stored)restore(stored);
  return {configure,canBegin,attach,onSession,renderReport,onView:render,drawRing,drawTracks};
})();

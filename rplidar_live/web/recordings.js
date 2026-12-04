"use strict";

function recordingTime(timestamp) {
  return new Date(timestamp).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3, hour12: false });
}

function durationText(milliseconds, precise = false) {
  const total = Math.max(0, milliseconds || 0);
  const minutes = Math.floor(total / 60000);
  const seconds = Math.floor(total / 1000) % 60;
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}${precise ? "." + String(Math.floor(total % 1000)).padStart(3, "0") : ""}`;
}

async function historyJSON(path, options) {
  const response = await fetch(path, { cache: "no-store", ...options });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "读取记录失败");
  return body;
}

let historyFilters = new URLSearchParams();

if (!playbackID) {
  let recordPending = false;
  let listItems = [];
  let listTotal = 0;
  let listRequest = 0;
  let previousRecordingKey = null;

  function recordingFeedback(message, id = "record-feedback") {
    $(id).textContent = message || "";
    $(id).hidden = !message;
  }

  function renderRecorder() {
    const recording = snapshot.recording || { active: false, session: null, last: null };
    const active = recording.active;
    const button = $("record-toggle");
    button.textContent = active ? "■ 结束录制" : "● 开始录制";
    button.classList.toggle("recording", active);
    button.disabled = !serviceConnected || recordPending || (!active && snapshot.status !== "scanning");
    $("recording-bar").classList.toggle("is-recording", active);
    $("record-indicator").classList.toggle("active", active);
    $("record-state-label").textContent = active ? "正在保存" : "未开启";
    if (active) {
      const session = recording.session;
      $("record-progress").textContent = `${durationText(Date.now() - session.started_at_ms)} · 已保存 ${session.frame_count.toLocaleString()} 帧 · 关闭网页仍继续记录`;
      const row = document.getElementById(`record-meta-${session.id}`);
      if (row) row.textContent = `${durationText(Date.now() - session.started_at_ms)} · ${session.frame_count.toLocaleString()} 帧 · ${session.point_count.toLocaleString()} 个非零点`;
    } else if (recording.last) {
      $("record-progress").textContent = `已保存 ${recordingTime(recording.last.started_at_ms)} · ${recording.last.frame_count.toLocaleString()} 帧`;
    } else {
      $("record-progress").textContent = snapshot.status === "scanning" ? "点击开始，只保存开启之后收到的帧。" : "先开始扫描，再选择是否录制。未开启时不保存帧。";
    }
    if (snapshot.recording_error) recordingFeedback(snapshot.recording_error);
    const key = `${active}:${recording.session?.id || ""}:${recording.last?.id || ""}`;
    if (key !== previousRecordingKey) {
      previousRecordingKey = key;
      loadRecordings();
    }
  }

  function makeRow(item) {
    const row = document.createElement("div");
    row.className = "history-row";
    const copy = document.createElement("div");
    if (item.label) {
      const label = document.createElement("div");
      label.className = "history-label";
      label.textContent = item.label;
      copy.appendChild(label);
    }
    const title = document.createElement("div");
    title.className = "history-time";
    title.textContent = recordingTime(item.started_at_ms);
    const status = document.createElement("span");
    status.className = `history-status ${item.status}`;
    status.textContent = { complete: "已保存", interrupted: "中断后保存", recording: "录制中" }[item.status] || item.status;
    title.appendChild(status);
    copy.appendChild(title);
    const meta = document.createElement("div");
    meta.className = "history-meta";
    meta.id = `record-meta-${item.id}`;
    meta.textContent = `${durationText(item.duration_ms)} · ${item.frame_count.toLocaleString()} 帧 · ${item.point_count.toLocaleString()} 个非零点`;
    copy.appendChild(meta);
    if (item.status === "interrupted") {
      const reason = document.createElement("div");
      reason.className = "history-stop-reason";
      reason.textContent = item.stop_reason;
      copy.appendChild(reason);
    }
    row.appendChild(copy);
    const actions = document.createElement("div");
    actions.className = "history-row-actions";
    if (item.status === "recording") {
      const hint = document.createElement("span"); hint.textContent = "结束后可查看"; actions.appendChild(hint);
    } else {
      const view = document.createElement("a");
      view.className = "button secondary";
      view.href = `/?recording=${encodeURIComponent(item.id)}`;
      view.target = "_blank";
      view.rel = "noopener";
      view.textContent = "查看回放";
      view.setAttribute("aria-label", `查看 ${recordingTime(item.started_at_ms)} 的录制`);
      actions.appendChild(view);
      const download = document.createElement("a");
      download.className = "button secondary";
      download.href = `/api/recordings/${encodeURIComponent(item.id)}/download`;
      download.textContent = "下载";
      actions.appendChild(download);
      const post = (path, payload) => historyJSON(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
      const rename = document.createElement("button");
      rename.className = "text-button";
      rename.textContent = "重命名";
      rename.addEventListener("click", async () => {
        const label = prompt("录制名称（最多 80 字，可留空）", item.label || "");
        if (label === null) return;
        recordingFeedback("", "history-feedback");
        try { await post(`/api/recordings/${encodeURIComponent(item.id)}/label`, { label }); await loadRecordings(); }
        catch (error) { recordingFeedback(error.message, "history-feedback"); }
      });
      const remove = document.createElement("button");
      remove.className = "text-button danger";
      remove.textContent = "删除";
      remove.addEventListener("click", async () => {
        if (!confirm(`删除 ${recordingTime(item.started_at_ms)} 的录制（${item.frame_count} 帧）及其真值标注？相关评分会保留，但无法再对照回放修正。此操作不能撤销。`)) return;
        recordingFeedback("", "history-feedback");
        try { await post(`/api/recordings/${encodeURIComponent(item.id)}/delete`, {}); await loadRecordings(); }
        catch (error) { recordingFeedback(error.message, "history-feedback"); }
      });
      actions.append(rename, remove);
    }
    row.appendChild(actions);
    return row;
  }

  async function loadRecordings(append = false) {
    const request = ++listRequest;
    const query = new URLSearchParams(historyFilters);
    query.set("limit", "20");
    query.set("offset", String(append ? listItems.length : 0));
    $("history-more").hidden = true;
    if (!append) {
      $("history-list").replaceChildren();
      $("history-count").textContent = "正在读取录制…";
    }
    let response;
    try { response = await historyJSON(`/api/recordings?${query}`); }
    catch (error) {
      if (request === listRequest) $("history-count").textContent = `无法读取录制：${error.message}`;
      return;
    }
    if (request !== listRequest) return;
    listItems = append ? [...listItems, ...response.items] : response.items;
    listTotal = response.total;
    $("history-count").textContent = `共 ${listTotal} 段 · 按开始时间区分（北京时间）`;
    $("history-list").replaceChildren(...listItems.map(makeRow));
    if (!listItems.length) {
      const empty = document.createElement("p");
      empty.className = "history-empty";
      empty.textContent = historyFilters.size ? "没有符合筛选条件的点云录制。" : "还没有保存的点云录制。";
      $("history-list").appendChild(empty);
    }
    $("history-more").hidden = listItems.length >= listTotal;
  }

  $("record-toggle").addEventListener("click", async () => {
    const action = snapshot.recording?.active ? "stop" : "start";
    recordPending = true;
    recordingFeedback("");
    renderRecorder();
    try {
      const state = await historyJSON(`/api/recordings/${action}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      renderState(state);
      await loadRecordings();
    } catch (error) { recordingFeedback(error.message); }
    finally { recordPending = false; renderRecorder(); }
  });
  $("history-refresh").addEventListener("click", () => loadRecordings());
  $("history-more").addEventListener("click", () => loadRecordings(true));
  window.addEventListener("refresh-history-recordings", () => loadRecordings());
  window.addEventListener("lidar-state", renderRecorder);
  setInterval(renderRecorder, 1000);
  renderRecorder();
} else {
  document.body.classList.add("playback");
  document.title = `${document.title} · 历史回放`;
  document.querySelector(".brand p").textContent = "独立查看 · 已保存的帧数据";
  document.querySelector(".plot-toolbar h2").textContent = "历史点云";
  $("radar").setAttribute("aria-label", "已保存的历史雷达点云，以雷达为原点的二维测距分布");
  document.querySelector(".canvas-label.top-left").lastChild.textContent = " 已保存测距点";
  $("playback-bar").hidden = false;
  document.querySelector(".metrics .metric:first-child > span").textContent = "录制平均帧率";
  document.querySelector(".metrics .metric:first-child > p").textContent = "按原始帧接收时间计算";
  document.querySelector(".metrics .metric:last-child > span").textContent = "当前来源";
  let metadata = null;
  let current = null;
  let index = 0;
  let playing = false;
  let generation = 0;
  let timer = null;

  function controls() {
    $("play-toggle").textContent = playing ? "暂停" : "播放";
    $("play-toggle").disabled = !metadata || metadata.frame_count < 2;
    $("play-previous").disabled = !metadata || index <= 0;
    $("play-next").disabled = !metadata || index >= metadata.frame_count - 1;
    $("play-seek").disabled = !metadata || metadata.frame_count < 2;
    $("play-seek").max = Math.max(0, (metadata?.frame_count || 1) - 1);
    $("play-seek").value = index;
    $("play-position").textContent = `${metadata?.frame_count ? index + 1 : 0} / ${metadata?.frame_count || 0} 帧`;
  }

  function paint(payload) {
    current = payload.frame;
    index = payload.index;
    serviceConnected = true;
    const state = {
      status: playing ? "replaying" : "paused", message: "本段录制的设备信息 · 不连接雷达",
      port: metadata.port, baudrate: metadata.baudrate, device: metadata.device, mode: metadata.mode,
      frame: current, frame_count: metadata.frame_count, recording_index: index,
      scan_hz: metadata.average_hz, error: null,
    };
    renderState(state);
    $("play-offset").textContent = durationText(Math.max(0, current.received_at_ms - (metadata.first_frame_at_ms || current.received_at_ms)), true);
    $("last-update").textContent = recordingTime(current.received_at_ms);
    controls();
  }

  function pause() {
    playing = false;
    generation++;
    clearTimeout(timer);
    if (current) paint({ index, frame: current });
    controls();
  }

  async function seek(target) {
    pause();
    const request = generation;
    try {
      const payload = await historyJSON(`/api/recordings/${encodeURIComponent(playbackID)}/frames/${target}`);
      if (request !== generation) return;
      paint(payload);
      showError("");
    } catch (error) { if (request === generation) showError(error.message); }
  }

  async function advance(request) {
    if (!playing || request !== generation) return;
    if (index >= metadata.frame_count - 1) { pause(); return; }
    const began = performance.now();
    try {
      const payload = await historyJSON(`/api/recordings/${encodeURIComponent(playbackID)}/frames/${index + 1}`);
      if (!playing || request !== generation) return;
      const wait = Math.max(0, (payload.frame.received_at_ms - current.received_at_ms) / Number($("play-speed").value) - (performance.now() - began));
      timer = setTimeout(() => {
        if (!playing || request !== generation) return;
        paint(payload);
        advance(request);
      }, wait);
    } catch (error) { if (request === generation) { pause(); showError(error.message); } }
  }

  $("play-toggle").addEventListener("click", async () => {
    if (playing) { pause(); return; }
    if (index >= metadata.frame_count - 1) await seek(0);
    if (!current) return;
    playing = true;
    const request = ++generation;
    paint({ index, frame: current });
    advance(request);
  });
  $("play-previous").addEventListener("click", () => seek(index - 1));
  $("play-next").addEventListener("click", () => seek(index + 1));
  $("play-seek").addEventListener("input", () => seek(Number($("play-seek").value)));
  $("play-speed").addEventListener("change", () => { if (playing) { pause(); $("play-toggle").click(); } });
  window.addEventListener("pagehide", pause);
  window.addEventListener("training-show-report", () => { if (playing) pause(); });
  window.addEventListener("lidar-seek-request", (event) => {
    if (metadata && event.detail.recording_id === playbackID) seek(Math.max(0, Math.min(metadata.frame_count-1, event.detail.index)));
  });

  (async () => {
    try {
      metadata = await historyJSON(`/api/recordings/${encodeURIComponent(playbackID)}`);
      $("playback-title").textContent = recordingTime(metadata.started_at_ms);
      $("playback-details").textContent = `${durationText(metadata.duration_ms)} · ${metadata.frame_count.toLocaleString()} 帧 · ${metadata.point_count.toLocaleString()} 个非零点`;
      $("playback-download").href = `/api/recordings/${encodeURIComponent(playbackID)}/download`;
      const port = document.createElement("option"); port.value = metadata.port; port.textContent = metadata.port || "历史设备";
      $("serial-port").appendChild(port);
      if (metadata.label || metadata.status !== "complete") {
        $("playback-notice").hidden = false;
        $("playback-notice").textContent = [metadata.label, metadata.status === "interrupted" ? metadata.stop_reason : "", metadata.status === "recording" ? "此段仍在录制；当前只查看已保存的帧，重新打开可更新。" : ""].filter(Boolean).join(" · ");
      }
      serviceConnected = true;
      controls();
      if (metadata.frame_count) await seek(0);
      else {
        renderState({ status: "paused", message: "本段未收到帧数据", port: metadata.port, baudrate: metadata.baudrate, device: metadata.device, mode: metadata.mode, frame: null, frame_count: 0, error: null });
        $("empty-state").querySelector("h3").textContent = "本段没有帧数据";
        $("empty-state").querySelector("p").textContent = "录制在下一帧到达之前结束，已保留本段时间信息。";
      }
    } catch (error) {
      $("playback-title").textContent = "无法打开这段录制";
      $("empty-state").querySelector("h3").textContent = "未找到可回放的数据";
      $("empty-state").querySelector("p").textContent = error.message;
      showError(error.message);
    }
  })();
}

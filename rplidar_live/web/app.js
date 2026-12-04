"use strict";

const $ = (id) => document.getElementById(id);
const playbackID = new URLSearchParams(window.location.search).get("recording");
const canvas = $("radar");
const context = canvas.getContext("2d");
let snapshot = { status: "stopped", frame: null, frame_count: 0 };
let serviceConnected = false;
let requestPending = false;
let radius = 3;
let nominalOnly = true;
let projected = [];
let hoverPoint = null;
let paintPending = false;
let canvasWidth = 0;
let canvasHeight = 0;
let knownPorts = [];
let lastFrameID = null;

const states = {
  stopped: ["已停止", "neutral"], starting: ["正在启动", "pending"],
  scanning: ["实时采集中", "live"], stopping: ["正在停止", "pending"], error: ["设备异常", "error"],
  replaying: ["历史播放中", "live"], paused: ["历史回放", "neutral"],
};

function updateBadge(label, kind) {
  const badge = $("connection-badge");
  badge.className = `badge ${kind}`;
  badge.lastElementChild.textContent = label;
}

function updateControls() {
  const running = ["starting", "scanning", "stopping"].includes(snapshot.status);
  $("start").disabled = !serviceConnected || requestPending || running || !knownPorts.length;
  $("stop").disabled = !serviceConnected || requestPending || !running || snapshot.status === "stopping";
  $("serial-port").disabled = running || requestPending;
  const network = /^(wifi|tcp):/.test($("serial-port").value);
  $("baudrate").disabled = running || requestPending || network;
  $("baudrate").hidden = network;
  $("baudrate-label").hidden = network;
  $("wifi-address-row").hidden = !network;
  $("wifi-address").disabled = running || requestPending || Boolean(playbackID);
  $("refresh-ports").disabled = running || requestPending;
  $("download").disabled = !snapshot.frame || !serviceConnected;
  $("quick-toggle").textContent = running ? "停止扫描" : "开始扫描";
  $("quick-toggle").classList.toggle("is-running", running);
  $("quick-toggle").disabled = !serviceConnected || requestPending || snapshot.status === "stopping" || (!running && !knownPorts.length);
  if (playbackID) {
    for (const id of ["start", "stop", "serial-port", "baudrate", "refresh-ports", "quick-toggle"]) $(id).disabled = true;
  }
}

function showError(message) {
  $("error-panel").textContent = message || "";
  $("error-panel").hidden = !message;
}

function renderState(state) {
  snapshot = state;
  const [label, kind] = states[state.status] || states.error;
  updateBadge(label, kind);
  $("device-message").textContent = (state.message || "") + (state.wifi_endpoint ? ` · ${state.wifi_endpoint.replace("tcp://", "")}` : "");
  const network = state.transport === "wifi" || /^(wifi|tcp):/.test(state.port || "");
  showError(state.error ? `采集提示：${state.error}。${network ? "请确认热点已开启，Mac 与 ESP32 连接同一热点，雷达已接 ESP32 OTG 口。" : "请确认 USB 已连接、串口未被其他程序占用，A1 波特率为 115200。"}` : "");
  const device = state.device;
  $("device-health").textContent = device ? (device.health === 0 ? "正常" : `警告 ${device.health}`) : "—";
  $("device-health").className = device && device.health === 0 ? "healthy" : "";
  $("device-firmware").textContent = device?.firmware || "—";
  $("device-mode").textContent = state.mode?.name || "—";
  if (["stopped", "error"].includes(state.status)) {
    $("baudrate").value = String(state.baudrate || 115200);
  }
  $("scan-hz").innerHTML = `${(state.status === "scanning" || playbackID) && state.scan_hz ? Number(state.scan_hz).toFixed(1) : "—"} <small>Hz</small>`;
  const frame = state.frame;
  if (frame) {
    $("point-count").innerHTML = `${frame.points.length.toLocaleString()} <small>点</small>`;
    $("raw-count").textContent = `原始 ${frame.raw_count} · 零距离 ${frame.zero_count}`;
    $("frame-caption").textContent = playbackID ? `第 ${state.recording_index + 1} / ${state.frame_count} 帧` : `本次已接收 ${state.frame_count.toLocaleString()} 帧`;
    $("frame-summary").textContent = `FRAME ${String(frame.id).padStart(5, "0")} · ${frame.points.length} 个非零测距点`;
    $("last-update").textContent = `接收于 ${new Date(frame.received_at_ms).toLocaleTimeString("zh-CN", { hour12: false })}`;
  } else {
    $("point-count").innerHTML = "— <small>点</small>";
    $("raw-count").textContent = "等待扫描数据";
    $("frame-caption").textContent = "尚未收到扫描帧";
    $("frame-summary").textContent = "等待第一帧";
    $("last-update").textContent = "—";
  }
  if (frame?.id !== lastFrameID) {
    hoverPoint = null;
    $("point-tooltip").hidden = true;
    lastFrameID = frame?.id ?? null;
  }
  $("empty-state").hidden = Boolean(frame);
  const emptyTitle = $("empty-state").querySelector("h3");
  const emptyMessage = $("empty-state").querySelector("p");
  emptyTitle.textContent = state.status === "starting" ? "正在连接雷达" : state.status === "error" ? "暂时无法读取雷达" : "准备观察周围环境";
  emptyMessage.textContent = state.status === "starting" ? "正在查询设备信息并等待第一圈扫描…" : state.status === "error" ? "检查设备连接提示后重新开始" : "连接 A1，点击「开始扫描」查看实时点云";
  updateAge();
  updateControls();
  schedulePaint();
  window.dispatchEvent(new CustomEvent("lidar-state", { detail: state }));
}

function updateAge() {
  if (!serviceConnected) {
    updateBadge("服务连接中断", "error");
    $("plot-status").textContent = "等待本机服务重新连接";
    return;
  }
  const frame = snapshot.frame;
  if (playbackID) {
    $("data-age").textContent = frame ? "历史帧" : "—";
    $("plot-status").textContent = snapshot.status === "replaying" ? "历史回放中 · 按原始接收间隔播放" : "历史回放已暂停";
    return;
  }
  const age = frame ? Math.max(0, Date.now() - frame.received_at_ms) : null;
  if (!frame) {
    $("data-age").textContent = "—";
    $("plot-status").textContent = snapshot.status === "starting" ? "正在等待第一帧" : "等待开始扫描";
  } else if (snapshot.status !== "scanning") {
    $("data-age").textContent = "已停止";
    $("plot-status").textContent = "最后一帧 · 采集已停止";
  } else {
    $("data-age").innerHTML = age < 1000 ? `${Math.round(age)} <small>ms 前</small>` : `${(age / 1000).toFixed(1)} <small>s 前</small>`;
    $("plot-status").textContent = age > 1800 ? "等待新数据 · 当前为最后一帧" : "实时更新 · 仅显示当前扫描帧";
    if (age > 1800) updateBadge("等待扫描数据", "pending");
  }
}

async function refreshPorts() {
  const response = await fetch("/api/config", { cache: "no-store" });
  if (!response.ok) throw new Error("无法获取设备列表");
  const config = await response.json();
  const choices = [
    ["wifi://auto", "Wi-Fi · 自动发现 ESP32"],
    ...(config.wifi_devices || []).map((device) => [device.source, `Wi-Fi · ${device.host}`]),
    ...config.ports.map((port) => [port, `USB · ${port}`]),
  ];
  knownPorts = choices.map(([port]) => port);
  const select = $("serial-port");
  const previous = select.value || snapshot.port;
  select.replaceChildren();
  for (const [port, label] of choices) {
    const option = document.createElement("option");
    option.value = port;
    option.textContent = label;
    select.appendChild(option);
  }
  if (!knownPorts.length) {
    const option = document.createElement("option");
    option.value = "";
    option.textContent = "未发现 USB 串口";
    select.appendChild(option);
  } else if (knownPorts.includes(previous)) {
    select.value = previous;
  }
  updateControls();
}

async function command(path, payload = {}) {
  requestPending = true;
  updateControls();
  try {
    const response = await fetch(path, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    const state = await response.json();
    if (!response.ok) throw new Error(state.error || "操作失败");
    renderState(state);
  } catch (error) {
    showError(error.message);
  } finally {
    requestPending = false;
    updateControls();
  }
}

function connectionPayload() {
  let port = $("serial-port").value;
  if (/^(wifi|tcp):/.test(port) && $("wifi-address").value.trim()) {
    const address = $("wifi-address").value.trim();
    port = address.startsWith("tcp://") ? address : `tcp://${address}`;
  }
  return { port, baudrate: Number($("baudrate").value) };
}
$("serial-port").addEventListener("change", updateControls);
$("start").addEventListener("click", () => command("/api/start", connectionPayload()));
$("stop").addEventListener("click", () => command("/api/stop"));
$("quick-toggle").addEventListener("click", () => {
  if (["starting", "scanning"].includes(snapshot.status)) command("/api/stop");
  else command("/api/start", connectionPayload());
});
$("refresh-ports").addEventListener("click", () => refreshPorts().catch((error) => showError(error.message)));
$("download").addEventListener("click", () => {
  if (playbackID && snapshot.frame) {
    const frame = snapshot.frame;
    const lines = ["frame_id,host_received_at_ms,estimated_scan_start_us,angle_deg,distance_mm,quality_raw,x_m,y_m,within_nominal_range"];
    for (const [angle, distance, quality] of frame.points) {
      const radians = angle * Math.PI / 180;
      lines.push([frame.id, frame.received_at_ms, frame.estimated_scan_start_us, angle, distance, quality,
        (distance / 1000 * Math.cos(radians)).toFixed(6), (distance / 1000 * Math.sin(radians)).toFixed(6), Number(distance >= 150 && distance <= 12000)].join(","));
    }
    const url = URL.createObjectURL(new Blob([lines.join("\n") + "\n"], { type: "text/csv;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `rplidar_${playbackID}_frame_${snapshot.recording_index + 1}.csv`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    return;
  }
  const link = document.createElement("a");
  link.href = "/api/frame.csv";
  link.download = "rplidar_scan.csv";
  link.click();
});

function setRadius(value) {
  radius = Number(value);
  $("view-range").value = radius;
  $("range-label").textContent = `${radius} m`;
  $("range-caption").textContent = `显示半径 ${radius} m`;
  document.querySelectorAll("[data-range]").forEach((button) => button.classList.toggle("active", Number(button.dataset.range) === radius));
  hoverPoint = null;
  $("point-tooltip").hidden = true;
  schedulePaint();
}
$("view-range").addEventListener("input", (event) => setRadius(event.target.value));
document.querySelectorAll("[data-range]").forEach((button) => button.addEventListener("click", () => setRadius(button.dataset.range)));
$("nominal-only").addEventListener("change", (event) => { nominalOnly = event.target.checked; schedulePaint(); });

function schedulePaint() {
  if (paintPending) return;
  paintPending = true;
  requestAnimationFrame(() => { paintPending = false; draw(); });
}

function draw() {
  const width = canvasWidth, height = canvasHeight;
  if (!width || !height) return;
  const dpr = window.devicePixelRatio || 1;
  context.setTransform(dpr, 0, 0, dpr, 0, 0);
  context.clearRect(0, 0, width, height);
  const cx = width / 2, cy = height / 2;
  const outer = Math.min(width / 2 - 42, height / 2 - 48);
  const scale = outer / radius;
  context.textAlign = "left";
  context.textBaseline = "middle";
  context.font = "10px ui-monospace, monospace";
  context.strokeStyle = "#254044";
  context.lineWidth = 1;
  for (let ring = 1; ring <= 4; ring++) {
    const r = outer * ring / 4;
    context.beginPath(); context.arc(cx, cy, r, 0, Math.PI * 2); context.stroke();
    context.fillStyle = "#69888a";
    context.fillText(`${Number((radius * ring / 4).toFixed(3))} m`, cx + 7, cy - r + 10);
  }
  context.strokeStyle = "#1b343a";
  for (let degrees = 0; degrees < 180; degrees += 30) {
    const angle = degrees * Math.PI / 180;
    context.beginPath(); context.moveTo(cx - Math.cos(angle) * outer, cy - Math.sin(angle) * outer);
    context.lineTo(cx + Math.cos(angle) * outer, cy + Math.sin(angle) * outer); context.stroke();
  }
  context.strokeStyle = "#3a565b";
  context.beginPath(); context.moveTo(cx - outer, cy); context.lineTo(cx + outer, cy);
  context.moveTo(cx, cy - outer); context.lineTo(cx, cy + outer); context.stroke();
  context.fillStyle = "#89a4a4";
  context.textAlign = "center";
  context.fillText("90° / +y", cx, cy - outer - 17);
  context.fillText("270°", cx, cy + outer + 20);
  context.textAlign = "left";
  context.fillText("0°", cx + outer + 9, cy);
  context.textAlign = "right";
  context.fillText("180°", cx - outer - 9, cy);

  window.radarView = {cx, cy, scale, outer, radius};
  window.Overlay?.drawRing(context, {cx, cy, scale, outer, radius});

  projected = [];
  const frame = snapshot.frame;
  for (const point of frame?.points || []) {
    const [angle, distance, quality] = point;
    const inNominal = distance >= 150 && distance <= 12000;
    if (distance <= 0 || distance > radius * 1000 || (nominalOnly && !inNominal)) continue;
    const radians = angle * Math.PI / 180;
    const x = cx + Math.cos(radians) * distance / 1000 * scale;
    const y = cy - Math.sin(radians) * distance / 1000 * scale;
    projected.push({ x, y, angle, distance, quality });
    context.fillStyle = inNominal ? "#64e4cf" : "#f6ba62";
    context.globalAlpha = snapshot.status === "scanning" || playbackID ? 0.9 : 0.52;
    context.beginPath(); context.arc(x, y, outer > 250 ? 2.2 : 1.9, 0, Math.PI * 2); context.fill();
  }
  context.globalAlpha = 1;
  window.Overlay?.drawTracks(context, {cx, cy, scale, outer, radius});
  window.Annotate?.draw(context, {cx, cy, scale, outer, radius});
  $("visible-count").innerHTML = `${frame ? projected.length.toLocaleString() : "—"} <small>点</small>`;
  context.strokeStyle = "#ebfaf6";
  context.lineWidth = 1.6;
  context.beginPath(); context.moveTo(cx - 6, cy); context.lineTo(cx + 6, cy);
  context.moveTo(cx, cy - 6); context.lineTo(cx, cy + 6); context.stroke();
  context.beginPath(); context.arc(cx, cy, 3, 0, Math.PI * 2); context.fillStyle = "#d6eee7"; context.fill();
  if (hoverPoint) {
    context.strokeStyle = "#fff"; context.lineWidth = 1.5;
    context.beginPath(); context.arc(hoverPoint.x, hoverPoint.y, 6, 0, Math.PI * 2); context.stroke();
  }
}

canvas.addEventListener("pointermove", (event) => {
  const rect = canvas.getBoundingClientRect();
  const x = event.clientX - rect.left, y = event.clientY - rect.top;
  let nearest = null, best = 144;
  for (const point of projected) {
    const distance = (point.x - x) ** 2 + (point.y - y) ** 2;
    if (distance < best) { nearest = point; best = distance; }
  }
  hoverPoint = nearest;
  const tooltip = $("point-tooltip");
  tooltip.hidden = !nearest;
  if (nearest) {
    tooltip.innerHTML = `<strong>${(nearest.distance / 1000).toFixed(3)} m</strong><br><span>角度 ${nearest.angle.toFixed(2)}° · 质量 ${nearest.quality}</span>`;
    tooltip.style.left = `${Math.min(x + 15, canvasWidth - 190)}px`;
    tooltip.style.top = `${Math.max(8, Math.min(y + 15, canvasHeight - 75))}px`;
  }
  schedulePaint();
});
canvas.addEventListener("pointerleave", () => { hoverPoint = null; $("point-tooltip").hidden = true; schedulePaint(); });

new ResizeObserver(() => {
  const rect = $("canvas-shell").getBoundingClientRect();
  canvasWidth = rect.width; canvasHeight = rect.height;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(rect.width * dpr); canvas.height = Math.round(rect.height * dpr);
  schedulePaint();
}).observe($("canvas-shell"));

if (!playbackID) {
const events = new EventSource("/events");
events.addEventListener("open", () => {
  serviceConnected = true;
  refreshPorts().catch((error) => showError(error.message));
  updateControls();
});
events.addEventListener("snapshot", (event) => {
  serviceConnected = true;
  try { renderState(JSON.parse(event.data)); }
  catch (error) { showError(`接收数据失败：${error.message}`); }
});
events.addEventListener("error", () => {
  serviceConnected = false;
  updateAge(); updateControls();
});
setInterval(updateAge, 200);
window.addEventListener("pagehide", () => events.close());
window.addEventListener("pageshow", (event) => { if (event.persisted) window.location.reload(); });
}
if (playbackID) setInterval(updateAge, 200);
$("connection-badge").title = window.location.origin;
document.querySelector(".local-tag").textContent = `本机服务 · ${window.location.port || "80"}`;

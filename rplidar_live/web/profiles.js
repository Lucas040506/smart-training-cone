"use strict";

/* Trainee profiles: shared athlete selects, management list and per-trainee trend chart. */
window.Profiles = (() => {
  let items = [];
  let showArchived = false;
  let selected = null;
  let trend = null;
  let hover = null;
  let selectionRequest = 0;
  let reviewRequest = 0;
  const metricInfo = {
    average_score: { label: "平均时间得分", unit: "分", max: 100 },
    best_seconds: { label: "最快正确组耗时", unit: "s", max: null },
    correctness: { label: "动作正确率", unit: "%", max: 100 },
    hit_score: { label: "目标命中率", unit: "%", max: 100 },
    rhythm_score: { label: "节奏得分", unit: "分", max: 100 },
  };

  async function post(path, payload) {
    return historyJSON(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  }
  async function refresh() {
    try {
      const data = await historyJSON(`/api/athletes${showArchived ? "?archived=1" : ""}`);
      items = data.items;
    } catch (error) { $("profiles-caption").textContent = `无法读取训练者：${error.message}`; }
    renderList();
    window.dispatchEvent(new CustomEvent("athletes-changed"));
  }
  function active() { return items.filter((item) => !item.archived); }
  function fill(select, emptyLabel) {
    const value = select.value;
    const empty = document.createElement("option"); empty.value = ""; empty.textContent = emptyLabel;
    select.replaceChildren(empty, ...active().map((item) => {
      const option = document.createElement("option"); option.value = item.id; option.textContent = item.name; return option;
    }));
    if ([...select.options].some((option) => option.value === value)) select.value = value;
  }
  function renderList() {
    $("profiles-archived").setAttribute("aria-pressed", String(showArchived));
    $("profiles-archived").textContent = showArchived ? "隐藏已归档" : "显示已归档";
    $("profiles-caption").textContent = `${active().length} 位训练者 · 点击姓名查看成绩趋势`;
    $("athlete-list").replaceChildren(...items.map((item) => {
      const row = document.createElement("div");
      row.className = `athlete-item${item.id === selected ? " selected" : ""}${item.archived ? " archived" : ""}`;
      const pick = document.createElement("button"); pick.type = "button"; pick.className = "athlete-name";
      pick.innerHTML = "<strong></strong><small></small>";
      pick.querySelector("strong").textContent = item.name + (item.archived ? "（已归档）" : "");
      pick.querySelector("small").textContent = `${item.reports} 份评分${item.note ? " · " + item.note : ""}`;
      pick.addEventListener("click", () => select(item.id));
      const archive = document.createElement("button"); archive.type = "button"; archive.className = "text-button"; archive.textContent = item.archived ? "恢复" : "归档";
      archive.addEventListener("click", async () => {
        try { await post(`/api/athletes/${item.id}`, { archived: !item.archived }); await refresh(); } catch (error) { alert(error.message); }
      });
      const remove = document.createElement("button"); remove.type = "button"; remove.className = "text-button danger"; remove.textContent = "删除";
      remove.disabled = item.reports > 0; remove.title = item.reports ? "已有评分的训练者只能归档" : "";
      remove.addEventListener("click", async () => {
        if (!confirm(`删除训练者「${item.name}」？`)) return;
        try { await post(`/api/athletes/${item.id}/delete`, {}); if (selected === item.id) { selectionRequest++; selected = null; trend = null; resetReview(); drawTrend(); } await refresh(); }
        catch (error) { alert(error.message); }
      });
      row.append(pick, archive, remove);
      return row;
    }));
    if (!items.length) {
      const empty = document.createElement("p"); empty.className = "history-empty"; empty.textContent = "还没有训练者。添加后，开始训练时可以选择本次的训练者。";
      $("athlete-list").appendChild(empty);
    }
  }
  async function select(id) {
    const request = ++selectionRequest;
    if (id !== selected) {
      trend = null;
      resetReview();
    }
    selected = id;
    renderList();
    try {
      const data = await historyJSON(`/api/athletes/${id}/trend`);
      if (request !== selectionRequest) return;
      if (trend && JSON.stringify(trend.points) !== JSON.stringify(data.points)) resetReview();
      trend = data;
    } catch (error) {
      if (request !== selectionRequest) return;
      trend = null;
      $("trend-caption").textContent = error.message;
    }
    $("coach-review").hidden = !trend?.points.length;
    for (const kind of ["csv", "json"]) {
      const link = $(`trend-export-${kind}`); link.hidden = !trend; link.href = `/api/training-reports/export.${kind}?athlete_id=${encodeURIComponent(id)}`;
    }
    drawTrend();
  }
  function resetReview() {
    reviewRequest++;
    $("coach-review").hidden = true;
    $("coach-review-content").hidden = true;
    $("coach-review-status").textContent = "";
    $("coach-review-generate").disabled = false;
  }
  async function generateReview() {
    if (!selected || !trend?.points.length) return;
    const request = ++reviewRequest;
    const button = $("coach-review-generate");
    const status = $("coach-review-status");
    button.disabled = true;
    status.textContent = "DeepSeek 正在分析训练报告…";
    try {
      const result = await post(`/api/athletes/${selected}/ai-review`, {});
      if (request !== reviewRequest) return;
      for (const [section, points] of Object.entries(result.review)) {
        $("coach-review-" + section).replaceChildren(...points.map((point) => {
          const item = document.createElement("li");
          item.textContent = point.text;
          const references = document.createElement("div");
          references.className = "coach-review-references";
          for (const index of point.reports) {
            const report = result.reports[index - 1];
            const link = document.createElement("button");
            link.type = "button";
            link.className = "text-button";
            link.textContent = `报告 ${index}`;
            link.title = recordingTime(report.saved_at_ms);
            link.addEventListener("click", () => window.dispatchEvent(new CustomEvent("open-report", { detail: { id: report.id } })));
            references.append(link);
          }
          item.append(references);
          return item;
        }));
      }
      $("coach-review-content").hidden = false;
      status.textContent = `基于 ${result.reports.length} 份报告 · 生成于 ${recordingTime(result.generated_at_ms).slice(0, 16)}`;
    } catch (error) {
      if (request === reviewRequest) status.textContent = error.message;
    } finally {
      if (request === reviewRequest) button.disabled = false;
    }
  }
  function series() {
    const key = $("trend-metric").value;
    return (trend?.points || []).map((point, index) => ({ ...point, index, value: point[key] })).filter((point) => Number.isFinite(point.value));
  }
  function layout() {
    const canvas = $("trend-canvas"), rect = canvas.parentElement.getBoundingClientRect();
    return { canvas, width: rect.width, height: rect.height, left: 44, right: 16, top: 16, bottom: 30 };
  }
  function drawTrend() {
    const { canvas, width, height, left, right, top, bottom } = layout();
    if (!width) return;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * dpr); canvas.height = Math.round(height * dpr);
    const ctx = canvas.getContext("2d"); ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, width, height);
    const info = metricInfo[$("trend-metric").value];
    const points = series();
    $("trend-title").textContent = trend ? `${trend.athlete.name} · ${info.label}` : "选择一位训练者";
    if (!trend) { $("trend-caption").textContent = "点击左侧训练者查看历次成绩。"; return; }
    if (!points.length) { $("trend-caption").textContent = `${trend.points.length} 份评分中没有可用的「${info.label}」数据。`; return; }
    const values = points.map((p) => p.value);
    let low = info.max ? 0 : Math.min(...values) * .9, high = info.max || Math.max(...values) * 1.1;
    if (high - low < 1e-6) { high += 1; low = Math.max(0, low - 1); }
    const plotW = width - left - right, plotH = height - top - bottom;
    const x = (i) => left + (points.length === 1 ? plotW / 2 : i / (points.length - 1) * plotW);
    const y = (v) => top + (1 - (v - low) / (high - low)) * plotH;
    ctx.font = "10px ui-monospace,monospace"; ctx.fillStyle = "#8a998d"; ctx.strokeStyle = "#e6ece5"; ctx.lineWidth = 1;
    for (let k = 0; k <= 4; k++) {
      const value = low + (high - low) * k / 4, py = y(value);
      ctx.beginPath(); ctx.moveTo(left, py); ctx.lineTo(width - right, py); ctx.stroke();
      ctx.textAlign = "right"; ctx.textBaseline = "middle"; ctx.fillText(value.toFixed(info.max ? 0 : 1), left - 7, py);
    }
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    const date = (ms) => new Date(ms).toLocaleDateString("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit" });
    ctx.fillText(date(points[0].saved_at_ms), x(0), height - bottom + 9);
    if (points.length > 1) ctx.fillText(date(points.at(-1).saved_at_ms), x(points.length - 1), height - bottom + 9);
    ctx.strokeStyle = "#3a9371"; ctx.lineWidth = 2; ctx.lineJoin = "round";
    ctx.beginPath(); points.forEach((p, i) => (i ? ctx.lineTo(x(i), y(p.value)) : ctx.moveTo(x(i), y(p.value)))); ctx.stroke();
    points.forEach((p, i) => {
      ctx.beginPath(); ctx.arc(x(i), y(p.value), hover === i ? 5.5 : 4, 0, Math.PI * 2);
      ctx.fillStyle = "#3a9371"; ctx.fill(); ctx.lineWidth = 2; ctx.strokeStyle = "#fff"; ctx.stroke();
    });
    if (hover !== null && points[hover]) {
      ctx.strokeStyle = "#b7c6ba"; ctx.lineWidth = 1; ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(x(hover), top); ctx.lineTo(x(hover), height - bottom); ctx.stroke(); ctx.setLineDash([]);
    }
    const last = points.at(-1);
    ctx.fillStyle = "#294f39"; ctx.textAlign = "right"; ctx.textBaseline = "bottom"; ctx.font = "11px ui-monospace,monospace";
    ctx.fillText(`${last.value.toFixed(1)} ${info.unit}`, Math.min(width - right, x(points.length - 1) + 4), y(last.value) - 8);
    const first = points[0];
    const change = points.length > 1 ? last.value - first.value : null;
    $("trend-caption").textContent = `${points.length} 次训练 · 最近 ${last.value.toFixed(1)} ${info.unit}` +
      (change === null ? "" : ` · 较首次 ${change >= 0 ? "+" : ""}${change.toFixed(1)} ${info.unit}`) +
      (info.label.includes("耗时") ? "（越低越快）" : "") + " · 点击数据点打开该次评分";
    trendGeometry = { points, x, y };
  }
  let trendGeometry = null;
  function nearest(event) {
    if (!trendGeometry) return null;
    const rect = $("trend-canvas").getBoundingClientRect(), px = event.clientX - rect.left;
    let best = null, distance = Infinity;
    trendGeometry.points.forEach((p, i) => { const d = Math.abs(trendGeometry.x(i) - px); if (d < distance) { distance = d; best = i; } });
    return distance <= 24 ? best : null;
  }
  $("trend-canvas").addEventListener("pointermove", (event) => {
    const index = nearest(event);
    if (index !== hover) { hover = index; drawTrend(); }
    const tip = $("trend-tip");
    if (index === null) { tip.hidden = true; return; }
    const p = trendGeometry.points[index], info = metricInfo[$("trend-metric").value];
    tip.hidden = false;
    tip.textContent = `${recordingTime(p.saved_at_ms).slice(0, 16)}\n${info.label}：${p.value.toFixed(1)} ${info.unit}\n正确 ${p.correct}/${p.planned} 组 · 目标 ${p.target_seconds} s${p.corrected ? " · 已修正" : ""}`;
    const rect = $("trend-canvas").getBoundingClientRect();
    tip.style.left = `${Math.min(trendGeometry.x(index) + 12, rect.width - 190)}px`;
    tip.style.top = `${Math.max(4, trendGeometry.y(p.value) - 60)}px`;
  });
  $("trend-canvas").addEventListener("pointerleave", () => { hover = null; $("trend-tip").hidden = true; drawTrend(); });
  $("trend-canvas").addEventListener("click", (event) => {
    const index = nearest(event);
    if (index !== null) window.dispatchEvent(new CustomEvent("open-report", { detail: { id: trendGeometry.points[index].report_id } }));
  });
  $("trend-metric").addEventListener("change", drawTrend);
  $("coach-review-generate").addEventListener("click", generateReview);
  new ResizeObserver(drawTrend).observe($("trend-canvas").parentElement);
  $("profiles-archived").addEventListener("click", () => { showArchived = !showArchived; refresh(); });
  $("athlete-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const created = await post("/api/athletes", { name: $("athlete-name").value, note: $("athlete-note").value });
      $("athlete-name").value = ""; $("athlete-note").value = "";
      await refresh(); select(created.id);
    } catch (error) { alert(error.message); }
  });
  async function quickAdd() {
    const name = prompt("新训练者姓名"); if (!name) return null;
    try { const created = await post("/api/athletes", { name }); await refresh(); return created; }
    catch (error) { alert(error.message); return null; }
  }
  refresh();
  return { refresh, fill, quickAdd, select, items: () => items, reload: () => selected && select(selected) };
})();

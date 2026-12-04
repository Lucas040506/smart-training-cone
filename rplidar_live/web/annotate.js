"use strict";

/* Algorithm parameter editor (all pages) and ground-truth annotation / evaluation (replay pages). */
window.ParamsEditor = (() => {
  let described = null;
  async function post(path, payload) {
    return historyJSON(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  }
  function load(data) {
    described = data;
    const form = $("params-form");
    form.replaceChildren(...Object.entries(data.groups).map(([group, title]) => {
      const box = document.createElement("fieldset"); box.className = "params-group";
      const legend = document.createElement("legend"); legend.textContent = title; box.appendChild(legend);
      for (const row of data.schema.filter((item) => item.group === group)) {
        const label = document.createElement("label"); label.className = "param-row"; label.title = row.help;
        const name = document.createElement("span"); name.textContent = row.label;
        let input;
        if (data.choices[row.key]) {
          input = document.createElement("select");
          for (const value of data.choices[row.key]) { const o = document.createElement("option"); o.value = value; o.textContent = { upright: "正装", inverted: "倒装" }[value] || value; input.appendChild(o); }
        } else {
          input = document.createElement("input"); input.type = "number";
          input.min = row.minimum; input.max = row.maximum; input.step = row.step;
        }
        input.dataset.key = row.key;
        input.value = data.values[row.key];
        input.addEventListener("input", () => label.classList.toggle("changed", String(input.value) !== String(data.values[row.key])));
        const unit = document.createElement("em"); unit.textContent = row.unit;
        const help = document.createElement("small"); help.textContent = `${row.help}（默认 ${data.defaults[row.key]}）`;
        label.append(name, input, unit, help);
        box.appendChild(label);
      }
      return box;
    }));
    $("params-summary").textContent = `${data.schema.length} 项 · 算法版本 ${data.version}`;
    window.dispatchEvent(new CustomEvent("params-loaded", { detail: data }));
  }
  function values() {
    const result = {};
    for (const input of $("params-form").querySelectorAll("[data-key]")) {
      result[input.dataset.key] = input.tagName === "SELECT" ? input.value : Number(input.value);
    }
    return result;
  }
  function message(text) { $("params-feedback").textContent = text; }
  $("params-save").addEventListener("click", async () => {
    try { load(await post("/api/params", { values: values() })); message("已保存，之后的训练与分析使用新参数。"); }
    catch (error) { message(error.message); }
  });
  $("params-reset").addEventListener("click", async () => {
    if (!confirm("恢复全部算法参数为默认值？")) return;
    try { load(await post("/api/params/reset", {})); message("已恢复默认参数。"); }
    catch (error) { message(error.message); }
  });
  $("params-background").hidden = Boolean(playbackID);
  $("params-background").addEventListener("click", async () => {
    try { await post("/api/perception/reset", {}); message("正在重新学习场地背景（约 2 秒），请让训练者暂时离开检测范围。"); }
    catch (error) { message(error.message); }
  });
  historyJSON("/api/params").then(load).catch((error) => message(error.message));
  return { load, values, current: () => described?.values };
})();

window.Annotate = (() => {
  if (!playbackID) return { draw() {} };
  const kindName = { step: "落脚", start: "出发", clockwise_end: "顺时针完成", counterclockwise_start: "逆时针开始", end: "本组完成" };
  let items = [];
  let picking = false;
  async function post(path, payload) {
    return historyJSON(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
  }
  function say(text) { $("annotate-feedback").textContent = text; }
  async function load() {
    try { items = (await historyJSON(`/api/recordings/${encodeURIComponent(playbackID)}/annotations`)).items; }
    catch (error) { say(error.message); }
    render();
  }
  function render() {
    $("annotate-count").textContent = `${items.length} 条标注`;
    $("annotate-rows").replaceChildren(...items.map((item) => {
      const tr = document.createElement("tr");
      const cells = [recordingTime(item.time_ms).slice(11), String(item.frame_index + 1), kindName[item.kind], item.x === null ? "—" : `${item.x.toFixed(2)}, ${item.y.toFixed(2)}`];
      cells.forEach((text) => { const td = document.createElement("td"); td.textContent = text; tr.appendChild(td); });
      const td = document.createElement("td");
      const go = document.createElement("button"); go.className = "text-button"; go.textContent = "跳转";
      go.addEventListener("click", () => window.dispatchEvent(new CustomEvent("lidar-seek-request", { detail: { recording_id: playbackID, index: item.frame_index } })));
      const remove = document.createElement("button"); remove.className = "text-button danger"; remove.textContent = "删除";
      remove.addEventListener("click", async () => { try { await post(`/api/annotations/${item.id}/delete`, {}); load(); } catch (error) { say(error.message); } });
      td.append(go, remove); tr.appendChild(td);
      return tr;
    }));
    schedulePaint();
  }
  async function add(payload) {
    if (!snapshot.frame) return;
    try {
      await post(`/api/recordings/${encodeURIComponent(playbackID)}/annotations`, { frame_index: snapshot.recording_index, ...payload });
      say(`已记录第 ${snapshot.recording_index + 1} 帧的「${kindName[payload.kind]}」。`);
      load();
    } catch (error) { say(error.message); }
  }
  function setPicking(value) {
    picking = value;
    $("annotate-step").setAttribute("aria-pressed", String(value));
    $("annotate-step").textContent = value ? "点击点云中的脚位置…（再次点击取消）" : "标注落脚：点击点云";
    canvas.style.cursor = value ? "crosshair" : "";
  }
  $("annotate-step").addEventListener("click", () => setPicking(!picking));
  document.querySelectorAll("[data-boundary]").forEach((button) => button.addEventListener("click", () => add({ kind: button.dataset.boundary })));
  canvas.addEventListener("click", (event) => {
    if (!picking || !window.radarView) return;
    const rect = canvas.getBoundingClientRect();
    const { cx, cy, scale } = window.radarView;
    const x = (event.clientX - rect.left - cx) / scale, y = -(event.clientY - rect.top - cy) / scale;
    add({ kind: "step", x: Number(x.toFixed(4)), y: Number(y.toFixed(4)) });
  });
  $("annotate-run").addEventListener("click", async () => {
    $("annotate-run").disabled = true;
    say("正在用参数编辑器中的值分析整段录制…");
    try {
      const result = await post(`/api/recordings/${encodeURIComponent(playbackID)}/evaluate`, { params: window.ParamsEditor.values(), step_tolerance_ms: Number($("annotate-tolerance").value) });
      const s = result.steps, pct = (v) => v === null ? "—" : `${(v * 100).toFixed(1)}%`;
      $("annotate-result").hidden = false;
      $("eval-precision").textContent = pct(s.precision);
      $("eval-precision-detail").textContent = `${s.matched} 个匹配 / ${s.detected} 个识别出的有效换步`;
      $("eval-recall").textContent = pct(s.recall);
      $("eval-recall-detail").textContent = `${s.matched} 个匹配 / ${s.truth} 个标注落脚 · F1 ${pct(s.f1)}`;
      $("eval-error").textContent = s.time_error_ms.mean === null ? "—" : `${Math.round(s.time_error_ms.mean)} ms`;
      $("eval-error-detail").textContent = `时间误差中位数 ${s.time_error_ms.median === null ? "—" : Math.round(s.time_error_ms.median) + " ms"} · 位置误差均值 ${s.position_error_m.mean === null ? "—" : (s.position_error_m.mean * 100).toFixed(1) + " cm"}`;
      $("annotate-boundaries-wrap").hidden = false;
      const ms = (v) => v === null ? "—" : `${(v / 1000).toFixed(2)} s`;
      $("annotate-boundaries").replaceChildren(...Object.entries(result.boundaries).map(([kind, b]) => {
        const tr = document.createElement("tr");
        [kindName[kind], b.truth, b.detected, b.matched, ms(b.error_ms.mean), ms(b.error_ms.max)].forEach((text) => { const td = document.createElement("td"); td.textContent = String(text); tr.appendChild(td); });
        return tr;
      }));
      say(`已分析 ${result.frames} 帧，自动识别 ${result.rounds.length} 组。满意后可在「算法参数」中保存这些值。`);
    } catch (error) { say(error.message); }
    finally { $("annotate-run").disabled = false; }
  });
  function draw(ctx, { cx, cy, scale }) {
    if (!snapshot.frame || !items.length) return;
    const now = snapshot.frame.received_at_ms;
    ctx.save();
    for (const item of items) {
      if (item.kind !== "step" || Math.abs(item.time_ms - now) > 400) continue;
      const x = cx + item.x * scale, y = cy - item.y * scale;
      ctx.strokeStyle = "#ff8a8a"; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.moveTo(x - 6, y - 6); ctx.lineTo(x + 6, y + 6); ctx.moveTo(x + 6, y - 6); ctx.lineTo(x - 6, y + 6); ctx.stroke();
      ctx.fillStyle = "#ff8a8a"; ctx.font = "10px ui-monospace,monospace"; ctx.fillText("标注", x + 9, y + 14);
    }
    ctx.restore();
  }
  load();
  return { draw, reload: load };
})();

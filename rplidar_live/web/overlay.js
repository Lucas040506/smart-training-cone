"use strict";

/* Draws the target ring, the detected trainee and foot candidates over the point cloud. */
window.Overlay = (() => {
  let ring = { inner_m: 0.6, outer_m: 1.0, detect_m: 2.5 };
  let historyModel = null;
  function enabled() { return $("overlay-toggle").checked; }
  function model() {
    const current = playbackID ? historyModel : snapshot.perception;
    if (!current || !snapshot.frame || current.time_ms !== snapshot.frame.received_at_ms) return null;
    return current;
  }
  function setRing(values) {
    if (values && [values.inner_m, values.outer_m, values.detect_m].every(Number.isFinite)) ring = { ...values };
    schedulePaint();
  }
  function setModel(value) { historyModel = value; schedulePaint(); }
  function drawRing(ctx, { cx, cy, scale, outer }) {
    if (!enabled()) return;
    ctx.save();
    ctx.beginPath(); ctx.arc(cx, cy, outer, 0, Math.PI * 2); ctx.clip();
    ctx.beginPath(); ctx.arc(cx, cy, ring.outer_m * scale, 0, Math.PI * 2); ctx.arc(cx, cy, ring.inner_m * scale, 0, Math.PI * 2, true);
    ctx.fillStyle = "#a9d3681c"; ctx.fill("evenodd");
    ctx.strokeStyle = "#b3d77c"; ctx.lineWidth = 1; ctx.setLineDash([5, 5]);
    for (const r of [ring.inner_m, ring.outer_m]) { ctx.beginPath(); ctx.arc(cx, cy, r * scale, 0, Math.PI * 2); ctx.stroke(); }
    ctx.strokeStyle = "#7da4b280"; ctx.setLineDash([2, 7]);
    ctx.beginPath(); ctx.arc(cx, cy, ring.detect_m * scale, 0, Math.PI * 2); ctx.stroke();
    ctx.setLineDash([]); ctx.fillStyle = "#c0d994"; ctx.font = "10px ui-monospace,monospace"; ctx.textAlign = "left";
    ctx.fillText(`目标 ${ring.inner_m}–${ring.outer_m} m`, cx + 8, cy + Math.min(ring.outer_m * scale, outer) - 10);
    ctx.restore();
  }
  function drawTracks(ctx, { cx, cy, scale, outer, radius }) {
    const current = model();
    if (!enabled() || !current) return;
    ctx.save();
    ctx.beginPath(); ctx.arc(cx, cy, outer, 0, Math.PI * 2); ctx.clip();
    const person = current.person;
    if (person && person.r <= radius) {
      const x = cx + person.x * scale, y = cy - person.y * scale;
      ctx.strokeStyle = "#7fd3ff"; ctx.lineWidth = 1.2; ctx.setLineDash([3, 4]);
      ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(x, y); ctx.stroke(); ctx.setLineDash([]);
      ctx.beginPath(); ctx.arc(x, y, Math.max(10, 0.25 * scale), 0, Math.PI * 2); ctx.stroke();
      ctx.fillStyle = "#7fd3ff"; ctx.beginPath(); ctx.moveTo(x, y - 6); ctx.lineTo(x + 6, y); ctx.lineTo(x, y + 6); ctx.lineTo(x - 6, y); ctx.closePath(); ctx.fill();
      ctx.font = "11px ui-monospace,monospace"; ctx.textAlign = "left";
      ctx.fillText(`训练者 ${person.r.toFixed(2)} m`, x + 14, y + 18);
    }
    for (const track of current.tracks || []) {
      if (track.distance_m > radius) continue;
      const x = cx + track.x * scale, y = cy - track.y * scale;
      ctx.strokeStyle = track.id % 2 ? "#f8c67f" : "#b5a8ff"; ctx.fillStyle = ctx.strokeStyle; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(x, y, 9, 0, Math.PI * 2); ctx.stroke();
      ctx.beginPath(); ctx.arc(x, y, 3, 0, Math.PI * 2); ctx.fill();
      ctx.font = "11px ui-monospace,monospace"; ctx.textAlign = "left";
      ctx.fillText(`#${track.id}${track.moving ? " ↝" : ""}`, x + 12, y - 11);
    }
    ctx.restore();
  }
  $("overlay-toggle").addEventListener("change", schedulePaint);
  return { setRing, setModel, drawRing, drawTracks, model };
})();

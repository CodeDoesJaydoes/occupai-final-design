"use strict";
let operatorToken = "";
let polling = false;
const modeSending = new Set();
const modeErrors = new Map();
const $ = id => document.getElementById(id);
async function request(path, data) {
  const response = await fetch(path, {method:data ? "POST" : "GET", headers:{Authorization:`Bearer ${operatorToken}`, ...(data ? {"Content-Type":"application/json"} : {})}, ...(data ? {body:JSON.stringify(data)} : {}), signal:AbortSignal.timeout(5000)});
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || `Request failed (${response.status})`);
  return value;
}
function cell(text) { const item = document.createElement("td"); item.textContent = text; return item; }
function render(state) {
  const room = state.rooms[0];
  $("count").textContent = room.count === null ? "—" : room.count;
  $("quality").textContent = room.quality_flags.some(f=>f.startsWith('POSSIBLE_MISSED_CROSSINGS:'))
    ? "Uncertain · crossings may be missing. Verify the room count after sensor quality recovers."
    : room.status === "ready" ? "Doorway estimate · nodes reporting" : `Uncertain · ${room.quality_flags.join(" · ")}`;
  $("total").textContent = state.total_events;
  $("online").textContent = `${state.devices.filter(d => d.online).length} / ${state.devices.length}`;
  $("updated").textContent = `Updated ${new Date(state.server_time_utc).toLocaleTimeString()}`;
  $("initial").max = room.capacity;
  $("devices").replaceChildren(...state.devices.map(device => {
    const box = document.createElement("article"); box.className = "device";
    const title = document.createElement("b"); title.textContent = `${device.node_id} / ${device.door_id}`;
    const status = document.createElement("p"); status.className = device.online && device.state === "ready" ? "good" : "bad";
    status.textContent = device.online ? device.state : "Offline · no recent heartbeat";
    const details = document.createElement("p"); details.textContent = `Buffered: ${device.diagnostics.queued_events ?? "—"} · Lost: ${device.diagnostics.lost_events ?? "—"} · ${device.firmware_version || "Firmware not reported"}`;
    const calibration = document.createElement("p"); calibration.textContent = `Calibration: ${device.diagnostics.config_version || "Not reported"}${device.sequence_gap ? " · Missing event sequence" : ""}`;
    const mode = document.createElement("p");
    const zones = device.diagnostics.resolution;
    mode.textContent = [16,64].includes(zones) ? `Mode: ${zones===16?'4×4':'8×8'} · Valid zones: ${device.diagnostics.valid_zones ?? '—'}/${zones}` : 'Mode not reported';
    const buttons = document.createElement("div"); buttons.className='sensor-mode-buttons';
    for (const resolution of [16,64]) {
      const button=document.createElement('button'); button.type='button';button.textContent=resolution===16?'4×4':'8×8';
      button.setAttribute('aria-pressed',String(zones===resolution));
      button.disabled=!device.online || device.diagnostics.resolution_control!==1 || device.diagnostics.time_synced!==true || !device.diagnostics.sensor_ready || device.diagnostics.queued_events>0 || ['calibrating','queue_full','storage_error'].includes(device.state) || zones===resolution || device.mode_control?.status==='pending' || modeSending.has(device.node_id);
      button.addEventListener('click',()=>switchSensorMode(device.node_id,resolution));buttons.append(button);
    }
    const message=document.createElement('p');message.setAttribute('role','status');
    message.textContent=modeErrors.get(device.node_id) || (device.mode_control?.status==='pending' ? 'Switch requested · waiting for the sensor to confirm.' : device.mode_control?.status==='failed' ? `Mode change failed: ${device.mode_control.error}` : device.mode_control?.status==='expired' ? 'Mode request expired. Check the connection and try again.' : device.diagnostics.resolution_control!==1 ? 'Mode controls need updated sensor firmware.' : 'Switching modes clears calibration. Calibrate the empty doorway again before counting.');
    box.append(title,status,details,calibration,mode,buttons,message);
    const quality=device.sensor_quality;
    if(quality?.monitor) {
      const q=quality.monitor,p=document.createElement('p');
      p.textContent=`Measurements: ${q.state} · Valid cells by row: ${q.valid_per_row.join(' / ')} (4 each)`;
      box.append(p);
      const metrics=document.createElement('p');
      metrics.textContent=`Ambient maximum: ${q.ambient_max_kcps_spad ?? '—'} kcps/SPAD · Return minimum: ${q.signal_min_kcps_spad ?? '—'} kcps/SPAD · Distance uncertainty maximum: ${q.sigma_max_mm ?? '—'} mm`;
      box.append(metrics);
    }
    if(quality?.uncertain) {
      const warning=document.createElement('p');warning.className='bad';
      warning.textContent='Crossings may be missing. Sensor recovery keeps this warning until you set a verified room count.';
      box.append(warning);
    }
    return box;
  }));
  $("events").replaceChildren(...state.events.map(event => {
    const flags=(event.quality_flags||[]).filter(f=>f!=='LOW_CONFIDENCE'||(typeof event.confidence==='number'&&Number.isFinite(event.confidence)&&event.confidence>=0&&event.confidence<0.5));
    const row = document.createElement("tr"); row.append(cell(new Date(event.server_received_at_utc).toLocaleTimeString()),cell(event.door_id),cell(event.direction),cell(event.sequence),cell(flags.join(", ") || "—")); return row;
  }));
  if (!state.events.length) { const row = document.createElement("tr"); const td = cell("No crossings received yet."); td.colSpan=5; row.append(td); $("events").append(row); }
}
async function switchSensorMode(node,resolution) {
  if(modeSending.has(node))return;
  modeSending.add(node);modeErrors.delete(node);
  try {await request('/api/v1/sensor-mode',{node_id:node,resolution});}
  catch(error) {modeErrors.set(node,error.message);}
  finally {modeSending.delete(node);await refresh();}
}
async function refresh() {
  if (!operatorToken || polling) return;
  polling = true;
  try { render(await request("/api/v1/state")); $("notice").textContent="Connected to the local sensor network."; }
  catch(error) { $("notice").textContent=error.message; $("quality").textContent="Server unavailable · last displayed count may be stale"; }
  finally { polling=false; }
}
$("connect").addEventListener("click", () => { operatorToken=$("token").value.trim(); $("token").value=""; refresh(); });
$("reconcile").addEventListener("submit", async event => {
  event.preventDefault();
  if (!operatorToken) { $("notice").textContent="Connect with your operator token first."; return; }
  const button=event.target.querySelector("button"); button.disabled=true;
  try { await request("/api/v1/reconciliations", {room_id:"room-1",count:Number($("initial").value),reason:$("reason").value.trim()}); await refresh(); }
  catch(error) { $("notice").textContent=error.message; }
  finally { button.disabled=false; }
});
setInterval(refresh, 500);

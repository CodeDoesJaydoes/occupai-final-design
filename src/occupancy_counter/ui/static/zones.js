'use strict';
// Shared by the overview and live-zone pages. Recovery uses real health reports;
// rechecking or opening the guide never resets the sensor or acknowledges gaps.
const SensorRecovery = (() => {
  function describe(state, roomId, elapsed = 0) {
    const room = state?.rooms?.find(r => r.room_id === roomId);
    const devices = state?.devices?.filter(d => d.room_id === roomId) || [];
    const receiver = Boolean(state?.available && state.receiver_online && elapsed <= 5);
    const issues = [];
    const add = (title, detail) => issues.push({title, detail});
    let fault = false;
    let canVerify = receiver && devices.length > 0;
    if (!receiver) {
      add('Local receiver unavailable', 'Run OccupAI from the workspace launcher, then check again. Saved records remain available; restarting the sensor will not restart the receiver.');
      fault = true;
    }
    if (!devices.length && state?.available) {
      add('No sensor assigned', 'Add a doorway from the live overview to connect a sensor to this room.');
      fault = true;
    }
    for (const node of devices) {
      const name = node.door_name && !/^door-/.test(node.door_name)
        ? node.door_name : (node.door_id || 'Doorway').replace(/^door-/, 'Doorway ');
      const label = `${name} · ${node.node_id}`;
      const diag = node.diagnostics || {};
      const quality = node.sensor_quality?.monitor;
      const coverageUsable = node.counting_coverage_usable === true || !quality || quality.state === 'normal';
      const online = node.online && node.age_seconds != null && node.age_seconds + elapsed <= 30;
      canVerify &&= online && node.state === 'ready' && diag.sensor_ready !== false
        && coverageUsable && (!['coverage16-v2','coverage12-v3'].includes(quality?.policy) || diag.counter_state === 'ARMED')
        && !diag.queued_events && !node.sequence_gap && !diag.lost_events;
      if (!online) {
        add(`${label}: offline`, 'Check the ESP32 power and its connection to the same local Wi-Fi network as this Mac. Allow up to 30 seconds for a new heartbeat.');
        fault = true;
      } else if (node.state === 'sensor_error' || diag.sensor_ready === false) {
        add(`${label}: sensor read fault`, 'Check sensor power and cable connections. If the fault persists, follow the restart guide below.');
        fault = true;
      } else if (node.state === 'uncalibrated' || node.state === 'calibrating') {
        add(`${label}: ${node.state === 'calibrating' ? 'calibration in progress' : 'calibration required'}`, 'Keep the entire doorway view empty and complete the device calibration before counting. A restart does not calibrate the sensor.');
        fault = true;
      } else if (['queue_full', 'storage_error'].includes(node.state)) {
        add(`${label}: ${node.state === 'queue_full' ? 'event buffer full' : 'storage fault'}`, 'Keep the receiver running so saved events can be delivered. Check power and storage before restarting.');
        fault = true;
      } else if (quality?.state === 'degraded' && coverageUsable) {
        add(`${label}: partial sensor coverage`, quality.policy === 'coverage12-v3'
          ? `Primary rows: ${quality.valid_per_row.slice(0,3).join(' / ')} out of 4 each. Coverage meets the counting rule. Bottom row: ${quality.valid_per_row[3]}/4; optional supporting evidence.`
          : `Valid cells by row: ${quality.valid_per_row.join(' / ')} out of 4 each. Coverage meets the installed counting rule; all 16 zones contribute when valid.`);
      } else if (quality && quality.state !== 'normal') {
        add(`${label}: coverage needs attention`, `Valid cells in the ${quality.valid_per_row.length} counting rows: ${quality.valid_per_row.join(' / ')} out of 4 each. Keep the view clear, inspect the live zones, and check mounting and power. Wait for usable coverage and a clear doorway before verifying the room count.`);
        fault = true;
      } else if (receiver) {
        add(`${label}: ${quality ? 'measurements normal' : 'sensor ready; measurement quality not reported'}`, `Last heartbeat ${Math.max(0, Math.round(node.age_seconds + elapsed))} seconds ago. ${diag.valid_zones ?? '—'}/${diag.resolution ?? '—'} valid zones reported.`);
      }
      if (['coverage16-v2','coverage12-v3'].includes(quality?.policy) && diag.counter_state && diag.counter_state !== 'ARMED') add('Counter waiting for a clear doorway', `Current state: ${diag.counter_state}. Counting confirmation is retained; the counter will rearm when its clear-view rule is met.`);
      if (diag.queued_events) add('Events waiting to upload', `${diag.queued_events} buffered events. Wait for delivery before restarting or verifying the count.`);
      if (node.sequence_gap) add('Missing event sequence', 'Resolve the missing events before verifying the room count.');
      if (diag.lost_events) add('Lost events reported', `${diag.lost_events} events were lost. Physically verify the room count after the sensor recovers.`);
    }
    const uncertain = Boolean(room?.quality_flags?.some(f => f.startsWith('POSSIBLE_MISSED_CROSSINGS:') && !devices.some(d => f===`POSSIBLE_MISSED_CROSSINGS:${d.node_id}` && d.sensor_quality?.notice_uncertain===false))
      || devices.some(d => d.sensor_quality?.notice_uncertain ?? d.sensor_quality?.uncertain));
    const verifyNeeded = Boolean(room && (uncertain || room.count == null));
    if (!uncertain && room?.count == null) add('Starting count required', 'Count the people currently in the room and save a starting count.');
    const unvalidated = Boolean(room?.quality_flags?.some(f => f.startsWith('COUNTING_UNVALIDATED:'))
      || devices.some(d => d.diagnostics?.counting_validated === false && !d.counting_confirmation?.confirmed));
    const partialOnly = room?.quality_flags?.length > 0 && room.quality_flags.every(f => devices.some(d => (f === `SENSOR_QUALITY:${d.node_id}:degraded` && d.counting_coverage_usable === true) || (f===`POSSIBLE_MISSED_CROSSINGS:${d.node_id}` && d.sensor_quality?.notice_uncertain===false)));
    const attention = fault || verifyNeeded || unvalidated || Boolean(room && room.status !== 'ready' && !partialOnly);
    const title = !receiver ? 'Check the sensor connection' : fault ? 'Sensor needs attention'
      : verifyNeeded ? 'Verify the room count' : unvalidated ? 'Sensor connected · accuracy review pending' : 'Sensor connected';
    const summary = !receiver ? 'The local receiver is unavailable. Start with the connection checks below.'
      : fault ? 'Follow the checks below for the current sensor report.'
      : verifyNeeded ? 'The sensor is connected. Update the room count after checking how many people are inside.'
      : unvalidated ? 'The sensor is reporting. Counting accuracy still needs physical validation.'
      : 'The receiver is connected. Check the latest sensor report below.';
    return {room, devices, receiver, issues, attention, title, summary, verifyNeeded, canVerify, fault};
  }

  function mount(root, {refresh, verify} = {}) {
    root.className = 'card sensor-recovery';
    root.innerHTML = `<div class="recovery-heading"><div><span class="eyebrow">SENSOR CARE</span><h2 id="sensorCareTitle">Checking sensor health…</h2></div><span class="subtle-badge" data-care-badge>CHECKING</span></div>
      <p data-care-summary></p><ul class="recovery-issues" data-care-issues></ul>
      <div class="recovery-actions"><button class="button button-secondary" type="button" data-care-check>↻ Check again</button><a class="button button-secondary" href="/zones" data-care-zones>Inspect live zones ↗</a><button class="button button-primary" type="button" data-care-verify hidden>Verify room count</button><button class="button button-secondary" type="button" data-care-restart>↻ Restart sensor</button></div>
      <p class="recovery-feedback" data-care-feedback role="status"></p>
      <p class="recovery-feedback" data-care-restart-feedback role="status"></p>
      <dialog class="sensor-restart-dialog" aria-labelledby="sensorRestartTitle"><div class="dialog-top"><h2 id="sensorRestartTitle">Restart the sensor</h2><button class="icon-button" type="button" aria-label="Close restart guide" data-care-close>×</button></div>
      <p class="field-note">Restart this ESP32 through its USB connection to this Mac. Keep the doorway clear while counting pauses briefly. Calibration and saved crossings are retained; verify the room count after measurements recover.</p>
      <p class="recovery-restart-status" data-care-restart-status></p>
      <p class="field-note" data-care-usb-reason></p><button class="button button-primary" type="button" data-care-reset disabled>Restart now (USB)</button><p class="recovery-feedback" data-care-job role="status"></p>
      <details class="recovery-manual"><summary>Physical restart steps</summary>
      <ol class="recovery-steps"><li>Keep people from crossing during the restart. Stop any live preview or recording and wait for buffered events to upload.</li><li>Press the ESP32 button labelled <strong>EN</strong> or <strong>RST</strong> once. If that does not restore the sensor, disconnect its power for five seconds, then reconnect it. Keep the sensor mounting in place.</li><li>Allow up to 30 seconds for Wi-Fi and a fresh heartbeat, then choose <strong>Check sensor again</strong> below.</li><li>When the sensor is ready and coverage is usable, physically verify the room count. Saved crossings stay in the history; missed crossings cannot be restored by a restart.</li></ol>
      <p class="field-note">If the fault returns, inspect power, wiring and the live zones before trying another restart.</p></details><button class="button button-secondary" type="button" data-care-recheck>Check sensor again</button><p class="recovery-feedback" data-care-dialog-feedback role="status"></p></dialog>`;
    const find = key => root.querySelector(`[data-care-${key}]`);
    const dialog = root.querySelector('dialog');
    let latest = null;
    let issueSignature = '';
    let checking = false;
    let restart = null;
    let restarting = false;
    let restartRequestId = null;
    function update(state, roomId, elapsed = 0) {
      latest = describe(state, roomId, elapsed);
      restart = state?.restart;
      const restartTarget = latest.devices.some(n => n.node_id === restart?.node_id);
      const restartBusy = restarting || ['restarting', 'waiting_for_wifi'].includes(restart?.phase);
      root.classList.toggle('needs-attention', latest.attention);
      root.querySelector('h2').textContent = latest.title;
      find('badge').textContent = latest.attention ? 'CHECK NEEDED' : 'CONNECTED';
      find('summary').textContent = latest.summary;
      const signature = JSON.stringify(latest.issues);
      if (signature !== issueSignature) {
        find('issues').replaceChildren(...latest.issues.map(issue => {
          const li = document.createElement('li');
          const title = document.createElement('strong'); title.textContent = issue.title;
          const detail = document.createElement('span'); detail.textContent = issue.detail;
          li.append(title, detail); return li;
        }));
        issueSignature = signature;
      }
      find('verify').hidden = !latest.verifyNeeded;
      find('verify').disabled = !latest.canVerify;
      find('verify').title = latest.canVerify ? 'Enter the number of people you have counted in this room.' : 'Wait for fresh usable coverage, an ARMED counter and uploaded events.';
      find('restart').disabled = !latest.devices.length;
      find('restart').textContent = restartBusy ? '↻ Restart in progress…' : '↻ Restart sensor';
      find('reset').disabled = !restart?.supported || !restartTarget || restartBusy;
      find('reset').textContent = restartBusy ? 'Restart in progress…' : 'Restart now (USB)';
      find('usb-reason').textContent = !restart ? 'Restart service unavailable. Refresh after the workspace update finishes.'
        : !restartTarget ? 'USB restart is available for the registered sensor in its assigned room.' : restart.reason;
      find('restart-feedback').textContent = restartTarget ? restart?.message || '' : '';
      find('job').textContent = restartTarget ? restart?.message || '' : '';
      find('restart-status').textContent = latest.devices.some(n => n.diagnostics?.queued_events)
        ? 'Wait: events are still buffered. Keep power connected while they upload.'
        : latest.fault ? 'Check the reported fault and connections first. A restart briefly interrupts counting.'
        : 'The sensor is currently connected. Verify the room count to address missed-crossing warnings; a restart is only a recovery step for a persistent sensor fault.';
      return latest;
    }
    async function check() {
      if (checking) return;
      checking = true;
      find('check').disabled = true; find('recheck').disabled = true;
      find('feedback').textContent = 'Checking the latest sensor report…';
      find('dialog-feedback').textContent = 'Checking the latest sensor report…';
      try {
        await refresh();
        const message = latest?.receiver ? `Status checked. ${latest.title}. See the latest heartbeat and measurements above.` : 'The receiver is still unavailable. Follow the connection checks above.';
        find('feedback').textContent = message; find('dialog-feedback').textContent = message;
      } catch (error) {
        find('feedback').textContent = error.message; find('dialog-feedback').textContent = error.message;
      } finally {
        checking = false; find('check').disabled = false; find('recheck').disabled = false;
      }
    }
    find('check').addEventListener('click', check);
    find('recheck').addEventListener('click', check);
    find('restart').addEventListener('click', () => { find('dialog-feedback').textContent = ''; dialog.showModal(); });
    find('reset').addEventListener('click', async () => {
      if (find('reset').disabled || restarting) return;
      restarting = true; find('reset').disabled = true;
      restartRequestId ||= crypto.randomUUID();
      find('job').textContent = 'Requesting the USB restart…';
      try {
        const response = await fetch('/api/sensor-restart', {method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({node_id: restart.node_id, request_id: restartRequestId}),
          signal: AbortSignal.timeout(8000)});
        const result = await response.json();
        if (!response.ok) {
          if (response.status === 401 && typeof returnToSignIn === 'function') returnToSignIn();
          throw Error(result.error || 'Restart request was not accepted.');
        }
        find('job').textContent = result.message;
        await refresh();
        // Acknowledged requests can be replaced only by a later deliberate click.
        restartRequestId = null;
      } catch (error) {
        find('dialog-feedback').textContent = error.message;
      } finally {
        restarting = false;
        find('reset').disabled = !restart?.supported || !latest?.devices.some(n => n.node_id === restart?.node_id)
          || ['restarting', 'waiting_for_wifi'].includes(restart?.phase);
      }
    });
    find('close').addEventListener('click', () => dialog.close());
    find('verify').addEventListener('click', () => verify?.(latest.room));
    find('zones').hidden = Boolean(document.getElementById('zoneFrame'));
    return {update};
  }
  return {describe, mount};
})();
if (typeof module !== 'undefined') module.exports = SensorRecovery;

// Live-zone page bootstrap. The overview loads the shared recovery view above.
(() => {
if (typeof document === 'undefined' || !document.getElementById('zoneFrame')) return;
const zoneFrame=document.getElementById('zoneFrame');
const zoneConnection=document.getElementById('zoneConnection');
const zoneRecovery=document.getElementById('zoneRecovery');
let zonePolling=false;
async function refreshZoneConnection(){
  if(zonePolling)return;
  zonePolling=true;
  try{
    const response=await fetch('/zones/api/state',{signal:AbortSignal.timeout(4000)});
    if(response.status===401){window.location.replace('/login?expired=1');return;}
    const state=await response.json();
    if(!response.ok)throw Error(state.error||'The local zone viewer is unavailable.');
    const active=['live','preflight','stopping'].includes(state.phase);
    zoneConnection.textContent=active?state.message:'Viewer connected · press Start live view below to preview the sensor.';
    if(zoneFrame.hidden)zoneFrame.src='/zones/view';
    zoneFrame.hidden=false;
    zoneRecovery.hidden=true;
  }catch(error){zoneConnection.textContent=error.message;zoneRecovery.hidden=false;zoneFrame.hidden=true;}
  finally{zonePolling=false;}
}
document.getElementById('reloadZones').addEventListener('click',()=>{zoneFrame.src='/zones/view';void refreshZoneConnection();});
zoneFrame.addEventListener('load',()=>{
  try{const height=zoneFrame.contentDocument?.documentElement.scrollHeight;if(height>300)zoneFrame.style.height=`${height+24}px`;}catch(_){}
});
void refreshZoneConnection();
setInterval(refreshZoneConnection,3000);
let careState = null;
let careReceivedAt = 0;
let carePolling = null;
const care = SensorRecovery.mount(document.getElementById('sensorCare'), {
  refresh: refreshSensorCare,
  verify: room => window.location.assign('/?verify_count=' + encodeURIComponent(room.room_id) + '#overview'),
});
async function refreshSensorCare() {
  if (carePolling) return carePolling;
  carePolling = (async () => {
    try {
      const response = await fetch('/api/sensors', {signal: AbortSignal.timeout(4000)});
      if (response.status === 401) { window.location.replace('/login?expired=1'); return; }
      if (!response.ok) throw Error('Could not read sensor health. Check the local receiver.');
      careState = await response.json(); careReceivedAt = Date.now();
      care.update(careState, careState.rooms?.[0]?.room_id);
    } catch (error) { careState = null; care.update(null); throw error; }
    finally { carePolling = null; }
  })();
  return carePolling;
}
void refreshSensorCare().catch(() => {});
setInterval(() => {
  care.update(careState, careState?.rooms?.[0]?.room_id, (Date.now() - careReceivedAt) / 1000);
  void refreshSensorCare().catch(() => {});
}, 3000);
})();

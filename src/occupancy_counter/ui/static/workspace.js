// Analytics and node setup use local endpoints; no external assets or services.
let analyticsLoading = false;
let analyticsGeneration = 0;
let lastAnalytics = null;
let pendingNodeSetup = null;
function analyticsVisible() { return window.location.hash === '#analytics'; }
function updateWorkspaceView() {
  const analytics = analyticsVisible();
  document.title = analytics ? 'OccupAI · Analytics' : 'OccupAI · Live overview';
  $('overviewPanel').hidden = analytics;
  $('analytics').hidden = !analytics;
  $('openSettings').hidden = analytics;
  $('workspaceBreadcrumb').textContent = analytics ? 'Analytics' : 'Live overview';
  $('workspaceEyebrow').textContent = analytics ? 'THE PATTERNS BEHIND THE PULSE' : 'THE BIG PICTURE';
  $('workspaceTitle').textContent = analytics ? 'Understand your space.' : 'Occupancy, made clear';
  $('workspaceDescription').textContent = analytics ? 'Explore occupancy trends, doorway activity and what may come next.' : 'Room occupancy from doorway crossings, with an optional camera view.';
  document.querySelectorAll('.sidebar .nav-link,.workspace-tabs a').forEach(link => {
    link.classList.toggle('selected', analytics ? link.getAttribute('href') === '#analytics' : link.getAttribute('href') === (window.location.hash || '#overview'));
    if (link.classList.contains('selected')) link.setAttribute('aria-current','page'); else link.removeAttribute('aria-current');
  });
  if (analytics) void loadAnalytics();
}
function prettyTime(value, date=false) {
  return new Date(value).toLocaleString([], date ? {month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false} : {hour:'2-digit',minute:'2-digit',hour12:false});
}
function svgElement(tag, attributes) {
  const el = document.createElementNS('http://www.w3.org/2000/svg',tag);
  Object.entries(attributes).forEach(([key,value])=>el.setAttribute(key,String(value)));
  return el;
}
function drawSeries(id, points, lines) {
  const svg = $(id+'Svg'); svg.replaceChildren();
  const all = points.flatMap(p=>lines.map(l=>p[l.key])).filter(v=>typeof v==='number' && Number.isFinite(v));
  const hasData = all.length > 0;
  $(id+'Empty').hidden = hasData;
  svg.hidden = !hasData;
  if (!hasData) { $(id).setAttribute('aria-label','No recorded data for this chart'); return; }
  const width=Math.max(240,Math.round($(id).clientWidth || 900));
  svg.setAttribute('viewBox',`0 0 ${width} 220`);
  const max=Math.max(2,...all), left=32, right=width-12, top=15, bottom=195;
  const first=new Date(points[0].time).getTime(), span=Math.max(1,new Date(points.at(-1).time).getTime()-first);
  const x=p=>left+(new Date(p.time).getTime()-first)/span*(right-left);
  const y=v=>bottom-v/max*(bottom-top);
  for (const ratio of [0,.5,1]) {
    svg.append(svgElement('line',{x1:left,y1:y(max*ratio),x2:right,y2:y(max*ratio),stroke:'var(--line)','stroke-width':1}));
    const label=svgElement('text',{x:0,y:y(max*ratio)+4,fill:'var(--muted)','font-size':12});label.textContent=String(Number((max*ratio).toFixed(1)));svg.append(label);
  }
  for (const line of lines) {
    let path='',previous=null;
    for (const point of points) {
      const value=point[line.key];
      if (typeof value!=='number' || !Number.isFinite(value)) {previous=null;continue;}
      path+=`${previous?'L':'M'}${x(point).toFixed(1)},${y(value).toFixed(1)} `;previous=point;
      // Mark actual bins so a single observation remains visible; no bridging gaps.
      svg.append(svgElement('circle',{cx:x(point),cy:y(value),r:points.length<10?3:1.5,fill:line.color}));
    }
    svg.append(svgElement('path',{d:path,fill:'none',stroke:line.color,'stroke-width':2,'stroke-dasharray':line.dashed?'6 5':'none','vector-effect':'non-scaling-stroke'}));
  }
  $(id).setAttribute('aria-label',`Time series with ${points.length} bins. Values range from 0 to ${max}. Missing readings are gaps.`);
}
function renderAnalytics(data) {
  lastAnalytics=data;
  const summary=data.summary;
  $('analyticsAverage').textContent=summary.mean ?? '—';
  $('analyticsPeak').textContent=summary.peak ?? '—';
  $('analyticsCoverage').textContent=summary.coverage_percent;
  $('analyticsCrossings').textContent=summary.entries==null?'—':summary.entries+summary.exits;
  $('analyticsFlowSummary').textContent=summary.entries==null?'Sensor history unavailable':`${summary.entries} entries · ${summary.exits} exits`;
  const reviewed=summary.operator_reviewed_samples || 0;
  const automatic=summary.automatically_approved_samples || 0;
  $('analyticsMessage').textContent=data.recording_error || data.history_warning || data.event_error || (summary.samples ? `Updated ${prettyTime(data.generated_at)} · ${summary.samples.toLocaleString()} usable readings from the selected source.${reviewed?` ${reviewed.toLocaleString()} accepted by operator review.`:''}${automatic?` ${automatic.toLocaleString()} automatically approved for provisional forecasts.`:''}` : data.collection?.observations ? `${data.collection.observations.toLocaleString()} readings saved; ${data.collection.usable_observations ?? data.collection.technically_usable_observations ?? 0} pass recording quality checks.` : 'Collecting your first readings. Missing history is left empty.');
  renderCollection(data.collection);
  renderAutomaticScores(data.evaluation);
  $('occupancyTrendCaption').textContent=`${data.bin_seconds/60}-minute averages · Doorway room count · camera observations shown separately`;
  drawSeries('occupancyTrend',data.series,[{key:'sensor',color:'var(--accent)'},{key:'ai',color:'var(--amber)',dashed:true}]);
  const hasFlow=data.event_history_available && data.flow.some(p=>p.entries||p.exits);
  if(hasFlow) drawSeries('flowTrend',data.flow,[{key:'entries',color:'var(--accent)'},{key:'exits',color:'var(--amber)'}]);
  else { $('flowTrendSvg').replaceChildren();$('flowTrendSvg').hidden=true;$('flowTrendEmpty').hidden=false;$('flowTrendEmpty').textContent=data.event_history_available?'No crossings were recorded in this period.':'Sensor event history is unavailable.';$('flowTrend').setAttribute('aria-label',data.event_history_available?'No recorded crossings for this period':'Sensor event history is unavailable'); }
  $('analyticsStart').textContent=prettyTime(data.series[0].time,true);$('analyticsEnd').textContent=prettyTime(data.generated_at,true);

}
async function loadAnalytics() {
  const generation=++analyticsGeneration;
  const query=new URLSearchParams({room:currentRoom(),hours:$('analyticsRange').value,source:$('analyticsSource').value,algorithm:'last_value'});
  analyticsLoading=true;
  try {
    const data=await api(`/api/analytics?${query}`,{signal:AbortSignal.timeout(8000)});
    if(generation===analyticsGeneration) renderAnalytics(data);
  } catch(error) {
    if(generation===analyticsGeneration) {
      $('analyticsMessage').textContent=`Analytics unavailable. ${error.message}`;
      $('analyticsAverage').textContent=$('analyticsPeak').textContent=$('analyticsCoverage').textContent=$('analyticsCrossings').textContent='—';
      renderCollection({status:'unavailable',message:'Collection status could not be loaded.',export_available:false});
      renderAutomaticScores({supported:true,status:'unavailable',error:'Current forecast scores could not be loaded.'});
      for(const id of ['occupancyTrend','flowTrend']) {$(id+'Svg').hidden=true;$(id+'Empty').hidden=false;$(id+'Empty').textContent='Current analytics could not be loaded.';$(id).setAttribute('aria-label','Current analytics could not be loaded');}
    }
  } finally { if(generation===analyticsGeneration) analyticsLoading=false; }
}
function renderAutomaticScores(data) {
  const card=$('automaticForecastScores');
  card.hidden=$('analyticsSource').value!=='sensor';
  if(card.hidden)return;
  const ready=data?.supported&&data.status!=='unavailable';
  $('forecastScoringMetrics').hidden=!ready;
  $('forecastScoringDetails').hidden=!ready||!data.latest?.length;
  $('downloadForecastScores').hidden=!ready;
  $('forecastScoreRows').replaceChildren();
  if(!ready) {
    $('forecastScoringMessage').textContent=data?.error||'Automatic forecast scoring status is unavailable.';
    $('forecastScoringQuality').textContent='';return;
  }
  const format=v=>typeof v==='number'&&Number.isFinite(v)?v.toFixed(2):'—';
  $('forecastScoredPairs').textContent=data.scored_pairs;
  $('forecastDistinctPeriods').textContent=`${data.unique_target_periods} distinct five-minute periods`;
  $('forecastSensorMae').textContent=format(data.sensor_agreement.mae);
  $('forecastSensorRmse').textContent=format(data.sensor_agreement.rmse);
  $('forecastPendingPairs').textContent=data.pending_pairs;
  $('forecastScoringMessage').textContent=data.scored_pairs?
    `${data.scored_pairs} scored predictions · updated automatically`:
    `Automatic scoring is on · ${data.pending_pairs} predictions awaiting outcomes. Scores appear after a future five-minute period finishes, with at least ${data.required_slots} recorded readings.`;
  $('forecastScoringQuality').textContent=`${data.flagged_pairs} with sensor warnings · ${data.skipped_pairs} excluded for coverage or source changes`;
  $('downloadForecastScores').href='/api/forecast-evaluation/export?'+new URLSearchParams({room:currentRoom(),algorithm:'last_value',hours:$('analyticsRange').value});
  const labels={scored:'Scored',pending:'Awaiting outcome',insufficient_coverage:'Insufficient readings',source_changed:'Count session changed',ambiguous_slots:'Ambiguous readings'};
  for(const point of data.latest) {
    const row=document.createElement('tr');
    const result=(labels[point.status]||point.status)+(point.status==='scored'&&point.flagged_slots?' · sensor warning':'');
    for(const value of [prettyTime(point.issued_at,true),`${prettyTime(point.start,true)}–${prettyTime(point.end)}`,format(point.prediction),format(point.actual),result]) {
      const cell=document.createElement('td');cell.textContent=value;row.append(cell);
    }
    $('forecastScoreRows').append(row);
  }
}
for(const id of ['analyticsRange','analyticsSource']) $(id).addEventListener('change',loadAnalytics);
$('refreshAnalytics').addEventListener('click',loadAnalytics);
$('roomSelect').addEventListener('change',()=>{if(analyticsVisible())void loadAnalytics();});
window.addEventListener('hashchange',updateWorkspaceView);
setInterval(()=>{if(analyticsVisible()&&!analyticsLoading)void loadAnalytics();},15000);

function renderCollection(collection) {
  const data=collection || {status:'unavailable',message:'Reconnect to the local workspace to load recording status.'};
  $('collectionStatus').textContent=data.status==='recording'?'RECORDING':data.status==='unavailable'?'UNAVAILABLE':'WAITING';
  $('collectionWindow').textContent=data.schedule_label || 'Every day 08:00–19:00 SAST';
  $('collectionMessage').textContent=data.export_error || data.message || 'Waiting for fresh observations.';
  $('collectionCount').textContent=(data.observations ?? 0).toLocaleString();
  $('collectionBins').textContent=(data.usable_exported_half_hours ?? 0).toLocaleString();
  $('collectionCoverage').textContent=data.exported_open_coverage_percent==null?'—':`${data.exported_open_coverage_percent}%`;
  $('collectionLatest').textContent=data.latest_export_at?prettyTime(data.latest_export_at,true):'Export after recording';
  $('collectionReadiness').textContent=data.readiness_reason || 'Record a source, then review its coverage and count quality.';
  const source=$('analyticsSource').value;
  $('reviewCollection').href=planningReviewURL(source);
  $('downloadHistory').disabled=!data.export_available;
}
function planningReviewURL(source) {
  const params={room:currentRoom(),source,target:source==='sensor'?'people_present':'camera_visible_people'};
  if(source!=='sensor')params.kind='review';
  return '/planning?'+new URLSearchParams(params)+(source==='sensor'?'#countReviewSection':'#inputSection');
}
$('downloadHistory').addEventListener('click',async()=>{
  const button=$('downloadHistory');
  if(button.disabled)return;
  button.disabled=true;
  const room=currentRoom(), source=$('analyticsSource').value;
  try {
    const response=await fetch(`/api/forecast-history/export?${new URLSearchParams({room,source})}`,{signal:AbortSignal.timeout(15000)});
    if(!response.ok) {const error=await response.json();throw Error(error.error || 'History export unavailable.');}
    const blob=await response.blob(), url=URL.createObjectURL(blob), link=document.createElement('a');
    link.href=url;link.download=`tablepulse-${source}-history.zip`;link.click();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
  } catch(error) {$('collectionMessage').textContent=`Download unavailable. ${error.message}`;}
  finally {button.disabled=!lastAnalytics?.collection?.export_available;}
});

function openDoorwaySetup() {
  if(!pendingNodeSetup) {
    $('doorwayForm').hidden=false;$('doorwayResult').hidden=true;
    $('doorwayName').value='';$('doorwayOperator').value='';$('doorwayMessage').textContent='';
  }
  $('doorwayRoom').textContent=`Room: ${$('roomSelect').selectedOptions[0]?.textContent || currentRoom()}`;
  $('doorwayDialog').showModal();
}
$('addDoorway').addEventListener('click',openDoorwaySetup);
$('closeDoorway').addEventListener('click',()=>{$('doorwayOperator').value='';$('doorwayDialog').close();});
$('doorwayDialog').addEventListener('close',()=>{$('doorwayOperator').value='';});
$('doorwayForm').addEventListener('submit',async event=>{
  event.preventDefault();
  if($('registerDoorway').disabled)return;
  if(!$('doorwayForm').reportValidity())return;
  $('registerDoorway').disabled=true;
  const operator=$('doorwayOperator').value.trim();$('doorwayOperator').value='';
  try {
    const result=await api('/api/doorways',{method:'POST',headers:{Authorization:`Bearer ${operator}`},body:JSON.stringify({name:$('doorwayName').value.trim(),room_id:currentRoom()})});
    pendingNodeSetup=result.provisioning;
    $('doorwayForm').hidden=true;$('doorwayResult').hidden=false;
    $('doorwayResultMessage').textContent=`${result.name} (${result.node_id}) is registered. Save its setup file before closing this page, then configure the ESP32.`;
    $('doorwayMessage').textContent='Registration is separate from device connection and calibration.';
    // Existing sensor polling picks up the new node without starting another receiver.
  } catch(error) { $('doorwayMessage').textContent=error.message; }
  finally {$('registerDoorway').disabled=false;}
});
$('saveNodeSetup').addEventListener('click',()=>{
  if(!pendingNodeSetup)return;
  const url=URL.createObjectURL(new Blob([JSON.stringify(pendingNodeSetup,null,2)],{type:'application/json'}));
  const link=document.createElement('a');link.href=url;link.download=`tablepulse-${pendingNodeSetup.node_id}-private-setup.json`;link.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
  pendingNodeSetup=null;
  $('doorwayMessage').textContent='Download requested. Keep the setup file private and check that it was saved.';
  $('doorwayDialog').close();
});
window.addEventListener('beforeunload',event=>{if(pendingNodeSetup){event.preventDefault();event.returnValue='';}});
updateWorkspaceView();

// An older running server may serve these new static files before activation.
// Reveal navigation only after this server confirms that its route is ready.
async function discoverPlanning(links = document.querySelectorAll('[data-planning-link]')) {
  if (!links.length) return;
  try {
    const result = await api('/api/planning');
    for (const link of links) link.hidden = result.contract_version !== 'venue-planning-v1';
  } catch (_) {
    for (const link of links) link.hidden = true;
  }
}
void discoverPlanning();

// A requested mode is pending until an authenticated node heartbeat confirms it.
let sensorModeTarget=null;
function openSensorMode(node,resolution) {
  sensorModeTarget={node_id:node.node_id,resolution};
  $('sensorModeTitle').textContent=`Switch to ${resolution===16?'4×4':'8×8'} mode`;
  $('sensorModeTarget').textContent=`${node.door_name || node.door_id} · ${node.node_id}`;
  $('sensorModeOperator').value='';$('sensorModeMessage').textContent='';
  $('sensorModeDialog').showModal();
}
$('closeSensorMode').addEventListener('click',()=>{$('sensorModeOperator').value='';$('sensorModeDialog').close();});
$('sensorModeDialog').addEventListener('close',()=>{$('sensorModeOperator').value='';});
$('sensorModeForm').addEventListener('submit',async event=>{
  event.preventDefault();
  if(!sensorModeTarget || $('switchSensorModeSubmit').disabled || !$('sensorModeForm').reportValidity())return;
  const target={...sensorModeTarget};
  const operator=$('sensorModeOperator').value.trim();$('sensorModeOperator').value='';
  $('switchSensorModeSubmit').disabled=true;
  try {
    await api('/api/sensor-mode',{method:'POST',headers:{Authorization:`Bearer ${operator}`},body:JSON.stringify(target)});
    $('sensorModeDialog').close();
    if(typeof pollSensors==='function')await pollSensors();
  } catch(error) {$('sensorModeMessage').textContent=error.message;}
  finally {$('switchSensorModeSubmit').disabled=false;}
});

let startingCountRoom = null;
$('setStartingCount').addEventListener('click',()=>{
  startingCountRoom=currentRoom();
  const room=typeof sensorState!=='undefined'?sensorState?.rooms?.find(r=>r.room_id===startingCountRoom):null;
  const verifying=room?.quality_flags?.some(f=>f.startsWith('POSSIBLE_MISSED_CROSSINGS:'));
  $('startingCountTitle').textContent=verifying?'Verify room count':'Set starting count';
  $('saveStartingCount').textContent=verifying?'Save verified count':'Save starting count';
  // A warning needs a physical recount, rather than pre-filling a possibly stale total.
  $('startingCountValue').value=verifying?'':room?.count ?? '';
  $('startingCountValue').max=room?.capacity ?? 100;
  $('startingCountRoom').textContent=`Room: ${$('roomSelect').selectedOptions[0]?.textContent || startingCountRoom}`;
  $('startingCountMessage').textContent='';
  $('startingCountDialog').showModal();
});
$('closeStartingCount').addEventListener('click',()=>{$('startingCountDialog').close();});
$('startingCountForm').addEventListener('submit',async event=>{
  event.preventDefault();
  if($('saveStartingCount').disabled || !$('startingCountForm').reportValidity())return;
  const raw=$('startingCountValue').value, count=Number(raw);
  if(raw==='' || !Number.isInteger(count) || count<0){$('startingCountMessage').textContent='Enter a whole number of people, zero or more.';return;}
  $('saveStartingCount').disabled=true;
  try {
    await api('/api/starting-count',{method:'POST',body:JSON.stringify({room_id:startingCountRoom,count})});
    $('startingCountDialog').close();
    if(typeof pollSensors==='function')await pollSensors();
  }catch(error){$('startingCountMessage').textContent=error.message;}
  finally{$('saveStartingCount').disabled=false;}
});

// The zones page can take the operator directly to this existing signed-in workflow.
const verifyCountRoom = new URLSearchParams(window.location.search || '').get('verify_count');
if (verifyCountRoom && typeof pollSensors === 'function') {
  void pollSensors().then(() => {
    if (!sensorState?.rooms?.some(r => r.room_id === verifyCountRoom)) return;
    $('roomSelect').value = verifyCountRoom;
    renderCombined();
    $('setStartingCount').click();
    const url = new URL(window.location.href); url.searchParams.delete('verify_count');
    window.history.replaceState(null, '', url);
  });
}

// Keep a failed request's ID so a retry never resets new crossings twice.
const pendingRoomResets = new Map();
let resetRoomTarget = null;
$('resetRoom').addEventListener('click', () => {
  resetRoomTarget = currentRoom();
  $('resetRoomTarget').textContent = `Room: ${$('roomSelect').selectedOptions[0]?.textContent || resetRoomTarget}`;
  $('resetRoomMessage').textContent = '';
  $('resetRoomDialog').showModal();
});
for (const id of ['closeResetRoom', 'cancelResetRoom']) {
  $(id).addEventListener('click', () => $('resetRoomDialog').close());
}
$('confirmResetRoom').addEventListener('click', async () => {
  if ($('confirmResetRoom').disabled) return;
  const room = resetRoomTarget;
  if (!pendingRoomResets.has(room)) pendingRoomResets.set(room, crypto.randomUUID());
  $('confirmResetRoom').disabled = true;
  $('resetRoomMessage').textContent = 'Resetting room…';
  try {
    const result = await api('/api/room-reset', {method: 'POST', body: JSON.stringify({
      room_id: room, request_id: pendingRoomResets.get(room)
    })});
    pendingRoomResets.delete(room);
    $('resetRoomDialog').close();
    await pollSensors();
    showToast(result.message);
  } catch (error) {
    $('resetRoomMessage').textContent = error.message;
  } finally {
    $('confirmResetRoom').disabled = false;
  }
});

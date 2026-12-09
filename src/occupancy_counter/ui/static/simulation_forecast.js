// Assumption-based and simulation-only SARIMAX models remain distinct from observations.
let simulationGeneration = 0;
function simulationTime(value) {
  return new Date(value).toLocaleString('en-ZA', {timeZone:'Africa/Johannesburg',
    month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false})+' SAST';
}
function clearSimulation(message) {
  $('simulationResults').hidden=true;
  $('outlookResults').hidden=true;
  $('outlookRows').replaceChildren();
  $('outlookMessage').textContent=message;
  $('simulationMessage').textContent=message;
  $('simulationTrendSvg').replaceChildren();
}
function renderSimulation(data) {
  const history=data.training_data_kind==='estimated_history_with_assumed_valid_sensor';
  if(data.real_world_accuracy_validated!==false || (history?
    data.synthetic!==false||data.contains_estimated_history!==true:data.synthetic!==true))throw Error('Unknown forecast provenance');
  $('simulationMessage').textContent='08:00–19:00 SAST · 95% prediction range';
  $('simulationTrainingNote').textContent=data.message+' '+(history?`${data.training.recorded_half_hours} recorded half-hours; ${data.training.estimated_half_hours} estimated half-hours.`:'');
  $('simulationProvenance').textContent=history?'RECORDED + ESTIMATED HISTORY':'ESTIMATED HISTORY';
  $('simulationModelBadge').textContent=history?'SARIMAX':'SIMULATION MODEL';
  $('simulationTrainingCaption').textContent=history?
    'Daily and weekly patterns · 30-minute intervals':
    'Eight estimated weeks · 30-minute intervals';
  $('simulationTrainingLabel').textContent=history?'Recorded doorway readings':'Estimated training history';
  $('simulationWeeks').textContent=history?data.training.real_observations.toLocaleString():data.training.weeks;
  $('simulationTrainingDetail').textContent=history?
    `${data.training.recorded_days} recorded days`:'weeks of estimated history';
  const counts=data.points.map(p=>p.count).filter(v=>typeof v==='number'&&Number.isFinite(v));
  $('simulationPeak').textContent=counts.length?Math.max(...counts).toFixed(1):'—';
  $('simulationAnchorStatus').textContent=data.anchor_applied?'Applied':data.anchor_requested?'Waiting':'Off';
  $('simulationAnchorDetail').textContent=data.anchor_applied?
    `${data.sensor_anchor.count} people · accepted ${data.sensor_anchor.age_seconds}s ago`:
    data.anchor_requested?'No fresh accepted reading':history?'Fitted history patterns':'Simulation patterns only';
  $('simulationResults').hidden=false;
  drawSeries('simulationTrend',data.points,[{key:'lower95',color:'var(--amber)',dashed:true},
    {key:'upper95',color:'var(--amber)',dashed:true},{key:'count',color:'var(--accent)'}]);
  $('simulationTrend').setAttribute('aria-label',history?
    'SARIMAX fitted to assumed-valid recorded doorway data and estimated history. Half-hour means and conditional 95% ranges; real-world accuracy unmeasured.':
    'Experimental SARIMAX trained on simulated occupancy. Half-hour means and conditional 95% ranges; real-world accuracy unmeasured.');
  $('simulationUncertainty').textContent='Forecast times use South African time. Estimates cover 08:00–19:00; other periods remain unknown. '+
    (data.uncertainty||'Conditional ranges exclude uncertainty in simulated assumptions.');
  $('simulationMethod').textContent=data.anchoring_method||'A sensor adjustment updates the current level with fading influence. It does not establish real-world accuracy.';
  $('simulationStart').textContent=simulationTime(data.points[0].interval_start);
  $('simulationEnd').textContent=simulationTime(data.points.at(-1).time);
  renderPredictionOutlook(data);
}
// Derive insights from the same forecast; never fill missing periods with zero.
function summarizePrediction(points) {
  const dateKey = value => new Intl.DateTimeFormat('en-CA', {
    timeZone:'Africa/Johannesburg',year:'numeric',month:'2-digit',day:'2-digit'
  }).format(new Date(value));
  const groups=new Map(), seen=new Set();
  const valid=points.filter(p=>typeof p.count==='number'&&Number.isFinite(p.count)&&p.count>=0&&
    Number.isFinite(Date.parse(p.interval_start))&&Date.parse(p.time)-Date.parse(p.interval_start)===1800000)
    .slice().sort((a,b)=>Date.parse(a.interval_start)-Date.parse(b.interval_start));
  for(const point of valid) {
    if(seen.has(Date.parse(point.interval_start)))continue;
    seen.add(Date.parse(point.interval_start));
    const key=dateKey(point.interval_start);
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key).push(point);
  }
  const summarize=rows=>{
    let peak=rows[0],quiet=rows[0];
    for(const point of rows) {
      if(point.count>peak.count)peak=point;
      if(point.count<quiet.count)quiet=point;
    }
    const hours=rows.length*.5, presence=rows.reduce((sum,p)=>sum+p.count*.5,0);
    return {peak,quiet,hours,presence,mean:hours?presence/hours:null};
  };
  const days=Array.from(groups,([date,rows])=>({date,...summarize(rows)}));
  return {days,...summarize(Array.from(groups.values()).flat())};
}
function outlookPeriod(point,withDate=false) {
  const options={timeZone:'Africa/Johannesburg',hour:'2-digit',minute:'2-digit',hour12:false};
  const start=new Date(point.interval_start).toLocaleString('en-GB',withDate?
    {...options,day:'numeric',month:'short'}:options);
  const end=new Date(point.time).toLocaleTimeString('en-GB',options);
  return `${start}–${end}`;
}
function renderPredictionOutlook(data) {
  const result=summarizePrediction(data.points);
  $('outlookProvenance').textContent=$('simulationProvenance').textContent;
  $('outlookRows').replaceChildren();
  $('outlookResults').hidden=!result.days.length;
  $('outlookMessage').textContent=result.days.length?
    `Selected forecast · ${result.days.length} dates · ${result.hours.toFixed(1)} hours with estimates · mean people per half-hour`:
    'No forecast periods available. Missing occupancy remains unknown.';
  if(!result.days.length)return;
  $('outlookPeak').textContent=result.peak.count.toFixed(1);
  $('outlookPeakTime').textContent=outlookPeriod(result.peak,true)+' SAST';
  $('outlookQuiet').textContent=result.quiet.count.toFixed(1);
  $('outlookQuietTime').textContent=outlookPeriod(result.quiet,true)+' SAST';
  $('outlookMean').textContent=result.mean.toFixed(1);
  $('outlookPresence').textContent=result.presence.toFixed(1);
  $('outlookCoverage').textContent=`people-hours across ${result.hours.toFixed(1)} forecast hours`;
  for(const day of result.days) {
    const row=document.createElement('tr');
    const date=new Date(day.peak.interval_start).toLocaleDateString('en-GB',
      {timeZone:'Africa/Johannesburg',weekday:'short',day:'numeric',month:'short',year:'numeric'});
    for(const value of [date,`${outlookPeriod(day.peak)} · ${day.peak.count.toFixed(1)}`,
      `${outlookPeriod(day.quiet)} · ${day.quiet.count.toFixed(1)}`,
      day.mean.toFixed(1),day.presence.toFixed(1),day.hours.toFixed(1)]) {
      const cell=document.createElement('td');cell.textContent=value;row.append(cell);
    }
    $('outlookRows').append(row);
  }
}
async function loadSimulation() {
  const generation=++simulationGeneration;
  if(window.location.hash!=='#analytics')return;
  // Hide old room/mode results while an updated request is in flight.
  clearSimulation('Updating forecast…');
  const query=new URLSearchParams({room:currentRoom(),days:$('simulationDays').value,
    anchor:$('simulationAnchor').checked?'1':'0'});
  try {
    const endpoint=$('simulationModel').value==='simulation'?'/api/simulation-forecast':'/api/occupancy-sarimax';
    const data=await api(endpoint+'?'+query,{signal:AbortSignal.timeout(8000)});
    if(generation===simulationGeneration)renderSimulation(data);
  } catch(error) {
    if(generation===simulationGeneration)clearSimulation('Forecast unavailable. '+error.message);
  }
}
window.addEventListener('hashchange',()=>void loadSimulation());
for(const id of ['simulationModel','simulationDays','simulationAnchor','roomSelect'])$(id).addEventListener('change',()=>void loadSimulation());
for(const id of ['refreshSimulation','refreshAnalytics'])$(id).addEventListener('click',()=>void loadSimulation());
setInterval(()=>{if(window.location.hash==='#analytics')void loadSimulation();},30000);
void loadSimulation();

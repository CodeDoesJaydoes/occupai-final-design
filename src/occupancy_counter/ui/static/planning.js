/* Offline venue planning. All imported text is rendered with textContent. */
'use strict';
if(typeof document!=='undefined'){
  const configuration=document.getElementById('planningMain')?.dataset?.planningWorkspace;
  if(configuration)window.occupaiPlanningWorkspace=JSON.parse(configuration);
}
const el = id => document.getElementById(id);
const kinds = {
  event: {label:'Venue event',help:'Add an event title and scheduled time.',fields:[['title','Event title'],['category','Category'],['evidence','Announcement / evidence']]},
  hours: {label:'Exceptional opening hours',help:'Set opening hours or mark a full-day closure.',fields:[['date','Local date','date'],['intervals','Opening windows (minutes)','json'],['reason','Reason']]},
  review: {label:'Human source-quality review',help:'Select the recordings you independently checked and record your decision.',fields:[['evidence','Review comment (optional)','optional_text'],['accepted','Accepted by operator','bool'],['operator_attested','I attest this is an independent operator review','bool'],['stream_ids','Recorded stream IDs (comma separated)','list'],['domains','Reviewed domains: counts, table_seats, duration, queue','list'],['accepted_quality_flags','Advisory flags accepted for this recording (optional)','optional_list']]},
  audit: {label:'Manual count audit',help:'Record a timestamped manual count.',fields:[['manual_count','Human count','integer'],['measured_count','Measured count (optional)','optional_number'],['conditions','Lighting / crowding / scope'],['evidence','Observation evidence']]},
  occupancy_label: {label:'Reviewed occupancy interval',help:'Enter a reviewed half-hour mean with at least 1,440 seconds of coverage.',fields:[['mean_people','Half-hour mean people','number'],['covered_seconds','Covered seconds (0–1800)','integer'],['review_id','Accepted source review ID'],['evidence','Observed interval evidence']]},
  reservation: {label:'Aggregate booking / attendance snapshot',help:'Record party size, arrival time and booking status. Exclude customer details.',fields:[['party_size','Party size','integer'],['status','Status','select',['booked','cancelled','seated','no_show','walk_in']],['evidence','Snapshot evidence']]},
  weather: {label:'Archived weather forecast',help:'Save the provider, issue time and forecast conditions.',fields:[['forecast_issued_at','Forecast issued at (SAST)','datetime'],['temperature_c','Forecast temperature °C','number'],['rain_mm','Forecast rainfall mm','number'],['location','Location'],['provider','Provider'],['version','Provider forecast version']]},
  table: {label:'Table layout / seat inventory',help:'Set seat capacity and position on the venue map (0–100).',fields:[['table_id','Table ID'],['section','Section'],['seats','Usable seats','integer'],['x','Map x (0–100)','number'],['y','Map y (0–100)','number'],['width','Map width (1–100)','number'],['height','Map height (1–100)','number']]},
  table_state: {label:'Observed table / occupied seats',help:'Record occupied seats against the current table layout and source review.',fields:[['table_id','Table ID'],['layout_record_id','Layout record ID'],['layout_revision','Layout revision','integer'],['occupied_seats','Occupied seats','integer'],['in_use','Table in use','bool'],['review_id','Accepted source review ID'],['evidence','Table observation evidence']]},
  stay: {label:'Table duration observation',help:'Enter the arrival time. Add an end time when the party leaves.',fields:[['table_id','Table ID'],['started_at','Stay started (SAST)','datetime'],['ended_at','Stay ended (optional)','optional_datetime'],['party_size','Party size','integer'],['evidence','Timing evidence']]},
  queue: {label:'Queue party observation',help:'Enter queue arrival, service or departure times.',fields:[['joined_at','Queue joined (SAST)','datetime'],['served_at','Served at (optional)','optional_datetime'],['left_at','Abandoned at (optional)','optional_datetime'],['party_size','Party size','integer'],['evidence','Queue / service evidence']]},
  settings: {label:'Capacity / staffing / alert assumptions',help:'Set capacity, staffing ratios and alert thresholds.',fields:[['capacity','Usable capacity (optional)','optional_integer'],['people_per_staff','People per staff (optional)','optional_number'],['min_staff','Minimum staff (optional)','optional_integer'],['max_staff','Maximum staff (optional)','optional_integer'],['busy_threshold','Busy threshold (optional)','optional_number'],['stale_minutes','Stale data threshold minutes (optional)','optional_number'],['bias_threshold','Absolute bias alert threshold (optional)','optional_number'],['bias_windows','Consecutive residual windows (optional)','optional_integer']]}
};
let planningData = null;
let loadGeneration = 0;
let mutationBusy = false;
function planningWorkspaceActive() {
  const workspace=typeof window!=='undefined'?window.occupaiPlanningWorkspace:null;
  return !!(workspace&&el('planRegime').value===workspace.regime&&el('planRoom').value===workspace.room&&el('planSource').value===workspace.source);
}
function planningNow() {
  return planningWorkspaceActive()?window.occupaiPlanningWorkspace.snapshot_time*1000:Date.now();
}
const display = v => v == null ? '—' : typeof v === 'number' ? Number(v.toFixed(2)).toLocaleString() : String(v);
const localInput = value => new Date(new Date(value).getTime()+7200000).toISOString().slice(0,16);
const offsetStamp = value => { if (!value) return null; const parsed = new Date(value+'+02:00'); if (!Number.isFinite(parsed.getTime())) throw Error('Enter a valid SAST date and time.'); return parsed.toISOString(); };
const localDate = value => localInput(value).slice(0,10);
const timeLabel = value => new Date(value).toLocaleString('en-ZA',{timeZone:'Africa/Johannesburg',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});
function node(tag, value, className) {const n=document.createElement(tag); if(value!=null)n.textContent=value;if(className)n.className=className;return n;}
function clearNode(id, message) {el(id).replaceChildren(node('p',message,'empty-state'));}
function table(id, columns, rows, empty='No records in the selected view.') {
  const holder=el(id);holder.replaceChildren();if(!rows.length){holder.append(node('p',empty,'empty-state'));return;}
  const t=node('table');const head=node('thead');const tr=node('tr');columns.forEach(c=>tr.append(node('th',c[0])));head.append(tr);t.append(head);const body=node('tbody');
  rows.forEach(row=>{const tr=node('tr');columns.forEach(c=>{const td=node('td');const value=typeof c[1]==='function'?c[1](row):row[c[1]];if(value&&typeof value==='object'&&value.nodeType)td.append(value);else td.textContent=display(value);tr.append(td);});body.append(tr);});t.append(body);holder.append(t);
}
function actionButton(label, action) {
  const button=node('button',label,'review-action');button.type='button';button.addEventListener('click',action);return button;
}
function goToSection(id, focusId) {
  const section=el(id);for(let parent=el(focusId)||section;parent;parent=parent.parentElement)if(parent.tagName==='DETAILS')parent.open=true;
  section.scrollIntoView({behavior:'smooth',block:'start'});(el(focusId)||section.querySelector('button,a,input,select,summary'))?.focus({preventScroll:true});
}
function sourceControls() {return el('planSource').value==='sensor'?'/zones':'/#overview';}
function showInputContext(title, detail, streams=[]) {
  const box=el('reviewContext');box.hidden=false;box.replaceChildren(node('h3',title),node('p',detail));
  streams.forEach(s=>box.append(node('p',`Stream ${s.stream_id} · session ${s.session} · configuration ${s.configuration}`,'review-stream')));
  const link=node('a','Open source controls ↗');link.href=sourceControls();box.append(link);
}
function openInput(kind, options={}) {
  if(!kinds[kind])return;
  el('recordKind').value=kind;newRecord();
  if(options.start)el('recordStart').value=localInput(options.start);
  if(options.end)el('recordEnd').value=localInput(options.end);
  if(options.values)renderFields(options.values);
  if(options.title)showInputContext(options.title,options.detail||'',options.streams||[]);
  goToSection('inputSection',kind==='review'?'domain_evidence':el('domainFields').querySelector('input,select,textarea')?.id||'recordKind');
}
function matchingRecord(kind, predicate=()=>true) {
  return (planningData?.records||[]).filter(r=>r.kind===kind&&(['hours','event','reservation','weather'].includes(kind)||r.source===el('planSource').value&&r.regime===el('planRegime').value&&r.target===el('planTarget').value)&&predicate(r));
}
function openSourceReview(bin=null, streamId=null) {
  if(!planningData){openInput('review');return;}
  if(Object.entries(scope()).some(([key,value])=>planningData[key]!==undefined&&planningData[key]!==value)){
    void loadPlanning().then(()=>{if(planningData)openSourceReview(null,streamId);});return;
  }
  const coverage=planningData.coverage;
  const candidates=coverage.bins.filter(b=>b.stream_ids.length&&new Date(b.time).getTime()+1800000<=new Date(planningData.as_of).getTime()&&(!streamId||b.stream_ids.includes(streamId)));
  const open=candidates.filter(b=>b.open!==false);
  const pending=open.filter(b=>!['reviewed','imported_reviewed'].includes(b.status));
  const selected=bin||pending.at(-1)||open.at(-1)||candidates.at(-1);
  const ids=streamId?[streamId]:selected?.stream_ids||[];
  const related=streamId?candidates:selected?[selected]:[];
  const start=related[0]?.time;
  const end=related.length?new Date(new Date(related.at(-1).time).getTime()+1800000).toISOString():null;
  const streams=coverage.streams.filter(s=>ids.includes(s.stream_id));
  const existing=matchingRecord('review',r=>(!start||new Date(r.valid_from)<=new Date(start))&&(!end||new Date(r.valid_to)>=new Date(end))&&ids.every(id=>(r.data.stream_ids||[]).includes(id)));
  if(existing.length===1&&ids.length){editRecord(existing[0]);}
  else openInput('review',{start,end,values:{stream_ids:ids,domains:['counts']}});
  const detail=selected?`${timeLabel(selected.time)} SAST · ${coverageState(selected.status)} · ${selected.open===false?'Outside configured planning hours':selected.covered_seconds+' / 1,440 required usable seconds'} · observed mean ${display(selected.observed_mean)} people. ${coverageGuidance(selected)} Verify the evidence before accepting a source.`:'Choose a recorded stream and the interval you observed, then document the source accuracy and compatibility evidence.';
  showInputContext(streamId?'Review recorded stream':'Review occupancy coverage',detail,streams);
  goToSection('inputSection','domain_evidence');
}
function coverageState(status) {return ({incomplete:'Recording in progress',unreviewed:'Source review',imported_unreviewed:'Imported source review',invalid:'Quality check',overlap:'Conflicting sessions',missing:'No recording',closed:'Outside opening hours',future:'Upcoming',partial:'Partial coverage',imported_partial:'Partial imported coverage',reviewed:'Reviewed',imported_reviewed:'Reviewed import'})[status]||status;}
function coverageGuidance(bin) {
  if(bin.status==='overlap')return 'Check overlapping sessions and configurations. Acceptance alone does not resolve duplicate recordings.';
  if(bin.status==='invalid')return 'All readings in this interval are excluded by quality checks. Inspect the source and document independent evidence; accept only advisory flags you can justify.';
  if(['partial','imported_partial'].includes(bin.status))return 'Check source-quality flags and coverage. Collect new intervals where recordings contain gaps. A source review cannot fill a recording gap.';
  if(bin.status==='missing')return 'Open source controls to collect new intervals, or add an independently observed interval.';
  if(['closed','future','incomplete'].includes(bin.status))return 'Check opening hours or return after this interval has finished.';
  return 'Compare the recorded counts with independent observations for this interval.';
}
function reviewRecordKind(kind, predicate=()=>true) {
  const records=matchingRecord(kind,predicate);if(records.length===1)editRecord(records[0]);else {
    openInput(kind);
    if(records.length){showInputContext('Choose a record to review','Select the existing record to load its next revision. Earlier revisions stay in history.');records.forEach(r=>el('reviewContext').append(actionButton(`${r.record_id} · revision ${r.revision}`,()=>editRecord(r))));goToSection('inputSection');}
  }
}
function healthAction(code) {
  const actions={
    OVERLAPPING_SESSIONS:['Review conflicting sessions',()=>openSourceReview(planningData.coverage.bins.find(b=>b.status==='overlap'))],
    SOURCE_REVIEW_REQUIRED:['Review recorded source',()=>openSourceReview()],
    SOURCE_CONFIGURATION_CHANGED:['Review source configurations',()=>openSourceReview()],
    NO_RECENT_DATA:['Open source controls',()=>{window.location.href=sourceControls();}],
    STALE_SOURCE:['Open source controls',()=>{window.location.href=sourceControls();}],
    WEATHER_SNAPSHOT_CONFLICT:['Review weather inputs',()=>reviewRecordKind('weather')],
    TABLE_OBSERVATION_OVERLAP:['Review table observations',()=>reviewRecordKind('table_state')],
    SUSTAINED_FORECAST_BIAS:['Review forecast accuracy',()=>goToSection('scoreSection','reviewCountAudit')],
    NO_ISSUED_FORECAST:['Open forecast workspace',()=>goToSection('plannerSection','issueBaseline')],
    STALE_FORECAST:['Update forecast',()=>goToSection('plannerSection','issueBaseline')],
    HOURS_CHANGED_AFTER_ISSUE:['Review opening hours',()=>reviewRecordKind('hours')]
  };
  return actions[code]||['Review source',()=>openSourceReview()];
}
async function request(url, payload) {
  const options={credentials:'same-origin',signal:AbortSignal.timeout(12000)};
  if(payload!==undefined)Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const response=await fetch(url,options);let body;try{body=await response.json();}catch(_){throw Error('The local service returned an invalid response.');}
  if(response.status===401){window.location.replace('/login?expired=1');throw Error('Sign in to continue.');}
  if(!response.ok)throw Error(body.error||'The local request failed.');return body;
}
function scope() {return {room:el('planRoom').value,source:el('planSource').value,regime:el('planRegime').value,target:el('planTarget').value};}
function clearOutputs() {
  planningData=null;el('planningOutputs').hidden=true;
  ['reviewedSummary','forecastSummary','auditSummary','healthSummary'].forEach(id=>el(id).textContent='—');
  ['recordsTable','historyTable'].forEach(id=>clearNode(id,'Current records could not be loaded.'));
  el('exportPlanning').disabled=true;
}
function reviewedSourceGroups(records, source, target) {
  return [...new Set(records.filter(r=>r.kind==='review'&&r.source===source&&r.target===target&&r.data.accepted===true).map(r=>r.regime))];
}
function automaticSourceGroup(records,source,target){
  const recent=records.filter(r=>r.kind==='review'&&r.source===source&&r.target===target&&r.data.accepted===true&&r.data.review_method==='automatic')
    .sort((a,b)=>Date.parse(b.valid_to)-Date.parse(a.valid_to));
  return recent[0]?.regime||null;
}
async function loadPlanning({discoverGroup=false}={}) {
  const generation=++loadGeneration;const query=new URLSearchParams({...scope(),start:el('planStart').value,coverage_start:el('coverageStart').value});
  if(el('planAsOf').value)query.set('as_of',offsetStamp(el('planAsOf').value));
  el('planningStatus').textContent='Loading the selected local planning view…';el('planningStatus').classList.remove('error');
  try{const data=await request('/api/planning?'+query);if(generation!==loadGeneration)return;
    const groups=[...new Set([...reviewedSourceGroups(data.records,data.source,data.target),...(data.available_source_groups||[])])];
    el('sourceGroups').replaceChildren();['unreviewed',...groups.filter(g=>g!=='unreviewed')].forEach(group=>{const option=node('option',group==='unreviewed'?'Default source group':group);option.value=group;el('sourceGroups').append(option);});
    const preferred=automaticSourceGroup(data.records,data.source,data.target)||(groups.length===1?groups[0]:null);
    if(discoverGroup&&!planningWorkspaceActive()&&preferred&&preferred!==el('planRegime').value){el('planRegime').value=preferred;return loadPlanning();}
    renderPlanning(data);}
  catch(error){if(generation!==loadGeneration)return;clearOutputs();el('planningStatus').textContent='Planning unavailable. '+error.message;el('planningStatus').classList.add('error');}
  updateMutationButtons();
}
function planningModelName(value) {
  const name=String(value || '—').replace(/@[a-f0-9]{16,}$/i,'').trim();
  return ({weekly_seasonal:'Weekly baseline',daily_seasonal:'Daily baseline',last_value:'Last-value baseline'})[name] || name;
}
function renderPlanning(data) {
  planningData=data;if(data.synthetic_preview)document.title='SYNTHETIC PREVIEW · OccupAI Planning';el('planningOutputs').hidden=false;el('exportPlanning').disabled=false;
  const p=data.planner,o=data.operations,c=data.coverage;
  el('planningStatus').textContent=`${data.synthetic_preview?'SYNTHETIC PREVIEW · ':''}Known as of ${timeLabel(data.as_of)} SAST · ${data.target.replaceAll('_',' ')} · ${data.source==='sensor'?'Doorway sensors':'AI camera'} · ${data.regime==='unreviewed'?'Default source group':data.regime}`;
  el('reviewedSummary').textContent=`${c.reviewed_slots} / ${c.open_slots}`;el('forecastSummary').textContent=`${p.prediction_count} / ${p.open_slots}`;
  el('auditSummary').textContent=display(data.count_audit.mae);el('healthSummary').textContent=data.alerts.length?`${data.alerts.length} alert${data.alerts.length===1?'':'s'}`:'No signals';
  el('coverageNote').textContent=`${c.reviewed_slots} reviewed half-hours · ${data.count_audit.n} count checks`;
  const grid=el('coverageGrid');grid.replaceChildren(node('span','SAST','coverage-time'));for(let i=0;i<48;i++)grid.append(node('span',i%4===0?String(Math.floor(i/2)).padStart(2,'0'):'','coverage-time'));
  c.bins.forEach((b,i)=>{if(i%48===0)grid.append(node('span',new Date(b.time).toLocaleDateString('en-ZA',{timeZone:'Africa/Johannesburg',month:'short',day:'numeric'}),'coverage-day'));const cell=node('button',null,'coverage-cell');cell.type='button';cell.dataset.state=b.status;const label=`${timeLabel(b.time)} SAST · ${coverageState(b.status)} · ${b.source_kind==='recorded_stream'?'Recorded readings':b.source_kind==='operator_imported_interval'?'Observed interval':'No recording'} · ${b.covered_seconds} seconds · observed mean ${display(b.observed_mean)}`;cell.title=label;cell.setAttribute('aria-label',label);cell.addEventListener('click',()=>openSourceReview(b));grid.append(cell);});
  table('streamList',[['Recorded stream','stream_id'],['Session','session'],['Configuration','configuration'],['Review',r=>actionButton('Review stream',()=>openSourceReview(null,r.stream_id))]],c.streams,'Record a source to add it to this view.');
  el('plannerNote').textContent=p.status==='issued'?`${p.model} · issued ${timeLabel(p.issued_at)} SAST`:'Create this week’s forecast from reviewed history, or import a saved forecast below.';
  const week=el('weekPlan');week.replaceChildren();for(let day=0;day<7;day++){const points=p.points.slice(day*48,(day+1)*48),open=points.filter(x=>x.open),values=open.filter(x=>x.point!=null),annotation=p.annotations[day];const card=node('article',null,'plan-day');card.append(node('h3',new Date(points[0].time).toLocaleDateString('en-ZA',{timeZone:'Africa/Johannesburg',weekday:'short',month:'short',day:'numeric'})));const tags=[...annotation.holidays,...annotation.paydays.map(x=>`Payday ${x.type}`),...annotation.events];if(tags.length)card.append(node('div',tags.join(' · '),'day-tag'));const peak=values.length?Math.max(...values.map(x=>x.point)):null;card.append(node('div',display(peak),'day-peak'));card.append(node('p','Peak occupancy'));const bars=node('div',null,'day-bars');open.forEach(x=>{const bar=node('span',null,'day-bar'+(x.point==null?' missing':''));bar.style.height=(x.point==null?3:Math.max(2,x.point/Math.max(1,peak)*40))+'px';bar.title=`${timeLabel(x.time)} · ${display(x.point)}`;bars.append(bar);});card.append(bars);card.append(node('p',`${values.length} / ${open.length} intervals forecast`));if(open.length&&values.length===open.length)card.append(node('p',`${display(values.reduce((s,x)=>s+x.point*.5,0))} people-hours`));if(!annotation.calendar_available)card.append(node('p','Holiday calendar unavailable for this date.'));week.append(card);}
  table('forecastTable',[['Half-hour SAST',r=>timeLabel(r.time)],['Current hours',r=>r.open?'Open':'Closed'],['Prediction','point'],['80% range',r=>r.lower80==null?'—':`${display(r.lower80)}–${display(r.upper80)}`],['95% range',r=>r.lower95==null?'—':`${display(r.lower95)}–${display(r.upper95)}`],['Hours revised',r=>r.current_schedule_changed?actionButton('Review hours',()=>reviewRecordKind('hours',record=>record.data.date===localDate(r.time))):'']],p.points.filter(r=>r.open||r.point!=null));
  el('scoreNote').textContent='Forecasts compared with recorded outcomes.';
  table('scoreTable',[['Model',r=>planningModelName(r.model)],['Matched outcomes','n'],['MAE','mae'],['RMSE','rmse'],['Bias','bias'],['MASE','mase'],['80% coverage',r=>r.coverage80==null?'—':display(r.coverage80*100)+'%'],['95% coverage',r=>r.coverage95==null?'—':display(r.coverage95*100)+'%'],['Intervals scored','interval_n']],data.scorecard.models);
  table('comparisonTable',[['Candidate',r=>planningModelName(r.model)],['Baseline',r=>planningModelName(r.baseline)],['Paired slots','n'],['Candidate MAE','mae'],['Baseline MAE','baseline_mae'],['MAE improvement','improvement']],data.scorecard.comparisons,'Model comparisons appear as matching outcomes are recorded.');
  table('cohortTable',[['Model',r=>planningModelName(r.model)],['Issue-known event cohort','cohort'],['N','n'],['MAE','mae'],['Bias','bias']],data.scorecard.models.flatMap(m=>(m.by_event||[]).map(r=>({...r,model:m.model}))));
  table('leadTable',[['Model',r=>planningModelName(r.model)],['Lead day','day'],['N','n'],['MAE','mae'],['Bias','bias']],data.scorecard.models.flatMap(m=>m.by_lead_day.map(r=>({...r,model:m.model}))));
  const events=el('eventList');events.replaceChildren();p.annotations.forEach(a=>{const item=node('div',null,'event-day');item.append(node('strong',a.local_date));item.append(node('div',[...a.holidays,...a.paydays.map(v=>'Shifted payday '+v.type),...a.events].join(' · ')||'No announced events'));events.append(item);});
  const health=el('healthList');health.replaceChildren();data.alerts.forEach(a=>{const row=node('div',null,'alert-row');const [label,action]=healthAction(a.code);row.append(node('p',a.message),actionButton(label+' ↗',action));health.append(row);});if(!data.alerts.length)health.append(node('p','No active alerts.','empty-state'));
  const settings=o.settings;el('scenarioNote').textContent=`Staffing estimate · Capacity: ${display(settings.capacity)}. People per staff: ${display(settings.people_per_staff)}. Busy threshold: ${display(settings.busy_threshold)}.`;
  table('scenarioTable',[['Half-hour SAST',r=>timeLabel(r.time)],['Demand','predicted'],['Capacity use',r=>r.utilisation_percent==null?'—':display(r.utilisation_percent)+'%'],['Over capacity',r=>r.over_capacity?'Yes':'—'],['Scenario staff','suggested_staff'],['Above max staff','staffing_gap'],['95% upper scenario','upper95_staff'],['Busy',r=>r.busy==null?'—':r.busy?'Yes':'No']],o.scenarios,'Set capacity and staffing assumptions, then create a forecast to compare scenarios.');
  el('reservationNote').textContent='Bookings and attendance by arrival time.';table('reservationTable',[['Arrival SAST',r=>timeLabel(r.time)],['Booked','booked'],['Cancelled','cancelled'],['Seated','seated'],['No-show','no_show'],['Walk-ins','walk_in']],o.reservations);
  table('weatherTable',[['Valid SAST',r=>timeLabel(r.valid_from)],['Issued SAST',r=>timeLabel(r.forecast_issued_at)],['Location','location'],['Provider','provider'],['°C','temperature_c'],['Rain mm','rain_mm']],o.weather);
  const map=el('venueMap');map.replaceChildren();o.tables.forEach(t=>{const tile=node('div',null,'venue-table'+(t.occupied_seats==null?'':' known'));Object.assign(tile.style,{left:t.x+'%',top:t.y+'%',width:t.width+'%',height:t.height+'%'});tile.append(node('strong',t.table_id),node('span',`${display(t.occupied_seats)} / ${t.seats} seats`));tile.title=`${t.section} · ${t.in_use==null?'Unknown':t.in_use?'In use':'Not in use'}`;map.append(tile);});if(!o.tables.length)map.append(node('p','Add the venue’s real table layout and usable seat inventory.','empty-state'));
  table('tableTable',[['Table','table_id'],['Section','section'],['Seats','seats'],['Observed occupied','occupied_seats'],['In use',r=>r.in_use==null?'Unknown':r.in_use?'Yes':'No'],['Observed seconds','observed_seconds'],['Seat use',r=>r.seat_utilisation_percent==null?'—':display(r.seat_utilisation_percent)+'%'],['Overlap',r=>r.overlap?actionButton('Review observations',()=>reviewRecordKind('table_state',record=>record.data.table_id===r.table_id)):'']],o.tables);
  const dwell=el('dwellView');dwell.replaceChildren(node('h3','Observed table stays'),node('div',`${display(o.dwell.completed_median_minutes)} min`,'duration-stat'),node('p',`${o.dwell.completed_n} completed · ${o.dwell.censored_n} unfinished. Completed p10–p90: ${display(o.dwell.completed_p10_minutes)}–${display(o.dwell.completed_p90_minutes)} minutes.`),node('p','Completed stays'));
  const queue=el('queueView');queue.replaceChildren(node('h3','Observed waiting times'),node('div',`${display(o.queue.served_median_wait_minutes)} min`,'duration-stat'),node('p',`${o.queue.served_n} served · ${o.queue.abandoned_n} abandoned · ${o.queue.waiting.length} still waiting. Served p90: ${display(o.queue.served_p90_wait_minutes)} minutes.`),node('p','Recorded wait times'));
  table('recordsTable',[['Kind','kind'],['Record ID','record_id'],['Revision','revision'],['Known SAST',r=>timeLabel(r.known_at)],['Revise',r=>{const button=node('button','Load next revision');button.type='button';button.addEventListener('click',()=>editRecord(r));return button;}]],data.records.filter(r=>kinds[r.kind]));
  table('historyTable',[['Kind','kind'],['Record ID','record_id'],['Revision','revision'],['Receipt SAST',r=>timeLabel(r.recorded_at)],['Active',r=>r.active?'Yes':'Retracted']],data.history.filter(r=>kinds[r.kind]));
}
function inputDefinition() {return kinds[el('recordKind').value];}
function renderFields(values={}) {
  const definition=inputDefinition();el('inputHelp').textContent=definition.help;const holder=el('domainFields');holder.replaceChildren();
  for(const [key,label,type='text',choices] of definition.fields){const wrap=node('label',label);let field=node(type==='select'?'select':type==='json'?'textarea':'input');field.id='domain_'+key;field.dataset.field=key;
    if(type==='select'){choices.forEach(v=>{const option=node('option',v||'Not selected');option.value=v;field.append(option);});}
    else if(type==='bool'){field.type='checkbox';field.checked=values[key]??false;}
    else if(type.includes('datetime'))field.type='datetime-local';else if(type==='date')field.type='date';else if(type.includes('number')||type.includes('integer')){field.type='number';field.step=type.includes('integer')?'1':'any';}else if(type!=='json')field.type='text';
    if(type!=='bool'&&!type.startsWith('optional')&&!(type==='select'&&choices.includes(''))&&type!=='list')field.required=true;
    if(values[key]!=null&&type!=='bool')field.value=type.includes('datetime')?localInput(values[key]):type==='json'?JSON.stringify(values[key]):type.includes('list')?values[key].join(', '):values[key];
    if(key==='intervals'&&values[key]==null)field.value='[[480,1140]]';
    wrap.append(field);holder.append(wrap);if(key==='intervals'){wrap.id='advancedHoursField';}
    if(key==='date')field.addEventListener('change',syncHoursDates);
  }
  el('simpleHours').hidden=el('recordKind').value!=='hours';
  if(el('recordKind').value==='hours'){const intervals=values.intervals??[[480,1140]];el('hoursClosed').checked=!intervals.length;el('hoursAdvanced').checked=intervals.length>1;if(intervals.length===1){el('hoursOpen').value=minuteTime(intervals[0][0]);el('hoursClose').value=minuteTime(intervals[0][1]);}updateSimpleHours();}
}
function minuteTime(value){return String(Math.floor(value/60)).padStart(2,'0')+':'+String(value%60).padStart(2,'0');}
function updateSimpleHours(){if(el('recordKind').value!=='hours')return;el('advancedHoursField').hidden=!el('hoursAdvanced').checked;el('hoursOpen').disabled=el('hoursClosed').checked;el('hoursClose').disabled=el('hoursClosed').checked;}
function syncHoursDates(){if(el('recordKind').value!=='hours'||!el('domain_date').value)return;const date=el('domain_date').value;el('recordStart').value=date+'T00:00';el('recordEnd').value=localInput(new Date(date+'T00:00:00+02:00').getTime()+86400000);}
function readDomain() {const data={};for(const [key,,type='text'] of inputDefinition().fields){const field=el('domain_'+key);const v=field.value;
  if(type==='bool')data[key]=field.checked;else if(type.includes('datetime'))data[key]=offsetStamp(v);else if(type==='json'){try{data[key]=JSON.parse(v);}catch(_){throw Error('Opening windows must be valid JSON.');}}
  else if(type.includes('list')){if(v||!type.startsWith('optional'))data[key]=v.split(',').map(x=>x.trim()).filter(Boolean);}else if(type.includes('integer')||type.includes('number')){data[key]=v===''?null:Number(v);if(data[key]!=null&&!Number.isFinite(data[key]))throw Error('Use finite numeric values.');}
  else data[key]=type==='optional_text'?v:v||null;}
  if(el('recordKind').value==='hours'&&!el('hoursAdvanced').checked){const minute=v=>{const parts=v.split(':').map(Number);return parts[0]*60+parts[1];};data.intervals=el('hoursClosed').checked?[]:[[minute(el('hoursOpen').value),minute(el('hoursClose').value)]];syncHoursDates();}
  return data;
}
function recordPayload() {const data=readDomain();if(['stay','queue'].includes(el('recordKind').value)){const started=data.started_at||data.joined_at;const ended=data.ended_at||data.served_at||data.left_at;el('recordStart').value=localInput(started);el('recordEnd').value=localInput(ended||Math.max(planningNow(),new Date(started).getTime()+60000));}const record={kind:el('recordKind').value,...scope(),revision:Number(el('recordRevision').value),valid_from:offsetStamp(el('recordStart').value),valid_to:offsetStamp(el('recordEnd').value),active:el('recordActive').checked,data};if(el('recordId').value)record.record_id=el('recordId').value;if(el('recordKnown').value)record.known_at=offsetStamp(el('recordKnown').value);return record;}
function seedNewValidity(){const kind=el('recordKind').value;const day=localDate(planningNow());if(['review','table','settings'].includes(kind)){el('recordStart').value=kind==='review'?localInput(planningNow()-28*86400000):day+'T00:00';el('recordEnd').value=localInput(planningNow()+28*86400000);}else if(['event','reservation','weather'].includes(kind)){el('recordStart').value=el('planStart').value+'T08:00';el('recordEnd').value=el('planStart').value+'T08:30';}}
function newRecord() {el('reviewContext').hidden=true;el('inputTitle').textContent=kinds[el('recordKind').value].label;el('recordId').value='';el('recordRevision').value='1';el('recordKnown').value='';el('recordActive').checked=true;const now=planningNow();el('recordStart').value=localInput(Math.floor(now/1800000)*1800000-1800000);el('recordEnd').value=localInput(Math.floor(now/1800000)*1800000);renderFields();seedNewValidity();if(el('recordKind').value==='hours'){el('domain_date').value=el('planStart').value;syncHoursDates();}}
function editRecord(r) {el('recordKind').value=r.kind;el('recordId').value=r.record_id;el('recordRevision').value=r.revision+1;el('recordKnown').value='';el('recordStart').value=localInput(r.valid_from);el('recordEnd').value=localInput(r.valid_to);el('recordActive').checked=true;el('planRoom').value=r.room;el('planSource').value=r.source;el('planRegime').value=r.regime;el('planTarget').value=r.target;renderFields(r.data);el('inputTitle').textContent='Revise '+kinds[r.kind].label.toLowerCase();el('reviewContext').hidden=true;goToSection('inputSection',r.kind==='review'?'domain_evidence':'recordKind');}
function updateMutationButtons(){const disabled=mutationBusy||!!el('planAsOf').value;['saveRecord','issueBaseline','importRecords','importForecast'].forEach(id=>el(id).disabled=disabled);}
async function mutate(action) {if(mutationBusy)return;if(el('planAsOf').value){message('Clear the historical as-of filter before adding current inputs.',true);return;}mutationBusy=true;updateMutationButtons();try{const result=await action();message(result.message||`Saved ${result.saved?.length??result.forecast_ids?.length??1} local record(s).`);if(typeof loadReviewQueue==='function')await loadReviewQueue();await loadPlanning();}catch(error){message(error.message,true);}finally{mutationBusy=false;updateMutationButtons();}}
function message(value,error=false){el('inputMessage').textContent=value;el('inputMessage').classList.toggle('error',error);}
function download(name,value) {const blob=new Blob([JSON.stringify(value,null,2)+'\n'],{type:'application/json'});const url=URL.createObjectURL(blob);const a=node('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
async function fileJSON(){const file=el('importFile').files[0];if(!file)throw Error('Choose a local JSON file.');if(file.size>65536)throw Error('Use a file smaller than 64 KB.');try{return JSON.parse(await file.text());}catch(_){throw Error('The selected file is not valid JSON.');}}
function bootPlanning(){Object.entries(kinds).forEach(([key,value])=>{const option=node('option',value.label);option.value=key;el('recordKind').append(option);});const now=planningNow();el('planStart').value=localDate(now+86400000);el('coverageStart').value=localDate(now-6*86400000);
  const query=new URLSearchParams(window.location.search);
  const defaults=window.occupaiPlanningWorkspace;
  if(defaults&&((!query.has('room')&&!query.has('source')&&!query.has('regime'))||query.get('regime')===defaults.regime)){
    for(const key of ['room','source','regime','target','start','coverage_start','review_start','review_end'])if(!query.has(key)&&defaults[key])query.set(key,defaults[key]);
  }
  for(const [key,id] of Object.entries({room:'planRoom',source:'planSource',regime:'planRegime',target:'planTarget',start:'planStart',coverage_start:'coverageStart'}))if(query.has(key))el(id).value=query.get(key);
  if(!query.has('target'))el('planTarget').value=el('planSource').value==='sensor'?'people_present':'camera_visible_people';
  newRecord();el('recordKind').addEventListener('change',newRecord);el('newRecord').addEventListener('click',newRecord);
  el('scopeForm').addEventListener('submit',event=>{event.preventDefault();void loadPlanning();});el('refreshPlan').addEventListener('click',()=>void loadPlanning());el('planAsOf').addEventListener('input',updateMutationButtons);
  el('recordForm').addEventListener('submit',event=>{event.preventDefault();void mutate(async()=>request('/api/planning/records',{records:[recordPayload()]}));});
  el('issueBaseline').addEventListener('click',()=>void mutate(()=>request('/api/planning/issue',{...scope(),start:el('planStart').value,mode:'baseline'})));
  el('importRecords').addEventListener('click',()=>void mutate(async()=>request('/api/planning/records',await fileJSON())));
  el('importForecast').addEventListener('click',()=>void mutate(async()=>request('/api/planning/issue',{...await fileJSON(),...scope(),start:el('planStart').value,mode:'fixed_import'})));
  el('exportPlanning').addEventListener('click',()=>{if(planningData)download('OccupAI-planning-view.json',planningData);});
  el('downloadTemplate').addEventListener('click',()=>{try{download('OccupAI-input-template.json',{records:[recordPayload()]});}catch(error){message(error.message,true);}});
  el('hoursClosed').addEventListener('change',updateSimpleHours);el('hoursAdvanced').addEventListener('change',updateSimpleHours);
  document.querySelectorAll('[data-kind]').forEach(link=>link.addEventListener('click',event=>{event.preventDefault();if(link.dataset.kind==='review')openSourceReview();else if(link.dataset.kind==='audit'&&el('countReviewSection'))goToSection('countReviewSection','checkCount');else openInput(link.dataset.kind);}));
  el('planSource').addEventListener('change',()=>{el('planTarget').value=el('planSource').value==='sensor'?'people_present':'camera_visible_people';el('planRegime').value='unreviewed';newRecord();void loadPlanning({discoverGroup:true});});
  el('openForecastImport').addEventListener('click',()=>goToSection('forecastImport','importFile'));
  void loadPlanning({discoverGroup:!query.has('regime')}).then(()=>{if(typeof bootCountReview==='function')bootCountReview(query);if(kinds[query.get('kind')]){if(query.get('kind')==='review')openSourceReview();else openInput(query.get('kind'));}});
}
if(typeof module!=='undefined'&&module.exports)module.exports={display,localInput,offsetStamp,localDate,kinds,coverageState,coverageGuidance,healthAction,openSourceReview,openInput,reviewedSourceGroups,automaticSourceGroup};
if(typeof document!=='undefined')bootPlanning();

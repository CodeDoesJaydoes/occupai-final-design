/* Assisted count checks. Measurements and review boundaries are validated locally. */
'use strict';
let countReviewData=null,countReviewPeriod=null,countReviewEditing=null,countReviewBusy=false,countReviewGeneration=0,countPeriodGeneration=0,countReviewRequestId=null;
let countCheckIssue=null,countPeriodIssue=null;
function countReviewNow(){return typeof planningNow==='function'?planningNow():Date.now();}
function countReviewWorkspace(){return typeof planningWorkspaceActive==='function'&&planningWorkspaceActive()?{regime:scope().regime}:{};}
function countReviewScope(){const s=scope();return {room:s.room,source:s.source,regime:s.regime};}
function countReadingTime(value){return new Intl.DateTimeFormat('en-GB',{timeZone:'Africa/Johannesburg',day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(new Date(value));}
function countDifferenceText(measured,actual){
  if(measured==null||actual==null)return 'Not paired';
  const difference=measured-actual;
  return difference===0?'Matches':`${difference>0?'+':''}${Number(difference.toFixed(2))} recorded vs actual`;
}
function countRecommendation(measured,actual,source='sensor'){
  if(source!=='sensor'||measured==null||actual==null||!Number.isFinite(measured)||!Number.isFinite(actual))return '';
  if(measured<actual)return 'Possible missed entry: the recorded count is below your observed count. A missed ENTER or an extra EXIT could explain it.';
  if(measured>actual)return 'Possible missed exit: the recorded count is above your observed count. A missed EXIT or an extra ENTER could explain it.';
  return 'Counts match at this time. This does not establish what happened during earlier sensor warnings.';
}
function showCountRecommendation(){
  const selected=countReviewEditing||countReviewData?.observations.find(r=>String(r.id)===el('checkReading').value);
  const measured=countReviewEditing?selected?.measured_count:selected?.count;
  const value=el('checkCount').value.trim();
  el('checkRecommendation').textContent=countRecommendation(measured,value===''?null:Number(value),el('planSource').value);
}
function countReviewMessage(text,error=false){el('countReviewMessage').textContent=text;el('countReviewMessage').classList.toggle('error',error);}
function updateCountReviewButtons(){
  const locked=countReviewBusy||!!el('planAsOf').value;
  el('checkSave').disabled=locked||(!countReviewEditing&&!el('checkReading').value);
  el('periodSave').disabled=locked||!countReviewPeriod||!el('periodDecision').value||
    (el('periodDecision').value==='accept'&&!countReviewPeriod.can_accept);
}
function showCountReading(){
  const selected=countReviewEditing||countReviewData?.observations.find(r=>String(r.id)===el('checkReading').value);
  const count=countReviewEditing?selected?.measured_count:selected?.count;
  const stale=selected&&countReviewData&&Date.parse(countReviewData.server_time)-Date.parse(selected.time)>30000;
  el('checkMeasured').textContent=selected?`${display(count)} recorded · ${countReadingTime(selected.time)} SAST${stale?' · Historical reading; compare only with what you observed then.':''}`:'No recorded reading is available for this source.';
  el('checkReading').disabled=!!countReviewEditing;
  el('checkSave').textContent=countReviewEditing?'Save correction as next revision':'Save count check';
  el('checkCancelEdit').hidden=!countReviewEditing;
  showCountRecommendation();
  updateCountReviewButtons();
}
function editCountCheck(audit){
  countCheckIssue=null;
  countReviewEditing=audit;el('checkCount').value=audit.manual_count;
  el('checkNote').value='';showCountReading();
  el('checkCount').focus();
  countReviewMessage('Editing this manual check. Its recorded count and time stay fixed; the earlier revision is preserved.');
}
async function loadCountReview(at=null){
  countCheckIssue=null;
  const generation=++countReviewGeneration;countReviewMessage('Loading recorded counts and forecast readiness…');
  try{
    const query=new URLSearchParams(countReviewScope());if(at)query.set('at',at);
    const data=await request('/api/count-checks?'+query);
    if(generation!==countReviewGeneration)return;
    countReviewData=data;countReviewEditing=null;countReviewRequestId='count-check-'+crypto.randomUUID();
    el('checkCount').value='';el('checkNote').value='';
    const selector=el('checkReading');selector.replaceChildren();
    data.observations.forEach(r=>{const option=node('option',`${countReadingTime(r.time)} · ${display(r.count)} recorded`);option.value=String(r.id);selector.append(option);});
    selector.value=data.selected_observation_id==null?'':String(data.selected_observation_id);
    showCountReading();
    table('checkHistory',[['Observed SAST',r=>countReadingTime(r.time)],['Recorded','measured_count'],['Actual','manual_count'],
      ['Result',r=>countDifferenceText(r.measured_count,r.manual_count)],['System suggestion',r=>r.recommendation?.title||'—'],['Review',r=>actionButton('Revise check',()=>editCountCheck(r))]],
      data.audits,'No manual count checks yet. Save an independent count above.');
    const f=data.forecast,ready=f.readiness;
    el('guidedForecastStatus').textContent=`${ready.covered_bins}/${ready.required_bins} completed periods ready · ${f.status==='provisional'?'Near-term baseline available':f.reason_code==='QUALITY_FLAGS'?'Recorded counts need review':f.reason_code==='NO_RECENT_READINGS'?'No recent readings':'More usable history needed'}`;
    const holder=el('guidedCoverageBins');holder.replaceChildren();
    (ready.recent_bins||[]).forEach(bin=>{const button=actionButton(`${timeLabel(bin.start)} · ${bin.usable_slots}/${bin.required_slots}`,()=>{
      el('periodStart').value=localInput(bin.start);el('periodEnd').value=localInput(bin.end);void loadCountPeriod();
    });button.title=`${timeLabel(bin.start)}–${timeLabel(bin.end)} SAST. ${bin.excluded_observations} flagged readings. Review only counts you independently observed.`;holder.append(button);});
    el('periodSourceNote').textContent=data.review_supported?'Review an exception or exclude a recorded period.':'For camera counts, use source review.';
    el('periodLoad').disabled=!data.review_supported;
    countReviewMessage('');
    await loadCountPeriod();
    if(generation===countReviewGeneration)return data;
  }catch(error){if(generation!==countReviewGeneration)return;countReviewData=null;countReviewPeriod=null;countReviewMessage(error.message,true);}
  updateCountReviewButtons();
}
async function loadCountPeriod(){
  countPeriodIssue=null;
  const generation=++countPeriodGeneration,key=JSON.stringify(countReviewScope());
  countReviewPeriod=null;el('periodDecision').value='';el('periodAttest').checked=false;el('periodEvidence').value='';updateCountReviewButtons();
  if(el('planSource').value!=='sensor'){el('periodContext').textContent='Choose Doorway sensors to use this guided period review.';return;}
  try{
    const query=new URLSearchParams({...countReviewScope(),start:offsetStamp(el('periodStart').value),end:offsetStamp(el('periodEnd').value)});
    const data=await request('/api/count-period?'+query);
    if(generation!==countPeriodGeneration||key!==JSON.stringify(countReviewScope()))return;
    countReviewPeriod=data;
    const box=el('periodContext');box.replaceChildren(node('p',`${data.recorded_slots}/${data.expected_slots} five-second slots recorded · ${data.readings} readings.`));
    if(data.accepted!==null)box.append(node('p',data.accepted?'An accepted review exists. Saving creates its next revision.':'This period is excluded. Saving creates the next review revision.'));
    data.blockers.forEach(message=>box.append(node('p',message,'review-blocker')));
    data.discrepancies.forEach(a=>box.append(node('p',`${timeLabel(a.time)}: ${display(a.measured_count)} recorded, ${display(a.manual_count)} actual. ${a.until?'Next verified count: '+timeLabel(a.until)+'.':'Unresolved: recount and verify the live room count.'}`,'review-blocker')));
    if(data.suggested_regime)box.append(actionButton('Use current setup group',()=>{el('planRegime').value=data.suggested_regime;void loadPlanning().then(()=>loadCountReview());}));
    if(data.can_accept)box.append(node('p','Counts may be accepted only after your independent check of the entire selected period. Missing slots remain gaps.'));
    const details=node('details');details.append(node('summary','Recorded source details'));
    details.append(node('p',`Recorded streams: ${data.stream_ids.join(', ')||'None'}`),node('p',`Advisory flags: ${data.reviewable_flags.join(', ')||'None'}`));box.append(details);
    updateCountReviewButtons();return data;
  }catch(error){if(generation!==countPeriodGeneration||key!==JSON.stringify(countReviewScope()))return;el('periodContext').textContent=error.message;}
  updateCountReviewButtons();
}
async function runCountReviewMutation(action){
  if(countReviewBusy)return;
  if(el('planAsOf').value){countReviewMessage('Clear the historical as-of filter before saving a current review.',true);return;}
  countReviewBusy=true;updateCountReviewButtons();
  try{const result=await action();await loadReviewQueue();countReviewMessage(result.message);await loadPlanning();await loadCountReview();countReviewMessage(result.message);}
  catch(error){countReviewMessage(error.message,true);}
  finally{countReviewBusy=false;updateCountReviewButtons();}
}
function bootCountReview(query){
  bootReviewQueue();
  const end=Math.floor(countReviewNow()/300000)*300000;
  el('periodStart').value=localInput(query.get('review_start')||end-300000);
  el('periodEnd').value=localInput(query.get('review_end')||end);
  el('checkReading').addEventListener('change',()=>{countCheckIssue=null;countReviewEditing=null;countReviewRequestId='count-check-'+crypto.randomUUID();el('checkCount').value='';showCountReading();});
  el('checkCount').addEventListener('input',showCountRecommendation);
  el('checkLatest').addEventListener('click',()=>{el('checkCount').value='';void loadCountReview();});
  el('checkCancelEdit').addEventListener('click',()=>{countReviewEditing=null;el('checkCount').value='';showCountReading();});
  el('checkForm').addEventListener('submit',event=>{event.preventDefault();void runCountReviewMutation(()=>{
    if(!el('checkCount').value.trim())throw Error('Enter the actual human count; it is never copied from the sensor.');
    const payload={...countReviewScope(),manual_count:Number(el('checkCount').value),note:el('checkNote').value.trim()};
    if(countCheckIssue)payload.issue_id=countCheckIssue;
    if(countReviewEditing)Object.assign(payload,{record_id:countReviewEditing.record_id,revision:countReviewEditing.revision+1});
    else Object.assign(payload,{observation_id:Number(el('checkReading').value),record_id:countReviewRequestId,revision:1});
    return request('/api/count-checks',payload);
  });});
  el('periodLoad').addEventListener('click',()=>void loadCountPeriod());
  ['periodStart','periodEnd'].forEach(id=>el(id).addEventListener('input',()=>{countPeriodIssue=null;countReviewPeriod=null;updateCountReviewButtons();}));
  el('periodHalfHour').addEventListener('click',()=>{const end=Math.floor(countReviewNow()/1800000)*1800000;el('periodStart').value=localInput(end-1800000);el('periodEnd').value=localInput(end);void loadCountPeriod();});
  el('periodDecision').addEventListener('change',updateCountReviewButtons);
  el('periodForm').addEventListener('submit',event=>{event.preventDefault();void runCountReviewMutation(()=>{
    if(!countReviewPeriod||!el('periodDecision').value)throw Error('Load a period and choose a review decision.');
    return request('/api/count-period',{...countReviewScope(),...(countPeriodIssue?{issue_id:countPeriodIssue}:{}),start:countReviewPeriod.start,end:countReviewPeriod.end,
      evidence:el('periodEvidence').value.trim(),
      accepted:el('periodDecision').value==='accept',operator_attested:el('periodAttest').checked});
  });});
  el('planAsOf').addEventListener('input',updateCountReviewButtons);
  el('refreshPlan').addEventListener('click',()=>void loadCountReview());
  el('scopeForm').addEventListener('submit',()=>void loadCountReview());
  el('planSource').addEventListener('change',()=>{countReviewEditing=null;el('checkCount').value='';void loadCountReview();});
  void loadCountReview(query.get('at')).then(()=>{if(query.has('at')||query.has('review_start'))goToSection('countReviewSection','checkCount');});
}
let reviewQueueData=null,reviewQueueGeneration=0,reviewQueueSelection=null,reviewQueueLoading=false,reviewBulkBusy=false;
function updateReviewBulkControls(){
  const ready=reviewQueueData && !reviewQueueLoading && !reviewBulkBusy && !el('planAsOf').value
    && reviewQueueData.room===el('planRoom').value && String(reviewQueueData.days)===el('queueDays').value;
  const open=reviewQueueData?.issues.filter(i=>i.state==='open').length||0;
  const reviewed=reviewQueueData?.issues.filter(i=>i.state==='reviewed').length||0;
  el('markAllReviewed').disabled=!ready||open===0;
  el('clearReviewedList').disabled=!ready||reviewed===0;
  el('reviewBulkScope').textContent=ready
    ? `Doorway flags · ${reviewQueueData.room} · ${el('queueDays').selectedOptions?.[0]?.textContent||'Last '+reviewQueueData.days+' days'} · ${open} need review · ${reviewed} reviewed`
    : el('planAsOf').value?'Return to current records to manage reviews.':'Refresh the selected room and window to manage reviews.';
}
async function runBulkReview(action){
  updateReviewBulkControls();
  const button=el(action==='mark_reviewed'?'markAllReviewed':'clearReviewedList');
  if(button.disabled)return;
  const selection={room:reviewQueueData.room,days:reviewQueueData.days,action,...countReviewWorkspace()};
  reviewBulkBusy=true;updateReviewBulkControls();el('reviewBulkMessage').textContent='Updating reviews…';
  try{
    const result=await request('/api/review-issues/bulk',selection);
    reviewQueueSelection=null;el('queueActionForm').hidden=true;
    if(action==='mark_reviewed')el('queueFilter').value='open';
    await loadReviewQueue();
    el('reviewBulkMessage').textContent=result.message;
  }catch(error){el('reviewBulkMessage').textContent=`Could not update reviews. ${error.message}`;}
  finally{reviewBulkBusy=false;updateReviewBulkControls();}
}
async function loadReviewQueue(){
  if(!el('reviewQueueItems'))return;
  const generation=++reviewQueueGeneration;
  reviewQueueLoading=true;updateReviewBulkControls();
  try{
    const query=new URLSearchParams({room:el('planRoom').value,days:el('queueDays').value,include_cleared:'1',...countReviewWorkspace()});
    const data=await request('/api/review-issues?'+query);
    if(generation!==reviewQueueGeneration)return;
    reviewQueueData=data;
    const reviewed=data.issues.filter(i=>i.state==='reviewed').length,archived=data.issues.filter(i=>i.state==='cleared').length;
    el('reviewQueueSummary').textContent=`Automatic approval is on · ${data.open} flags need review · ${reviewed} reviewed · ${archived} archived.`;
    const holder=el('reviewQueueItems');holder.replaceChildren();
    const filter=el('queueFilter').value;
    const issues=data.issues.filter(i=>filter==='all'||i.state===filter);
    if(!issues.length)holder.append(node('p',filter==='open'?'No flagged discrepancies need review in this window.':'No flags match this filter.'));
    issues.forEach(issue=>{
      const card=node('article',null,'review-queue-item');
      const title=issue.kind==='flagged_period'?`Sensor period · ${countReadingTime(issue.start)}–${countReadingTime(issue.end)} SAST`:issue.title;
      card.append(node('h3',title),node('p',`${countReadingTime(issue.time)} SAST · ${issue.state==='open'?'Needs review':issue.state==='cleared'?'Archived':'Reviewed'}`,'subtle'),node('p',issue.reason));
      if(issue.recommendation)card.append(node('p',`System suggestion: ${issue.recommendation.title}. ${issue.recommendation.detail}`,'system-note'));
      if(issue.count_correction){const c=issue.count_correction;card.append(node('p',`Confirmed missed ${c.direction==='ENTER'?'entry (+1)':'exit (−1)'} · count ${c.previous_count} → ${c.new_count}`,'review-note'));}
      if(issue.review)card.append(node('p',`Reviewed by ${issue.review.reviewed_by}${issue.review.note?': '+issue.review.note:'.'}`,'review-note'));
      const actions=node('div',null,'form-actions');
      if(issue.kind!=='sensor_gap'||issue.period_complete)actions.append(actionButton('Review period',()=>{
        el('planSource').value='sensor';el('planTarget').value='people_present';
        el('periodStart').value=localInput(issue.start);el('periodEnd').value=localInput(issue.end);
        void loadCountPeriod().then(loaded=>{if(loaded&&loaded===countReviewPeriod&&el('planRoom').value===data.room&&el('planSource').value==='sensor')countPeriodIssue=issue.issue_id;});goToSection('countReviewSection','periodStart');
      }));
      if(issue.observation_time)actions.append(actionButton('Check recorded count',()=>{
        el('planSource').value='sensor';el('planTarget').value='people_present';
        void loadCountReview(issue.observation_time).then(loaded=>{if(loaded&&loaded===countReviewData&&el('planRoom').value===data.room&&el('planSource').value==='sensor')countCheckIssue=issue.issue_id;});goToSection('countReviewSection','checkCount');
      }));
      if(issue.can_confirm_crossing&&!el('planAsOf').value){
        actions.append(actionButton('Confirm missed entry (+1)',()=>void openCrossingReview(issue,data.room,'ENTER')));
        actions.append(actionButton('Confirm missed exit (−1)',()=>void openCrossingReview(issue,data.room,'EXIT')));
      }
      actions.append(actionButton(issue.state==='open'?'Mark reviewed':'Reopen',()=>{
        reviewQueueSelection={issue,state:issue.state==='open'?'reviewed':'open',room:data.room};
        el('queueActionTitle').textContent=`${issue.state==='open'?'Review':'Reopen'}: ${issue.title}`;
        el('queueNote').value='';el('queueActionForm').hidden=false;
        el('queueActionSave').focus();
      }));
      card.append(actions);holder.append(card);
    });
  }catch(error){if(generation===reviewQueueGeneration){reviewQueueData=null;el('reviewQueueSummary').textContent=`Flag queue unavailable: ${error.message}`;}}
  finally{if(generation===reviewQueueGeneration){reviewQueueLoading=false;updateReviewBulkControls();}}
}
function bootReviewQueue(){
  bootCrossingReview();
  el('markAllReviewed').addEventListener('click',()=>runBulkReview('mark_reviewed'));
  el('clearReviewedList').addEventListener('click',()=>runBulkReview('clear_reviewed'));
  for(const id of ['planRoom','planAsOf'])el(id).addEventListener('input',updateReviewBulkControls);
  el('refreshReviewQueue').addEventListener('click',()=>void loadReviewQueue());
  el('queueDays').addEventListener('change',()=>void loadReviewQueue());
  el('queueFilter').addEventListener('change',()=>void loadReviewQueue());
  el('queueActionCancel').addEventListener('click',()=>{reviewQueueSelection=null;el('queueActionForm').hidden=true;});
  el('queueActionForm').addEventListener('submit',async event=>{
    event.preventDefault();if(!reviewQueueSelection)return;
    const selection=reviewQueueSelection;el('queueActionSave').disabled=true;
    try{
      const result=await request('/api/review-issues',{room:selection.room,issue_id:selection.issue.issue_id,state:selection.state,
        note:el('queueNote').value.trim(),...countReviewWorkspace()});
      reviewQueueSelection=null;el('queueActionForm').hidden=true;await loadReviewQueue();
      el('reviewQueueSummary').append(node('p',result.message));
    }catch(error){el('reviewQueueSummary').textContent=error.message;}
    finally{el('queueActionSave').disabled=false;}
  });
  el('scopeForm').addEventListener('submit',()=>{reviewQueueSelection=null;el('queueActionForm').hidden=true;void loadReviewQueue();});
  void loadReviewQueue();
}
if(typeof module!=='undefined'&&module.exports)module.exports={countDifferenceText,countReadingTime,countRecommendation};

let crossingReviewSelection=null,crossingReviewGeneration=0,crossingReviewBusy=false;
async function openCrossingReview(issue,room,direction){
  if(crossingReviewBusy||el('planAsOf').value||room!==el('planRoom').value)return;
  const generation=++crossingReviewGeneration;
  crossingReviewSelection=null;el('crossingReviewForm').hidden=false;
  el('crossingReviewSave').disabled=true;el('crossingReviewNote').value='';
  el('crossingReviewTitle').textContent=direction==='ENTER'?'Confirm missed entry (+1)':'Confirm missed exit (−1)';
  el('crossingReviewPreview').textContent='Loading the current room count…';el('crossingReviewMessage').textContent='';
  try{
    const snapshot=await request('/api/sensors');
    if(generation!==crossingReviewGeneration||el('planRoom').value!==room||el('planAsOf').value)return;
    const current=snapshot.rooms.find(r=>r.room_id===room);
    if(!snapshot.receiver_online||!current||!Number.isInteger(current.count))throw Error('The live room count is unavailable.');
    const next=current.count+(direction==='ENTER'?1:-1);
    if(next<0||next>current.capacity)throw Error('This correction exceeds the room count limits. Verify the headcount instead.');
    crossingReviewSelection={room,issue_id:issue.issue_id,direction,expected_count:current.count};
    el('crossingReviewPreview').textContent=`Current occupancy: ${current.count} → ${next}. Flag: ${countReadingTime(issue.time)} SAST. Original sensor evidence stays in history.`;
    el('crossingReviewSave').disabled=false;el('crossingReviewSave').focus();
  }catch(error){el('crossingReviewMessage').textContent=error.message;}
}
function bootCrossingReview(){
  const cancel=()=>{++crossingReviewGeneration;crossingReviewSelection=null;el('crossingReviewForm').hidden=true;};
  el('crossingReviewCancel').addEventListener('click',()=>{if(!crossingReviewBusy)cancel();});
  for(const id of ['planRoom','planAsOf','planRegime','planSource'])el(id).addEventListener('input',cancel);
  el('scopeForm').addEventListener('submit',cancel);
  el('crossingReviewForm').addEventListener('submit',async event=>{
    event.preventDefault();
    if(!crossingReviewSelection||crossingReviewBusy||el('planAsOf').value||crossingReviewSelection.room!==el('planRoom').value)return;
    const selection={...crossingReviewSelection,note:el('crossingReviewNote').value.trim()};
    crossingReviewBusy=true;el('crossingReviewSave').disabled=true;
    try{
      const result=await request('/api/review-issues/crossing',selection);
      cancel();await loadReviewQueue();el('reviewQueueSummary').append(node('p',result.message));
    }catch(error){el('crossingReviewMessage').textContent=error.message;}
    finally{crossingReviewBusy=false;el('crossingReviewSave').disabled=false;}
  });
}

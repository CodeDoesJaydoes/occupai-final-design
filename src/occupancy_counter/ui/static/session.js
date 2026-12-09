// Access is enforced by the server; this script provides session feedback.
'use strict';
function returnToSignIn() {
  if (typeof releaseCamera === 'function') releaseCamera();
  if (typeof detachFeed === 'function') detachFeed();
  const next = ['#analytics','#activity','#overview'].includes(window.location.hash) ? window.location.hash : '#overview';
  window.location.replace('/login?expired=1&next=' + encodeURIComponent(next));
}
async function refreshSession() {
  try {
    const response = await fetch('/api/auth/session', {signal: AbortSignal.timeout(8000)});
    if (!response.ok) return;
    const session = await response.json();
    if (!session.authenticated) { returnToSignIn(); return; }
    document.getElementById('operatorName').textContent = session.username;
  } catch (_) { /* Existing source-status controls report service availability. */ }
}
document.getElementById('signOut').addEventListener('click', async () => {
  const button = document.getElementById('signOut');
  button.disabled = true;
  try {
    const response = await fetch('/api/auth/logout', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}', signal:AbortSignal.timeout(8000)});
    if (!response.ok && response.status !== 401) throw Error('Could not sign out. Try again.');
    if (typeof releaseCamera === 'function') releaseCamera();
    if (typeof detachFeed === 'function') detachFeed();
    window.location.replace('/login');
  } catch (error) {
    document.getElementById('sessionMessage').textContent = error.message;
    button.disabled = false;
  }
});
void refreshSession();
setInterval(refreshSession, 60000);

// A persistent in-app health notification. Identical polls do not re-announce.
let sensorNoticeSignature='',sensorNoticeBusy=false;
async function refreshSensorNotice(){
  if(sensorNoticeBusy||document.hidden)return;
  sensorNoticeBusy=true;
  try{
    const room=document.getElementById('planRoom')?.value||document.getElementById('roomSelect')?.value||'room-1';
    const response=await fetch('/api/review-status?'+new URLSearchParams({room}),{signal:AbortSignal.timeout(8000)});
    if(response.status===401)return;
    if(!response.ok)throw Error('Sensor health could not be checked.');
    const status=await response.json();
    const title = status.title === 'Forecast unavailable' ? 'Sensor-history forecast unavailable' : status.title;
    showSensorNotice(status.needs_attention??status.blocked,title,status.reasons,room,status.severity);
  }catch(error){showSensorNotice(true,'Sensor health unavailable',['The dashboard could not check sensor health. Check the local service.'],'room-1','warning');}
  finally{sensorNoticeBusy=false;}
}
function showSensorNotice(needsAttention,title,reasons,room,severity){
  const signature=JSON.stringify([needsAttention,title,reasons,room,severity]);if(signature===sensorNoticeSignature)return;
  sensorNoticeSignature=signature;
  let notice=document.getElementById('sensorHealthNotification');
  if(!notice){
    notice=document.createElement('aside');notice.id='sensorHealthNotification';notice.setAttribute('role','status');notice.setAttribute('aria-live','polite');
    Object.assign(notice.style,{padding:'8px 12px',margin:'0 0 10px',border:'1px solid #66503b',borderRadius:'8px',background:'#24232b',color:'#f2e8d9',fontSize:'13px'});
    document.querySelector('main')?.prepend(notice);
  }
  const wasOpen=notice.dataset.room===room && notice.children[0]?.open===true;
  notice.hidden=!needsAttention;notice.replaceChildren();notice.dataset.room=room;if(!needsAttention)return;
  notice.dataset.severity=severity;
  const disclosure=document.createElement('details');disclosure.open=wasOpen;
  const summary=document.createElement('summary');summary.textContent='Sensor status · '+(severity==='critical'?'Check connection':'Needs attention');summary.style.cursor='pointer';
  disclosure.append(summary);notice.append(disclosure);
  const heading=document.createElement('strong');heading.textContent=title;heading.style.display='block';heading.style.marginTop='10px';disclosure.append(heading);
  const detail=document.createElement('p');detail.textContent=(reasons||[]).join(' ');detail.style.margin='6px 0';disclosure.append(detail);
  const health=document.createElement('a');health.href='/zones';health.textContent='Open sensor health';
  const review=document.createElement('a');review.href='/planning?'+new URLSearchParams({room,source:'sensor'})+'#discrepancyQueueSection';review.textContent='Review flagged discrepancies';review.style.marginLeft='14px';
  disclosure.append(health,review);
}
void refreshSensorNotice();
setInterval(refreshSensorNotice,15000);
document.getElementById('roomSelect')?.addEventListener('change',()=>void refreshSensorNotice());
document.getElementById('scopeForm')?.addEventListener('submit',()=>void refreshSensorNotice());

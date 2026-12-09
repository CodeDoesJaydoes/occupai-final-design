"use strict";
const viewerEndpoint = path => (document.documentElement.dataset.apiPrefix || "") + path;
const byId = id => document.getElementById(id);
let token = null, selected = 2, state = null, connected = false, postBusy = false, clientError = null;
const cells = [];
for (let i=0;i<8;i++) { const c=document.createElement("span");c.textContent=i;byId("columns").append(c);const r=c.cloneNode(true);byId("rows").append(r); }
for (let z=0;z<64;z++) {
  const cell=document.createElement("button");cell.className="cell invalid";cell.type="button";
  cell.innerHTML=`<span class="zone">z${z}</span><span class="value">—</span><span class="recent">—</span>`;
  cell.setAttribute("aria-label",`Zone ${z}, raw row ${Math.floor(z/8)}, column ${z%8}`);
  cell.addEventListener("click",()=>{selected=z;render();});byId("grid").append(cell);cells.push(cell);
}
async function post(path, payload={}) {
  const response=await fetch(viewerEndpoint(path),{method:"POST",headers:{"Content-Type":"application/json","X-Viewer-Token":token},body:JSON.stringify(payload),signal:AbortSignal.timeout(2500)});
  const value=await response.json();if(!response.ok)throw new Error(value.error||"Request failed");return value;
}
function setError(message) { byId("error").textContent=message||"";byId("error").hidden=!message; }
function colour(mm) {
  const t=Math.max(0,Math.min(1,mm/Number(byId("scale").value)));
  const stops=[[255,196,88],[103,199,178],[44,108,169]];
  const segment=t<=.5?0:1, f=t<=.5?t*2:(t-.5)*2;
  return `rgb(${stops[segment].map((v,i)=>Math.round(v+(stops[segment+1][i]-v)*f)).join(",")})`;
}
function render() {
  if(!state)return;
  const f=state.frame, active=["preflight","live","stopping"].includes(state.phase), stale=!connected||state.phase!=="live"||state.frame_age_ms>700;
  byId("start").disabled=postBusy||!connected||active||state.start_blocked;
  byId("stop").disabled=postBusy||!active;byId("duration").disabled=active;
  byId("check").hidden=state.phase!=="error";byId("check").disabled=postBusy||active||!connected;
  byId("status").textContent=connected?state.message:"Viewer disconnected";
  byId("substatus").textContent=connected?(state.phase==="live"?"Positioning feedback only · no person count":state.phase==="stopped"?`${state.stop_reason}. Last frame retained; press Start for another preview.`:state.phase==="preflight"?"Waiting for verified native 8×8 / 10 Hz status before streaming.":"USB is closed until Start; previews stop automatically after the selected time."):"No live values are being received. Any active stream will stop when its page heartbeat expires.";
  byId("dot").className="dot "+(state.phase==="live"&&connected&&!stale?"live":state.phase==="error"||!connected?"error":"");
  byId("remaining").textContent=state.phase==="live"&&state.remaining_seconds!==null?`${Math.ceil(state.remaining_seconds)}s left`:"";
  byId("freshness").textContent=f?(state.phase==="live"?(state.frame_age_ms>700?"STALE · ":"")+`${state.frame_age_ms} ms old`:"Last frame · not live"):"No frame received";
  byId("freshness").classList.toggle("offline",Boolean(f&&stale));
  for(let z=0;z<64;z++) {
    const cell=cells[z],valid=f&&f.valid[z];cell.className=`cell${valid?"":" invalid"}${selected===z?" selected":""}${stale&&f?" stale":""}`;
    cell.style.background=valid?colour(f.depth_mm[z]):"";cell.style.color=valid?(f.depth_mm[z]>Number(byId("scale").value)*.6?"#f3f7ff":"#0a2530"):"";
    cell.querySelector(".value").textContent=valid?String(f.depth_mm[z]):"—";
    cell.querySelector(".recent").textContent=f?`${state.support_valid_counts[z]}/${state.support_window_frames}`:"—";
    cell.title=f?`z${z} · r${Math.floor(z/8)} c${z%8}\nRaw depth ${f.depth_mm[z]} mm · status ${f.raw_status[z]} · targets ${f.targets[z]}${valid?"":"\nInvalid: raw depth is not a measured surface"}`:`z${z}`;
  }
  byId("zone-title").textContent=`Zone ${selected} · r${Math.floor(selected/8)} c${selected%8}`;
  byId("selected-depth").replaceChildren(document.createTextNode(f&&f.valid[selected]?f.depth_mm[selected].toLocaleString():"—"),Object.assign(document.createElement("small"),{textContent:"mm"}));
  byId("valid-label").textContent=f?(f.valid[selected]?"Status 5 · valid distance":"Invalid / no valid return")+(stale?" · last frame":""):"Waiting for a frame";
  byId("raw-status").textContent=f?f.raw_status[selected]:"—";byId("targets").textContent=f?f.targets[selected]:"—";
  byId("support").textContent=f?`${state.support_valid_counts[selected]} / ${state.support_window_frames}`:"—";
  byId("raw-depth").textContent=f?`${f.depth_mm[selected]} mm${f.valid[selected]?"":" (invalid)"}`:"—";
  byId("frames").textContent=state.frames_received;byId("device-time").textContent=f?`${(f.timestamp_ms/1000).toFixed(3)} s`:"—";
  byId("valid-zones").textContent=f?`${f.valid.filter(Boolean).length} / 64`:"—";
  byId("off").textContent=state.recording_off_verified===null?"—":state.recording_off_verified?"Yes":"Unconfirmed";
  byId("usb").textContent=state.serial_closed?"Closed":"Open";
  byId("far-label").textContent=`${Number(byId("scale").value).toLocaleString()} mm`;
  setError(state.error||clientError);
}
byId("scale").addEventListener("change",render);
byId("start").addEventListener("click",async()=>{postBusy=true;clientError=null;render();try{await post("/api/start",{seconds:Number(byId("duration").value)});}catch(e){clientError=e.message;}finally{postBusy=false;render();}});
byId("stop").addEventListener("click",async()=>{postBusy=true;clientError=null;render();try{await post("/api/stop");}catch(e){clientError=e.message;}finally{postBusy=false;render();}});
byId("check").addEventListener("click",async()=>{postBusy=true;clientError=null;render();try{await post("/api/check");}catch(e){clientError=e.message;}finally{postBusy=false;render();}});
window.addEventListener("pagehide",()=>{if(token)fetch(viewerEndpoint("/api/stop"),{method:"POST",headers:{"Content-Type":"application/json","X-Viewer-Token":token},body:"{}",keepalive:true}).catch(()=>{});});
async function poll() {
  while(true){try{const response=await fetch(viewerEndpoint("/api/state"),{signal:AbortSignal.timeout(2000)});if(!response.ok)throw new Error("State unavailable");state=await response.json();connected=true;}catch(e){connected=false;}render();await new Promise(resolve=>setTimeout(resolve,100));}
}
async function heartbeat(){while(true){try{if(token)await post("/api/heartbeat");}catch(e){}await new Promise(resolve=>setTimeout(resolve,1000));}}
(async()=>{try{const response=await fetch(viewerEndpoint("/api/config"));const config=await response.json();token=config.token;poll();heartbeat();}catch(e){setError("Unable to reach the local viewer. "+e.message);byId("status").textContent="Viewer unavailable";}})();

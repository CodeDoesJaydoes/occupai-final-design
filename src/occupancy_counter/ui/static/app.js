const $ = (id) => document.getElementById(id);
const activeStates = new Set(["starting", "running", "stopping"]);
const LIVE_REFRESH_MS = 250;
let cameraSource = "native";
let cameraStream = null;
let frameToken = null;
let streamSession = null;
let lastStatus = null;
let serverAvailable = false;
let busy = false;
let toastTimer;
let cameraGeneration = 0;
let uploadGeneration = 0;
let cancelCameraRequest = null;
let lastError = "";
let sensorState = null;
let sensorReceivedAt = 0;
let sensorRoomSignature = "";
let sensorPollTimer = null;
let sensorPollInFlight = null;
let manualCrossingInFlight = false;
const pendingManualCrossings = new Map();
let statusReceivedAt = 0;
let countHistory = [];
let historySession = null;
let historyFrame = -1;
const frameCanvas = document.createElement("canvas");
const frameContext = frameCanvas.getContext("2d", { alpha: false });

function showToast(message) {
  $("toast").textContent = message;
  $("toast").classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("toast").classList.remove("show"), 6500);
}

function showError(message = "") {
  $("errorBanner").textContent = message;
  $("errorBanner").hidden = !message;
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...options.headers },
    signal: options.signal || AbortSignal.timeout(12000),
  });
  const payload = await response.json();
  if (response.status === 401 && payload.login_required && typeof returnToSignIn === 'function') returnToSignIn();
  if (!response.ok) throw new Error(payload.error || "OccupAI request failed.");
  return payload;
}

function isActive() { return activeStates.has(lastStatus?.status); }

function updateControls() {
  const active = isActive();
  $("setupControls").disabled = active || busy;
  $("startButton").disabled = !serverAvailable || active || busy || !$("modelSelect").value;
  $("startButton").hidden = active;
  $("stopButton").hidden = !active;
  $("stopButton").disabled = busy || lastStatus?.status === "stopping";
  $("stopButton").textContent = lastStatus?.status === "stopping" ? "Stopping…" : "■  Stop camera";
  $("cancelCameraConnection").hidden = !cancelCameraRequest;
  $("sessionHint").textContent = active
    ? (lastStatus.settings?.camera_source === "browser" ? "Keep this tab visible while counting. Stop to switch cameras." : "Stop the camera to change cameras or settings.")
    : "One camera at a time. Switch after stopping.";
}

async function loadModels() {
  try {
    const previous = $("modelSelect").value;
    const { models } = await api("/api/models");
    $("modelSelect").replaceChildren(...models.map((model) => {
      const option = new Option(model.label, model.id);
      option.dataset.size = model.size_mb;
      option.dataset.kind = model.kind || "detector";
      option.dataset.experimental = String(Boolean(model.experimental));
      option.dataset.confidence = model.default_confidence ?? 0.35;
      option.dataset.imgsz = model.default_imgsz ?? 416;
      option.dataset.iou = model.default_iou ?? 0.70;
      return option;
    }));
    if (!models.length) $("modelSelect").add(new Option("No models found", ""));
    else if (models.some((model) => model.id === previous)) $("modelSelect").value = previous;
    else {
      $("modelSelect").value = (models.find(model => model.preferred) || models[0]).id;
      applyModelDefaults();
    }
    updateModelNote();
  } catch (error) { showError(error.message); }
  updateControls();
}

function applyModelDefaults() {
  const option = $("modelSelect").selectedOptions[0];
  if (!option?.value) return;
  $("imgsz").value = option.dataset.imgsz;
  $("confidence").value = option.dataset.confidence;
  $("confidenceValue").textContent = Number(option.dataset.confidence).toFixed(2);
  if (option.dataset.kind === "native_rtdetr") $("device").value = "auto";
  if (option.dataset.kind === "onnx_detector") $("device").value = "cpu";
}

function updateModelNote() {
  const option = $("modelSelect").selectedOptions[0];
  const directCounter = option?.dataset.kind === "transformer_count";
  const nativeDetector = option?.dataset.kind === "native_rtdetr";
  const onnxDetector = option?.dataset.kind === "onnx_detector";
  if (!option?.value) {
    $("modelNote").textContent = "No camera models are available. Refresh after adding a model.";
  } else if (directCounter) {
    $("modelNote").textContent = "Counts people across the full camera view without drawing individual boxes.";
  } else if (nativeDetector) {
    $("modelNote").textContent = "Apple acceleration at image size 640. Choose Auto for acceleration or CPU for compatibility.";
  } else if (onnxDetector) {
    $("modelNote").textContent = `Counts people, chairs and tables locally on CPU at image size ${option.dataset.imgsz}.`;
  } else {
    $("modelNote").textContent = "Detects people and displays their locations in the camera view.";
  }
  $("imgsz").disabled = directCounter || nativeDetector || onnxDetector;
  $("device").querySelector('option[value="mps"]').disabled = onnxDetector;
  $("confidence").disabled = directCounter;
}

function releaseCamera() {
  if (cancelCameraRequest) cancelCameraRequest();
  cameraGeneration += 1;
  uploadGeneration += 1;
  frameToken = null;
  if (cameraStream) cameraStream.getTracks().forEach((track) => track.stop());
  cameraStream = null;
  $("cameraPreview").srcObject = null;
  $("cameraStage").classList.remove("previewing");
  $("connectCamera").textContent = "Connect camera";
}

function detachFeed() {
  $("cameraFeed").removeAttribute("src");
  $("cameraStage").classList.remove("streaming");
  streamSession = null;
}

function setSource(source) {
  if (isActive() || busy) return;
  releaseCamera();
  cameraSource = source;
  $("nativeSource").setAttribute("aria-pressed", String(source === "native"));
  $("browserSource").setAttribute("aria-pressed", String(source === "browser"));
  $("nativeOptions").hidden = source !== "native";
  $("nativeIndexField").hidden = source !== "native";
  $("browserOptions").hidden = source !== "browser";
  $("feedState").textContent = "STANDBY";
  $("activeCamera").textContent = "No camera active";
  showError();
}

function cameraError(error) {
  const messages = {
    NotAllowedError: "Camera access was denied. Allow camera access for this site and for your browser in macOS System Settings → Privacy & Security → Camera, then reconnect.",
    NotFoundError: "No camera is available. Connect your iPhone by USB, enable Continuity Camera, then refresh the camera list.",
    NotReadableError: "The camera could not start. Close other camera apps, check the iPhone connection, then reconnect.",
    OverconstrainedError: "The selected camera is no longer available. Refresh the list and select it again.",
    AbortError: "Camera connection was interrupted. Reconnect and try again.",
  };
  return messages[error.name] || error.message || "The camera could not connect.";
}

function checkMediaSupport() {
  if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
    throw new Error("Open OccupAI at http://127.0.0.1:8765 in Safari or Chrome on this Mac to use your iPhone camera.");
  }
}

function requestCameraStream(constraints) {
  // getUserMedia cannot be aborted; stop any stream arriving after cancellation.
  return new Promise((resolve, reject) => {
    let finished = false;
    const cancel = (message = "Camera connection cancelled.") => {
      if (finished) return;
      finished = true; clearTimeout(timer); cancelCameraRequest = null;
      reject(new Error(message));
    };
    const timer = setTimeout(() => cancel("The camera did not respond. Reconnect the USB cable, unlock and trust this Mac on the iPhone, then retry. Safari or Chrome can also be used at http://127.0.0.1:8765."), 25000);
    cancelCameraRequest = cancel;
    navigator.mediaDevices.getUserMedia(constraints).then(stream => {
      if (finished) { stream.getTracks().forEach(track => track.stop()); return; }
      finished = true; clearTimeout(timer); cancelCameraRequest = null; resolve(stream);
    }, error => {
      if (finished) return;
      finished = true; clearTimeout(timer); cancelCameraRequest = null; reject(error);
    });
    updateControls();
  });
}

async function refreshCameraList(preferredId) {
  checkMediaSupport();
  const devices = (await navigator.mediaDevices.enumerateDevices()).filter((device) => device.kind === "videoinput" && device.deviceId);
  const previous = preferredId || $("browserCamera").value;
  const selectedGone = previous && !devices.some((device) => device.deviceId === previous);
  $("browserCamera").replaceChildren(...devices.map((device, index) => new Option(device.label || `Camera ${index + 1}`, device.deviceId)));
  if (!devices.length) $("browserCamera").add(new Option("Connect to find cameras", ""));
  else if (!selectedGone && previous) $("browserCamera").value = previous;
  else if (!previous) {
    const iphone = devices.find((device) => /iphone|continuity/i.test(device.label));
    if (iphone) $("browserCamera").value = iphone.deviceId;
  }
  if (selectedGone && !cameraStream) $("cameraHint").textContent = "Your selected camera disconnected. Select a camera and reconnect.";
  return devices;
}

async function connectCamera() {
  checkMediaSupport();
  const requestedId = $("browserCamera").value;
  releaseCamera();
  const generation = cameraGeneration;
  $("cameraHint").textContent = "Waiting for camera access… Allow access when your browser asks.";
  const stream = await requestCameraStream({
    audio: false,
    video: { ...(requestedId ? { deviceId: { exact: requestedId } } : {}), width: { ideal: 1280 }, height: { ideal: 720 }, frameRate: { ideal: 15 } },
  });
  if (generation !== cameraGeneration) { stream.getTracks().forEach((track) => track.stop()); return false; }
  cameraStream = stream;
  const track = stream.getVideoTracks()[0];
  track.addEventListener("ended", () => {
    if (cameraStream !== stream) return;
    const message = "Camera disconnected. Reconnect your iPhone, refresh the camera list, then restart the camera.";
    if (isActive()) stopTest().then(() => showError(message));
    else { releaseCamera(); $("feedState").textContent = "STANDBY"; showError(message); }
  });
  $("cameraPreview").srcObject = stream;
  try {
    await $("cameraPreview").play();
    await refreshCameraList(track.getSettings().deviceId);
  } catch (error) { releaseCamera(); throw error; }
  $("cameraStage").classList.add("previewing");
  $("feedState").textContent = "PREVIEW";
  $("activeCamera").textContent = track.label || "Browser camera";
  $("connectCamera").textContent = "Disconnect preview";
  $("cameraHint").textContent = /iphone|continuity/i.test(track.label)
    ? "iPhone connected. Check your framing, then start the camera."
    : "Preview connected. If this is your Mac camera, choose your iPhone from the list above.";
  return true;
}

async function handleConnect() {
  if (busy || isActive()) return;
  if (cameraStream) {
    releaseCamera();
    $("cameraHint").textContent = "Preview disconnected. Connect again when you’re ready.";
    $("feedState").textContent = "STANDBY";
    $("activeCamera").textContent = "No camera active";
    return;
  }
  busy = true; updateControls(); showError();
  try { await connectCamera(); }
  catch (error) { const message = cameraError(error); showError(message); $("cameraHint").textContent = message; }
  finally { busy = false; updateControls(); }
}

async function switchBrowserCamera() {
  if (!cameraStream || busy || isActive()) return;
  busy = true; updateControls(); showError();
  try { await connectCamera(); }
  catch (error) { showError(cameraError(error)); }
  finally { busy = false; updateControls(); }
}

function settingsPayload() {
  const settings = {
    room_id: $("roomSelect").value || "room-1",
    model_id: $("modelSelect").value,
    camera_source: cameraSource,
    camera_label: cameraSource === "browser" ? cameraStream?.getVideoTracks()[0]?.label || "Browser camera" : `Mac / USB · Camera ${$("cameraIndex").value}`,
    camera_index: Number($("cameraIndex").value), device: $("device").value,
    imgsz: Number($("imgsz").value), confidence: Number($("confidence").value), iou: Number($("modelSelect").selectedOptions[0]?.dataset.iou ?? 0.7), max_det: 100,
  };
  settings.ignore_regions = $("modelSelect").selectedOptions[0]?.dataset.kind === "transformer_count" ? [] : savedPhotoAreas(settings);
  return settings;
}

async function uploadFrames(token, generation) {
  while (generation === uploadGeneration && token === frameToken && cameraStream) {
    const started = performance.now();
    try {
      const video = $("cameraPreview");
      if (video.readyState >= 2 && video.videoWidth) {
        const scale = Math.min(1, 1280 / Math.max(video.videoWidth, video.videoHeight));
        frameCanvas.width = Math.max(1, Math.round(video.videoWidth * scale));
        frameCanvas.height = Math.max(1, Math.round(video.videoHeight * scale));
        frameContext.drawImage(video, 0, 0, frameCanvas.width, frameCanvas.height);
        const blob = await new Promise((resolve) => frameCanvas.toBlob(resolve, "image/jpeg", 0.82));
        if (generation !== uploadGeneration || token !== frameToken) return;
        if (!blob) throw new Error("The camera preview could not be captured. Reconnect and try again.");
        await api("/api/frame", { method: "POST", headers: { "Content-Type": "image/jpeg", "X-Camera-Token": token }, body: blob });
      }
    } catch (error) {
      if (generation !== uploadGeneration) return;
      await stopTest();
      showError(`Camera connection interrupted. ${error.message}`);
      return;
    }
    // One request at a time; the server keeps the newest frame instead of a growing queue.
    await new Promise((resolve) => setTimeout(resolve, Math.max(10, 100 - (performance.now() - started))));
  }
}

async function startTest(event) {
  event?.preventDefault();
  if (busy || isActive() || !$("setupForm").reportValidity()) return;
  busy = true; updateControls(); showError(); lastError = "";
  try {
    if (cameraSource === "browser" && !cameraStream && !await connectCamera()) return;
    const settings = settingsPayload();
    detachFeed();
    const result = await api("/api/start", { method: "POST", body: JSON.stringify(settings) });
    frameToken = result.frame_token;
    lastStatus = { ...lastStatus, status: "starting", settings };
    if (frameToken) void uploadFrames(frameToken, ++uploadGeneration);
    renderStatus({ ...lastStatus, error: null, frame_index: 0, visible_people: 0, occupancy: 0, fps: 0, inference_ms: 0 });
    $("settingsDialog").close();
  } catch (error) { releaseCamera(); showError(cameraError(error)); }
  finally { busy = false; updateControls(); }
}

async function stopTest() {
  busy = true;
  const token = frameToken;
  releaseCamera(); detachFeed(); updateControls();
  try {
    const result = await api("/api/stop", { method: "POST", body: JSON.stringify(token ? { frame_token: token } : {}) });
    if (lastStatus) renderStatus({ ...lastStatus, status: result.status, fps: 0 });
  } catch (error) { showError(`Could not confirm the camera stopped. ${error.message}`); }
  finally { busy = false; updateControls(); }
}

function renderStatus(status) {
  const previouslyActive = isActive();
  lastStatus = status;
  statusReceivedAt = Date.now();
  $("fps").textContent = Number(status.fps).toFixed(1);
  $("latency").textContent = Number(status.inference_ms).toFixed(1);
  $("photoAreaSummary").textContent = `${status.settings?.ignore_regions?.length || 0} photograph areas`;
  $("frameCounter").textContent = `${Number(status.frame_index).toLocaleString()} frames processed`;
  $("activeModel").textContent = status.model_label || "No model running";
  $("activeModel").title = status.model_label || "";
  $("visibleTables").textContent = status.visible_tables ?? "—";
  $("visibleChairs").textContent = status.visible_chairs ?? "—";
  $("availableSeats").textContent = status.available_seats ?? "View table inventory ↗";
  $("countingMethod").textContent = status.model_kind === "transformer_count"
    ? "Direct transformer estimate"
    : "Person detections";
  $("statusPill").className = `status-pill ${status.status}`;
  const labels = { idle: "Camera standby", starting: "Starting camera…", running: "Live inference", stopping: "Stopping…", stopped: "Camera stopped", error: "Needs attention" };
  $("statusPill").querySelector("span").textContent = labels[status.status] || status.status;
  document.querySelector(".live-dot").classList.toggle("active", status.status === "running");
  $("feedState").textContent = status.status === "running" ? "LIVE" : status.status === "starting" ? "STARTING" : cameraStream ? "PREVIEW" : "STANDBY";
  if (isActive()) {
    $("activeCamera").textContent = status.settings?.camera_label || "Mac / USB camera";
  } else if (!cameraStream) $("activeCamera").textContent = "No camera active";
  if (status.status === "running" && status.frame_index > 0 && streamSession !== status.started_at) {
    $("cameraFeed").src = `/api/stream?t=${Date.now()}`;
    streamSession = status.started_at;
  }
  if (!isActive()) {
    if (previouslyActive) releaseCamera();
    detachFeed();
  }
  $("emptyTitle").textContent = status.status === "starting" ? "Getting your camera ready…" : status.status === "error" ? "Let’s reconnect your camera." : "Bring your room into view.";
  $("emptyDescription").textContent = status.status === "starting" ? "Loading your model. The first frame may take a moment." : status.status === "error" ? "Check the message below, then restart the camera." : "Connect a camera to see person detections and the current visible count.";
  if (status.error && status.error !== lastError) { showError(status.error); lastError = status.error; }
  updateControls();
  renderCombined();
}

async function pollStatus() {
  try {
    const status = await api("/api/status");
    serverAvailable = true;
    // Control requests set their own interim state; avoid racing an older status response.
    if (!busy) renderStatus(status);
  } catch (_) {
    serverAvailable = false;
    renderCombined();
    $("statusPill").className = "status-pill error";
    $("statusPill").querySelector("span").textContent = "Server unavailable";
    if (!busy) { releaseCamera(); detachFeed(); }
    updateControls();
  } finally { setTimeout(pollStatus, LIVE_REFRESH_MS); }
}

// The camera is an observation; the sensor ledger remains a separate source.
function currentRoom() { return $("roomSelect").value || "room-1"; }
function liveCamera() {
  return serverAvailable && lastStatus?.status === "running" && lastStatus.frame_index > 0
    && lastStatus.frame_age_seconds != null
    && lastStatus.frame_age_seconds + (Date.now() - statusReceivedAt) / 1000 <= 5
    && (lastStatus.settings?.room_id || "room-1") === currentRoom();
}
function cell(tag, text, className) {
  const el = document.createElement(tag); el.textContent = text;
  if (className) el.className = className;
  return el;
}
function ageText(age) {
  if (age == null) return "No heartbeat received";
  if (age < 60) return `${Math.max(0, Math.round(age))}s ago`;
  if (age < 3600) return `${Math.floor(age / 60)}m ago`;
  if (age < 86400) return `${Math.floor(age / 3600)}h ago`;
  return `${Math.floor(age / 86400)}d ago`;
}
function timeText(value) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime()) ? date.toLocaleTimeString([], { hour12: false }) : "—";
}
const faultLabels = {
  ready: "Ready", uncalibrated: "Calibration needed", calibrating: "Calibrating",
  sensor_error: "Sensor needs attention", queue_full: "Event buffer full", storage_error: "Storage needs attention",
};
function receiverReadyForCountDisplay(state, room, devices, elapsed) {
  return state?.receiver_online && elapsed <= 5 && devices.length > 0
    && devices.every(d => d.online && d.age_seconds != null && d.age_seconds + elapsed <= 30
      && d.state === 'ready' && d.counting_confirmation?.confirmed && d.counting_coverage_usable)
    && room.quality_flags?.every(f => devices.some(d => f === `SENSOR_QUALITY:${d.node_id}:degraded`
      || (f === `POSSIBLE_MISSED_CROSSINGS:${d.node_id}` && d.sensor_quality?.notice_uncertain === false)));
}
function renderSensors() {
  const state = sensorState;
  const available = state?.available;
  const elapsed = (Date.now() - sensorReceivedAt) / 1000;
  const room = available ? state.rooms.find(r => r.room_id === currentRoom()) : null;
  const devices = available ? state.devices.filter(d => d.room_id === currentRoom()) : [];
  const online = devices.filter(d => d.online && d.age_seconds != null && d.age_seconds + elapsed <= 30).length;
  $("sensorOccupancy").textContent = room?.count ?? "—";
  $("compareSensor").textContent = room?.count ?? "—";
  $("sensorEntries").textContent = room?.entries ?? "—";
  $("sensorExits").textContent = room?.exits ?? "—";
  const resetAt = room?.count_reset_at_utc;
  const manualReset = resetAt && new Date(resetAt).toLocaleTimeString('en-GB', {timeZone:'Africa/Johannesburg',hour12:false}) !== '00:00:00';
  if ($('sensorEntriesNote')) $('sensorEntriesNote').textContent = manualReset ? `Entries since reset · ${timeText(resetAt)}` : 'Doorway entries since midnight';
  if ($('sensorExitsNote')) $('sensorExitsNote').textContent = manualReset ? `Exits since reset · ${timeText(resetAt)}` : 'Doorway exits since midnight';

  $("sensorCountNote").textContent = !available ? "Sensor records unavailable"
    : !room ? "No sensor room selected"
    : room.count == null ? "Set a starting count to begin"
    : room.boundary_adjustments > 0 ? "Entries +1 · exits −1 · earlier count boundary warning retained"
    : devices.some(d=>(d.sensor_quality?.notice_uncertain ?? d.sensor_quality?.uncertain)) ? "Recorded room count · review needed"
    : receiverReadyForCountDisplay(state, room, devices, elapsed) ? 'Entries +1 · exits −1 automatically'
    : room.status !== "ready" || online !== devices.length || !devices.length || !state.receiver_online || elapsed > 5
      ? "Recorded room count · needs attention"
      : room.count_basis === "daily_reset" ? "Entries +1 · exits −1 · reset at midnight"
      : "Entries +1 · exits −1 automatically";
  $("nodeSummary").textContent = available ? `${online} / ${devices.length} ONLINE` : "UNAVAILABLE";
  const receiver = Boolean(available && state.receiver_online && elapsed <= 5);
  updateCrossingButtons(room, receiver);
  $("receiverStatus").className = `receiver-status ${receiver ? "" : "offline"}`;
  $("receiverStatus").querySelector("span").textContent = receiver ? "Local sensor receiver connected"
    : available ? "Receiver offline · showing saved records" : "Sensor connection unavailable";
  $("sensorUpdated").textContent = available ? `Records read ${timeText(state.server_time_utc)}` : "No current sensor update";
  $("sensorDevices").replaceChildren();
  for (const node of devices) {
    const age = node.age_seconds == null ? null : node.age_seconds + elapsed;
    const active = node.online && age != null && age <= 30;
    const row = cell("div", "", "node");
    const top = cell("div", "", "node-top");
    const title = cell("div", "", "node-title");
    title.append(cell("strong", (node.door_name && !/^door-/.test(node.door_name) ? node.door_name : node.door_id.replace(/^door-/, "Doorway "))), cell("small", node.node_id));
    top.append(cell("span", "⇄", "node-icon"), title, cell("span", active ? "Online" : "Offline", `node-state ${active ? "online" : ""}`));
    const meta = cell("div", "", "node-meta");
    meta.append(cell("span", active ? faultLabels[node.state] || node.state : "Last heartbeat"), cell("span", ageText(age)));
    row.append(top, meta);
    const zones=node.diagnostics?.resolution;
    const mode=cell('div','', 'sensor-mode');
    mode.append(cell('span',[16,64].includes(zones) ? `${zones===16?'4×4':'8×8'} mode · ${node.diagnostics.valid_zones ?? '—'}/${zones} valid zones` : 'Mode not reported','sensor-mode-label'));
    const modeButtons=cell('div','', 'sensor-mode-buttons');
    modeButtons.hidden=node.diagnostics?.resolution_control!==1;
    for(const resolution of [16,64]) {
      const button=cell('button',resolution===16?'4×4':'8×8');button.type='button';
      button.setAttribute('aria-pressed',String(zones===resolution));
      button.disabled=!active || !receiver || node.diagnostics?.resolution_control!==1 || !node.diagnostics?.sensor_ready || node.diagnostics?.time_synced!==true || node.diagnostics?.queued_events>0 || ['calibrating','queue_full','storage_error'].includes(node.state) || zones===resolution || node.mode_control?.status==='pending';
      button.addEventListener('click',()=>openSensorMode(node,resolution));modeButtons.append(button);
    }
    mode.append(modeButtons);row.append(mode);
    const control=node.mode_control;
    if(control?.status==='pending')row.append(cell('p',`Switch to ${control.resolution===16?'4×4':'8×8'} requested · waiting for sensor confirmation.`,'node-warning'));
    else if(control?.status==='failed')row.append(cell('p',`Mode change failed: ${control.error}`,'node-warning'));
    else if(control?.status==='expired')row.append(cell('p','Mode request expired. Check the connection and try again.','node-warning'));
    const notes = [];
    const quality=node.sensor_quality;
    if(quality?.notice_uncertain ?? quality?.uncertain) notes.push('Room count needs review');
    if (node.state && node.state !== "ready") notes.push(faultLabels[node.state] || node.state);
    if (node.diagnostics?.counting_validated === false && !node.counting_confirmation?.confirmed) {
      const review=cell('a','Review source accuracy ↗','inline-button');
      review.href='/planning?'+new URLSearchParams({room:currentRoom(),source:'sensor',target:'people_present'})+'#countReviewSection';
      row.append(review);
    }
    if (node.sequence_gap) notes.push("Missing event sequence");
    if (node.diagnostics?.lost_events) notes.push(`${node.diagnostics.lost_events} events lost`);
    if (node.diagnostics?.queued_events) notes.push(`${node.diagnostics.queued_events} events buffered`);
    if (notes.length) row.append(cell("p", `${active ? "" : "Last reported: "}${notes.join(" · ")}`, "node-warning"));
    $("sensorDevices").append(row);
  }
  if (!devices.length) $("sensorDevices").append(cell("p", available ? "No sensors are assigned to this room." : "Start the local sensor service to receive doorway events.", "empty-note"));
  const events = available ? state.events.filter(e => e.room_id === currentRoom()) : [];
  $("sensorEventCount").textContent = `${events.length} RECENT EVENTS`;
  $("sensorEvents").replaceChildren();
  if (!events.length) {
    const tr = document.createElement("tr");
    const td = cell("td", available ? "No saved crossings for this room yet. New entries and exits will appear here." : "Sensor records are unavailable.", "table-empty");
    td.setAttribute("colspan", "6"); tr.append(td); $("sensorEvents").append(tr);
  }
  events.forEach(event => {
    const tr = document.createElement("tr");
    const received = cell("td", timeText(event.server_received_at_utc));
    received.title = event.server_received_at_utc || "";
    const dir = document.createElement("td");
    dir.append(cell("span", event.direction === "ENTER" ? "↙ Entry" : "↗ Exit", `direction ${event.direction === "EXIT" ? "exit" : ""}`));
    const quality = crossingWarnings(event).map(f => ({TIME_UNSYNCED:"Time unsynchronised",LOW_CONFIDENCE:"Low confidence"}[f] || f)).join(" · ") || "—";
    const review=document.createElement('a');review.textContent='Review count';
    review.href='/planning?'+new URLSearchParams({room:event.room_id||currentRoom(),source:'sensor',target:'people_present',at:event.server_received_at_utc||''})+'#countReviewSection';
    const reviewCell=document.createElement('td');reviewCell.append(review);
    tr.append(received, dir, cell("td", event.door_id), cell("td", event.node_id), cell("td", quality),reviewCell);
    $("sensorEvents").append(tr);
  });
  return {room, available, receiver, online, devices};
}
function crossingWarnings(event) {
  // Fixed development scores are not evidence of a low-confidence crossing.
  return (event.quality_flags||[]).filter(flag=>flag!=='LOW_CONFIDENCE'||
    (typeof event.confidence==='number'&&Number.isFinite(event.confidence)&&event.confidence>=0&&event.confidence<0.5));
}
function renderCountChart(live) {
  if (historySession !== lastStatus?.started_at) {
    countHistory = []; historyFrame = -1; historySession = lastStatus?.started_at;
  }
  if (live && lastStatus.frame_index !== historyFrame) {
    countHistory.push({count:lastStatus.occupancy, time:Date.now()});
    countHistory = countHistory.slice(-60); historyFrame = lastStatus.frame_index;
  }
  const enough = countHistory.length > 1;
  $("chartEmpty").hidden = enough;
  $("chartEmpty").textContent = live ? "Collecting live readings…" : "Your count stream will appear when the camera is running.";
  $("countChartSvg").hidden = !enough;
  $("chartHigh").hidden = !enough;
  $("chartLow").hidden = !enough;
  $("chartEnd").textContent = live ? "Now" : "Last reading";
  if (enough) {
    const max = Math.max(2, ...countHistory.map(v => v.count));
    $("chartHigh").textContent = `${max} people`;
    const t0 = countHistory[0].time;
    const duration = Math.max(1, countHistory.at(-1).time - t0);
    const points = countHistory.map(v => `${((v.time-t0)/duration*700).toFixed(1)},${(90-v.count/max*80).toFixed(1)}`).join(" ");
    $("countLine").setAttribute("points", points);
    $("countArea").setAttribute("d", `M0,100 L${points.replaceAll(" ", " L")} L700,100 Z`);
    $("chartRange").textContent = `${live ? "Live" : "Previous readings"} · ${countHistory.length} readings · ${Math.round(duration/1000)}s span`;
    $("countChart").setAttribute("aria-label", `${live ? "Live" : "Previous"} AI count history. Current recorded count ${countHistory.at(-1).count}. Range 0 to ${max} people.`);
  } else $("chartRange").textContent = live ? "Collecting live readings" : "Waiting for live readings";
}
function renderCombined() {
  const live = liveCamera();
  const sameRoom = (lastStatus?.settings?.room_id || "room-1") === currentRoom();
  const {room} = renderSensors();
  for (const id of ["occupancy", "compareAI"]) $(id).textContent = live ? lastStatus.occupancy : "—";
  $("visiblePeople").textContent = live ? lastStatus.visible_people : "—";
  $("fps").textContent = live ? Number(lastStatus.fps).toFixed(1) : "0.0";
  $("visibleTables").textContent = live ? lastStatus.visible_tables ?? "—" : "—";
  $("visibleChairs").textContent = live ? lastStatus.visible_chairs ?? "—" : "—";
  $("aiCountNote").textContent = live ? "People visible in the current camera view"
    : !sameRoom && isActive() ? "Camera is monitoring a different room"
    : lastStatus?.status === "starting" ? "Camera is starting…"
    : lastStatus?.status === "running" ? "No fresh camera reading" : "Start the camera to see a live count";
  if (lastStatus?.status === "running" && !live) {
    $("feedState").textContent = "NO FRESH COUNT";
    $("statusPill").className = "status-pill error";
    $("statusPill").querySelector("span").textContent = "Waiting for camera";
    document.querySelector(".live-dot").classList.remove("active");
  }
  $("comparisonNote").textContent = live && room?.count != null
    ? `Difference: ${Math.abs(lastStatus.occupancy-room.count)} people`
    : "Doorway count and camera view.";
  renderCountChart(live);
}
function pollSensors() {
  // Operator actions can request an immediate refresh. Reuse an active request
  // and replace the pending timer so each page keeps just one polling loop.
  clearTimeout(sensorPollTimer);
  sensorPollTimer = null;
  if (sensorPollInFlight) return sensorPollInFlight;
  sensorPollInFlight = (async () => {
    try {
      sensorState = await api("/api/sensors", {signal:AbortSignal.timeout(4000)});
      sensorReceivedAt = Date.now();
      const signature = JSON.stringify((sensorState.rooms || []).map(r => [r.room_id, r.name]));
      if (signature !== sensorRoomSignature && sensorState.rooms?.length) {
        const selected = currentRoom();
        $("roomSelect").replaceChildren(...sensorState.rooms.map(r => new Option(r.name, r.room_id)));
        if (sensorState.rooms.some(r => r.room_id === selected)) $("roomSelect").value = selected;
        sensorRoomSignature = signature;
      }
      renderCombined();
    } catch (_) { sensorState = null; renderCombined(); }
    finally {
      sensorPollInFlight = null;
      sensorPollTimer = setTimeout(pollSensors, LIVE_REFRESH_MS);
    }
  })();
  return sensorPollInFlight;
}

function updateCrossingButtons(room, receiver) {
  const unavailable = manualCrossingInFlight || !receiver || !room?.counting_day || room.count == null;
  $("addRoomEntry").disabled = unavailable || room.count >= room.capacity;
  $("addRoomExit").disabled = unavailable || room.count <= 0;
}

async function addRoomCrossing(button, direction) {
  const room = sensorState?.rooms?.find(r => r.room_id === currentRoom());
  if (!room || button.disabled || manualCrossingInFlight) return;

  // Reuse the request ID if a response was lost after the receiver saved it.
  const key = JSON.stringify([room.room_id, direction]);
  let payload = pendingManualCrossings.get(key);
  if (payload?.counting_day !== room.counting_day) {
    payload = {room_id: room.room_id, direction, counting_day: room.counting_day, request_id: crypto.randomUUID()};
    pendingManualCrossings.set(key, payload);
  }
  manualCrossingInFlight = true;
  updateCrossingButtons(room, true);
  try {
    const result = await api("/api/manual-crossing", {method: "POST", body: JSON.stringify(payload)});
    pendingManualCrossings.delete(key);
    showToast(result.message);
  } catch (error) {
    showToast(error.message);
  } finally {
    manualCrossingInFlight = false;
    await pollSensors();
  }
}

for (const [id, direction] of [["addRoomEntry", "ENTER"], ["addRoomExit", "EXIT"]]) {
  const button = $(id);
  button.addEventListener("click", () => addRoomCrossing(button, direction));
}

// Photograph areas are scoped to the selected room and physical camera label.
function photoAreaKey(settings) {
  return "tablepulse-photo-areas-v1:" + JSON.stringify([settings.room_id, settings.camera_source, settings.camera_index, settings.camera_label]);
}
function savedPhotoAreas(settings) {
  try { return JSON.parse(window.localStorage.getItem(photoAreaKey(settings)) || "[]"); }
  catch (_) { return []; }
}
function normalisePhotoRect(start, end) {
  return [Math.min(start[0], end[0]), Math.min(start[1], end[1]), Math.max(start[0], end[0]), Math.max(start[1], end[1])];
}
let photoDraft = [], photoImage = null, photoStart = null, photoSession = null, photoSettings = null;
function drawPhotoAreas(current = null) {
  const canvas = $("photoCanvas"), ctx = canvas.getContext("2d");
  ctx.drawImage(photoImage, 0, 0, canvas.width, canvas.height);
  for (const [x1,y1,x2,y2] of [...photoDraft, ...(current ? [current] : [])]) {
    ctx.fillStyle = "rgba(232,170,69,0.22)"; ctx.strokeStyle = "#ffca72"; ctx.lineWidth = 3;
    ctx.fillRect(x1*canvas.width,y1*canvas.height,(x2-x1)*canvas.width,(y2-y1)*canvas.height);
    ctx.strokeRect(x1*canvas.width,y1*canvas.height,(x2-x1)*canvas.width,(y2-y1)*canvas.height);
  }
  $("photoEditSummary").textContent = `${photoDraft.length} of 12 areas marked. Drag to add another.`;
}
function photoPoint(event) {
  const bounds = $("photoCanvas").getBoundingClientRect();
  return [Math.max(0, Math.min(1, (event.clientX-bounds.left)/bounds.width)), Math.max(0, Math.min(1, (event.clientY-bounds.top)/bounds.height))];
}
async function openPhotoEditor() {
  try {
    const state = await api("/api/status");
    if (state.status !== "running") { showToast("Start the camera, then choose Ignore photographs."); return; }
    if (state.model_kind === "transformer_count") { showToast("Choose RT-DETR or YOLO to mark photograph areas."); return; }
    photoSession = state.started_at; photoSettings = state.settings;
    photoDraft = (state.settings.ignore_regions || []).map(rect => [...rect]); photoStart = null;
    const image = new Image();
    await new Promise((resolve, reject) => {
      image.onload = resolve; image.onerror = () => reject(new Error("No camera image is available. Restart the camera and try again."));
      image.src = `/api/camera-snapshot?t=${Date.now()}`;
    });
    photoImage = image;
    $("photoCanvas").height = Math.round(1000*image.naturalHeight/image.naturalWidth);
    drawPhotoAreas(); $("photoDialog").showModal();
  } catch (error) { showError(error.message); }
}
$("editPhotoAreas").addEventListener("click", openPhotoEditor);
$("cancelPhotoAreas").addEventListener("click", () => { photoStart=null; $("photoDialog").close(); });
$("photoCanvas").addEventListener("pointerdown", event => {
  if (photoDraft.length >= 12 || !photoImage) return;
  photoStart = photoPoint(event); $("photoCanvas").setPointerCapture(event.pointerId);
});
$("photoCanvas").addEventListener("pointermove", event => { if (photoStart) drawPhotoAreas(normalisePhotoRect(photoStart,photoPoint(event))); });
$("photoCanvas").addEventListener("pointerup", event => {
  if (!photoStart) return;
  const rect = normalisePhotoRect(photoStart, photoPoint(event)); photoStart=null;
  if (rect[2]-rect[0] >= .005 && rect[3]-rect[1] >= .005) photoDraft.push(rect);
  drawPhotoAreas();
});
$("photoCanvas").addEventListener("pointercancel", () => { photoStart=null; if(photoImage) drawPhotoAreas(); });
$("undoPhotoArea").addEventListener("click", () => { photoDraft.pop(); drawPhotoAreas(); });
$("clearPhotoAreas").addEventListener("click", () => { photoDraft=[]; drawPhotoAreas(); });
$("savePhotoAreas").addEventListener("click", async () => {
  try {
    await api("/api/ignore-regions", {method:"POST",body:JSON.stringify({regions:photoDraft,session:photoSession})});
    let saved = true;
    try { window.localStorage.setItem(photoAreaKey(photoSettings),JSON.stringify(photoDraft)); } catch (_) { saved=false; }
    $("photoDialog").close();
    showToast(saved ? "Photograph areas applied and saved for this camera. Recheck them if the camera moves." : "Areas applied for this session. Browser storage is unavailable; mark them again after restarting.");
    renderStatus(await api("/api/status"));
  } catch(error) { showError(error.message); $("photoEditSummary").textContent=error.message; }
});

function openCameraSettings() { $("settingsDialog").showModal(); }
for (const id of ["openSettings", "setupCamera"]) $(id).addEventListener("click", openCameraSettings);
$("closeSettings").addEventListener("click", () => { if (cancelCameraRequest) cancelCameraRequest(); $("settingsDialog").close(); });
$("settingsDialog").addEventListener("cancel", () => { if (cancelCameraRequest) cancelCameraRequest(); });
$("cancelCameraConnection").addEventListener("click", () => { if (cancelCameraRequest) cancelCameraRequest(); });
$("roomSelect").addEventListener("change", () => {
  countHistory = []; historyFrame = -1; renderCombined();
});
setInterval(renderCombined, 1000);
pollSensors();

$("confidence").addEventListener("input", (event) => $("confidenceValue").textContent = Number(event.target.value).toFixed(2));
$("modelSelect").addEventListener("change", () => { applyModelDefaults(); updateModelNote(); updateControls(); });
$("refreshModels").addEventListener("click", loadModels);
$("nativeSource").addEventListener("click", () => setSource("native"));
$("browserSource").addEventListener("click", () => setSource("browser"));
$("connectCamera").addEventListener("click", handleConnect);
$("browserCamera").addEventListener("change", switchBrowserCamera);
$("refreshCameras").addEventListener("click", async () => {
  if (!cameraStream) { await handleConnect(); return; }
  try { await refreshCameraList(); showToast("Camera list refreshed. Select your iPhone when it appears."); }
  catch (error) { showError(cameraError(error)); }
});
$("setupForm").addEventListener("submit", startTest);
$("stopButton").addEventListener("click", stopTest);
$("iphoneHelp").addEventListener("click", () => $("iphoneDialog").showModal());
for (const id of ["closeIphoneHelp", "doneIphoneHelp"]) $(id).addEventListener("click", () => $("iphoneDialog").close());
$("fullscreenButton").addEventListener("click", async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else if ($("cameraStage").requestFullscreen) await $("cameraStage").requestFullscreen();
    else document.body.classList.toggle("expanded");
  } catch (_) { document.body.classList.toggle("expanded"); }
});
document.addEventListener("keydown", (event) => { if (event.key === "Escape") document.body.classList.remove("expanded"); });
$("cameraFeed").addEventListener("load", () => { if (isActive()) $("cameraStage").classList.add("streaming"); });
$("cameraFeed").addEventListener("error", () => { detachFeed(); });
navigator.mediaDevices?.addEventListener("devicechange", () => {
  if (cameraSource === "browser" && !busy && !isActive()) refreshCameraList().catch(() => {});
});
window.addEventListener("pagehide", () => {
  if (frameToken) navigator.sendBeacon("/api/stop", new Blob([JSON.stringify({ frame_token: frameToken })], { type: "application/json" }));
  releaseCamera();
});
function updateClock() { $("clock").textContent = new Date().toLocaleTimeString([], { hour12: false }); }
updateClock(); setInterval(updateClock, 1000);
loadModels(); pollStatus();

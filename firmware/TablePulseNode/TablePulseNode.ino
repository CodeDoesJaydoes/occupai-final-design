/* TablePulse doorway node: ESP32 + intact ST SATEL-VL53L7A breakout.
 * Commands at 115200 baud: c=empty-scene calibration, d=depth diagnostics,
 * s=status. Calibration is manual: never learn an occupied scene at boot.
 * Networking runs in another task, so HTTP timeouts do not block sensing.
 */
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <vl53l7cx_class.h>
#include <esp_timer.h>
#include <esp_system.h>
#include "DirectionFSM.h"
#include "CountingLayout.h"
#include "ObservedRowCrossing.h"
#include "AdaptiveBackground.h"
#include "EmptyReferenceCalibration.h"
#include "ActiveRowCounter.h"
#include "QualityMonitor.h"
#include "PrivateLanAddress.h"
#include "PreviewLease.h"
#if __has_include("Config.h")
#include "Config.h"
#else
#include "Config.example.h"
#endif
#ifndef ROOM_SIDE_THREE_BANDS
#define ROOM_SIDE_THREE_BANDS false
#endif

static_assert(SENSOR_SIDE == 4 || SENSOR_SIDE == 8, "Use 4x4 or 8x8.");
static_assert(SENSOR_HZ > 0 && SENSOR_HZ <= (SENSOR_SIDE == 8 ? 15 : 60), "Invalid ranging frequency.");
constexpr int MAX_ZONES = 64;
int sensorSide=SENSOR_SIDE, zoneCount=SENSOR_SIDE*SENSOR_SIDE;
constexpr int QUEUE_SIZE = 64;
constexpr char FIRMWARE_VERSION[] = "tablepulse-node-0.1.39-queue-recovery";
constexpr uint32_t FIRST_RETRY_MS = 250;
constexpr uint32_t MAX_RETRY_MS = 5000;
constexpr const char *COUNTING_LAYOUT = ROOM_SIDE_THREE_BANDS ? "core12-three-bands-v1" : "legacy";
constexpr const char *SUPPORT_LAYOUT = "bottom-row-linked-corroboration-v1";
// Continuous mode prioritises ranging performance for this USB-powered bench.
constexpr uint8_t RANGING_MODE = VL53L7CX_RANGING_MODE_CONTINUOUS;
VL53L7CX sensor(&Wire, PIN_LPN, PIN_I2C_RST);
VL53L7CX_ResultsData distances;
ActiveRowCounter counter;
DirectionFSM &crossing=counter.legacy;
ObservedRowCrossing &candidate=counter.row;
AdaptiveBackground background;
EmptyReferenceCalibration emptyCalibration;
QualityMonitor quality;
char qualityEpoch[37]={};
static_assert(VL53L7CX_NB_TARGET_PER_ZONE==1,"Quality metrics require the pinned one-target driver.");
static_assert(SENSOR_SIDE == 4 && SENSOR_HZ == 10 && TRAVEL_AXIS_ROWS && ROOM_SIDE_THREE_BANDS,
              "Observed-row counter build requires the pinned native4x4/10Hz room-side row layout.");
bool traceRecording=false;
uint32_t traceSession=0,traceFrames=0,traceDropped=0,traceEntries=0,traceExits=0;
uint64_t traceDeadline=0,frameSequence=0;
String loadedCalibrationBody;
Preferences prefs;
SemaphoreHandle_t guard;
uint16_t baseline[MAX_ZONES] = {};

char bootId[37] = {}, configVersion[37] = {};
uint64_t sequence=0, lastFrame=0;
uint64_t lastDiagnosticFrame=0;
uint8_t reportedRangingMode=255, reportedResolution=0, reportedFrequencyHz=0;
String pendingModeId, modeAckId, modeAckError;
uint8_t pendingResolution=0;
uint32_t pendingExpires=0;
bool modeAckSuccess=false;
uint32_t reportedIntegrationMs=0;
uint32_t lostEvents=0, calibrationFrames=0;
int lastValidZones=0, lastCountingValidZones=0, lastCoreValidZones=0;
bool sensorReady=false, calibrated=false, calibrating=false, storageOk=true, diagnostics=false;
bool configUploaded=false;
String runtimeSsid, runtimePassword, serialLine, runtimeServer;
bool bottomSupportReady() {
  if(!calibrated)return false;
  for(int z=12;z<16;++z)if(background.reference[z])return true;
  return false;
}
bool emptySurfaceReady() {return calibrated;}
void beginBackground() {
  background.begin(baseline);
}
bool serialSetup=false;
uint8_t queueHead=0, queueCount=0;
String queueItems[QUEUE_SIZE];
// A single overwrite slot: sensing never waits for a network consumer. Frames
// skipped by Wi-Fi are explicit in the viewer; no reconstruction or NVS writes.
struct PreviewFrame {
  uint64_t sequence,ms;
  int16_t depth[16];uint8_t status[16],targets[16];
  uint32_t signal[16],ambient[16],spads[16];uint16_t sigma[16];
};
QueueHandle_t previewFrames=nullptr;
PreviewLease previewLease;

uint64_t monotonicMs() { return esp_timer_get_time() / 1000ULL; }
void makeUuid(char *out) {
  uint8_t bytes[16]; esp_fill_random(bytes, sizeof(bytes));
  bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
  snprintf(out,37,"%02x%02x%02x%02x-%02x%02x-%02x%02x-%02x%02x-%02x%02x%02x%02x%02x%02x",bytes[0],bytes[1],bytes[2],bytes[3],bytes[4],bytes[5],bytes[6],bytes[7],bytes[8],bytes[9],bytes[10],bytes[11],bytes[12],bytes[13],bytes[14],bytes[15]);
}
String nowUtc() {
  time_t current=time(nullptr);
  if (current < 1700000000) return "";
  struct tm timeinfo; gmtime_r(&current,&timeinfo);
  char output[25]; strftime(output,sizeof(output),"%Y-%m-%dT%H:%M:%SZ",&timeinfo);
  return output;
}
String queueKey(int index) { return "event" + String(index); }
void incrementLost() {
  lostEvents++;
  if (prefs.putUInt("lost",lostEvents) != sizeof(uint32_t)) storageOk=false;
}
void popQueueHead(int slot) {
  queueItems[slot] = "";
  queueHead = (queueHead + 1) % QUEUE_SIZE;
  queueCount--;
}
// Finish an interrupted removal without counting the same empty slot twice.
// A journal entry contains the new loss total and the slot that may be erased.
bool finishEmptySlotRemoval(uint64_t record) {
  int slot = int(record & 0xff) - 1;
  uint32_t lossTotal = record >> 8;
  if (slot < 0 || slot >= QUEUE_SIZE || lossTotal == 0) return false;
  String key = queueKey(slot);
  bool present = prefs.isKey(key.c_str());
  if (present && prefs.getString(key.c_str(), "") != "{}") return false;
  if (lostEvents < lossTotal) {
    if (prefs.putUInt("lost", lossTotal) != sizeof(lossTotal)) return false;
    lostEvents = lossTotal;
  }
  if (present && !prefs.remove(key.c_str())) return false;
  return prefs.remove("eventLoss");
}

bool removeEmptyQueueHead(int slot) {
  uint64_t record = prefs.getULong64("eventLoss", 0);
  if (!record) {
    record = (uint64_t(lostEvents + 1) << 8) | uint64_t(slot + 1);
    if (prefs.putULong64("eventLoss", record) != sizeof(record)) return false;
  }
  if (int(record & 0xff) - 1 != slot || !finishEmptySlotRemoval(record)) return false;
  popQueueHead(slot);
  Serial.printf("Empty event slot %d cleared; lost=%u\n", slot, lostEvents);
  return true;
}
void persistEvent(const String &event) {
  xSemaphoreTake(guard,portMAX_DELAY);
  if (queueCount == QUEUE_SIZE || !storageOk) { incrementLost(); xSemaphoreGive(guard); return; }
  int tail=(queueHead+queueCount)%QUEUE_SIZE;
  // Each blob is committed independently. On reboot scan all slots, rather than
  // trusting queue metadata which could have been interrupted by power loss.
  if (prefs.putString(queueKey(tail).c_str(),event) != event.length()) { storageOk=false; incrementLost(); }
  else { queueItems[tail]=event; queueCount++; }
  xSemaphoreGive(guard);
}
void emitCrossing(int direction, uint64_t started, uint64_t ended) {
  if (REVERSE_DIRECTION) direction=-direction;
  JsonDocument doc; char id[37]; makeUuid(id);
  doc["event_id"]=id; doc["node_id"]=NODE_ID; doc["door_id"]=DOOR_ID;
  doc["boot_id"]=bootId; doc["sequence"]=++sequence;
  doc["direction"]=direction>0 ? "ENTER" : "EXIT";
  doc["crossing_started_monotonic_ms"]=started; doc["crossing_ended_monotonic_ms"]=ended;
  String utc=nowUtc();
  if (utc.length()) doc["device_time_utc"]=utc; else doc["device_time_utc"]=nullptr;
  // This is an unvalidated deterministic heuristic, not a calibrated probability.
  doc["confidence"]=0.5;
  JsonArray flags=doc["quality_flags"].to<JsonArray>(); flags.add("LOW_CONFIDENCE");
  if (!utc.length()) flags.add("TIME_UNSYNCED");
  doc["sensor_config_version"]=configVersion; doc["firmware_version"]=FIRMWARE_VERSION;
  doc["payload_schema_version"]="1";
  String body;
  size_t size = measureJson(doc);
  if (doc.overflowed() || !body.reserve(size) || serializeJson(doc, body) != size ||
      body.length() != size || body == "{}") {
    xSemaphoreTake(guard, portMAX_DELAY);
    incrementLost();
    xSemaphoreGive(guard);
    Serial.println("Crossing serialization failed; event counted as lost.");
    return;
  }
  persistEvent(body);
  Serial.printf("%s seq=%llu buffered=%u\n",direction>0 ? "ENTER" : "EXIT",(unsigned long long)sequence,queueCount);
}
void persistQuality() {
  if(quality.exhausted)storageOk=false;
  if(!quality.changed)return;
  JsonDocument doc;doc["epoch"]=qualityEpoch;doc["revision"]=quality.revision;
  doc["acknowledged"]=quality.acknowledged;
  String body;serializeJson(doc,body);
  if(prefs.putString("qualityV1",body)!=body.length())storageOk=false;
  quality.changed=false;
}
void appendQuality(JsonObject q) {
  q["policy"]="coverage12-v3";q["epoch"]=qualityEpoch;q["revision"]=quality.revision;
  q["state"]=quality.state;q["gap_reason"]=quality.gapReason;
  q["gap_start_ms"]=quality.gapStart;
  if(quality.gapOpen)q["gap_end_ms"]=nullptr;else q["gap_end_ms"]=quality.gapEnd;
  JsonArray rows=q["valid_per_row"].to<JsonArray>();for(int r=0;r<4;++r)rows.add(quality.rows[r]);
  q["ambient_max_kcps_spad"]=quality.ambientMax;
  if(quality.validTargets) {q["signal_min_kcps_spad"]=quality.signalMin;q["sigma_max_mm"]=quality.sigmaMax;}
  else {q["signal_min_kcps_spad"]=nullptr;q["sigma_max_mm"]=nullptr;}
  q["valid_targets"]=quality.validTargets;q["invalid_targets"]=quality.invalidTargets;
}
void receiveQualityAck(const String &reply) {
  JsonDocument doc;if(deserializeJson(doc,reply) || doc["ok"]!=true)return;
  JsonObject a=doc["quality_ack"].as<JsonObject>();
  if(a["epoch"].as<String>()!=String(qualityEpoch) || !a["revision"].is<uint32_t>())return;
  xSemaphoreTake(guard,portMAX_DELAY);
  if(quality.ack(a["revision"].as<uint32_t>()))persistQuality();
  xSemaphoreGive(guard);
}
String configurationBody() {
  JsonDocument doc;
  doc["node_id"]=NODE_ID; doc["config_version"]=configVersion;
  JsonObject p=doc["parameters"].to<JsonObject>();
  p["resolution"]=zoneCount; p["frequency_hz"]=SENSOR_HZ; p["foreground_mm"]=FOREGROUND_MM;
  p["ranging_mode"]=RANGING_MODE;
  p["empty_reference_policy"]="manual-nearest-cluster-sparse-v2";
  p["calibration_frames"]=EmptyReferenceCalibration::FRAMES;
  p["calibration_min_valid_per_zone"]=EmptyReferenceCalibration::MIN_VALID;
  p["observation_policy"]="core12-confirmed-recovery-v9";
  p["empty_observability_window_ms"]=2000;
  p["provisional_origin_window_ms"]=500;
  p["idle_partial_view_pause_ms"]=300;
  p["clearance_partial_view_pause_ms"]=300;
  p["empty_observability_min_samples"]=3;
  p["low_coverage_middle_foreground_per_band"]=2;
  p["recovered_middle_overlap_min_cells_per_band"]=2;
  p["partial_view_middle_policy"]="measured-connected-origin-middle-only";
  p["minimum_current_valid_per_row"]=1;
  p["observation_pause_ms"]=300;
  p["clear_evidence_window_ms"]=500;
  p["counting_clearance_ms"]=WideRowCrossing::CLEAR_MS;
  p["minimum_valid_zones"]=9;
  p["minimum_valid_per_row"]=2;
  JsonArray calibrationCoverage=p["calibration_valid_samples"].to<JsonArray>();
  for(int i=0;i<zoneCount;i++) calibrationCoverage.add(emptyCalibration.counts[i]);
  p["counting_zones"]=12;
  JsonArray supportZones=p["support_zones"].to<JsonArray>();for(int z=12;z<16;++z)supportZones.add(z);
  p["travel_axis_rows"]=TRAVEL_AXIS_ROWS; p["reverse_direction"]=REVERSE_DIRECTION;
  p["firmware_version"]=FIRMWARE_VERSION;
  p["counting_layout"]=COUNTING_LAYOUT;
  p["support_layout"]=SUPPORT_LAYOUT;p["support_profile_sha256"]="";
  p["empty_surface_profile_sha256"]="manual-nearest-cluster-sparse-v2";
  p["empty_surface_fixed_bits"]=0xffff;
  JsonArray bands=p["zone_bands"].to<JsonArray>();
  for(int i=0;i<zoneCount;i++) bands.add(countingBand(i,sensorSide,TRAVEL_AXIS_ROWS,ROOM_SIDE_THREE_BANDS));
  JsonArray array=p["baseline_mm"].to<JsonArray>(); for(int i=0;i<zoneCount;i++) array.add(baseline[i]);
  String body; serializeJson(doc,body); return body;
}
String calibrationSignature() {
  String signature=String(sensorSide)+":"+String(SENSOR_HZ)+":"+String(FOREGROUND_MM)+":"+String(TRAVEL_AXIS_ROWS)+":"+String(REVERSE_DIRECTION)+":"+String(RANGING_MODE);
  // Both layouts need their own configuration identity after the metadata upgrade.
  // Otherwise a legacy UUID would be re-uploaded with a different immutable body.
  // Preserve the measurement calibration identity and immutable saved body.
  // Counting policy is independently versioned in current heartbeat diagnostics.
  if(ROOM_SIDE_THREE_BANDS) signature+=":all-zone-three-bands-v1";
  else signature+=":legacy-layout-v1";
  signature+=":remount-20261031-manual-calibration-required";
  return signature;
}
int post(const char *endpoint,const String &body,String &reply,int timeout=1500) {
  xSemaphoreTake(guard,portMAX_DELAY);String base=String("https://")+runtimeServer+":8767";xSemaphoreGive(guard);
  WiFiClient plain; WiFiClientSecure secure; HTTPClient http;
  if(base.startsWith("https://")) {
    if(!strlen(API_ROOT_CA)) return -10;
    secure.setCACert(API_ROOT_CA);
    secure.setHandshakeTimeout(2);
    if(!http.begin(secure,base+endpoint)) return -11;
  } else if(base.startsWith("http://") && ALLOW_BENCH_HTTP) {
    if(!http.begin(plain,base+endpoint)) return -11;
  } else return -12;
  http.setConnectTimeout(timeout); http.setTimeout(timeout);
  http.addHeader("Content-Type","application/json");
  http.addHeader("Authorization",String("Bearer ")+DEVICE_TOKEN);
  int status=http.POST(body); if(status>0) reply=http.getString(); http.end(); return status;
}
// Dedicated verified TLS connection reused only by the observational preview.
int postPreview(const String &body,String &reply) {
  static WiFiClientSecure secure;static HTTPClient http;
  static String address;static bool begun=false;
  xSemaphoreTake(guard,portMAX_DELAY);String next=runtimeServer;xSemaphoreGive(guard);
  if(address!=next) {http.setReuse(false);http.end();secure.stop();begun=false;address=next;}
  if(!begun) {
    secure.setCACert(API_ROOT_CA);secure.setHandshakeTimeout(2);
    begun=http.begin(secure,String("https://")+address+":8767/api/v1/preview");
    if(!begun)return -11;
    http.setReuse(true);http.setConnectTimeout(500);http.setTimeout(500);
  }
  http.addHeader("Content-Type","application/json");
  http.addHeader("Authorization",String("Bearer ")+DEVICE_TOKEN);
  int status=http.POST(body);if(status>0)reply=http.getString();
  if(status<=0) {http.setReuse(false);http.end();secure.stop();begun=false;}
  return status;
}
bool eventAcknowledged(const String &reply, const String &id) {
  JsonDocument doc;
  return !deserializeJson(doc, reply) && doc["ok"] == true &&
         doc["event_id"].as<String>() == id;
}
bool configurationAcknowledged(const String &reply, const String &version) {
  JsonDocument doc;
  return !deserializeJson(doc, reply) && doc["ok"] == true &&
         doc["config_version"].as<String>() == version;
}
bool receiverNeedsConfiguration(const String &reply) {
  JsonDocument doc;
  return !deserializeJson(doc, reply) &&
         doc["error"] == "Upload this device's calibration configuration first.";
}
struct DeliveryResult {
  const char *error;
  int httpStatus;
};
DeliveryResult deliverQueuedEvent(int slot, const String &event);

DeliveryResult deliverQueuedEvent(int slot, const String &event) {
  if (event == "{}") {
    // This placeholder has no identity, direction or timing to retransmit.
    xSemaphoreTake(guard, portMAX_DELAY);
    bool removed = removeEmptyQueueHead(slot);
    if (!removed) storageOk = false;
    xSemaphoreGive(guard);
    return {removed ? "" : "queue_storage_error", 0};
  }
  JsonDocument parsed;
  if (deserializeJson(parsed, event)) return {"invalid_queued_payload", 0};
  String id = parsed["event_id"].as<String>();
  String version = parsed["sensor_config_version"].as<String>();
  if (id.length() != 36 || version.length() != 36) return {"invalid_queued_payload", 0};

  // Try the immutable event first. An already registered calibration needs no
  // extra request or even a local archive entry for the receiver to accept it.
  String reply;
  int status = post("/api/v1/events", event, reply);
  if (status == 409 && receiverNeedsConfiguration(reply)) {
    xSemaphoreTake(guard, portMAX_DELAY);
    String config = prefs.getString(version.substring(0, 15).c_str(), "");
    if (!config.length() && version == configVersion) config = loadedCalibrationBody;
    xSemaphoreGive(guard);
    if (!config.length()) return {"configuration_missing", status};
    reply = "";
    status = post("/api/v1/configurations", config, reply);
    if (status != 200 || !configurationAcknowledged(reply, version)) {
      return {"configuration_unacknowledged", status};
    }
    reply = "";
    status = post("/api/v1/events", event, reply);
  }
  if (status != 200 || !eventAcknowledged(reply, id)) return {"event_unacknowledged", status};

  // Only the delivery task removes events. Crossings can append concurrently
  // while TLS runs. Commit the flash removal before advancing the RAM queue.
  xSemaphoreTake(guard, portMAX_DELAY);
  bool removed = prefs.remove(queueKey(slot).c_str());
  if (removed) {
    popQueueHead(slot);
    if (calibrated && version == configVersion) configUploaded = true;
  } else {
    storageOk = false;
  }
  xSemaphoreGive(guard);
  return {removed ? "" : "queue_storage_error", status};
}
bool configureRanging(uint8_t resolution) {
  return sensor.vl53l7cx_set_resolution(resolution)==0
    && sensor.vl53l7cx_set_ranging_frequency_hz(SENSOR_HZ)==0
    && sensor.vl53l7cx_set_ranging_mode(RANGING_MODE)==0
    && sensor.vl53l7cx_get_resolution(&reportedResolution)==0 && reportedResolution==resolution
    && sensor.vl53l7cx_get_ranging_frequency_hz(&reportedFrequencyHz)==0 && reportedFrequencyHz==SENSOR_HZ
    && sensor.vl53l7cx_get_ranging_mode(&reportedRangingMode)==0 && reportedRangingMode==RANGING_MODE
    && sensor.vl53l7cx_start_ranging()==0;
}
void receiveModeControl(const String &reply) {
  JsonDocument doc;
  if(deserializeJson(doc,reply) || doc["ok"]!=true) return;
  if(SENSOR_HZ!=15) return;
  JsonObject control=doc["sensor_control"].as<JsonObject>();
  String id=control["request_id"].as<String>();
  int resolution=control["resolution"] | 0;
  if(id.length()!=36 || (resolution!=16 && resolution!=64)) return;
  // The network task only stages requests. Only the sensing task touches I2C.
  xSemaphoreTake(guard,portMAX_DELAY);
  if(!pendingModeId.length() && id!=modeAckId) {
    pendingModeId=id;pendingResolution=resolution;pendingExpires=control["expires_epoch"] | 0UL;
  }
  xSemaphoreGive(guard);
}
void applyPendingMode() {
  xSemaphoreTake(guard,portMAX_DELAY);
  if(!pendingModeId.length()) {xSemaphoreGive(guard);return;}
  String id=pendingModeId;int resolution=pendingResolution;pendingModeId="";
  bool success=false;String error;
  if(queueCount || calibrating || !storageOk || !sensorReady) error="Sensor is busy or needs attention. Try again when ready.";
  else if(time(nullptr)<1700000000 || time(nullptr)>=pendingExpires) error="Mode request expired or local time is unavailable.";
  else {
    // Invalidate the active baseline first; a reset cannot revive an incompatible one.
    bool cleared=!prefs.isKey("activeCal") || prefs.remove("activeCal");
    calibrated=false;configUploaded=false;configVersion[0]=0;counter.resetTracking();
    memset(baseline,0,sizeof(baseline));emptyCalibration.reset();
    lastValidZones=0;lastCountingValidZones=0;lastFrame=0;
    if(!cleared) {storageOk=false;error="Calibration storage could not be cleared.";}
    else {
      sensorReady=sensor.vl53l7cx_stop_ranging()==0 && configureRanging(resolution);
      if(sensorReady) {zoneCount=resolution;sensorSide=resolution==16 ? 4 : 8;success=true;}
      else error="Sensor mode change failed. Restart the node before retrying.";
    }
  }
  modeAckId=id;modeAckSuccess=success;modeAckError=error;
  JsonDocument saved;saved["resolution"]=zoneCount;saved["request_id"]=id;saved["success"]=success;saved["error"]=error;
  String blob;serializeJson(saved,blob);
  if(prefs.putString("modeState",blob)!=blob.length()) {
    storageOk=false;calibrated=false;modeAckSuccess=false;modeAckError="Mode storage failed. Counting disabled.";
  }
  Serial.printf("mode_request=%s success=%d resolution=%u frequency_hz=%u calibrated=%d\n",id.c_str(),modeAckSuccess,reportedResolution,reportedFrequencyHz,calibrated);
  xSemaphoreGive(guard);
}
void networkTask(void*) {
  uint64_t lastHeartbeat=0,lastReconnect=0,lastPreview=0,lastPreviewFrame=0;
  uint64_t nextEventAttempt=0,nextConfigAttempt=0;
  uint32_t eventRetryMs=FIRST_RETRY_MS;
  bool wasConnected=false;
  DeliveryResult delivery={"",0};
  for(;;) {
    if(WiFi.status()!=WL_CONNECTED) {
      wasConnected=false;
      if(monotonicMs()-lastReconnect>10000) {
        xSemaphoreTake(guard,portMAX_DELAY);String ssid=runtimeSsid,password=runtimePassword;bool configured=!serialSetup && ssid.length() && ssid!="CHANGE_ME";xSemaphoreGive(guard);
        if(configured) {WiFi.disconnect();WiFi.begin(ssid.c_str(),password.c_str());}
        lastReconnect=monotonicMs();
      }
      vTaskDelay(pdMS_TO_TICKS(100)); continue;
    }
    uint64_t now=monotonicMs();
    if(!wasConnected) {
      nextEventAttempt=nextConfigAttempt=0;
      eventRetryMs=FIRST_RETRY_MS;
      wasConnected=true;
    }
    String config,sentConfigVersion,event;
    int slot=-1;
    xSemaphoreTake(guard,portMAX_DELAY);
    if(queueCount) {
      if(now>=nextEventAttempt) {slot=queueHead;event=queueItems[slot];}
    } else if(now>=nextConfigAttempt && calibrated && !calibrating && !configUploaded) {
      // Preserve the complete immutable calibration body across firmware updates.
      config=loadedCalibrationBody.length() ? loadedCalibrationBody : configurationBody();
      sentConfigVersion=configVersion;
    }
    xSemaphoreGive(guard);
    if(config.length()) {
      String reply;
      if(post("/api/v1/configurations",config,reply)==200 && configurationAcknowledged(reply,sentConfigVersion)) {
        xSemaphoreTake(guard,portMAX_DELAY); if(calibrated && sentConfigVersion==String(configVersion)) configUploaded=true; xSemaphoreGive(guard);
      }
      nextConfigAttempt=monotonicMs()+MAX_RETRY_MS;
    }
    if(slot>=0) {
      delivery=deliverQueuedEvent(slot,event);
      if(delivery.error[0]) {
        nextEventAttempt=monotonicMs()+eventRetryMs;
        eventRetryMs=eventRetryMs<MAX_RETRY_MS/2 ? eventRetryMs*2 : MAX_RETRY_MS;
      } else {
        nextEventAttempt=0;
        eventRetryMs=FIRST_RETRY_MS;
      }
    }
    if(monotonicMs()-lastHeartbeat>=10000) {
      JsonDocument health; health["node_id"]=NODE_ID;health["firmware_version"]=FIRMWARE_VERSION;
      xSemaphoreTake(guard,portMAX_DELAY);
      health["state"]=!storageOk ? "storage_error" : queueCount==QUEUE_SIZE ? "queue_full" : !sensorReady || monotonicMs()-lastFrame>2000 ? "sensor_error" : calibrating ? "calibrating" : !countingViewValid(lastCoreValidZones,12) ? "sensor_error" : calibrated ? "ready" : "uncalibrated";
      JsonObject d=health["diagnostics"].to<JsonObject>(); d["queued_events"]=queueCount; d["lost_events"]=lostEvents;d["rejected_passages"]=candidate.rejected;
      if(delivery.error[0]) {
        d["delivery_error"]=delivery.error;d["delivery_http_status"]=delivery.httpStatus;
      }
      d["config_version"]=configVersion;d["rssi_dbm"]=WiFi.RSSI();d["uptime_ms"]=monotonicMs();d["counting_validated"]=calibrated && !strcmp(configVersion,"53337925-c672-48f6-980d-c4d588f33a97");d["counting_validation_source"]="operator-acceptance-2026-11-08";d["valid_zones"]=lastValidZones;d["time_synced"]=nowUtc().length()>0;
      d["sensor_ready"]=sensorReady;d["ranging_mode"]=reportedRangingMode;
      d["integration_time_ms"]=reportedIntegrationMs;
      d["resolution"]=reportedResolution;d["frequency_hz"]=reportedFrequencyHz;
      d["resolution_control"]=(SENSOR_HZ==15 ? 1 : 0);d["calibrated"]=calibrated;
      d["counting_layout"]=COUNTING_LAYOUT;d["counting_valid_zones"]=lastCountingValidZones;
      d["counting_zones"]=12;
      d["core_counting_zones"]=12;d["core_valid_zones"]=lastCoreValidZones;
      d["support_layout"]=SUPPORT_LAYOUT;d["support_ready"]=bottomSupportReady();
      d["support_profile_sha256"]="";
      JsonArray supportReferences=d["support_nearest_background_mm"].to<JsonArray>();
      for(int z=12;z<16;++z)supportReferences.add(background.reference[z]);
      d["support_bits"]=counter.supportBits;d["last_crossing_support_bits"]=counter.lastCommittedSupportBits;
      d["corroborated_crossings"]=counter.corroboratedCrossings;
      JsonArray supportZones=d["support_zones"].to<JsonArray>();for(int z=12;z<16;++z)supportZones.add(z);
      d["background_policy"]="manual-empty-static-16-v1";d["background_adapted_bits"]=background.adaptedBits;d["background_learning_bits"]=background.learningBits;
      d["empty_surface_ready"]=emptySurfaceReady();d["empty_surface_fixed_bits"]=background.fixedBits;
      d["empty_surface_profile_sha256"]="manual-nearest-cluster-sparse-v2";
      JsonArray coreReferences=d["core_background_mm"].to<JsonArray>();
      for(int z=0;z<12;++z)coreReferences.add(background.reference[z]);
      d["candidate_policy"]="observed-row-v21-adjacent-continuity";d["candidate_authoritative"]=true;d["counting_clearance_ms"]=WideRowCrossing::CLEAR_MS;
      d["counter_entries"]=counter.entries;d["counter_exits"]=counter.exits;
      d["counter_state"]=ObservedRowCrossing::stateName(candidate.lifecycleState());d["counter_reason"]=candidate.lifecycleReason();
      d["trace_recording"]=traceRecording;d["trace_dropped"]=traceDropped;
      appendQuality(d["quality"].to<JsonObject>());
      d["quality_observational"]=true;
      d["trace_entries"]=traceEntries;d["trace_exits"]=traceExits;
      if(modeAckId.length()) {JsonObject a=d["mode_ack"].to<JsonObject>();a["request_id"]=modeAckId;a["success"]=modeAckSuccess;a["error"]=modeAckError;}
      xSemaphoreGive(guard);
      String body,reply;serializeJson(health,body);if(post("/api/v1/heartbeat",body,reply)==200) {receiveModeControl(reply);receiveQualityAck(reply);}lastHeartbeat=monotonicMs();
    }
    // Preview is observational and follows normal configuration/event delivery.
    // Only this task performs TLS/JSON work; the sensor task copies fixed data.
    uint64_t previewNow=monotonicMs();
    if(previewNow-lastPreview >= (previewLease.active(previewNow)?200:1000)) {
      JsonDocument doc;doc["node_id"]=NODE_ID;doc["preview_protocol"]=1;
      JsonObject st=doc["device_status"].to<JsonObject>();
      xSemaphoreTake(guard,portMAX_DELAY);
      st["resolution"]=reportedResolution;st["frequency_hz"]=reportedFrequencyHz;
      st["ranging_mode"]=reportedRangingMode;st["sensor_ready"]=sensorReady;
      st["recording"]=traceRecording;bool canPreview=sensorReady && !calibrating && queueCount==0;
      xSemaphoreGive(guard);
      st["reset_reason"]=unsigned(esp_reset_reason());st["firmware"]=FIRMWARE_VERSION;
      st["readback_error"]=(reportedResolution==16 && reportedFrequencyHz==10 && reportedRangingMode==1)?0:1;
      PreviewFrame f;
      if(canPreview && previewLease.active(previewNow) && previewFrames &&
         xQueuePeek(previewFrames,&f,0)==pdTRUE && f.sequence!=lastPreviewFrame &&
         previewNow>=f.ms && previewNow-f.ms<500) {
        doc["session"]=previewLease.session;
        JsonObject frame=doc["frame"].to<JsonObject>();
        frame["boot"]=bootId;frame["frame"]=f.sequence;frame["timestamp_ms"]=f.ms;
        JsonArray depth=frame["depth_mm"].to<JsonArray>(),status=frame["raw_status"].to<JsonArray>(),targets=frame["targets"].to<JsonArray>();
        JsonObject q=frame["quality"].to<JsonObject>();
        JsonArray signal=q["signal_kcps_spad"].to<JsonArray>(),ambient=q["ambient_kcps_spad"].to<JsonArray>(),sigma=q["sigma_mm"].to<JsonArray>(),spads=q["enabled_spads_driver_units"].to<JsonArray>();
        for(int z=0;z<16;++z) {depth.add(f.depth[z]);status.add(f.status[z]);targets.add(f.targets[z]);signal.add(f.signal[z]);ambient.add(f.ambient[z]);sigma.add(f.sigma[z]);spads.add(f.spads[z]);}
        lastPreviewFrame=f.sequence;
      }
      String body,reply;serializeJson(doc,body);
      if(postPreview(body,reply)==200) {
        JsonDocument response;
        if(!deserializeJson(response,reply) && response["ok"]==true) {
          JsonObject c=response["preview_control"].as<JsonObject>();
          previewLease.update(c["session"] | "",c["lease_ms"] | 0U,monotonicMs());
        }
      }
      lastPreview=monotonicMs();
    }
    vTaskDelay(pdMS_TO_TICKS(20));
  }
}
bool validZone(int i) {
  return distances.nb_target_detected[i]>0 && (distances.target_status[i]==5 || distances.target_status[i]==9) && distances.distance_mm[i]>0 && distances.distance_mm[i]<=3500;
}
void beginCalibration() {
  xSemaphoreTake(guard,portMAX_DELAY);
  if(queueCount || traceRecording) { Serial.println("Wait until events are acknowledged and tracing is off before recalibrating."); xSemaphoreGive(guard);return; }
  background.initialized=false;
  
  loadedCalibrationBody="";
  calibrating=true;calibrated=false;configUploaded=false;calibrationFrames=0;
  emptyCalibration.reset();counter.resetTracking();
  xSemaphoreGive(guard);
  Serial.printf("Calibration: keep the entire field of view EMPTY for %u frames (about 30 seconds).\n",unsigned(EmptyReferenceCalibration::FRAMES));
}
void processFrame() {
  xSemaphoreTake(guard,portMAX_DELAY);
  lastFrame=monotonicMs();
  ++frameSequence;
  if(previewFrames && zoneCount==16) {
    PreviewFrame f;f.sequence=frameSequence;f.ms=lastFrame;
    for(int z=0;z<16;++z) {
      f.depth[z]=distances.distance_mm[z];f.status[z]=distances.target_status[z];f.targets[z]=distances.nb_target_detected[z];
      f.signal[z]=distances.signal_per_spad[z];f.ambient[z]=distances.ambient_per_spad[z];
      f.sigma[z]=distances.range_sigma_mm[z];f.spads[z]=distances.nb_spads_enabled[z];
    }
    xQueueOverwrite(previewFrames,&f);
  }
  if(calibrating) {
    for(int i=0;i<zoneCount;i++) if(validZone(i)) emptyCalibration.add(i,distances.distance_mm[i]);
    if(++calibrationFrames>=EmptyReferenceCalibration::FRAMES) {
      bool good=emptyCalibration.finish(baseline);
      calibrating=false;
      if(good) {
        makeUuid(configVersion);
        String signature=calibrationSignature();
        String config=configurationBody();
        // Archive first, then atomically replace the active complete calibration.
        // A reset cannot pair a new baseline with an old version identifier.
        storageOk=prefs.putString(String(configVersion).substring(0,15).c_str(),config)==config.length();
        JsonDocument active;active["signature"]=signature;active["configuration"]=config;
        String saved;serializeJson(active,saved);
        storageOk=storageOk && prefs.putString("activeCal",saved)==saved.length();
        calibrated=storageOk;
        if(calibrated) loadedCalibrationBody=config;
        Serial.println(calibrated ? "Calibration saved. Check orientation with d, then test passages." : "Calibration storage failed; counting disabled.");
      } else Serial.println("Calibration failed: not enough valid samples or repeated empty surface in each primary zone. Adjust mounting/mode and retry c.");
    }
    xSemaphoreGive(guard);return;
  }
  uint8_t mask=0;int active=0,valid=0,countingValid=0;
  uint16_t validBits=0,foregroundBits=0;
  for(int i=0;i<zoneCount;i++) {
    if(validZone(i)) {
      valid++;
      uint8_t band=countingBand(i,sensorSide,TRAVEL_AXIS_ROWS,ROOM_SIDE_THREE_BANDS);
      if(band)countingValid++;
      validBits |= uint16_t(1u<<i);
      if(calibrated && baseline[i]-distances.distance_mm[i]>FOREGROUND_MM) {
        active++;mask |= band;
        foregroundBits |= uint16_t(1u<<i);
      }
    }
  }
  lastValidZones=valid;lastCoreValidZones=countingValid;
  lastCountingValidZones=countingValid;
  if(calibrated && !background.initialized) beginBackground();
  bool adaptiveTracking=counter.backgroundTracking();
  uint16_t effectiveForeground=foregroundBits;
  if(calibrated && storageOk) effectiveForeground=background.update(distances.distance_mm,validBits,lastFrame,adaptiveTracking);
  active=ObservedRowCrossing::count(effectiveForeground & 0x0fff);
  mask=active<2 ? 0 : ObservedRowCrossing::mask(effectiveForeground);
  // Report invalid zones too; otherwise the early validity gate hides the fault.
  // Limit UART output to four frames/second while diagnostics are enabled.
  if(diagnostics && !traceRecording && lastFrame-lastDiagnosticFrame>=250) {
    lastDiagnosticFrame=lastFrame;
    Serial.printf("band=%u valid=%d depth:",mask,valid);
    for(int i=0;i<zoneCount;i++) Serial.printf(" %d",distances.distance_mm[i]);
    Serial.print(" targets:");
    for(int i=0;i<zoneCount;i++) Serial.printf(" %u",distances.nb_target_detected[i]);
    Serial.print(" status:");
    for(int i=0;i<zoneCount;i++) Serial.printf(" %u",distances.target_status[i]);
    Serial.println();
  }
  auto pre=crossing.trace();
  auto qualityBefore=candidate.lifecycleState();
  auto decision=counter.update(effectiveForeground,validBits,lastFrame,calibrated && storageOk);
  quality.observe(validBits,lastFrame,qualityBefore,candidate.lifecycleState(),candidate.lifecycleReason());
  quality.metrics(distances,validBits);persistQuality();
  auto after=crossing.trace();
  int direction=decision.direction;
  int legacyDirection=decision.legacyDirection;
  if(traceRecording && direction>0) ++traceEntries;
  if(traceRecording && direction<0) ++traceExits;
  if(traceRecording) {
    ++traceFrames;
    char line[1200];
    int used=snprintf(line,sizeof(line),"TRACE,%u,%llu,%llu,%u,%u,%u,%u,%d,%d,%s,%s,%u,%u,%u,%u,%u,%u,%u,%u,%u,%u,%s,%u",
      traceSession,(unsigned long long)frameSequence,(unsigned long long)lastFrame,unsigned(sensor.get_stream_count()),
      foregroundBits,validBits,mask,legacyDirection,direction,ObservedRowCrossing::stateName(candidate.lifecycleState()),candidate.lifecycleReason(),
      pre.origin,pre.phase,pre.stable,pre.clear,pre.blocked,
      after.origin,after.phase,after.stable,after.clear,after.blocked,crossing.lastReason,traceDropped);
    for(int i=0;i<zoneCount && used>0 && used<int(sizeof(line));++i) used+=snprintf(line+used,sizeof(line)-used,",%d",distances.distance_mm[i]);
    for(int i=0;i<zoneCount && used>0 && used<int(sizeof(line));++i) used+=snprintf(line+used,sizeof(line)-used,",%u",distances.nb_target_detected[i]);
    for(int i=0;i<zoneCount && used>0 && used<int(sizeof(line));++i) used+=snprintf(line+used,sizeof(line)-used,",%u",distances.target_status[i]);
    if(used>0 && used<int(sizeof(line))) used+=snprintf(line+used,sizeof(line)-used,",%u,%u,%u",effectiveForeground,background.adaptedBits,background.learningBits);
    for(int i=0;i<zoneCount && used>0 && used<int(sizeof(line));++i) used+=snprintf(line+used,sizeof(line)-used,",%u",background.reference[i]);
    // One writer formats each complete line. Never wait for UART buffer space:
    // a missed trace is explicit, while sensor processing retains priority.
    if(used>0 && used<int(sizeof(line))-1 && Serial.availableForWrite()>=used+1) {
      line[used++]='\n';Serial.write(reinterpret_cast<const uint8_t*>(line),used);
    } else ++traceDropped;
  }
  xSemaphoreGive(guard);
  if(direction) emitCrossing(direction,decision.started,decision.ended);
}
void traceStatus() {
  Serial.printf("trace_recording=%d session=%u frames=%u dropped=%u trace_entries=%u trace_exits=%u candidate_authoritative=1 config=%s\n",
    traceRecording,traceSession,traceFrames,traceDropped,traceEntries,traceExits,configVersion);
  Serial.printf("counter_policy=observed-row-v21-adjacent-continuity entries=%u exits=%u state=%s reason=%s rejected=%u\n",counter.entries,counter.exits,ObservedRowCrossing::stateName(candidate.lifecycleState()),candidate.lifecycleReason(),candidate.rejected);
  Serial.printf("quality_state=%s uncertain=%d revision=%u acknowledged=%u gap_open=%d reason=%s\n",quality.state,quality.uncertain(),quality.revision,quality.acknowledged,quality.gapOpen,quality.gapReason);
  Serial.printf("adaptive_background=manual-empty-static-16-v1 adapted_bits=%u learning_bits=%u fixed_bits=%u profile_ready=%u profile_sha256=%s persistent=1\n",background.adaptedBits,background.learningBits,background.fixedBits,emptySurfaceReady(),"manual-nearest-cluster-sparse-v2");
}
void stopTrace(const char *reason) {
  xSemaphoreTake(guard,portMAX_DELAY);traceRecording=false;diagnostics=false;
  Serial.printf("TRACE_END,%u,%u,%u,%u,%u,%s\n",traceSession,traceFrames,traceDropped,traceEntries,traceExits,reason);
  xSemaphoreGive(guard);
}
void setup() {
  previewFrames=xQueueCreate(1,sizeof(PreviewFrame));
  Serial.setTxBufferSize(4096);Serial.begin(115200);delay(300);makeUuid(bootId);
  guard=xSemaphoreCreateMutex();
  if(!guard || !prefs.begin("tablepulse",false)) { Serial.println("NVS unavailable; cannot safely count.");while(true) delay(1000); }
  JsonDocument savedQuality;String qualityBlob=prefs.getString("qualityV1","");
  uint32_t savedRevision=0,savedAck=0;
  if(qualityBlob.length()) {
    if(deserializeJson(savedQuality,qualityBlob) || !savedQuality["revision"].is<uint32_t>() ||
       !savedQuality["acknowledged"].is<uint32_t>() || savedQuality["epoch"].as<String>().length()!=36)storageOk=false;
    else {
      savedRevision=savedQuality["revision"];savedAck=savedQuality["acknowledged"];
      savedQuality["epoch"].as<String>().toCharArray(qualityEpoch,sizeof(qualityEpoch));
      if(savedAck>savedRevision)storageOk=false;
    }
  } else makeUuid(qualityEpoch);
  if(!strlen(qualityEpoch))makeUuid(qualityEpoch);
  if(!quality.begin(savedRevision,savedAck))storageOk=false;
  if(storageOk)persistQuality();
  JsonDocument modeState;
  if(!deserializeJson(modeState,prefs.getString("modeState",""))) {
    int resolution=modeState["resolution"] | 0;
    if(resolution==16 || resolution==64) {zoneCount=resolution;sensorSide=resolution==16 ? 4 : 8;}
    modeAckId=modeState["request_id"].as<String>();modeAckSuccess=modeState["success"] | false;modeAckError=modeState["error"].as<String>();
  }
  lostEvents=prefs.getUInt("lost",0);
  uint64_t pendingLoss = prefs.getULong64("eventLoss", 0);
  if (pendingLoss && !finishEmptySlotRemoval(pendingLoss)) storageOk = false;
  // Restore queue in physical ring order. A single run of occupied slots is
  // preserved by atomic per-slot writes/removes, including a completely full queue.
  for(int i=0;i<QUEUE_SIZE;i++) {queueItems[i]=prefs.getString(queueKey(i).c_str(),"");if(queueItems[i].length()) queueCount++;}
  if(queueCount && queueCount<QUEUE_SIZE) for(int i=0;i<QUEUE_SIZE;i++) if(queueItems[i].length() && !queueItems[(i+QUEUE_SIZE-1)%QUEUE_SIZE].length()) {queueHead=i;break;}
  if(queueCount==QUEUE_SIZE) {
    // Full ring has no empty predecessor. Delivery may be reordered on reboot;
    // the server retains per-boot sequences and flags gaps until replay fills them.
    // All 64 slots are replayed, with no deletion before durable acknowledgement.
    queueHead=0;
  }
  String signature=calibrationSignature();
  JsonDocument active, saved;
  String activeBlob=prefs.getString("activeCal","");
  calibrated=!deserializeJson(active,activeBlob) && active["signature"].as<String>()==signature && !deserializeJson(saved,active["configuration"].as<String>());
  if(calibrated) {
    String version=saved["config_version"].as<String>();version.toCharArray(configVersion,sizeof(configVersion));
    JsonArray values=saved["parameters"]["baseline_mm"].as<JsonArray>();
    calibrated=version.length()==36 && values.size()==zoneCount;
    if(calibrated) for(int i=0;i<zoneCount;i++) {baseline[i]=values[i];if((i<12 && !baseline[i]) || baseline[i]>3500) calibrated=false;}
  }
  if(!calibrated) configVersion[0]=0;
  else loadedCalibrationBody=active["configuration"].as<String>();
  pinMode(PIN_PWR_EN,OUTPUT);digitalWrite(PIN_PWR_EN,HIGH);delay(20);
  Wire.begin(PIN_SDA,PIN_SCL,400000);sensor.begin();
  sensorReady=sensor.init_sensor()==0 && configureRanging(zoneCount);
  if(sensorReady && sensor.vl53l7cx_get_integration_time_ms(&reportedIntegrationMs)!=0) reportedIntegrationMs=0;
  Serial.printf("%s %s sensor=%s calibration=%s buffered=%u\n",NODE_ID,FIRMWARE_VERSION,sensorReady ? "OK" : "ERROR",calibrated ? "loaded" : "required",queueCount);
  JsonDocument wifi;
  String wifiBlob=prefs.getString("wifi","");
  if(!deserializeJson(wifi,wifiBlob)) {runtimeSsid=wifi["ssid"].as<String>();runtimePassword=wifi["password"].as<String>();}
  else {runtimeSsid=WIFI_SSID;runtimePassword=WIFI_PASSWORD;}
  WiFi.mode(WIFI_STA);
  if(runtimeSsid.length() && runtimeSsid!="CHANGE_ME") WiFi.begin(runtimeSsid.c_str(),runtimePassword.c_str());
  else Serial.println("Wi-Fi setup required. Use scripts/configure_wifi.py; no firmware rebuild is needed.");
  // The laptop supplies UTC on this LAN; no public internet time dependency.
  runtimeServer=prefs.getString("server",TIME_SERVER);
  configTime(0,0,runtimeServer.c_str());
  WiFi.onEvent([](WiFiEvent_t event, WiFiEventInfo_t info) { Serial.printf("wifi_disconnect_reason=%u\n",unsigned(info.wifi_sta_disconnected.reason)); }, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
  xTaskCreatePinnedToCore(networkTask,"delivery",16384,nullptr,1,nullptr,0);
}
void loop() {
  while(Serial.available()) {
    char command=Serial.read();
    if(command=='\r') continue;
    if(command!='\n') {if(serialLine.length()<180) serialLine+=command;continue;}
    String line=serialLine;serialLine="";
    if(line=="c" && sensorReady) beginCalibration();
    else if(line=="d") {if(!traceRecording)diagnostics=!diagnostics;else Serial.println("Full-rate trace is active; legacy preview remains off.");}
    else if(line=="trace on") {
      xSemaphoreTake(guard,portMAX_DELAY);
      // Active diagnostics never reset tracking/background or suppress real events.
      // The version/mode marker rejects historical shadow-only collectors.
      bool ok=!traceRecording && sensorReady && calibrated && !calibrating && storageOk && queueCount<QUEUE_SIZE && zoneCount==16;
      if(ok) {
        if(!background.initialized) beginBackground();
        ++traceSession;traceFrames=traceDropped=traceEntries=traceExits=0;
        diagnostics=false;traceDeadline=monotonicMs()+120000;traceRecording=true;
        Serial.printf("TRACE_BEGIN,%u,%s,%s,%s,120000,active_counter,%llu\n",traceSession,bootId,configVersion,FIRMWARE_VERSION,(unsigned long long)frameSequence);
        Serial.printf("TRACE_BASELINE,%u",traceSession);
        for(int i=0;i<16;++i)Serial.printf(",%u",baseline[i]);Serial.println();
        Serial.printf("TRACE_BACKGROUND,%u,%u",traceSession,background.adaptedBits);
        for(int i=0;i<16;++i)Serial.printf(",%u",background.reference[i]);Serial.println();
      } else Serial.println("TRACE_REFUSED: idle calibrated healthy node required");
      xSemaphoreGive(guard);
    }
    else if(line=="trace off") stopTrace("host_stop");
    else if(line=="trace status") traceStatus();
    else if(line=="quality status") {
      xSemaphoreTake(guard,portMAX_DELAY);
      JsonDocument doc;appendQuality(doc.to<JsonObject>());
      doc["counter_state"]=ObservedRowCrossing::stateName(candidate.lifecycleState());
      doc["uncertain"]=quality.uncertain();doc["recording"]=traceRecording;
      Serial.print("QUALITY_JSON,");serializeJson(doc,Serial);Serial.println();
      xSemaphoreGive(guard);
    }
    else if(line=="s") {
      Serial.printf("node=%s firmware=%s sensor=%d calibrated=%d queued=%u lost=%u rejected=%u WiFi=%d time_synced=%d mode=%u integration_ms=%u resolution=%u frequency_hz=%u\n",NODE_ID,FIRMWARE_VERSION,sensorReady,calibrated,queueCount,lostEvents,candidate.rejected,WiFi.status(),nowUtc().length()>0,reportedRangingMode,reportedIntegrationMs,reportedResolution,reportedFrequencyHz);
      Serial.printf("counting_layout=%s counting_valid=%d/%d reverse=%d\n",COUNTING_LAYOUT,lastCountingValidZones,12,REVERSE_DIRECTION);
      traceStatus();
    }
    else if(line=="w") {
      xSemaphoreTake(guard,portMAX_DELAY); bool allowed=!calibrated && !calibrating && !queueCount; String expected=runtimeSsid; if(allowed) serialSetup=true; xSemaphoreGive(guard);
      if(!allowed) {Serial.println("Wi-Fi scan refused while counting or calibration is active.");continue;}
      WiFi.disconnect();delay(100);
      int n=WiFi.scanNetworks(false,true);int matches=0;
      for(int i=0;i<n;i++) if(WiFi.SSID(i)==expected) {matches++;Serial.printf("wifi_target channel=%d rssi=%d security=%d\n",WiFi.channel(i),WiFi.RSSI(i),int(WiFi.encryptionType(i)));}
      Serial.printf("wifi_scan total=%d target_matches=%d ssid_bytes=%u server=%s\n",n,matches,unsigned(expected.length()),runtimeServer.c_str());
      WiFi.scanDelete();xSemaphoreTake(guard,portMAX_DELAY);serialSetup=false;xSemaphoreGive(guard);WiFi.begin(runtimeSsid.c_str(),runtimePassword.c_str());
    }
    else if(line.startsWith("server ")) {
      IPAddress host;String next=line.substring(7);
      if(!host.fromString(next) || !privateLanAddress(host[0],host[1],host[2],host[3])) {Serial.println("Expected a private LAN IPv4 receiver address.");continue;}
      xSemaphoreTake(guard,portMAX_DELAY);bool ok=prefs.putString("server",next)==next.length();if(ok)runtimeServer=next;xSemaphoreGive(guard);
      if(ok)configTime(0,0,next.c_str());Serial.println(ok ? "Receiver address saved." : "Receiver address storage failed.");
    }
    else if(line.startsWith("wifi ")) {xSemaphoreTake(guard,portMAX_DELAY);runtimeSsid=line.substring(5);serialSetup=true;xSemaphoreGive(guard);Serial.println("Wi-Fi name staged.");}
    else if(line.startsWith("password ")) {xSemaphoreTake(guard,portMAX_DELAY);runtimePassword=line.substring(9);serialSetup=true;xSemaphoreGive(guard);Serial.println("Wi-Fi password staged (not echoed).");}
    else if(line=="join") {
      xSemaphoreTake(guard,portMAX_DELAY);
      JsonDocument wifi;wifi["ssid"]=runtimeSsid;wifi["password"]=runtimePassword;
      String blob;serializeJson(wifi,blob);
      bool good=prefs.putString("wifi",blob)==blob.length();
      if(good) {serialSetup=false;WiFi.disconnect();WiFi.begin(runtimeSsid.c_str(),runtimePassword.c_str());}
      xSemaphoreGive(guard);
      Serial.println(good ? "Wi-Fi settings saved; connecting." : "Wi-Fi storage failed.");
    }
  }
  if(traceRecording && monotonicMs()>=traceDeadline) stopTrace("device_120s_expiry");
  applyPendingMode();
  if(sensorReady) {
    uint8_t ready=0;
    if(sensor.vl53l7cx_check_data_ready(&ready)!=0) {sensorReady=false;Serial.println("Sensor I2C error; restart after checking wiring.");}
    else if(ready) {if(sensor.vl53l7cx_get_ranging_data(&distances)==0) processFrame();else sensorReady=false;}
  }
  xSemaphoreTake(guard,portMAX_DELAY);
  quality.tick(monotonicMs(),sensorReady,calibrating);persistQuality();
  xSemaphoreGive(guard);
  delay(2);
}

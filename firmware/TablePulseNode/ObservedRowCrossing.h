#pragma once
#include <stdint.h>

// Revised development tracker. Only the native 4x4 room-side row layout.
// Validity and foreground classification happen before this tracker. Unknown
// zones never activate a cell; a missing/invalid frame never supplies clear.
class WideRowCrossing {
 public:
  enum State { WAIT_CLEAR, ARMED, ORIGIN, MIDDLE, DESTINATION, BLOCKED };
  static constexpr uint64_t CLEAR_MS = 200;
  static constexpr uint64_t MAX_FRAME_GAP_MS = 500;
  static constexpr uint64_t MAX_PASSAGE_MS = 5000;
  static constexpr uint64_t MAX_MIDDLE_LOSS_MS = 300;
  static constexpr uint64_t MAX_DESTINATION_LOSS_MS = 300;
  State state = WAIT_CLEAR;
  const char* reason = "boot_wait_clear";
  uint32_t rejected = 0;
  uint64_t started = 0, committedStarted = 0;
  bool backgroundTracking() const { return anchored && tracking(); }

  // Rows 0/1/2 alone supply inside/middle/door-side ordering. Mask at the
  // public boundary so optional row 3 cannot influence any state or guard.
  int update(uint16_t foreground, uint16_t valid, uint64_t now) {
    foreground &= 0x0fff; valid &= 0x0fff;
    bool discontinuity = haveTime && (now <= lastTime || now-lastTime > MAX_FRAME_GAP_MS);
    haveTime = true; lastTime = now;
    if (discontinuity) { block("clock_or_frame_gap"); return 0; }
    if (tracking() && now-started > MAX_PASSAGE_MS) {
      block("passage_timeout"); return 0;
    }
    // A single edge glimpse while the body remains at origin is provisional.
    // After one origin-only sample, require stronger actual middle evidence on
    // the very next sample. This cannot infer middle, departure or destination.
    if (glimpsePending) {
      const uint16_t destinationBand = direction == 1 ? 0x000f : 0x0f00;
      if (now-glimpseAt > 200 || count(valid)<9 ||
          !(valid&0x000f) || !(valid&0x00f0) || !(valid&0x0f00) ||
          (foreground&~valid) || !connected(foreground) ||
          count(foreground&0x00f0)<2 || !(foreground&glimpseCell) ||
          (foreground&destinationBand)) {
        block("middle_glimpse_not_confirmed"); return 0;
      }
      glimpsePending=false; glimpseEligible=false;
    }
    // A recovered middle with a one-cell destination is a bounded hypothesis.
    // It supplies no progress, destination, clearance or event. The original
    // missing-observation clock never restarts on another ambiguous frame.
    if (recoveryPending && (now-recoverySince > MAX_OBSERVATION_PAUSE_MS ||
        !foreground || state != ORIGIN)) {
      block("middle_overlap_not_confirmed"); return 0;
    }
    // Keep actual clear observations per cell. An invalid cell contributes
    // nothing: it cannot create foreground, advance a band, or clear occupancy.
    if (foreground & ~valid) { block("invalid_view_or_foreground"); return 0; }
    for (int z=0;z<12;++z) {
      const uint16_t bit=uint16_t(1u<<z);
      if (foreground & bit) observedClear &= ~bit;
      else if (valid & bit) {
        observedClear |= bit; clearObservedAt[z]=now;
        emptyClearHistory[z][emptyClearNext[z]]=now;
        emptyClearNext[z]=uint8_t((emptyClearNext[z]+1)%3);
        if (emptyClearCount[z]<3) ++emptyClearCount[z];
      }
    }
    if (observationPaused && now-pauseTime > MAX_OBSERVATION_PAUSE_MS) {
      block("observation_not_reacquired"); return 0;
    }
    // At 9/12, a wholly missing primary row could otherwise be hidden.
    // Preserve every primary direction band as well as the 75% core floor.
    // Optional row 3 cannot compensate for missing primary observations.
    if (count(valid) < 9 || !(valid & 0x000f) || !(valid & 0x00f0) ||
        !(valid & 0x0f00) || (foreground & ~valid)) {
      if (recoveryPending) { block("middle_overlap_not_confirmed"); return 0; }
      // Once measured destination clearance is already being confirmed, a
      // brief partial-view loss pauses that confirmation. It cannot emit or
      // add a clear frame. A later real qualifying clear view must return.
      // Its clock is the last actual qualifying clear observation, not the
      // earlier foreground footprint, which may already be over 500 ms old.
      if (!foreground && state == DESTINATION && anchored && destinationOnly &&
          clearFrames && count(valid) >= 9 &&
          now-lastQualifiedClear <= MAX_OBSERVATION_PAUSE_MS) {
        if (!observationPaused) pauseTime = now;
        if (now-pauseTime <= MAX_OBSERVATION_PAUSE_MS) {
          observationPaused = true;
          reason = "clearance_observation_pause"; return 0;
        }
      }
      // A brief loss of an otherwise empty physical row does not erase a
      // previously measured clear baseline. It supplies no new clear, origin
      // or movement evidence, and expires on the same bounded pause clock.
      if (state == ARMED && !foreground && count(valid) >= 9) {
        if (!observationPaused) pauseTime = now;
        if (now-pauseTime <= MAX_OBSERVATION_PAUSE_MS) {
          observationPaused = true; clearFrames = 0;
          reason = "idle_observation_pause"; return 0;
        }
      }
      if (!(foreground & ~valid) && pauseObservation(now)) {
        if (state == ORIGIN && anchored && progress == 0)
          pausedMissingMiddle |= uint16_t(~valid & 0x00f0);
        // The missing physical row cannot hide real, connected measurements
        // in the other rows. Retain a positively measured origin+middle
        // overlap while paused. With poorer background coverage, require
        // two actual origin and two actual middle foreground cells. This never supplies destination, clearance,
        // a missing cell, or an event; coverage must return within 300 ms.
        const uint8_t measuredBands = mask(foreground);
        const uint8_t originBand = direction == 1 ? 1 : 4;
        const uint8_t destinationBand = direction == 1 ? 4 : 1;
        const uint16_t originCells = foreground & (direction == 1 ? 0x0f00 : 0x000f);
        const bool measuredMiddle = count(valid) >= 9 ||
            (count(originCells) >= 2 && count(foreground & 0x00f0) >= 2);
        if (state == ORIGIN && anchored && progress == 0 && measuredMiddle &&
            (measuredBands & originBand) && (measuredBands & 2) &&
            !(measuredBands & destinationBand) && connected(foreground) &&
            touching(previousForeground, foreground)) {
          progress = 1; state = MIDDLE;
          visited |= foreground; previousForeground = foreground; lastActive = now;
          reason = "measured_middle_partial_view";
        }
        return 0;
      }
      block("invalid_view_or_foreground"); return 0;
    }
    // A one-cell edge glimpse can briefly disappear before the body grows
    // into a confirmed origin. Retain only its hypothesis, within the same
    // 500 ms origin deadline. A blank frame cannot anchor or advance it.
    if (!foreground && state == ORIGIN && !anchored &&
        now-started <= MAX_FRAME_GAP_MS && now-lastActive <= MAX_OBSERVATION_PAUSE_MS) {
      reason = "provisional_origin_pause"; return 0;
    }
    if (!foreground) {
      // At least nine current primary cells, with at least one in each core row.
      // Two actual clear cells per row may arrive across the rolling window. Previously
      // occupied cells that were observable in the empty view must each have
      // a REAL later clear observation within 500 ms. Weak background-return
      // cells stay unknown; they never manufacture foreground or clear.
      uint16_t recentClear=0;
      for (int z=0;z<12;++z) if ((observedClear & (1u<<z)) &&
          now-clearObservedAt[z] <= CLEAR_EVIDENCE_MS) recentClear |= uint16_t(1u<<z);
      bool clearView = count(recentClear & 0x000f) >= 2 &&
                       count(recentClear & 0x00f0) >= 2 &&
                       count(recentClear & 0x0f00) >= 2 &&
                       (!anchored || (visited & clearRequired & ~recentClear) == 0);
      if (!clearView) {
        clearFrames = 0;
        // Unknown cells never supply clear. Briefly await observability only
        // after an anchored passage has reached a distinct destination.
        if (state == DESTINATION && anchored && destinationOnly) {
          if (!uncertainClear) { uncertainClear = true; uncertainSince = now; }
          if (now-uncertainSince <= MAX_FRAME_GAP_MS) {
            reason = "awaiting_observable_clear"; return 0;
          }
        }
        if (pauseObservation(now)) return 0;
        block("uncertain_clear"); return 0;
      }
      if (uncertainClear && now-uncertainSince > MAX_FRAME_GAP_MS) {
        block("uncertain_clear_timeout"); return 0;
      }
      uncertainClear = false;
      observationPaused = false;
      pausedMissingMiddle = 0;
      lastQualifiedClear = now;
      if (!clearFrames) clearSince = now;
      if (clearFrames < 3) ++clearFrames;
      if (clearFrames < 3 || now-clearSince < CLEAR_MS) {
        reason = "confirming_clear"; return 0;
      }
      int result = state == DESTINATION && anchored && destinationOnly ? direction : 0;
      if (result) committedStarted = started;
      state = ARMED; visited = previousForeground = 0; progress = 0; direction = 0;
      glimpseEligible=glimpsePending=false; glimpseCell=0;
      originLeft = middleLeft = false;
      anchored = destinationOnly = middleLoss = uncertainClear = false;
      destinationLoss = destinationHoldUsed = false;
      observationPaused = false;
      reason = result ? "ordered_rows_then_clear" : "clear_armed";
      return result;
    }
    clearFrames = 0;
    if (state == WAIT_CLEAR || state == BLOCKED) return 0;
    uint8_t bands = mask(foreground);
    if (!connected(foreground)) {
      if (recoveryPending) { block("middle_overlap_not_confirmed"); return 0; }
      const uint16_t missing = previousForeground & ~valid;
      // Pause only when one actually missing occupied cell could connect the
      // measured components; never add that cell to measured foreground.
      if (count(missing)==1 && connected(foreground|missing) &&
          touching(previousForeground,foreground) && pauseObservation(now)) return 0;
      block("disconnected_foreground"); return 0;
    }
    const uint64_t recoveryEvidenceAt = recoveryPending ? recoverySince :
        (observationPaused ? pauseTime : measuredMissingAt);
    const uint16_t recoveredMissingMiddle = recoveryPending ? recoveryMissingMiddle :
        observationPaused ? pausedMissingMiddle :
        (now-measuredMissingAt<=MAX_OBSERVATION_PAUSE_MS ? measuredMissingMiddle : 0);
    measuredMissingMiddle=0;
    observationPaused = false; pausedMissingMiddle = 0;
    if (state == ARMED) {
      if (bands != 1 && bands != 4) { block("missing_origin"); return 0; }
      // A singleton only seeds a direction hypothesis. Counting requires a
      // connected two-cell origin growing within the normal 500 ms bound.
      // Snapshot actual empty-view observability before this passage. A zone
      // that has no recent background return may still detect foreground, but
      // cannot be required to return an empty measurement it never provided.
      // Require three actual empty returns in that window before treating a
      // cell as reliably background-observable. Isolated corner returns do
      // not establish a reliable empty-view channel. Other cells in every
      // physical row must still positively confirm clear.
      clearRequired = 0;
      for (int z=0;z<12;++z) if ((observedClear & (1u<<z)) && emptyClearCount[z]>=3 &&
          now-emptyClearHistory[z][emptyClearNext[z]] <= EMPTY_OBSERVABILITY_MS) clearRequired |= uint16_t(1u<<z);
      clearRequired |= foreground; // The initially observed origin must clear.
      anchored = count(foreground) >= 2;
      direction = bands == 1 ? 1 : -1;
      started = now; progress = 0; state = ORIGIN;
      visited = previousForeground = foreground; lastActive = now;
      reason = anchored ? "anchored_origin" : "provisional_origin"; return 0;
    }
    if (now-lastActive > MAX_FRAME_GAP_MS) { block("foreground_gap"); return 0; }
    if (!touching(previousForeground, foreground)) {
      block("spatial_discontinuity"); return 0;
    }
    bool origin = bands & (direction == 1 ? 1 : 4);
    bool middle = bands & 2;
    bool destination = bands & (direction == 1 ? 4 : 1);
    if (recoveryPending && !(origin && middle && destination)) {
      block("middle_overlap_not_confirmed"); return 0;
    }
    if (!anchored) {
      uint16_t originCells = foreground & (direction == 1 ? 0x0f00 : 0x000f);
      if (now-started > MAX_FRAME_GAP_MS || !origin || destination) {
        block("unconfirmed_origin"); return 0;
      }
      if (count(originCells) < 2) {
        if (middle) { block("unconfirmed_origin"); return 0; }
        previousForeground = foreground; visited |= foreground; lastActive = now;
        reason = "provisional_origin"; return 0;
      }
      anchored = true;
    }
    // One invalid destination observation during the middle/destination overlap
    // is unresolved, not evidence of retreat. Only the next observation can
    // resolve it, with positive valid destination foreground and no origin.
    if (destinationLoss) {
      if (!destination || origin || now-destinationLossTime > MAX_DESTINATION_LOSS_MS) {
        if (!destination && !origin && middle && !(destinationHeldCells & valid) &&
            now-destinationLossTime <= MAX_DESTINATION_LOSS_MS) {
          reason="uncertain_destination_hold"; return 0;
        }
        block("destination_not_reacquired"); return 0;
      }
      destinationLoss = false;
    }
    // A connected body may span all three bands after prior middle evidence.
    // Opposing endpoints cannot establish a direction or supply that evidence.
    if (origin && destination && (!middle || !progress || originLeft)) {
      // Recover only from an actual bounded missing-middle observation.
      // The restored connected footprint supplies MIDDLE now; it cannot
      // supply destination progress or an event on this same observation.
      // A later real destination and the normal actual-clear guards remain.
      const uint16_t sourceCells = foreground & (direction == 1 ? 0x0f00 : 0x000f);
      const uint16_t destinationCells = foreground & (direction == 1 ? 0x000f : 0x0f00);
      if (!progress && !originLeft && middle &&
          count(sourceCells) >= 2 && count(foreground & 0x00f0) >= 2 &&
          count(destinationCells) >= 2 && count(foreground & recoveredMissingMiddle) >= 2) {
        recoveryPending = false; recoveryMissingMiddle = 0;
        progress = 1; state = MIDDLE;
        visited |= foreground; previousForeground = foreground; lastActive = now;
        reason = "recovered_middle_overlap_pending"; return 0;
      }
      // A single real destination edge may grow on the next measured frame.
      // Retain only a previously anchored, connected, actually recovered
      // two-cell middle. A later frame must independently satisfy the full
      // two-cell source/middle/destination guard above, then a separate real
      // destination and normal clear confirmation. Unknown pixels never count.
      if (!progress && !originLeft && middle &&
          count(sourceCells) >= 2 && count(foreground & 0x00f0) >= 2 &&
          count(destinationCells) == 1 &&
          count(foreground & recoveredMissingMiddle) >= 2 &&
          now-recoveryEvidenceAt <= MAX_OBSERVATION_PAUSE_MS) {
        recoveryPending = true; recoveryMissingMiddle = recoveredMissingMiddle;
        recoverySince = recoveryEvidenceAt;
        visited |= foreground; previousForeground = foreground; lastActive = now;
        reason = "recovered_middle_edge_pending"; return 0;
      }
      block("opposing_endpoints"); return 0;
    }
    if (middleLoss) {
      if (!middle || now-middleLossTime > MAX_MIDDLE_LOSS_MS) {
        if (!middle && origin && !destination && (visited & 0x00f0 & ~valid) &&
            now-middleLossTime <= MAX_MIDDLE_LOSS_MS) {
          reason="uncertain_middle_hold"; return 0;
        }
        block("middle_not_reacquired"); return 0;
      }
      middleLoss = false;
    } else if (progress == 1 && origin && !middle && !destination &&
               !originLeft && (visited & 0x00f0 & ~valid)) {
      // One uncertain observation must reacquire middle promptly. A fully
      // observable return, repeated loss, direct destination or clear cannot pass.
      middleLoss = true; middleLossTime = now;
      visited |= foreground;
      reason = "uncertain_middle_hold"; return 0;
    }
    const uint16_t priorDestination = previousForeground & (direction == 1 ? 0x000f : 0x0f00);
    if (state == DESTINATION && anchored && !destination && middle && !origin &&
        !destinationOnly && !middleLeft && priorDestination && !(priorDestination & valid)) {
      destinationHoldUsed = true;
      destinationLoss = true; destinationLossTime = now;
      destinationHeldCells = priorDestination;
      visited |= foreground; previousForeground = foreground; lastActive = now;
      reason = "uncertain_destination_hold"; return 0;
    }
    // Retain only the direction hypothesis through ONE short return to the
    // same measured origin after the first singleton middle overlap. Fully
    // observed source, no departure and no destination are mandatory. A strong
    // or repeated middle observation retains the original reversal rule.
    if (glimpseEligible && progress==1 && !originLeft && origin &&
        !middle && !destination && valid==0x0fff &&
        now-glimpseAt<=150 &&
        foreground==(previousForeground & (direction==1 ? 0x0f00 : 0x000f))) {
      glimpsePending=true; glimpseEligible=false;
      reason="middle_glimpse_pending"; return 0;
    }
    // Once the footprint has advanced, return to its origin is ambiguous.
    // After reaching the destination, returning to middle-only is a retreat.
    if ((originLeft && origin) || (progress && !middle && !destination) ||
        (progress == 2 && (!destination || (middleLeft && middle)))) {
      block("retreat_or_reversal"); return 0;
    }
    if (destination && progress == 0 && !middle) {
      block("missing_middle"); return 0;
    }
    glimpseEligible = middle && progress==0 && origin && !destination &&
        !originLeft && count(foreground&0x00f0)==1 &&
        count(foreground & (direction==1 ? 0x0f00 : 0x000f))>=2;
    if (glimpseEligible) { glimpseAt=now; glimpseCell=foreground&0x00f0; }
    if (middle && progress == 0) progress = 1;
    // OFFLINE EXPERIMENT: a first all-three-band overlap is provisional.
    // It does not advance destination progress or supply clear. A following
    // destination observation must still satisfy the unchanged validity,
    // connection, ordering, reversal and clearance guards. If this first
    // overlap disappears while origin+middle remain, progress stays MIDDLE.
    const uint16_t destinationBand = direction == 1 ? 0x000f : 0x0f00;
    if (destination && origin && middle && progress == 1 &&
        !(previousForeground & destinationBand)) {
      state = MIDDLE;
      visited |= foreground; previousForeground = foreground; lastActive = now;
      reason = "destination_overlap_pending"; return 0;
    }
    if (destination) progress = 2;
    if (!origin) originLeft = true;
    if (progress == 2 && !middle) middleLeft = true;
    if (destination && !origin && !middle) destinationOnly = true;
    state = progress == 2 ? DESTINATION : progress == 1 ? MIDDLE : ORIGIN;
    visited |= foreground; previousForeground = foreground; lastActive = now;
    // A primary view can meet 9/12 while middle cells are unknown. Retain
    // those actual missing cells independently of the global coverage gate.
    // They only explain a later two-cell measured middle overlap; they never
    // supply foreground, destination progress or clear evidence themselves.
    if(state==ORIGIN && anchored && !progress && !middle && !destination) {
      measuredMissingMiddle=uint16_t(~valid & 0x00f0);measuredMissingAt=now;
    }
    reason = destination ? "destination_seen" : middle ? "middle_seen" : "origin_seen";
    return 0;
  }

  static uint8_t count(uint16_t bits) {
    uint8_t n=0; for (; bits; bits &= bits-1) ++n; return n;
  }
  static uint8_t mask(uint16_t bits) {
    return ((bits & 0x0f00) ? 1 : 0) | ((bits & 0x00f0) ? 2 : 0) |
           ((bits & 0x000f) ? 4 : 0);
  }
  static const char* stateName(State s) {
    switch (s) {
      case WAIT_CLEAR: return "WAIT_CLEAR"; case ARMED: return "ARMED";
      case ORIGIN: return "ORIGIN"; case MIDDLE: return "MIDDLE";
      case DESTINATION: return "DESTINATION"; default: return "BLOCKED";
    }
  }

 private:
  uint16_t visited=0, previousForeground=0, clearRequired=0;
  bool glimpseEligible=false, glimpsePending=false;
  uint16_t glimpseCell=0;
  uint64_t glimpseAt=0;
  uint8_t progress=0, clearFrames=0;
  int direction=0;
  static constexpr uint64_t MAX_OBSERVATION_PAUSE_MS = 300;
  static constexpr uint64_t CLEAR_EVIDENCE_MS = 500;
  static constexpr uint64_t EMPTY_OBSERVABILITY_MS = 2000;
  bool observationPaused=false;
  uint16_t observedClear=0, destinationHeldCells=0, pausedMissingMiddle=0;
  bool recoveryPending=false;
  uint16_t recoveryMissingMiddle=0;
  uint64_t recoverySince=0;
  uint16_t measuredMissingMiddle=0;
  uint64_t measuredMissingAt=0;
  uint64_t clearObservedAt[16]={};
  uint64_t emptyClearHistory[16][3]={};
  uint8_t emptyClearNext[16]={}, emptyClearCount[16]={};
  uint64_t pauseTime=0;
  bool pauseObservation(uint64_t now) {
    if (!anchored || !tracking() || now-lastActive>MAX_FRAME_GAP_MS) return false;
    if (!observationPaused) pauseTime=now;
    if (now-pauseTime>MAX_OBSERVATION_PAUSE_MS) return false;
    observationPaused=true;clearFrames=0;
    reason="uncertain_observation_pause";return true;
  }
  bool haveTime=false, originLeft=false, middleLeft=false;
  bool anchored=false, destinationOnly=false, middleLoss=false, uncertainClear=false;
  bool destinationLoss=false, destinationHoldUsed=false;
  uint64_t destinationLossTime=0;
  uint64_t middleLossTime=0, uncertainSince=0;
  uint64_t lastTime=0, clearSince=0, lastActive=0, lastQualifiedClear=0;
  bool tracking() const { return state == ORIGIN || state == MIDDLE || state == DESTINATION; }
  void block(const char* why) {
    if (state != BLOCKED) ++rejected;
    state=BLOCKED; clearFrames=0; reason=why;
    // An aborted passage never emits. Discard its hypothesis so a fresh,
    // adequately observed clear interval can rearm despite fluctuating corners.
    visited=previousForeground=clearRequired=0; observedClear=0;
    for (int z=0;z<12;++z) emptyClearNext[z]=emptyClearCount[z]=0;
    anchored=destinationOnly=middleLoss=destinationLoss=uncertainClear=false;
    observationPaused=destinationHoldUsed=false; pausedMissingMiddle=0;
    measuredMissingMiddle=0; recoveryPending=false; recoveryMissingMiddle=0;
    glimpseEligible=glimpsePending=false; glimpseCell=0;
    direction=0;progress=0;originLeft=middleLeft=false;
  }
  static bool adjacent(int a, int b) {
    int dr=a/4-b/4, dc=a%4-b%4;
    return dr>=-1 && dr<=1 && dc>=-1 && dc<=1;
  }
  static bool touching(uint16_t a, uint16_t b) {
    for (int i=0;i<16;++i) if (a & (1u<<i))
      for (int j=0;j<16;++j) if ((b & (1u<<j)) && adjacent(i,j)) return true;
    return false;
  }
  static bool connected(uint16_t bits) {
    uint16_t reached=bits & (~bits+1);
    for (int pass=0;pass<16;++pass) {
      uint16_t next=reached;
      for (int i=0;i<16;++i) if ((bits & (1u<<i)) && touching(reached, 1u<<i)) next |= 1u<<i;
      if (next == reached) return reached == bits;
      reached=next;
    }
    return reached == bits;
  }
};

// Temporal same-column path. Adjacent measured overlaps and bounded empty
// observations retain a hypothesis; neither manufactures pixels or an event.
class NarrowColumnCrossing {
 public:
  enum Stage { WAIT, ARMED, ORIGIN, MIDDLE, DEST };
  Stage stage=WAIT;
  uint64_t started=0;
  const char *reason="clear_armed";
  bool active() const {return stage>=ORIGIN;}
  void reset(){*this=NarrowColumnCrossing();}
  int update(uint16_t fg,uint16_t valid,uint64_t t) {
    fg&=0xfff;valid&=0xfff;
    bool gap=haveTime && (t<=previous || t-previous>500);
    haveTime=true;previous=t;
    if(gap){fail("clock_or_frame_gap");return 0;}
    bool good=WideRowCrossing::count(valid)>=9 && (valid&15) && (valid&240) && (valid&3840) && !(fg&~valid);
    if(!good){fail("invalid_view_or_foreground");return 0;}
    if(active() && t-started>5000){fail("passage_timeout");return 0;}
    if(!fg){
      if(stage==ORIGIN){
        // Unknown origin may interrupt an already measured origin briefly.
        // Retain only the hypothesis; no clear, hit or timestamp is added.
        if(!(valid&origin) && hits>=3 && lastForeground-entered>=200 &&
            t-started<=500 && t-lastForeground<=300){
          originBlankPending=true;reason="origin_observation_pending";return 0;
        }
        fail("incomplete_narrow_path");return 0;
      }
      if(stage==MIDDLE){
        if(destinationPending || departurePending){fail("unresolved_transition_clear");return 0;}
        if(t-lastForeground>300 || !(valid&origin)){fail("observation_not_reacquired");return 0;}
        // Real lane-clear samples can bound a later cadence-edge arrival.
        // Invalid cells contribute no clear evidence or refreshed clock.
        if((valid&lane)==lane){
          if(!middleBlankHits)middleBlankSince=t;
          if(middleBlankHits<255)++middleBlankHits;lastMiddleBlank=t;
        }else middleBlankHits=0;
        reason="narrow_middle_observation_pending";return 0;
      }
      bool clear=WideRowCrossing::count(valid&15)>=2 && WideRowCrossing::count(valid&240)>=2 && WideRowCrossing::count(valid&3840)>=2;
      if(!clear || (stage==DEST && (valid&lane)!=lane)){clearHits=0;reason="uncertain_clear";return 0;}
      if(!clearHits)clearSince=t;
      if(clearHits<3)++clearHits;
      if(clearHits>=3 && t-clearSince>=WideRowCrossing::CLEAR_MS){
        bool repeated=hits>=2 && lastForeground-entered>=90;
        bool terminal=strongOrigin && strongMiddle && destinationOnly;
        int event=stage==DEST && destinationOnly && (repeated || terminal) ? direction : 0;
        stage=ARMED;reason=event?"narrow_column_then_clear":"clear_armed";return event;
      }
      reason="confirming_clear";return 0;
    }
    clearHits=0;
    if(stage==WAIT)return 0;
    if(stage==ARMED){
      if(WideRowCrossing::count(fg)!=1){fail("not_narrow");return 0;}
      int z=0;while(!(fg&(1u<<z)))++z;
      if(z/4==1){fail("missing_origin");return 0;}
      origin=fg;middle=1u<<(4+z%4);destination=1u<<((z/4==2?0:8)+z%4);
      lane=origin|middle|destination;direction=z/4==2?1:-1;
      stage=ORIGIN;started=entered=lastForeground=t;hits=1;
      strongOrigin=strongMiddle=originLeft=destinationOnly=expanded=expandedDestinationPending=false;
      departurePending=destinationPending=originBlankPending=false;middleBlankHits=0;
      reason="narrow_origin";return 0;
    }
    // One bounded expansion, only from repeated measured middle overlap while
    // the original singleton origin remains observed. Keep that origin fixed.
    // Both old and adjacent middle cells must be actual foreground together;
    // a lateral jump, third column or later expansion cannot seed this path.
    if(!expanded && stage==MIDDLE && !originLeft && !departurePending &&
        !destinationPending && hits>=2 && lastForeground-entered>=90 &&
        t-lastForeground<=150 && (fg&(origin|middle))==(origin|middle)) {
      const uint16_t extra=fg & ~lane;
      if(WideRowCrossing::count(extra)==1 && (extra&0x00f0)) {
        int c=0;while(!(middle&(1u<<(4+c))))++c;
        const uint16_t adjacent=uint16_t((c>0 ? 1u<<(3+c):0) |
                                                    (c<3 ? 1u<<(5+c):0));
        if(extra&adjacent) {
          expanded=true;middle|=extra;
          destination|=direction==1 ? extra>>4 : extra<<4;
          lane=origin|middle|destination;
        }
      }
    }
    // Predicates below refer only to nonempty ACTUAL measured cells in a band.
    const bool midOnly=(fg&middle) && !(fg&~middle);
    const bool origMid=(fg&origin) && (fg&middle) && !(fg&~(origin|middle));
    const bool destOnly=(fg&destination) && !(fg&~destination);
    const bool midDest=(fg&middle) && (fg&destination) && !(fg&~(middle|destination));
    if((fg&~lane) || ((fg&origin) && (fg&destination))){fail("narrow_spatial_discontinuity");return 0;}
    if(stage==ORIGIN){
      if(originBlankPending && (!midOnly || !(valid&origin))){
        fail("origin_observation_not_resolved");return 0;
      }
      // Permit one cadence edge only for an already strong measured origin.
      // No late origin sample or overlap can extend the origin stage.
      bool cadenceEdge=t-started<=600 && t-lastForeground<=150 &&
          lastForeground-started<=500 && hits>=4 && lastForeground-entered>=300 && midOnly;
      if(t-started>500 && !cadenceEdge)fail("origin_confirmation_timeout");
      else if(fg==origin){if(hits<255)++hits;lastForeground=t;}
      else if(midOnly || origMid){
        // An actual adjacent overlap still observes the origin. Credit that
        // measured sample before testing its unchanged count/duration guards.
        // A middle-only sample supplies no origin credit; a stale origin
        // cannot be revived by an overlap arriving after the 300 ms bound.
        if(t-lastForeground>300){fail("unconfirmed_origin");return 0;}
        if(origMid){if(hits<255)++hits;lastForeground=t;}
        if(hits<3 || lastForeground-entered<200){fail("unconfirmed_origin");return 0;}
        strongOrigin=hits>=4 && lastForeground-entered>=300;
        stage=MIDDLE;entered=lastForeground=t;hits=1;
        originLeft=!(fg&origin) && (valid&origin);
        departurePending=!(fg&origin) && !(valid&origin);
        pendingSince=t;
        originBlankPending=false;middleBlankHits=0;
        middleOnlyHits=midOnly && (valid&origin)?1:0;middleOnlySince=t;reason="narrow_middle";
      }else fail("unconfirmed_origin");
    }else if(stage==MIDDLE){
      if(expandedDestinationPending && !destOnly && !midDest){
        fail("adjacent_destination_not_confirmed");return 0;
      }
      if(departurePending && t-pendingSince>300){fail("origin_departure_not_observed");return 0;}
      if(destinationPending){
        // The first measured destination supplied no transition or hit.
        // Resolve within the fixed window using real clear origin+middle.
        if(t-pendingSince>300){fail("destination_transition_not_observed");return 0;}
        if(!destOnly){fail("destination_pending_contradicted");return 0;}
        if((valid&(origin|middle))!=(origin|middle)){
          reason="destination_transition_observation_pending";return 0;
        }
        destinationPending=false;stage=DEST;entered=lastForeground=t;
        hits=1;destinationOnly=true;reason="narrow_destination";return 0;
      }
      // A destination one sample beyond the usual 300ms may only follow
      // two actual lane-clear observations, not missing readings. It still
      // needs repeated actual destination evidence and final clearance.
      bool observedBridge=t-lastForeground>300 && t-lastForeground<=400 && middleBlankHits>=2 &&
          lastMiddleBlank-middleBlankSince>=90 && t-lastMiddleBlank<=150 &&
          destOnly && originLeft && !departurePending &&
          hits>=2 && lastForeground-entered>=90 && (valid&lane)==lane;
      if(t-lastForeground>300 && !observedBridge)fail("observation_not_reacquired");
      else if(midOnly || (origMid && !originLeft)){
        if(departurePending && (fg&origin)){fail("origin_departure_contradicted");return 0;}
        if(originLeft && !(valid&origin)){fail("origin_departure_not_observed");return 0;}
        if(!(fg&origin) && !(valid&origin)){
          if(!departurePending){departurePending=true;pendingSince=t;}
          if(t-pendingSince>300){fail("origin_departure_not_observed");return 0;}
          // Middle is measured; origin remains unknown, never clear.
          if(hits<255)++hits;lastForeground=t;
          reason="origin_departure_observation_pending";return 0;
        }
        departurePending=false;middleBlankHits=0;
        if(hits<255)++hits;lastForeground=t;if(!(fg&origin))originLeft=true;
        if(midOnly && (valid&origin)){if(!middleOnlyHits)middleOnlySince=t;if(middleOnlyHits<255)++middleOnlyHits;}
      }else if(expanded && midDest && !originLeft && !departurePending &&
          hits>=2 && lastForeground-entered>=90 && (valid&lane)==lane){
        // First connected middle/destination overlap observes origin departure
        // only. A later actual destination is still mandatory; no destination
        // hit, progress or event is credited on this sample.
        originLeft=true;middleBlankHits=0;expandedDestinationPending=true;
        if(hits<255)++hits;lastForeground=t;
        reason="adjacent_origin_departure_pending_destination";
      }else if((destOnly || midDest) && originLeft && hits>=2 && lastForeground-entered>=90 && (valid&(origin|middle))==(origin|middle)){
        strongMiddle=!observedBridge && middleOnlyHits>=4 && lastForeground-middleOnlySince>=300;
        stage=DEST;entered=lastForeground=t;hits=1;destinationOnly=destOnly;reason="narrow_destination";
      }else if(destOnly && originLeft && hits>=2 && lastForeground-entered>=90 &&
          (valid&origin) && ((valid&middle)!=middle)){
        destinationPending=true;pendingSince=t;
        reason="destination_transition_observation_pending";
      }else if((destOnly || midDest) && !originLeft){
        fail("origin_departure_not_observed");
      }else if(fg&origin){fail("retreat_or_reversal");}
      else fail("middle_confirmation_missing");
    }else if(stage==DEST){
      if(destOnly || (midDest && !destinationOnly)){
        if(t-lastForeground>300){fail("destination_not_reacquired");return 0;}
        if(hits<255)++hits;lastForeground=t;if(destOnly)destinationOnly=true;
      }else fail("retreat_or_reversal");
    }
    return 0;
  }
 private:
  bool expanded=false,expandedDestinationPending=false;
  bool haveTime=false,strongOrigin=false,strongMiddle=false,originLeft=false,destinationOnly=false;
  bool departurePending=false,destinationPending=false,originBlankPending=false;
  uint8_t middleBlankHits=0;
  uint64_t middleBlankSince=0,lastMiddleBlank=0;
  uint64_t pendingSince=0;
  uint16_t origin=0,middle=0,destination=0,lane=0;
  uint8_t hits=0,clearHits=0,middleOnlyHits=0;
  int direction=0;
  uint64_t previous=0,entered=0,lastForeground=0,clearSince=0,middleOnlySince=0;
  void fail(const char *why){stage=WAIT;clearHits=0;reason=why;}
};

// Both trackers share a single commit, consuming both hypotheses. Each
// passage requires actual baseline clearance and actual destination clearance.
class ObservedRowCrossing : public WideRowCrossing {
 public:
  NarrowColumnCrossing narrow;
  bool backgroundTracking() const {return WideRowCrossing::backgroundTracking() || narrow.active();}
  State lifecycleState() const {
    if(narrow.active())return narrow.stage==NarrowColumnCrossing::ORIGIN?ORIGIN:narrow.stage==NarrowColumnCrossing::MIDDLE?MIDDLE:DESTINATION;
    return narrowFailure?BLOCKED:state;
  }
  const char *lifecycleReason() const {return narrow.active()?narrow.reason:(narrowFailure?narrow.reason:reason);}
  int update(uint16_t fg,uint16_t valid,uint64_t now){
    bool wasNarrow=narrow.active();
    int wide=WideRowCrossing::update(fg,valid,now);
    int small=narrow.update(fg,valid,now);
    narrowFailure=wasNarrow && !narrow.active() && !small && !wide &&
      (state==BLOCKED || state==WAIT_CLEAR || state==ARMED);
    int result=wide?wide:small;
    if(result){
      uint64_t start=wide?WideRowCrossing::committedStarted:narrow.started;
      if(!wide){
        auto rejects=rejected;
        static_cast<WideRowCrossing&>(*this)=WideRowCrossing();
        rejected=rejects;state=ARMED;
      }
      committedStarted=start;
      narrow.reset();
      reason=wide?"ordered_rows_then_clear":"narrow_column_then_clear";
      return result;
    }
    return 0;
  }
 private:
  bool narrowFailure=false;
};

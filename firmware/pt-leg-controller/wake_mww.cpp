// Ported from ESPHome's micro_wake_word component (Apache-2.0): the frontend
// settings, the feature scaling, the op list and the detection rule must match
// what microWakeWord trains with, or a trained model hears nothing.
// [TH] ดัดแปลงจากคอมโพเนนต์ micro_wake_word ของ ESPHome ค่า frontend การสเกลฟีเจอร์ รายการ op และกฎการตรวจจับ
//      ต้องตรงกับที่ microWakeWord ใช้ฝึก ไม่อย่างนั้นโมเดลจะไม่ได้ยินอะไรเลย
#include "wake_mww.h"
#include <Arduino.h>
#include <esp_heap_caps.h>
#include <tensorflow/lite/micro/micro_allocator.h>
#include <tensorflow/lite/micro/micro_interpreter.h>
#include <tensorflow/lite/micro/micro_mutable_op_resolver.h>
#include <tensorflow/lite/micro/micro_resource_variable.h>
#include <tensorflow/lite/schema/schema_generated.h>
#include "audio.h"
#include "src/mwfe/frontend.h"
#include "src/mwfe/frontend_util.h"
#include "wake_model.h"
#if __has_include("stop_model.h")
#include "stop_model.h"
#define HAVE_STOP_MODEL 1
#endif

static constexpr int FEATURES = 40;
static constexpr int MIN_SLICES_BEFORE_DETECTION = 100;  // cooldown and stop detector
static constexpr int WAKE_WARMUP_SLICES = 25;  // 250 ms after resetting the wake frontend
static constexpr size_t VAR_ARENA = 1024;

// One streaming model and its detection state.
// [TH] หนึ่งโมเดลสตรีมและสถานะการตรวจจับของมัน
struct Model {
  const char* name;
  const uint8_t* data;
  uint8_t cutoff, window;
  uint32_t arena;
  tflite::MicroInterpreter* interp = nullptr;
  tflite::MicroResourceVariables* vars = nullptr;
  uint8_t* arenaMem = nullptr;
  uint8_t* varArena = nullptr;
  uint8_t probs[16] = {0};
  uint8_t probIdx = 0;
  int ignoreWindows = -MIN_SLICES_BEFORE_DETECTION;
  uint8_t stride = 1, strideStep = 0, peak = 0;
};

static FrontendState frontend;
static bool frontendOk = false;
static tflite::MicroMutableOpResolver<20> ops;
static bool opsAdded = false;
static Model wakeModel{WAKE_MODEL_NAME, WAKE_MODEL, WAKE_MODEL_CUTOFF, WAKE_MODEL_WINDOW, WAKE_MODEL_ARENA};
#ifdef HAVE_STOP_MODEL
static Model stopModel{STOP_MODEL_NAME, STOP_MODEL, STOP_MODEL_CUTOFF, STOP_MODEL_WINDOW, STOP_MODEL_ARENA};
#endif

const char* mwwName() { return wakeModel.name; }
uint8_t mwwCutoff() { return wakeModel.cutoff; }

bool mwwWakeNear() {
  const Model& m = wakeModel;
  if (!m.interp || !m.window || m.ignoreWindows < 0) return false;
  unsigned sum = 0;
  for (int i=0; i<m.window; ++i) sum += m.probs[i];
  return sum * 4 >= 3u * m.cutoff * m.window;
}

static uint8_t takePeak(Model& m) {
  uint8_t p = m.peak;
  m.peak = 0;
  return p;
}
uint8_t mwwPeak() { return takePeak(wakeModel); }

#ifdef HAVE_STOP_MODEL
bool mwwStopLoaded() { return stopModel.interp != nullptr; }
const char* mwwStopName() { return stopModel.name; }
uint8_t mwwStopPeak() { return takePeak(stopModel); }
uint8_t mwwStopCutoff() { return stopModel.cutoff; }
#else
bool mwwStopLoaded() { return false; }
const char* mwwStopName() { return "none"; }
uint8_t mwwStopPeak() { return 0; }
uint8_t mwwStopCutoff() { return 0; }
#endif

static bool frontendBegin() {
  FrontendConfig c;
  c.window.size_ms = 30;
  c.window.step_size_ms = WAKE_MODEL_STEP_MS;
  c.filterbank.num_channels = FEATURES;
  c.filterbank.lower_band_limit = 125.0f;
  c.filterbank.upper_band_limit = 7500.0f;
  c.noise_reduction.smoothing_bits = 10;
  c.noise_reduction.even_smoothing = 0.025f;
  c.noise_reduction.odd_smoothing = 0.06f;
  c.noise_reduction.min_signal_remaining = 0.05f;
  c.pcan_gain_control.enable_pcan = 1;
  c.pcan_gain_control.strength = 0.95f;
  c.pcan_gain_control.offset = 80.0f;
  c.pcan_gain_control.gain_bits = 21;
  c.log_scale.enable_log = 1;
  c.log_scale.scale_shift = 6;
  return FrontendPopulateState(&c, &frontend, 16000);
}

static void modelReset(Model& m) {
  if (m.vars) m.vars->ResetAll();
  memset(m.probs, 0, sizeof m.probs);
  m.ignoreWindows = &m == &wakeModel ? -WAKE_WARMUP_SLICES : -MIN_SLICES_BEFORE_DETECTION;
  m.peak = m.probIdx = 0;
  m.strideStep = 0;
}

static bool modelBegin(Model& m) {
  if (m.interp) return true;
  // PSRAM, not internal RAM: the AI's TLS handshake needs the internal blocks.
  // [TH] ใช้ PSRAM ไม่ใช้ RAM ภายใน เพราะการเชื่อมต่อ TLS ของ AI ต้องใช้ก้อนหน่วยความจำภายใน
  size_t arenaSize = (m.arena * 3 / 2 + 15) & ~15;
  m.arenaMem = (uint8_t*)heap_caps_aligned_alloc(16, arenaSize, MALLOC_CAP_SPIRAM);
  m.varArena = (uint8_t*)heap_caps_aligned_alloc(16, VAR_ARENA, MALLOC_CAP_SPIRAM);
  if (!m.arenaMem || !m.varArena) {
    say("[WAKE] no PSRAM for the model \"%s\"\n", m.name);
    return false;
  }
  m.vars = tflite::MicroResourceVariables::Create(tflite::MicroAllocator::Create(m.varArena, VAR_ARENA), 20);
  m.interp = new tflite::MicroInterpreter(tflite::GetModel(m.data), ops, m.arenaMem, arenaSize, m.vars);
  if (m.interp->AllocateTensors() != kTfLiteOk) {
    say("[WAKE] model \"%s\" tensors do not fit in %u bytes\n", m.name, (unsigned)arenaSize);
    delete m.interp;
    m.interp = nullptr;
    return false;
  }
  TfLiteTensor* in = m.interp->input(0);
  TfLiteTensor* out = m.interp->output(0);
  if (in->dims->size != 3 || in->dims->data[2] != FEATURES || in->type != kTfLiteInt8 || out->type != kTfLiteUInt8) {
    say("[WAKE] model \"%s\" is not a microWakeWord streaming model\n", m.name);
    delete m.interp;
    m.interp = nullptr;
    return false;
  }
  m.stride = in->dims->data[1];
  say("[WAKE] \"%s\" loaded: arena %u of %u B used, stride %u, cutoff %u/255, window %u\n", m.name,
      (unsigned)m.interp->arena_used_bytes(), (unsigned)arenaSize, m.stride, m.cutoff, m.window);
  modelReset(m);
  return true;
}

bool mwwBegin() {
  if (wakeModel.interp) return true;
  if (!opsAdded) {
    ops.AddCallOnce();
    ops.AddVarHandle();
    ops.AddReshape();
    ops.AddReadVariable();
    ops.AddStridedSlice();
    ops.AddConcatenation();
    ops.AddAssignVariable();
    ops.AddConv2D();
    ops.AddMul();
    ops.AddAdd();
    ops.AddMean();
    ops.AddFullyConnected();
    ops.AddLogistic();
    ops.AddQuantize();
    ops.AddDepthwiseConv2D();
    ops.AddAveragePool2D();
    ops.AddMaxPool2D();
    ops.AddPad();
    ops.AddPack();
    ops.AddSplitV();
    opsAdded = true;
  }
  if (!frontendOk) frontendOk = frontendBegin();
  if (!frontendOk) {
    say("[WAKE] frontend could not start\n");
    return false;
  }
  if (!modelBegin(wakeModel)) return false;
#ifdef HAVE_STOP_MODEL
  modelBegin(stopModel);  // optional: without it only the wake word works
#endif
  mwwReset();
  return true;
}

// The microphone changes owner across wake/connect/reply boundaries. Keep
// the shared frontend and stop history continuous across that handoff.
void mwwResetWake() {
  if (wakeModel.interp) modelReset(wakeModel);
}

void mwwReset() {
  FrontendReset(&frontend);
  modelReset(wakeModel);
#ifdef HAVE_STOP_MODEL
  modelReset(stopModel);
#endif
}

// One 10 ms feature slice into a model; true on a detection.
// [TH] ป้อนฟีเจอร์ 10 ms หนึ่งชุดเข้าโมเดล คืนค่า true เมื่อตรวจพบคำ
static bool infer(Model& m, const int8_t* f) {
  int8_t* in = m.interp->input(0)->data.int8;
  memcpy(in + FEATURES * m.strideStep, f, FEATURES);
  if (++m.strideStep >= m.stride) {
    m.strideStep = 0;
    if (m.interp->Invoke() != kTfLiteOk) return false;
    m.probIdx = (m.probIdx + 1) % m.window;
    m.probs[m.probIdx] = m.interp->output(0)->data.uint8[0];
    m.peak = max(m.peak, m.probs[m.probIdx]);
  }
  if (m.probs[m.probIdx] < m.cutoff) m.ignoreWindows = min(m.ignoreWindows + 1, 0);
  if (m.ignoreWindows < 0) return false;
  uint32_t sum = 0;
  for (int i = 0; i < m.window; i++) sum += m.probs[i];
  if (sum <= (uint32_t)m.cutoff * m.window) return false;
  memset(m.probs, 0, sizeof m.probs);  // cool off, so one phrase is one detection
  m.ignoreWindows = -MIN_SLICES_BEFORE_DETECTION;
  return true;
}

uint8_t mwwFeed(const int16_t* s, size_t n, uint8_t which) {
  if (!wakeModel.interp) return 0;
  uint8_t heard = 0;
  while (n) {
    size_t used = 0;
    FrontendOutput o = FrontendProcessSamples(&frontend, s, n, &used);
    s += used;
    n -= used;
    if (o.size == FEATURES) {
      int8_t f[FEATURES];
      for (int i = 0; i < FEATURES; i++) {
        // Matches the int8 input the model was quantized for (see ESPHome).
        int32_t v = ((int32_t)o.values[i] * 256 + 333) / 666 - 128;
        f[i] = (int8_t)constrain(v, -128, 127);
      }
      if ((which & MWW_WAKE) && infer(wakeModel, f)) heard |= MWW_WAKE;
#ifdef HAVE_STOP_MODEL
      if ((which & MWW_STOP) && stopModel.interp && infer(stopModel, f)) heard |= MWW_STOP;
#endif
    }
    if (!used) break;
  }
  return heard;
}

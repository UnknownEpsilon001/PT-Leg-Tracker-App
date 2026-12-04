// Offline bench test for the MedFlex ESP32-S3, INMP441 and MAX98357A.
// LEO WAS HERE ;3

#include <ESP_I2S.h>
#include <driver/gpio.h>
#include <esp_ns.h>

static constexpr int MIC_SCK = 4;
static constexpr int MIC_WS = 5;
static constexpr int MIC_SD = 6;
static constexpr int AMP_BCLK = 15;
static constexpr int AMP_LRC = 16;
static constexpr int AMP_DIN = 17;

static constexpr size_t SAMPLE_RATE = 16000;
static constexpr size_t BLOCK_SAMPLES = 320;  // 20 ms
static constexpr size_t RECORD_SAMPLES = 3 * SAMPLE_RATE;
static constexpr int PLAYBACK_GAIN = 8;
static constexpr int PLAYBACK_LIMIT = 8192;
static constexpr int LIVE_GAIN = 4;
static constexpr int LIVE_LIMIT = 2048;
static constexpr int NS_FRAME_MS = 10;
static constexpr size_t NS_FRAME_SAMPLES = SAMPLE_RATE * NS_FRAME_MS / 1000;
static_assert(RECORD_SAMPLES % BLOCK_SAMPLES == 0, "Recording must fill whole I2S blocks");
static_assert(BLOCK_SAMPLES % NS_FRAME_SAMPLES == 0, "I2S blocks must fill whole NS frames");

static I2SClass mic(I2S_NUM_0);
static I2SClass amp(I2S_NUM_1);
static bool micReady = false;
static bool ampReady = false;
enum class MicMode { Idle, Meter, Live };
static MicMode micMode = MicMode::Idle;
static bool hasRecording = false;
static ns_handle_t noiseSuppressor = nullptr;
alignas(16) static int16_t recording[RECORD_SAMPLES];
alignas(16) static int16_t block[BLOCK_SAMPLES];

// Send logs to both the native USB port and the USB-to-UART bridge.
static void say(const char *format, ...) {
  char message[128];
  va_list args;
  va_start(args, format);
  vsnprintf(message, sizeof(message), format, args);
  va_end(args);
  Serial.print(message);
#if ARDUINO_USB_CDC_ON_BOOT
  Serial0.print(message);
#endif
}

static bool readMic(int16_t *samples) {
  if (mic.readBytes(reinterpret_cast<char *>(samples), sizeof(block)) == sizeof(block)) return true;
  say("Mic I2S read timed out. Reset the board and retry.\n");
  return false;
}

static bool startNoiseSuppression() {
  noiseSuppressor = ns_pro_create(NS_FRAME_MS, 1, SAMPLE_RATE);  // Medium suppression.
  if (noiseSuppressor) return true;
  say("Noise suppression could not start. Mic audio is unfiltered.\n");
  return false;
}

static void stopNoiseSuppression() {
  ns_destroy(noiseSuppressor);
  noiseSuppressor = nullptr;
}

static void resetNoiseSuppression() {
  if (!noiseSuppressor) return;
  stopNoiseSuppression();
  startNoiseSuppression();
}

static void suppressNoise(int16_t *samples) {
  if (!noiseSuppressor) return;

  // ESP-SR reads and writes separate mono PCM frames at 16 kHz.
  alignas(16) static int16_t filtered[NS_FRAME_SAMPLES];
  for (size_t offset = 0; offset < BLOCK_SAMPLES; offset += NS_FRAME_SAMPLES) {
    ns_process(noiseSuppressor, samples + offset, filtered);
    memcpy(samples + offset, filtered, sizeof(filtered));
  }
}

static bool writeSpeaker() {
  if (amp.write(static_cast<const void *>(block), sizeof(block)) == sizeof(block)) return true;
  say("Speaker I2S write timed out. Reset the board and retry.\n");
  return false;
}

static void finishPlayback() {
  // Queue 100 ms of silence to push the last audio out of the DMA buffers.
  memset(block, 0, sizeof(block));
  for (int i = 0; i < 5; i++) {
    if (!writeSpeaker()) return;
  }
  say("Playback complete.\n");
}

static void playTone() {
  say("Playing a 1 kHz beep for 0.6 seconds.\n");
  for (size_t i = 0; i < BLOCK_SAMPLES; i++) {
    block[i] = static_cast<int16_t>(4000 * sinf(2 * PI * (i % 16) / 16.0f));
  }
  for (int i = 0; i < 30; i++) {
    if (!writeSpeaker()) return;
  }
  finishPlayback();
}

static int peakLevel(const int16_t *samples, size_t count) {
  int peak = 0;
  for (size_t i = 0; i < count; i++) peak = max(peak, abs(static_cast<int>(samples[i])));
  return peak;
}

static void recordMic() {
  hasRecording = false;
  resetNoiseSuppression();
  // Discard samples queued before the command so the clip starts fresh.
  for (int i = 0; i < 5; i++) {
    if (!readMic(block)) return;
  }
  say("Recording for 3 seconds. Speak now.\n");
  for (size_t offset = 0; offset < RECORD_SAMPLES; offset += BLOCK_SAMPLES) {
    if (!readMic(recording + offset)) return;
    suppressNoise(recording + offset);
  }
  hasRecording = true;
  say("Recording saved in RAM. Mic peak %d. Send p to play it.\n",
      peakLevel(recording, RECORD_SAMPLES));
}

static void scalePlayback(const int16_t *samples, int gain, int limit) {
  for (size_t i = 0; i < BLOCK_SAMPLES; i++) {
    block[i] = static_cast<int16_t>(constrain(samples[i] * gain, -limit, limit));
  }
}

static void playMicLive() {
  if (!readMic(block)) {
    micMode = MicMode::Idle;
    return;
  }
  suppressNoise(block);
  // Keep live output quiet to reduce feedback from the speaker into the mic.
  scalePlayback(block, LIVE_GAIN, LIVE_LIMIT);
  if (!writeSpeaker()) micMode = MicMode::Idle;
}

static void playRecording() {
  if (!hasRecording) {
    say("Send r to record first.\n");
    return;
  }
  say("Playing your recording.\n");
  for (size_t offset = 0; offset < RECORD_SAMPLES; offset += BLOCK_SAMPLES) {
    scalePlayback(recording + offset, PLAYBACK_GAIN, PLAYBACK_LIMIT);
    if (!writeSpeaker()) return;
  }
  finishPlayback();
}

static void printMicLevel() {
  int peak = 0;
  for (int i = 0; i < 10; i++) {
    if (!readMic(block)) {
      micMode = MicMode::Idle;
      return;
    }
    peak = max(peak, peakLevel(block, BLOCK_SAMPLES));
  }
  float db = 20 * log10f(max(peak, 1) / 32768.0f);
  char bar[] = "########################";
  int bars = constrain(static_cast<int>((db + 72) / 3), 0, 24);
  bar[bars] = '\0';
  say("Mic %5d  %6.1f dBFS  |%-24s|\n", peak, db, bar);
}

static void printHelp() {
  say("\nl live mic to speaker on/off | t speaker beep | m mic meter on/off\n"
      "r record 3 seconds | p play recording | h help\n");
  say("n noise suppression on/off (live playback and new recordings)\n");
}

void setup() {
  Serial.begin(115200);
#if ARDUINO_USB_CDC_ON_BOOT
  Serial0.begin(115200);
#endif
  delay(500);

  mic.setTimeout(250);
  mic.setPins(MIC_SCK, MIC_WS, -1, MIC_SD);
  // INMP441 sends on the left slot when L/R is tied to GND.
  micReady = mic.begin(I2S_MODE_STD, SAMPLE_RATE, I2S_DATA_BIT_WIDTH_32BIT,
                       I2S_SLOT_MODE_MONO, I2S_STD_SLOT_LEFT) &&
             mic.configureRX(SAMPLE_RATE, I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO,
                             I2S_RX_TRANSFORM_32_TO_16, I2S_STD_SLOT_LEFT);
  // The mic data line is high impedance between samples.
  if (micReady) gpio_pulldown_en(static_cast<gpio_num_t>(MIC_SD));

  amp.setTimeout(250);
  amp.setPins(AMP_BCLK, AMP_LRC, AMP_DIN);
  ampReady = amp.begin(I2S_MODE_STD, SAMPLE_RATE, I2S_DATA_BIT_WIDTH_16BIT,
                       I2S_SLOT_MODE_MONO, I2S_STD_SLOT_BOTH);
  say("\nMedFlex offline audio test\nI2S setup: mic %s, speaker %s\n",
      micReady ? "ready" : "failed", ampReady ? "ready" : "failed");
  printHelp();
}

void loop() {
  int command = Serial.read();
#if ARDUINO_USB_CDC_ON_BOOT
  if (command < 0) command = Serial0.read();
#endif
  switch (command) {
    case 'n':
      if (noiseSuppressor) {
        stopNoiseSuppression();
        say("Noise suppression off.\n");
      } else if (startNoiseSuppression()) say("Noise suppression on.\n");
      break;
    case 'l':
      if (!micReady || !ampReady) say("Live mode needs both I2S ports ready.\n");
      else if (micMode == MicMode::Live) {
        micMode = MicMode::Idle;
        say("Live playback off.\n");
      } else {
        // Drop mic data queued while idle before starting live playback.
        micMode = MicMode::Idle;
        resetNoiseSuppression();
        for (int i = 0; i < 5; i++) {
          if (!readMic(block)) return;
        }
        micMode = MicMode::Live;
        say("Live playback on. Send l to stop.\n");
      }
      break;
    case 't':
    case 'p':
      micMode = MicMode::Idle;
      if (!ampReady) say("Speaker I2S setup failed.\n");
      else if (command == 't') playTone();
      else playRecording();
      break;
    case 'm':
      if (!micReady) say("Mic I2S setup failed.\n");
      else {
        micMode = micMode == MicMode::Meter ? MicMode::Idle : MicMode::Meter;
        say("Mic meter %s.\n", micMode == MicMode::Meter ? "on" : "off");
      }
      break;
    case 'r':
      micMode = MicMode::Idle;
      if (micReady) recordMic();
      else say("Mic I2S setup failed.\n");
      break;
    case 'h':
      printHelp();
      break;
  }
  if (micMode == MicMode::Live) playMicLive();
  else if (micMode == MicMode::Meter) printMicLevel();
  else delay(5);
}

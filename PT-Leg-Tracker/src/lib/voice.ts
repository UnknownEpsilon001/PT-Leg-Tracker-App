// คุยกับผู้ช่วยเสียง AI ผ่านเซิร์ฟเวอร์: ส่งเสียงไมค์ 16 kHz ขึ้นไป และเล่นเสียงตอบ 24 kHz ที่ส่งกลับมา
// Talk to the voice assistant through the server: stream 16 kHz mic audio up and
// play the 24 kHz reply. Message format: server/app/voice.py.

export type VoiceStatus = 'connecting' | 'listening' | 'speaking' | 'closed'

export interface Bubble {
  role: 'user' | 'ai'
  text: string
  open: boolean // still receiving fragments of this turn
}

const MIC_RATE = 16000
const PLAY_RATE = 24000
const SEND_SAMPLES = 800 // 50 ms of mic audio per WebSocket message
// [TH] ปิดบทสนทนาเองเมื่อเงียบเกินนี้หลังเสียงตอบเล่นจบ (เหมือนบนเครื่อง)
export const SILENCE_CLOSE_MS = 5000
// Mic peak (0..1) that counts as the patient talking, for the silence timer only.
// [TH] ระดับเสียงไมค์ที่ถือว่าผู้ป่วยกำลังพูด ใช้กับตัวจับเวลาความเงียบเท่านั้น
const VOICE_LEVEL = 0.04
// The mic stays closed this long after playback, so the speaker's tail is not
// sent back as the patient's words.
// [TH] ปิดไมค์ต่ออีกเท่านี้หลังเสียงตอบจบ เพื่อไม่ให้หางเสียงจากลำโพงถูกส่งกลับไปเป็นคำพูดของผู้ป่วย
const ECHO_TAIL_SEC = 0.3

/** http(s)://host/ -> ws(s)://host/api/voice?deviceId=...[&token=...]
 *  A browser WebSocket cannot send headers, so the server token goes in the query. */
export function voiceUrl(serverUrl: string, deviceCode: string, token = ''): string {
  const base = serverUrl.trim().replace(/\/+$/, '').replace(/^http/, 'ws')
  const auth = token.trim() ? `&token=${encodeURIComponent(token.trim())}` : ''
  return `${base}/api/voice?deviceId=${encodeURIComponent(deviceCode.trim() || 'default')}${auth}`
}

export function floatToPcm16(samples: Float32Array): Int16Array<ArrayBuffer> {
  const out = new Int16Array(samples.length)
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]!))
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff
  }
  return out
}

export function pcm16ToFloat(bytes: ArrayBuffer): Float32Array {
  const pcm = new Int16Array(bytes, 0, Math.floor(bytes.byteLength / 2))
  const out = new Float32Array(pcm.length)
  for (let i = 0; i < pcm.length; i++) out[i] = pcm[i]! / 0x8000
  return out
}

/** Transcripts arrive in fragments: grow the open bubble of the same speaker. */
// [TH] ข้อความถอดเสียงมาเป็นชิ้นๆ จึงต่อท้ายฟองข้อความล่าสุดของผู้พูดคนเดิมที่ยังเปิดอยู่
export function addTranscript(list: Bubble[], role: Bubble['role'], text: string): Bubble[] {
  const last = list[list.length - 1]
  if (last && last.open && last.role === role) {
    return [...list.slice(0, -1), { ...last, text: last.text + text }]
  }
  return [...list.map((b) => ({ ...b, open: false })), { role, text: text.trimStart(), open: true }]
}

export function closeBubbles(list: Bubble[]): Bubble[] {
  return list.map((b) => ({ ...b, open: false }))
}

// [TH] ข้อความแจ้งผู้ใช้เมื่อคุยไม่ได้ แยกตามสาเหตุ
export const ERROR_TEXT: Record<string, string> = {
  ai_unavailable: 'ผู้ช่วย AI ไม่พร้อมใช้งานตอนนี้ ลองใหม่อีกครั้งภายหลัง',
  busy: 'เครื่องนี้กำลังคุยกับผู้ช่วยอยู่แล้ว',
  mic: 'แอปไม่ได้รับอนุญาตให้ใช้ไมโครโฟน',
  connect: 'เชื่อมต่อผู้ช่วยไม่ได้ ตรวจสอบอินเทอร์เน็ตและเซิร์ฟเวอร์',
}

export interface VoiceCallbacks {
  status(s: VoiceStatus): void
  bubbles(list: Bubble[]): void
  error(code: keyof typeof ERROR_TEXT): void
}

// Captures raw mic samples off the audio thread. Inline so Vite needs no extra file.
// [TH] ดึงตัวอย่างเสียงไมค์ออกจากเธรดเสียง เขียนไว้ในไฟล์นี้เลยจะได้ไม่ต้องมีไฟล์แยก
const TAP_WORKLET = `
class Tap extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0] && inputs[0][0]
    if (ch) this.port.postMessage(ch.slice(0))
    return true
  }
}
registerProcessor('pcm-tap', Tap)
`

/** One conversation. Call start() from a tap: browsers only allow audio after a gesture. */
export class VoiceSession {
  private ws?: WebSocket
  private stream?: MediaStream
  private micCtx?: AudioContext
  private playCtx?: AudioContext
  private sources = new Set<AudioBufferSourceNode>()
  private playEnd = 0 // playCtx time when the queued reply finishes
  private pending: number[] = []
  private lastActivity = 0
  private timer?: ReturnType<typeof setInterval>
  private list: Bubble[] = []
  private ready = false
  private closed = false

  constructor(
    private url: string,
    private cb: VoiceCallbacks,
  ) {}

  async start(): Promise<void> {
    if (this.closed) return
    this.cb.status('connecting')
    let stream: MediaStream
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
      })
    } catch {
      this.fail('mic')
      return
    }
    if (this.closed) {
      stream.getTracks().forEach((track) => track.stop())
      return
    }
    this.stream = stream

    try {
      // A 16 kHz context makes the browser resample the mic for us.
      // [TH] ใช้ AudioContext 16 kHz ให้เบราว์เซอร์แปลงอัตราสุ่มของไมค์ให้เอง
      this.micCtx = new AudioContext({ sampleRate: MIC_RATE })
      this.playCtx = new AudioContext({ sampleRate: PLAY_RATE })
      const blobUrl = URL.createObjectURL(new Blob([TAP_WORKLET], { type: 'text/javascript' }))
      try {
        await this.micCtx.audioWorklet.addModule(blobUrl)
      } finally {
        URL.revokeObjectURL(blobUrl)
      }
      if (this.closed) return

      const tap = new AudioWorkletNode(this.micCtx, 'pcm-tap')
      tap.port.onmessage = (e: MessageEvent<Float32Array>) => this.onMic(e.data)
      this.micCtx.createMediaStreamSource(stream).connect(tap)

      this.ws = new WebSocket(this.url)
      this.ws.binaryType = 'arraybuffer'
      this.ws.onmessage = (e) => this.onMessage(e.data)
      this.ws.onclose = () => {
        if (!this.ready) this.fail('connect')
        else this.stop()
      }
    } catch {
      this.fail('connect')
    }
  }

  /** End the conversation and free the mic. Safe to call twice. */
  stop(): void {
    if (this.closed) return
    this.closed = true
    clearInterval(this.timer)
    if (this.ws) {
      if (this.ws.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify({ type: 'end' }))
      this.ws.close()
    }
    this.stream?.getTracks().forEach((t) => t.stop())
    void this.micCtx?.close()
    void this.playCtx?.close()
    this.cb.status('closed')
  }

  private fail(code: keyof typeof ERROR_TEXT): void {
    if (this.closed) return
    this.cb.error(code)
    this.stop()
  }

  private playing(): boolean {
    return !!this.playCtx && this.playCtx.currentTime < this.playEnd + ECHO_TAIL_SEC
  }

  private onMic(samples: Float32Array): void {
    if (!this.ready || this.closed) return
    // Half-duplex: while the reply plays, the mic would mostly hear the speaker.
    // [TH] ฟังทีละฝั่ง ระหว่างเล่นเสียงตอบ ไมค์จะได้ยินแต่เสียงลำโพง จึงไม่ส่ง
    if (this.playing()) {
      this.pending = []
      return
    }
    let peak = 0
    for (const s of samples) peak = Math.max(peak, Math.abs(s))
    if (peak > VOICE_LEVEL) this.lastActivity = Date.now()
    for (const s of samples) this.pending.push(s)
    if (this.pending.length >= SEND_SAMPLES) {
      this.ws?.send(floatToPcm16(Float32Array.from(this.pending)))
      this.pending = []
    }
  }

  private onMessage(data: ArrayBuffer | string): void {
    if (this.closed) return
    if (typeof data !== 'string') {
      this.play(data)
      return
    }
    const msg = JSON.parse(data) as { type: string; role?: Bubble['role']; text?: string; code?: string }
    if (msg.type === 'ready') {
      this.ready = true
      this.lastActivity = Date.now()
      this.cb.status('listening')
      this.timer = setInterval(() => this.tick(), 250)
    } else if (msg.type === 'transcript' && msg.role && msg.text) {
      this.list = addTranscript(this.list, msg.role, msg.text)
      this.cb.bubbles(this.list)
    } else if (msg.type === 'interrupted') {
      this.sources.forEach((s) => s.stop())
      this.sources.clear()
      this.playEnd = 0
    } else if (msg.type === 'turn_complete') {
      // Also arrives, without audio, after a tool call: only closes the bubbles.
      // [TH] มาหลังการเรียกเครื่องมือด้วยโดยไม่มีเสียง จึงแค่ปิดฟองข้อความ
      this.list = closeBubbles(this.list)
      this.cb.bubbles(this.list)
    } else if (msg.type === 'error') {
      this.fail(msg.code === 'busy' ? 'busy' : 'ai_unavailable')
    }
  }

  private play(bytes: ArrayBuffer): void {
    const ctx = this.playCtx
    if (!ctx || this.closed) return
    const samples = pcm16ToFloat(bytes)
    if (!samples.length) return
    const buf = ctx.createBuffer(1, samples.length, PLAY_RATE)
    buf.copyToChannel(samples as Float32Array<ArrayBuffer>, 0)
    const src = ctx.createBufferSource()
    src.buffer = buf
    src.connect(ctx.destination)
    // Frames queue back to back; a small lead absorbs network jitter.
    // [TH] เฟรมต่อคิวกันไม่มีช่องว่าง เผื่อเวลานำเล็กน้อยกันเครือข่ายกระตุก
    const at = Math.max(ctx.currentTime + 0.08, this.playEnd)
    src.start(at)
    this.playEnd = at + buf.duration
    this.sources.add(src)
    src.onended = () => this.sources.delete(src)
    this.cb.status('speaking')
  }

  private tick(): void {
    if (this.playing()) {
      this.lastActivity = Date.now()
      return
    }
    this.cb.status('listening')
    if (Date.now() - this.lastActivity > SILENCE_CLOSE_MS) this.stop()
  }
}

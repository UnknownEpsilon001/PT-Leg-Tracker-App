import { afterEach, describe, expect, it, vi } from 'vitest'
import { addTranscript, closeBubbles, floatToPcm16, pcm16ToFloat, voiceUrl, VoiceSession } from './voice'

describe('voiceUrl', () => {
  it('turns the server URL into a WebSocket URL for the device', () => {
    expect(voiceUrl('https://srv.example.net/', 'KNEE-01')).toBe(
      'wss://srv.example.net/api/voice?deviceId=KNEE-01',
    )
    expect(voiceUrl('http://192.168.1.5:8000', ' D 1 ')).toBe(
      'ws://192.168.1.5:8000/api/voice?deviceId=D%201',
    )
  })

  it('falls back to the default device', () => {
    expect(voiceUrl('http://srv', '')).toBe('ws://srv/api/voice?deviceId=default')
  })

  it('carries the server token in the query, since WebSockets cannot send headers', () => {
    expect(voiceUrl('https://srv', 'D1', ' a+b ')).toBe(
      'wss://srv/api/voice?deviceId=D1&token=a%2Bb',
    )
  })
})

describe('PCM conversion', () => {
  it('clamps and scales floats to 16-bit', () => {
    expect(Array.from(floatToPcm16(new Float32Array([0, 1, -1, 2, -2])))).toEqual([
      0, 32767, -32768, 32767, -32768,
    ])
  })

  it('reads 16-bit little-endian back to floats and ignores an odd trailing byte', () => {
    const bytes = new Uint8Array([0x00, 0x40, 0x00, 0xc0, 0x7f]).buffer
    expect(Array.from(pcm16ToFloat(bytes))).toEqual([0.5, -0.5])
  })
})

describe('addTranscript', () => {
  it('grows the open bubble of the same speaker', () => {
    let list = addTranscript([], 'ai', 'สวัสดี')
    list = addTranscript(list, 'ai', 'ค่ะ')
    expect(list).toEqual([{ role: 'ai', text: 'สวัสดีค่ะ', open: true }])
  })

  it('starts a new bubble when the speaker changes, closing the old one', () => {
    let list = addTranscript([], 'user', 'เหลือกี่รอบ')
    list = addTranscript(list, 'ai', ' อีก 6 รอบค่ะ')
    expect(list).toEqual([
      { role: 'user', text: 'เหลือกี่รอบ', open: false },
      { role: 'ai', text: 'อีก 6 รอบค่ะ', open: true },
    ])
  })

  it('starts a new bubble after the turn closed, even for the same speaker', () => {
    const list = addTranscript(closeBubbles(addTranscript([], 'ai', 'หนึ่ง')), 'ai', 'สอง')
    expect(list.map((b) => b.text)).toEqual(['หนึ่ง', 'สอง'])
  })
})

describe('VoiceSession startup', () => {
  const url = 'wss://example.test/api/voice'

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  function callbacks() {
    return { status: vi.fn(), bubbles: vi.fn(), error: vi.fn() }
  }

  it('releases the mic if permission arrives after the user ends the conversation', async () => {
    const stop = vi.fn()
    type TestStream = { getTracks: () => { stop: typeof stop }[] }
    let grantPermission!: (stream: TestStream) => void
    const permission = new Promise<TestStream>((resolve) => {
      grantPermission = resolve
    })
    const audioContext = vi.fn()
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: () => permission } })
    vi.stubGlobal('AudioContext', audioContext)
    const cb = callbacks()
    const voice = new VoiceSession(url, cb)

    const start = voice.start()
    voice.stop()
    grantPermission({ getTracks: () => [{ stop }] })
    await start

    expect(stop).toHaveBeenCalledOnce()
    expect(audioContext).not.toHaveBeenCalled()
    expect(cb.status.mock.calls).toEqual([['connecting'], ['closed']])
    expect(cb.error).not.toHaveBeenCalled()
  })

  it('frees the mic and both contexts if the worklet cannot load', async () => {
    const stop = vi.fn()
    const close = vi.fn().mockResolvedValue(undefined)
    const socket = vi.fn()
    const revoke = vi.spyOn(URL, 'revokeObjectURL')
    vi.stubGlobal('navigator', {
      mediaDevices: { getUserMedia: async () => ({ getTracks: () => [{ stop }] }) },
    })
    vi.stubGlobal(
      'AudioContext',
      class {
        audioWorklet = { addModule: vi.fn().mockRejectedValue(new Error('worklet unavailable')) }
        close = close
      },
    )
    vi.stubGlobal('WebSocket', socket)
    const cb = callbacks()

    await new VoiceSession(url, cb).start()

    expect(stop).toHaveBeenCalledOnce()
    expect(close).toHaveBeenCalledTimes(2)
    expect(revoke).toHaveBeenCalledOnce()
    expect(socket).not.toHaveBeenCalled()
    expect(cb.error).toHaveBeenCalledWith('connect')
    expect(cb.status).toHaveBeenLastCalledWith('closed')
  })
})

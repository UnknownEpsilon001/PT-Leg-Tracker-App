import { describe, expect, it } from 'vitest'
import { addTranscript, closeBubbles, floatToPcm16, pcm16ToFloat, voiceUrl } from './voice'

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

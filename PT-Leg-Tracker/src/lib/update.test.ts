// ทดสอบการเทียบเวอร์ชันและการเรียก API แอดมินของเซิร์ฟเวอร์ (update.ts)
// Tests for version comparison and the server admin calls.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { getServerVersion, isNewer, requestServerUpdate } from './update'

vi.mock('@capacitor/core', () => ({
  Capacitor: { isNativePlatform: () => false },
  CapacitorHttp: {},
}))
vi.mock('@capacitor/app', () => ({ App: {} }))

afterEach(() => vi.unstubAllGlobals())

function stubFetch(status: number, body: unknown) {
  const fn = vi.fn().mockResolvedValue({
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  })
  vi.stubGlobal('fetch', fn)
  return fn
}

describe('isNewer', () => {
  it('compares each part as a number', () => {
    expect(isNewer('1.10.0', '1.9.9')).toBe(true)
    expect(isNewer('1.2.0', '1.2.0')).toBe(false)
    expect(isNewer('1.1.9', '1.2.0')).toBe(false)
    expect(isNewer('v2.0.0', '1.9.9')).toBe(true)
  })

  it('never offers an unparsable version', () => {
    expect(isNewer('', '1.0.0')).toBe(false)
    expect(isNewer('1.2', '1.0.0')).toBe(false)
    expect(isNewer('1.2.0', 'dev')).toBe(false)
  })
})

describe('admin calls', () => {
  it('sends the admin key and asks for main', async () => {
    const fn = stubFetch(202, { ref: 'origin/main' })
    await expect(requestServerUpdate('http://s/', ' k ')).resolves.toBe('origin/main')
    const [url, init] = fn.mock.calls[0]!
    expect(url).toBe('http://s/api/admin/update')
    expect(new Headers(init.headers).get('X-Admin-Key')).toBe('k')
    expect(JSON.parse(init.body)).toEqual({ target: 'main' })
  })

  it('turns refusals into Thai messages', async () => {
    stubFetch(401, { detail: 'admin key required' })
    await expect(getServerVersion('http://s', 'x')).rejects.toThrow('กุญแจแอดมินไม่ถูกต้อง')
    stubFetch(409, { detail: 'a session or voice conversation is running' })
    await expect(requestServerUpdate('http://s', 'x')).rejects.toThrow('เครื่องกำลังใช้งานอยู่')
    stubFetch(503, { detail: 'server was not started by update-server.cmd' })
    await expect(requestServerUpdate('http://s', 'x')).rejects.toThrow('update-server.cmd')
  })

  it('reports an unreachable server', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('network')))
    await expect(getServerVersion('http://s', 'x')).rejects.toThrow('เชื่อมต่อเซิร์ฟเวอร์ไม่ได้')
  })
})

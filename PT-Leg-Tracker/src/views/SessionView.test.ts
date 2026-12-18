import { afterEach, expect, it, vi } from 'vitest'
import type { Ref } from 'vue'
import { DeviceError, getCurrent, queueStart, queueStop } from '@/lib/device'
import SessionView from './SessionView.vue'

vi.mock('vue', async (original) => ({
  ...(await original<typeof import('vue')>()),
  useSSRContext: () => ({ modules: new Set() }),
  onMounted: vi.fn(),
  onUnmounted: vi.fn(),
}))
vi.mock('vue-router', () => ({ useRouter: () => ({}) }))
vi.mock('@/stores/settings', () => ({
  useSettingsStore: () => ({ settings: { serverUrl: 'http://test', deviceCode: 'D1' } }),
}))
vi.mock('@/stores/painlog', () => ({ usePainLogStore: () => ({}) }))
vi.mock('@/stores/profile', () => ({ useProfileStore: () => ({}) }))
vi.mock('@/lib/device', async (original) => ({
  ...(await original<typeof import('@/lib/device')>()),
  queueStart: vi.fn(),
  queueStop: vi.fn(),
  getCurrent: vi.fn(),
}))

function setup() {
  vi.useFakeTimers()
  vi.mocked(getCurrent).mockImplementation(() => new Promise(() => {}))
  const component = SessionView as unknown as {
    setup: (props: object, context: object) => {
      start(): Promise<void>
      cancelStart(): Promise<void>
      stop(): Promise<void>
      phase: Ref<string>
      sessionId: Ref<string | null>
      errorMsg: Ref<string>
      connLost: Ref<boolean>
      stopPending: Ref<boolean>
      elapsedSec: Ref<number | null>
      reps: Ref<number>
    }
  }
  return component.setup({}, { expose: vi.fn() })
}

afterEach(() => {
  vi.useRealTimers()
  vi.resetAllMocks()
})

it('sends STOP immediately while the status lookup is unavailable', async () => {
  const view = setup()
  vi.mocked(queueStop).mockResolvedValueOnce('active')
  const pending = view.stop()
  expect(queueStop).toHaveBeenCalledWith('http://test', 'D1')
  expect(getCurrent).not.toHaveBeenCalled()
  await pending
  expect(view.sessionId.value).toBe('active')
})

it('keeps cancellation available when the network drops', async () => {
  const view = setup()
  await view.start()
  vi.mocked(queueStop).mockRejectedValueOnce(new DeviceError('unreachable'))
  await view.cancelStart()
  expect(view.phase.value).toBe('starting')
  expect(view.errorMsg.value).toContain('ยกเลิก')
})

it('waits for confirmation if cancellation crossed a real start', async () => {
  const view = setup()
  await view.start()
  vi.mocked(queueStop).mockResolvedValueOnce('active')
  await view.cancelStart()
  expect(view.phase.value).toBe('running')
  expect(view.sessionId.value).toBe('active')
})

it('withdraws a delayed START even if its response timed out after cancel', async () => {
  const view = setup()
  let rejectStart!: (reason: Error) => void
  vi.mocked(queueStart).mockReturnValueOnce(new Promise((_, reject) => { rejectStart = reject }))
  const pending = view.start()
  await view.cancelStart()
  rejectStart(new DeviceError('unreachable'))
  await pending
  expect(queueStop).toHaveBeenCalledTimes(2)
})

const active = {
  sessionId: 'first', state: 'running' as const, deviceOnline: true,
  elapsedSec: 17, reps: 2, targetReps: 9,
}

it('keeps STOP available and marks cached running status as offline', async () => {
  const view = setup()
  vi.mocked(getCurrent).mockResolvedValueOnce({ ...active, deviceOnline: false })
  await view.start()
  await vi.advanceTimersByTimeAsync(0)
  expect(view.phase.value).toBe('running')
  expect(view.connLost.value).toBe(true)
  expect(view.errorMsg.value).toContain('ออฟไลน์')
  vi.mocked(getCurrent).mockResolvedValueOnce(active)
  await vi.advanceTimersByTimeAsync(1000)
  expect(view.connLost.value).toBe(false)
  expect(view.errorMsg.value).toBe('')
})

it('never merges a later run into the original patient session', async () => {
  const view = setup()
  vi.mocked(getCurrent).mockResolvedValueOnce(active)
    .mockResolvedValueOnce({ ...active, sessionId: 'other', elapsedSec: 1, reps: 0 })
  await view.start()
  await vi.advanceTimersByTimeAsync(1000)
  expect(view.sessionId.value).toBe('first')
  expect(view.elapsedSec.value).toBe(17)
  expect(view.reps.value).toBe(2)
  expect(view.phase.value).toBe('running')
  expect(view.errorMsg.value).toContain('รอบใหม่')
})

it('does not show completion while a stop is queued and no session row remains', async () => {
  const view = setup()
  const idle = { ...active, state: 'idle' as const, sessionId: null }
  vi.mocked(getCurrent).mockResolvedValueOnce(active)
    .mockResolvedValueOnce({ ...idle, stopPending: true })
    .mockResolvedValueOnce(idle)
  await view.start()
  await vi.advanceTimersByTimeAsync(1000)
  expect(view.phase.value).toBe('running')
  expect(view.stopPending.value).toBe(true)
  await vi.advanceTimersByTimeAsync(1000)
  expect(view.phase.value).toBe('after')
})

it('keeps cancel available if the device fetched START before acknowledging it', async () => {
  const view = setup()
  await view.start()
  const idle = { ...active, state: 'idle' as const, sessionId: null }
  vi.mocked(getCurrent).mockResolvedValueOnce({ ...idle, stopPending: true })
    .mockResolvedValueOnce(idle)
  await view.cancelStart()
  await vi.advanceTimersByTimeAsync(0)
  expect(view.phase.value).toBe('starting')
  expect(view.stopPending.value).toBe(true)
  await vi.advanceTimersByTimeAsync(1000)
  expect(view.phase.value).toBe('before')
  expect(view.stopPending.value).toBe(false)
})

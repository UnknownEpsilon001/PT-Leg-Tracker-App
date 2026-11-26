import { afterEach, describe, expect, it } from 'vitest'
import { setApiToken, withAuth } from './auth'

afterEach(() => setApiToken(''))

describe('withAuth', () => {
  it('leaves requests alone when no token is set', () => {
    const init = { method: 'POST' }
    expect(withAuth(init)).toBe(init)
  })

  it('adds a bearer header and keeps existing headers', () => {
    setApiToken('  abc  ')
    const headers = new Headers(withAuth({ headers: { 'Content-Type': 'application/json' } }).headers)
    expect(headers.get('Authorization')).toBe('Bearer abc')
    expect(headers.get('Content-Type')).toBe('application/json')
  })
})

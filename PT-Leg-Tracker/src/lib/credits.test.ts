import { describe, expect, it } from 'vitest'
import { CREDITS } from './credits'

describe('credits', () => {
  it('lists the team, advisors and approvers once each', () => {
    const names = CREDITS.flatMap((g) => g.people.map((p) => p.name))
    expect(names).toContain('นายคมกฤช เปไธสง')
    expect(names).toContain('นายปภังกร ปาวงค์')
    expect(names).toContain('นายธนุรเวท อายุมั่น')
    expect(new Set(names).size).toBe(names.length)
    expect(names).toHaveLength(12)
  })

  it('has names and roles only, nothing private', () => {
    const text = JSON.stringify(CREDITS)
    expect(text).not.toMatch(/\d{9,}|@|หมู่/)
  })
})

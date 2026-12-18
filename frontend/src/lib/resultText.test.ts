import { describe, it, expect } from 'vitest'
import { describeResult, dislodgedBy, noResultsText, resultBadgeClass, type OrderResultEntry } from './resultText'

function entry(overrides: Partial<OrderResultEntry> = {}): OrderResultEntry {
  return {
    order: { type: 'MOVE', power: 'FRANCE', unit: 'PAR', dest: 'BUR' },
    result: 'OK',
    dislodged: false,
    retreat_options: [],
    power: 'FRANCE',
    order_str: 'A PAR - BUR',
    ...overrides,
  }
}

describe('describeResult', () => {
  it('says an own unit that failed to leave blocked the move', () => {
    const e = entry({ result: 'BOUNCE', power: 'FRANCE', bounced_off: "FRANCE's A BUR", occupant_move_to: 'MUN' })
    expect(describeResult(e)).toBe(
      'Move was blocked: the destination was still occupied by your own A BUR, whose move to MUN failed — the unit stayed in place.'
    )
  })

  it("names another power's unit that failed to leave", () => {
    const e = entry({ result: 'BOUNCE', power: 'FRANCE', bounced_off: "GERMANY's A BUR", occupant_move_to: 'MUN' })
    expect(describeResult(e)).toBe(
      "Move was blocked: the destination was still occupied by GERMANY's A BUR, whose move to MUN failed — the unit stayed in place."
    )
  })

  it('names who a bounced move ran into', () => {
    expect(describeResult(entry({ result: 'BOUNCE', bounced_off: "RUSSIA's A BUR" }))).toBe(
      "Move was blocked (bounced off RUSSIA's A BUR) — the unit stayed in place."
    )
    expect(describeResult(entry({ result: 'BOUNCE', bounced_with: ["RUSSIA's A WAR", "ITALY's A VEN"] }))).toBe(
      "Move was blocked (bounced; RUSSIA's A WAR and ITALY's A VEN also moved there) — the unit stayed in place."
    )
  })

  it('says a move lost to a stronger move rather than standing off', () => {
    expect(describeResult(entry({ result: 'BOUNCE', beaten_by: "TURKEY's A BUL" }))).toBe(
      "Move failed — TURKEY's A BUL moved in with more support; the unit stayed in place."
    )
  })

  it('never leaks a raw enum value for any of the nine engine result codes', () => {
    const codes = [
      'OK', 'BOUNCE', 'CUT', 'VOID', 'NO_CONVOY', 'DISLODGED', 'DISBAND', 'BUILD', 'WAIVE',
    ] as const
    for (const result of codes) {
      const text = describeResult(entry({ result }))
      expect(text).not.toBe(result)
      expect(text.length).toBeGreaterThan(0)
    }
  })

  it('gives the server reason for a void support and a broken convoy (CA4)', () => {
    expect(
      describeResult(
        entry({
          order: { type: 'SUPPORT_MOVE', power: 'AUSTRIA' },
          result: 'VOID',
          reason: 'it would dislodge your own F TRI',
        })
      )
    ).toBe('Had no effect: it would dislodge your own F TRI.')
    expect(describeResult(entry({ result: 'NO_CONVOY', reason: 'F NTH was dislodged' }))).toBe(
      'Convoy failed — F NTH was dislodged, so the move did not happen.'
    )
    expect(describeResult(entry({ result: 'VOID' }))).toBe('Order was invalid and was not carried out.')
  })

  it('describes a blocked move in plain language, not "BOUNCE"', () => {
    expect(describeResult(entry({ result: 'BOUNCE' }))).toMatch(/blocked/i)
  })

  it('describes a cut support', () => {
    expect(
      describeResult(entry({ order: { type: 'SUPPORT_HOLD', power: 'FRANCE' }, result: 'CUT' }))
    ).toMatch(/cut/i)
  })

  it('distinguishes a disbanded retreat from a general disband', () => {
    const retreatDisband = describeResult(
      entry({ order: { type: 'RETREAT', power: 'FRANCE' }, result: 'DISBAND' })
    )
    const adjustmentDisband = describeResult(
      entry({ order: { type: 'DISBAND', power: 'FRANCE' }, result: 'DISBAND' })
    )
    expect(retreatDisband).toBe('The retreat was not legal — the unit was disbanded.')
    expect(adjustmentDisband).toBe('Unit was disbanded.')
  })

  it('tells a bounced retreat from a blocked move', () => {
    expect(
      describeResult(entry({ order: { type: 'RETREAT', power: 'FRANCE' }, result: 'BOUNCE' }))
    ).toBe('Retreat bounced: another unit retreated to the same province, and the unit was disbanded.')
  })

  it('says an unordered retreat-phase unit was disbanded by civil disorder', () => {
    expect(
      describeResult(
        entry({
          order: { type: 'DISBAND', power: 'RUSSIA', unit: 'WAR' },
          result: 'DISBAND',
          civil_disorder: true,
          retreat_options: ['UKR', 'SIL'],
          power: 'RUSSIA',
          order_str: 'D A WAR',
        })
      )
    ).toBe('Disbanded: it had no valid retreat order when the phase was processed.')
  })

  it('says a civil-disorder disband was not ordered', () => {
    expect(
      describeResult(
        entry({
          order: { type: 'DISBAND', power: 'GERMANY', unit: 'MUN' },
          result: 'DISBAND',
          civil_disorder: true,
          power: 'GERMANY',
          order_str: 'D A MUN',
        })
      )
    ).toBe('Disbanded by civil disorder: too few disbands were ordered, so the unit farthest from its home centres was removed.')
  })

  it('keeps an ordered disband as a plain disband', () => {
    for (const civil_disorder of [false, undefined]) {
      expect(
        describeResult(
          entry({ order: { type: 'DISBAND', power: 'GERMANY' }, result: 'DISBAND', civil_disorder })
        )
      ).toBe('Unit was disbanded.')
    }
  })

  it('gives a successful build its own message', () => {
    expect(
      describeResult(entry({ order: { type: 'BUILD', power: 'FRANCE' }, result: 'BUILD' }))
    ).toMatch(/build succeeded/i)
  })
})

describe('resultBadgeClass', () => {
  it('returns a non-empty class string for every known code', () => {
    const codes = [
      'OK', 'BOUNCE', 'CUT', 'VOID', 'NO_CONVOY', 'DISLODGED', 'DISBAND', 'BUILD', 'WAIVE',
    ]
    for (const code of codes) {
      expect(resultBadgeClass(code).length).toBeGreaterThan(0)
    }
  })

  it('falls back gracefully for an unknown code instead of throwing', () => {
    expect(() => resultBadgeClass('SOMETHING_NEW')).not.toThrow()
  })
})

describe('dislodged by', () => {
  const victim = entry({
    order: { type: 'HOLD', power: 'AUSTRIA', unit: 'BUL' },
    result: 'DISLODGED',
    dislodged: true,
    power: 'AUSTRIA',
    order_str: 'A BUL H',
  })
  const attacker = entry({
    order: { type: 'MOVE', power: 'RUSSIA', unit: 'SER', dest: 'BUL' },
    power: 'RUSSIA',
    order_str: 'A SER - BUL',
  })
  it('names the attacker found among the results', () => {
    expect(describeResult(victim, [victim, attacker])).toBe('Unit was dislodged by A SER (RUSSIA).')
    expect(dislodgedBy(victim, [victim, attacker])).toBe(' by A SER (RUSSIA)')
  })
  it('matches a coast destination and ignores a bounced move', () => {
    const coast = entry({ ...attacker, order: { ...attacker.order, dest: 'BUL/SC' } })
    expect(describeResult(victim, [coast])).toBe('Unit was dislodged by A SER (RUSSIA).')
    expect(describeResult(victim, [{ ...attacker, result: 'BOUNCE' }])).toBe('Unit was dislodged.')
  })
  it('is unchanged without the other results', () => {
    expect(describeResult(victim)).toBe('Unit was dislodged.')
  })
})

describe('noResultsText', () => {
  const build = entry({ order: { type: 'BUILD', power: 'FRANCE' }, result: 'BUILD', order_str: 'BUILD A PAR' })
  it('says a power owed nothing in an adjustment phase', () => {
    expect(noResultsText('AUSTRIA', [build])).toBe('AUSTRIA had nothing to build or disband.')
  })
  it('keeps the missed-turn wording for other phases', () => {
    expect(noResultsText('AUSTRIA', [entry()])).toBe('AUSTRIA had no orders recorded for that turn.')
  })
  it('says a power had nothing to retreat in a retreat phase (DP3)', () => {
    const disband = entry({ order: { type: 'DISBAND', power: 'GERMANY' }, result: 'DISBAND', order_str: 'D A BUR' })
    expect(noResultsText('RUSSIA', [disband], true)).toBe('RUSSIA had no units to retreat.')
  })
})

describe('waives (DP3)', () => {
  const waive = entry({ order: { type: 'WAIVE', power: 'RUSSIA' }, result: 'WAIVE', order_str: 'WAIVE' })
  it('tells an unused build from a waive the power ordered', () => {
    expect(describeResult({ ...waive, unordered: true })).toBe('Build was waived: no build was ordered for it.')
    expect(describeResult(waive)).toBe('Build was waived.')
  })
})

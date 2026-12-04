/** What happens to a power's missing orders, by phase, as the engine plays it: a unit with
 * no movement order holds; a dislodged unit with no retreat order is disbanded; in Winter
 * unused builds are waived and unchosen disbands are picked by civil disorder. */
export function unorderedConsequence(phaseType: string, perPower = false): string {
  if (phaseType === 'RETREAT') {
    return perPower
      ? "Any power that hasn't submitted retreat orders will have its dislodged units disbanded."
      : 'Any dislodged unit without a submitted retreat order will be disbanded.'
  }
  if (phaseType === 'ADJUSTMENT') {
    return perPower
      ? "Any power that hasn't submitted adjustments will have its builds waived and its disbands chosen by civil disorder."
      : 'Unused builds are waived, and disbands not chosen are made by civil disorder.'
  }
  return perPower
    ? "Any power that hasn't submitted orders will have its units hold."
    : 'Any unit without a submitted order will hold.'
}

/** What the server's auto-process waits for (`_orders_complete`): every unit in movement,
 * every dislodged unit that can retreat, every owed build/waive or disband in Winter. */
export function autoProcessCondition(phaseType: string): string {
  if (phaseType === 'RETREAT') return 'every dislodged unit that can retreat has an order'
  if (phaseType === 'ADJUSTMENT') return 'every power has chosen its builds or disbands'
  return 'every unit has an order'
}

/** The tail of "FRANCE still has …" for a power that submitted only part of its orders. */
export function incompleteWhat(phaseType: string): string {
  if (phaseType === 'RETREAT') return 'dislodged units without a retreat order'
  if (phaseType === 'ADJUSTMENT') return 'builds or disbands left to choose'
  return 'units without an order'
}

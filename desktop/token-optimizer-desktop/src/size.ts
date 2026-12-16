// What the band's headline says, by its width in text cells. Pure.
import { dashboardStatus } from './actions.ts'
import type { Snapshot } from './contracts.ts'
import type { Run, Sentence } from './ladder.ts'
import { savingsPill } from './marks.ts'

/** The full savings line fits beside the buttons. */
export const WIDE_COLUMNS = 125
/** Room for the big Clawd. */
export const ROOMY_COLUMNS = 80

export type Headline = { kind: 'say' | 'savings'; runs: Run[] }

/** A calm band shows what was saved; anything that needs saying wins over it. */
export function headline(say: Sentence, s: Snapshot, columns: number, showSavings: boolean): Headline {
  const status = dashboardStatus(s.busy, s.note)
  if (status !== null) return { kind: 'say', runs: [{ text: status }] }
  const pill = showSavings && !s.busy && !s.note && !s.handoffPending ? savingsPill(s, say) : null
  if (pill === null) return { kind: 'say', runs: say.runs }
  const long = columns >= WIDE_COLUMNS ? s.savingsHeadline?.display?.long : ''
  return { kind: 'savings', runs: [{ text: long || pill.text }] }
}

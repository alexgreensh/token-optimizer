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
  const room = headlineRoom(columns)
  const long = columns >= WIDE_COLUMNS ? s.savingsHeadline?.display?.long ?? '' : ''
  const forms = [long, pill.text, pill.tiny].filter(f => f !== '')
  const text = forms.find(f => f.length <= room) ?? forms[forms.length - 1] ?? pill.text
  return { kind: 'savings', runs: [{ text }] }
}

// Generous: the headline also ends in an ellipsis, so a low guess costs words, never a cut edge.
export const ROOMY_FIXED_CELLS = 48
export const STACKED_FIXED_CELLS = 14

export function headlineRoom(columns: number | undefined): number {
  if (columns === undefined || !Number.isFinite(columns) || columns <= 0) return Infinity
  const besideHeadline = columns >= ROOMY_COLUMNS ? ROOMY_FIXED_CELLS : STACKED_FIXED_CELLS
  return columns - besideHeadline
}

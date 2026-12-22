// Reading the TOKEN_OPTIMIZER_STATUS_BAR env switches. Pure.
import type { FormatOptions } from './format.ts'

/** Set to 0, false, off or no, a Token Optimizer switch turns its feature off. */
export function switchedOff(value: string | undefined): boolean {
  return /^(0|false|off|no)$/i.test((value ?? '').trim())
}

/** Whether a control-group experiment runs here: a share above 0 and up to 1, or a paired job (docs/holdout.md, holdout.py). */
export function runsTrial(share: string | undefined, job: string | undefined): boolean {
  const text = (share ?? '').trim()
  const value = /^\+?[\d.]+(e[+-]?\d+)?$/i.test(text) ? Number(text) : 0
  return (job ?? '') !== '' || (value > 0 && value <= 1)
}

/** TOKEN_OPTIMIZER_STATUS_BAR_TIME_FORMAT: 24h or 12h force a clock; anything else (or unset) follows the locale. */
export function timeOptions(value: string | undefined): FormatOptions {
  const v = (value ?? '').trim().toLowerCase()
  if (v === '24h' || v === '24') return { hourCycle: 'h23' }
  if (v === '12h' || v === '12') return { hourCycle: 'h12' }
  return {}
}

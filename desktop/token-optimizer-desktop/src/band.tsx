import type { Elements } from 'claude-code'
import { LIGHT, type Palette } from './clawd.ts'
import type { Snapshot } from './contracts.ts'
import { savingsRetryNote, type FormatOptions } from './format.ts'
import { ICON_ALT, iconSvg, type IconName } from './icons.ts'
import { QUALITY_FLOOR, sentence, type ActionId, type Run } from './ladder.ts'
import { cards, marks, row, type Card, type Mark, type MarkTone } from './marks.ts'
import { headline, ROOMY_COLUMNS, type Headline } from './size.ts'

export type Desktop = Elements['desktop']
type Tones = { good: string; caution: string; bad: string; cold: string; ink: string; track: string; card: string; line: string }

/** The design page's tone colours (light; each picture follows dark mode itself, see DARK_STYLE). */
export function tonesFor(p: Palette): Tones {
  return { good: '#2f9e55', caution: '#c98a1b', bad: p.bad, cold: p.cold, ink: p.ink, track: '#d9d6cd', card: p.card, line: '#e2dfd6' }
}

// ---- drawing ----

const ring = (p: number, color: string, track: string, cold: boolean): string => {
  const c = 2 * Math.PI * 7
  const bg = cold ? `stroke="${color}" stroke-dasharray="2.2 2.2"` : `class="t" stroke="${track}"`
  return (
    `<circle cx="10" cy="10" r="7" fill="none" stroke-width="3.2" ${bg}/>` +
    (p > 0 ? `<circle cx="10" cy="10" r="7" fill="none" stroke-width="3.2" stroke="${color}" stroke-linecap="round" stroke-dasharray="${((c * p) / 100).toFixed(1)} ${c.toFixed(1)}" transform="rotate(-90 10 10)"/>` : '')
  )
}

/**
 * The desktop gives the band no light/dark signal (the config's theme is the
 * terminal's), so the marks and icons follow the app's own appearance through their
 * colour-scheme query; the drawn colours are the light ones, the fallback.
 * Classes: k = ink stroke, kf = ink fill, t = track stroke, tf = track fill.
 */
const DARK_STYLE = '<style>@media (prefers-color-scheme: dark){.k{stroke:#f3f1ea}.kf{fill:#f3f1ea}.t{stroke:#4b4a46}.tf{fill:#4b4a46}}</style>'

function themed(svg: string, rootClass?: string): string {
  const open = svg.indexOf('>') + 1
  const head = rootClass ? svg.slice(0, open - 1).replace('<svg ', `<svg class="${rootClass}" `) + '>' : svg.slice(0, open)
  return head + DARK_STYLE + svg.slice(open)
}

const esc = (v: string): string => v.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;')

/** A mark's ring or grade badge, as the artifact draws it: the colour lives here, the text stays ink. */
function markSvg(mark: Mark, t: Tones): string {
  const color = toneColor(mark.tone, t)
  const right =
    mark.badge !== undefined
      ? `<rect x="1" y="1" width="18" height="18" rx="5"${mark.tone === 'none' ? ' class="tf"' : ''} fill="${mark.tone === 'none' ? t.track : color}"/>` +
        `<text x="10" y="14" text-anchor="middle" font-family="system-ui, sans-serif" font-size="11.5" font-weight="700" fill="${t.card}">${esc(mark.badge)}</text>`
      : ring(mark.ringPercent ?? 0, color, t.track, mark.tone === 'cold')
  return themed(`<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 20 20" role="img" aria-label="${esc(mark.alt)}"><title>${esc(mark.alt)}</title>${right}</svg>`)
}

function toneColor(tone: MarkTone, t: Tones): string {
  return tone === 'none' ? t.track : t[tone]
}

/** `inCard`: a loss keeps its bold but takes the card's own text colour, since the app paints the card's fill. */
function runsOf(D: Desktop, runs: Run[], t: Tones, inCard = false) {
  const { Text } = D
  return runs.map(r => (r.lose ? <Text bold color={inCard ? undefined : t.bad}>{r.text}</Text> : r.strong ? <Text bold>{r.text}</Text> : r.text))
}

/** One icon size everywhere, so the headline's words start where the gauges' numbers do. */
const ICON_PX = 20

function icon(D: Desktop, name: IconName, color: string, alt?: string) {
  const { Svg } = D
  const label = alt ?? ICON_ALT[name]
  const svg = iconSvg(name, color, { alt: label })
  return <Svg source={color === LIGHT.ink ? themed(svg, 'k') : svg} alt={label} width={ICON_PX} height={ICON_PX} />
}

export type Model = {
  snap: Snapshot
  tones: Tones
  sheetOpen: boolean
  /** The mark whose explanation is showing. */
  openMark?: Mark['id'] | null
  /** The marks' explanations; off, the marks are plain and do nothing. */
  hoverCards?: boolean
  /** The savings headline and the row's full savings line; TOKEN_OPTIMIZER_STATUS_BAR_SAVINGS=0 hides it. */
  showSavingsChip?: boolean
  savingsReason: string | null
  keepwarmNote: string | null
  savingsComputedAt: number | null
  savingsRefreshFailed: boolean
  /** Keep warm can run now (the one guard): only then does the row offer it. */
  canWarm: boolean
  /** Clawd's pictures, bottom first: the previous pose stays beneath a new one while it fades in. */
  clawd: ClawdLayer[]
  /** The band's width in text cells. */
  columns: number
}

export type ClawdLayer = { key: string; source: string; alt: string }
export type Handlers = { act: (id: ActionId) => void; dashboard: () => void; details: () => void; explain: (id: Mark['id']) => void }

/** The five marks. Pressing one opens its explanation under them; no hover, so none can overlap. */
function markRow(D: Desktop, m: Model, markList: Mark[], on: Handlers) {
  const { Box, Text, Svg, Button } = D
  return (
    <Box flexDirection="row" flexWrap="wrap" alignItems="center" columnGap={3} rowGap={1}>
      {markList.map(mark => {
        const open = m.openMark === mark.id
        // Always labelled: without the word, nobody knows which number is which.
        const words = [<Text bold>{mark.value}</Text>, ' ', <Text underline={open}>{mark.label}</Text>]
        return (
          <Box key={`mark-${mark.id}`} flexDirection="row" alignItems="center" columnGap={1} flexShrink={0}>
            <Svg source={markSvg(mark, m.tones)} alt={mark.alt} width={ICON_PX} height={ICON_PX} />
            {/* A button holds text only, so the ring stays outside it. */}
            {m.hoverCards === false ? (
              <Text>{words}</Text>
            ) : (
              <Button key={`explain-${mark.id}`} plain onPress={() => on.explain(mark.id)}>{words}</Button>
            )}
          </Box>
        )
      })}
    </Box>
  )
}

/** One explanation per mark, only the pressed one shown, on the band's own left edge. */
function panel(D: Desktop, card: Card, open: boolean, t: Tones, on: Handlers) {
  const { Box, Text, Button } = D
  return (
    <Box key={`panel-${card.id}`} flexDirection="column" display={open ? 'flex' : 'none'}>
      <Text bold>{card.title}</Text>
      <Text wrap="wrap">{runsOf(D, card.means, t, true)}</Text>
      {card.todo.length > 0 ? <Text wrap="wrap">{runsOf(D, card.todo, t, true)}</Text> : ''}
      {card.actions.length > 0 ? (
        <Box flexDirection="row" columnGap={1} marginTop={1}>
          {card.actions.map(a => (
            <Button key={`card-${card.id}-${a.id}`} label={a.label} onPress={() => on.act(a.id)} />
          ))}
        </Box>
      ) : (
        ''
      )}
    </Box>
  )
}

/** The unfolded row: the facts, what the headline had no room for, and the quality actions when it sags. */
function detailRow(D: Desktop, m: Model, head: Headline, on: Handlers, timeOpts: FormatOptions) {
  const { Box, Text, Button } = D
  const { snap, tones: t } = m
  const say = sentence(snap, timeOpts)
  const cardList = cards(snap, timeOpts)
  const detail = row(snap)
  const display = m.showSavingsChip === false ? null : snap.savingsHeadline?.display
  const long = display ? display.long || display.short : ''
  // Not twice: a wide headline already spells it out.
  const savingsLine = head.kind === 'savings' && head.runs[0]?.text === long ? '' : long
  const q = snap.quality
  const sagging = q !== null && (q.score < QUALITY_FLOOR || q.recoveryStatus === 'needs_attention')
  const rowActions = (sagging ? cardList.find(c => c.id === 'quality')?.actions ?? [] : [])
    .filter(a => a.id !== say.action?.id && !(a.id === 'clean' && say.action?.id === 'clean-first'))

  const retry = savingsRetryNote(m.savingsRefreshFailed, m.savingsComputedAt, snap.now)
  const savingsNote =
    detail.savings.state === 'unavailable' || (snap.savingsLoading && !snap.savings) ? (
      <Box flexDirection="row" alignItems="center" columnGap={1}>
        {icon(D, 'saved', t.ink)}
        <Text>{m.savingsReason ?? (snap.savingsLoading ? 'Still counting savings.' : detail.savings.reason) ?? 'Savings appear once Token Optimizer has measured some.'}</Text>
      </Box>
    ) : retry ? <Text>{retry}</Text> : ''

  return (
    <Box key="row" flexDirection="column" rowGap={1}>
      <Box flexDirection="row" flexWrap="wrap" alignItems="center" columnGap={2} rowGap={1}>
        {detail.facts.map(f => (
          <Box flexDirection="row" alignItems="center" columnGap={1}>
            {icon(D, f.icon, t.ink)}
            <Text>{runsOf(D, f.runs, t)}</Text>
          </Box>
        ))}
        {rowActions.map(a => (
          <Button key={`row-${a.id}`} label={a.label} onPress={() => on.act(a.id)} />
        ))}
      </Box>
      {/* Plain text, not a button: it lines up with the facts, and Dashboard is already above. */}
      {savingsLine === '' ? '' : <Text wrap="wrap">{savingsLine}</Text>}
      {savingsNote}
      {m.keepwarmNote ? <Text>{m.keepwarmNote}</Text> : ''}
    </Box>
  )
}

/**
 * Three columns, centred on each other: Clawd, the words (headline over marks), the buttons.
 * The unfolded row sits under the words, on their left edge. Narrow, the buttons go under the marks.
 */
export function drawBand(D: Desktop, m: Model, on: Handlers, timeOpts: FormatOptions) {
  const { Box, Text, Button, Svg } = D
  const { snap, tones: t } = m
  const say = sentence(snap, timeOpts)
  const head = headline(say, snap, m.columns, m.showSavingsChip !== false)
  const cardList = m.hoverCards === false ? [] : cards(snap, timeOpts)
  const roomy = m.columns >= ROOMY_COLUMNS
  // Offered here, not only in the hover card: a card can open where it cannot be reached.
  const warm = m.canWarm && !snap.busy && say.action?.id !== 'warm' && (snap.cache.state === 'warm' || snap.cache.state === 'warning')
  return (
    <Box key="band" flexDirection="row" alignItems="center" columnGap={2} paddingX={1}>
      {/* Box sizes count text cells on desktop, so the bottom picture sizes the stack and the new one sits over it.
          No hover on this Box: the desktop rebuilds a hover box's pictures on every redraw (Clawd blanked once a second). */}
      <Box position="relative" flexShrink={0}>
        {m.clawd.map((c, i) => (
          <Box key={c.key} {...(i === 0 ? {} : { position: 'absolute' as const, top: 0, left: 0 })}>
            {/* Not isInteractive: the desktop reloads an interactive picture on every redraw (a blank frame); a plain one keeps its animation. */}
            <Svg source={c.source} alt={c.alt} width={roomy ? 72 : 48} height={roomy ? 57 : 38} />
          </Box>
        ))}
      </Box>
      {/* minWidth 0 down the words: otherwise their widest line sets the band's width and the right edge is cut off (beta report, 2026-12-17). */}
      <Box key="words" flexDirection="column" flexGrow={1} flexShrink={1} minWidth={0} rowGap={1}>
        <Box flexDirection={roomy ? 'row' : 'column'} alignItems={roomy ? 'center' : 'flex-start'} justifyContent="space-between" columnGap={3} rowGap={1} minWidth={0}>
          <Box flexDirection="column" flexShrink={1} minWidth={0} rowGap={1}>
            <Box flexDirection="row" alignItems="center" columnGap={1} minWidth={0}>
              {head.kind === 'savings' ? icon(D, 'saved', t.ink) : icon(D, say.icon, toneColor(say.tone, t))}
              <Box flexShrink={1} minWidth={0}>
                {/* Savings stay one line; a warning wraps so its reason is never lost. */}
                <Text wrap={head.kind === 'savings' ? 'truncate-end' : 'wrap'}>{runsOf(D, head.runs, t)}</Text>
              </Box>
            </Box>
            {markRow(D, m, marks(snap, timeOpts), on)}
          </Box>
          <Box key="buttons" flexDirection="row" flexWrap="wrap" alignItems="center" columnGap={1} rowGap={1} flexShrink={0}>
            {say.action ? <Button key="action" variant="primary" label={say.action.label} onPress={() => on.act(say.action!.id)} /> : ''}
            {warm ? <Button key="row-warm" label="Keep warm" onPress={() => on.act('warm')} /> : ''}
            <Button key="dashboard" plain label="Dashboard ↗" onPress={() => on.dashboard()} />
            {/* A native button, not a bare glyph: its frame says "press me". */}
            <Button key="details" label={m.sheetOpen ? '▴' : '▾'} onPress={() => on.details()} />
          </Box>
        </Box>
        {cardList.map(c => panel(D, c, c.id === m.openMark, t, on))}
        {/* A mark that has since gone (a limit renewed) holds no panel, so it must not hide the row either. */}
        {m.sheetOpen && !cardList.some(c => c.id === m.openMark) ? detailRow(D, m, head, on, timeOpts) : ''}
      </Box>
    </Box>
  )
}

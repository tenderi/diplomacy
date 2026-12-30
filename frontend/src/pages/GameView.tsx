import { TAP_CHECKBOX, TAP_LINK, TAP_ROW } from '@/lib/touch'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useParams, Link } from 'react-router'
import { toast } from 'sonner'
import { apiJson, apiFetch, ApiError } from '@/api/client'
import {
  provinceLabel,
  provinceNamesFromResponse,
  type ProvinceInfo,
  type ProvinceNames,
} from '@/lib/provinceNames'
import { NicknameForm } from '@/components/NicknameForm'
import { useAuth } from '@/contexts/AuthContext'
import { Button } from '@/components/ui/button'
import MapViewer, { MapLightbox, isPhoneWidth } from '@/components/MapViewer'
import { TelegramGroupCard } from '@/components/TelegramGroupCard'
import { PrivateGameGate } from '@/components/PrivateGameGate'
import { Textarea } from '@/components/ui/textarea'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Label } from '@/components/ui/label'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from '@/components/ui/alert-dialog'
import { cn } from '@/lib/utils'
import { formatDeadline } from '@/lib/deadline'
import { autoProcessCondition, incompleteWhat, unorderedConsequence } from '@/lib/phaseWording'
import { DeadlineCard, type DeadlineProposal } from '@/components/DeadlineCard'
import {
  formatMessageTime,
  readSeenMessageId,
  unreadMessageIds,
  writeSeenMessageId,
} from '@/lib/messageMeta'
import {
  type GroupedByType,
  groupLegalOrdersByType,
  extractUnitFromOrderString,
} from '@/lib/orderParsing'
import { type OrderResultEntry, noResultsText } from '@/lib/resultText'
import PreviousTurns from '@/components/PreviousTurns'
import {
  POWERS,
  PHASE_BADGE_CLASS,
  PHASE_LABEL,
  type DislodgedOut,
  type LegalOrdersView,
  type NewUnit,
  type PhaseType,
  type UnitOut,
  BuildOrdersSection,
  ResultList,
  UnitOrdersSection,
  toUnitOut,
  unitKey,
} from '@/components/OrderEntry'
import { OrderNotes } from '@/components/OrderNotes'

/** A seat from GET /games/{id}/players. An anonymous game sends `seated` but no `user_id` or name. */
type Player = { power: string; user_id: number | null; is_active: boolean; nickname?: string | null; seated?: boolean; out?: boolean; eliminated?: boolean }
/**
 * The GameState-native view returned by GET /games/{id}/state (see GameService.view).
 * `phase` is a code like "S1901M"; `phase_type` drives the order UI.
 */
type GameState = {
  game_id: string
  map_name: string
  phase: string
  year: number
  season: string
  phase_type: PhaseType
  status: 'ACTIVE' | 'COMPLETED'
  units: NewUnit[]
  units_by_power: Record<string, NewUnit[]>
  ownership: Record<string, string>
  supply_centers: Record<string, string>
  dislodged: DislodgedOut[]
  contested: string[]
  players: Record<string, { user_id: number | null; is_active: boolean }>
  /** Powers played by civil disorder (W9): never joinable, never waited on. */
  dummy_powers?: string[]
  /** W8: joining needs the game's password (the creator is exempt). */
  private?: boolean
  /** Players are known only by their power: no API read says who holds a seat. */
  anonymous?: boolean
  /** Joiners don't choose a power: the server deals each an open one. */
  random_powers?: boolean
  /** The user who created the game -- the only one who may end a turn early. */
  created_by_user_id?: number | null
  /** Set once COMPLETED: one power (a solo win), several (a draw), or empty (nobody left). */
  winners?: string[] | null
}
type Message = {
  id?: number
  sender_user_id?: number | null
  /** The sender's power; `sender_name` only in a public game. */
  sender_power?: string | null
  sender_name?: string | null
  recipient_power?: string
  text?: string
  is_broadcast?: boolean
  /** A rumour: a broadcast sent anonymously. The sender is hidden from everyone but
   *  the sender, who still gets their own `sender_power`. */
  anonymous?: boolean
  /** Naive UTC ISO time the message was written. */
  timestamp?: string
  /** The phase it was written in (null for messages that predate the column). */
  phase_code?: string | null
}
/**
 * GET /games/{id}/draw_vote_status response (see GameService.get_draw_votes).
 * `required` is every surviving power that still has a unit; `votes` is who among
 * them has voted yes so far. A draw is not the same as a concede -- a concede
 * removes one power's units but leaves the rest playing on, while a draw (reached
 * when `votes` covers all of `required`) ends the game immediately.
 */
type DrawVoteStatus = {
  phase: string
  game_status: string
  required: string[]
  votes: string[]
  missing: string[]
  quorum_reached: boolean
}
/**
 * GET /games/{id}/orders_status response (see GameService.orders_status). Every
 * active power is in exactly one of `submitted` (has an order stored) and `missing`;
 * a power with nothing to order this phase is in `nothing_to_do` instead.
 */
type OrdersStatus = {
  phase: string
  active_powers: string[]
  submitted: string[]
  missing: string[]
  /** Adjustment phase only: what each active power owes, e.g. `{ RUSSIA: { build: 1 } }`. */
  owed?: Record<string, { build?: number; disband?: number }>
  /** Powers in `submitted` that have not yet ordered every unit that must act (W10 waits for them). */
  incomplete?: string[]
  /** Powers still in the game with no order due this phase (e.g. nothing to retreat). */
  nothing_to_do?: string[]
  /** W10: powers that asked the table to wait before auto-processing. */
  waiting?: string[]
  /** W10: the turn runs by itself once nothing is missing and nobody waits. */
  auto_process?: boolean
}
/** One entry of `POST /games/set_orders`' per-order `results`. */
type SetOrderResult = { order: string; success: boolean; error: string | null; replaced?: string[]; note?: string | null }

/**
 * GET /games/{id}/last_resolution response (see GameService.last_resolution_view).
 * `{"results": []}` before any turn has been processed -- not an error, just nothing to show.
 */
type LastResolution = {
  results: OrderResultEntry[]
  /** Present when `results` are a retreat phase's: the movement phase's results before it. */
  movement?: { results: OrderResultEntry[] }
  /** Present when supply centres changed hands that turn (a Fall's): per power, what it gained and lost. */
  centres?: Record<string, { gained: string[]; lost: string[]; count: number }>
  /** Seated powers that sent no orders for this turn; `phase_type` is the resolved phase's (M, R or A). */
  unordered?: { phase_type: 'M' | 'R' | 'A'; powers: string[] }
}

const joinNames = (names: string[]) =>
  names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`

/** "AUSTRIA and ENGLAND had no orders, so their units held." (what the engine does by default). */
function unorderedText(u: NonNullable<LastResolution['unordered']>): string {
  const who = joinNames(u.powers)
  const its = u.powers.length === 1 ? 'its' : 'their'
  if (u.phase_type === 'R') return `${who} had no retreat orders, so ${its} dislodged units were disbanded.`
  if (u.phase_type === 'A') return `${who} had no adjustment orders, so ${its} builds were waived and any surplus units disbanded.`
  return `${who} had no orders, so ${its} units held.`
}
/** Which overlay the board image shows: the plain board, currently pending orders, or the
 * last processed turn's adjudicated results (arrows coloured by outcome). */
type MapMode = 'board' | 'orders' | 'resolution'
/** Single source for the mode-switch button labels and the viewer's accessible name, so the
 * dialog announces the same words the player clicked. */
const MAP_MODE_LABELS: Record<MapMode, string> = {
  board: 'Board',
  orders: 'My pending orders',
  resolution: 'Last resolution',
}
/** The part of `GET /games/{id}/deadline` the page shows. */
type DeadlineInfo = {
  deadline: string | null
  schedule?: { description: string } | null
  pending_proposal?: DeadlineProposal | null
}

/** A 409 StaleGameError carries a raw backend string (see game_repo.py) not meant for
 * display; translate it and any other action error into something a player can act on. */
function describeActionError(e: unknown, fallback: string): string {
  // The table is not full yet: the server's message names the open powers, and the
  // stale-write text below would misdescribe it. Likewise orders composed for a phase
  // that has since been processed (`phase_moved`): the server names both phases.
  if (e instanceof ApiError && (e.code === 'seats_unfilled' || e.code === 'phase_moved')) return e.message
  if (e instanceof ApiError && e.status === 409) {
    return 'Someone else updated this game a moment ago. The latest state has been reloaded — please check before trying again.'
  }
  return e instanceof Error ? e.message : fallback
}

const titleCase = (power: string) => power.charAt(0) + power.slice(1).toLowerCase()

/** "lost Trieste (TRI) to Italy" / "gained Denmark (DEN) from Germany": one line per changed centre. */
function centreLines(
  power: string,
  centres: NonNullable<LastResolution['centres']>,
  names: ProvinceNames,
): string[] {
  const label = (p: string) => (names[p] ? `${names[p]} (${p})` : p)
  const change = centres[power]
  if (!change) return []
  const takers = (p: string) => Object.keys(centres).filter((o) => o !== power && centres[o].gained.includes(p))
  const losers = (p: string) => Object.keys(centres).filter((o) => o !== power && centres[o].lost.includes(p))
  const lines = change.lost.map((p) => {
    const to = takers(p)
    return `lost ${label(p)}${to.length ? ` to ${titleCase(to[0])}` : ''}`
  })
  const gained = change.gained.map((p) => {
    const from = losers(p)
    return `gained ${label(p)}${from.length ? ` from ${titleCase(from[0])}` : ''}`
  })
  return [...gained, ...lines]
}

/**
 * "What happened to my orders" -- the question a turn-based game player actually has
 * after a phase resolves. Leads with the viewer's own power (the primary question);
 * every other power's results are available but secondary, tucked behind a disclosure
 * so the panel doesn't drown the player in six other powers' business by default.
 *
 * Renders nothing at all -- not even a header -- when there's nothing to show yet (a
 * fresh game before any turn has processed returns `{"results": []}`, not an error).
 * An empty scary panel is worse than no panel.
 */
function ResultsSection({
  resolution,
  myPower,
  provinceNames = {},
  phaseType,
}: {
  resolution: LastResolution | null
  myPower: string | null
  provinceNames?: ProvinceNames
  phaseType?: PhaseType
}) {
  if (!resolution || resolution.results.length === 0) return null

  // Why a power owes a build or a disband: which centres changed hands. The viewer's own
  // power first (prominent), then a compact line per other power.
  const centres = resolution.centres ?? {}
  const myCentreLines = myPower ? centreLines(myPower, centres, provinceNames) : []
  const otherCentres = Object.keys(centres)
    .filter((p) => p !== myPower)
    .sort()
    .map((p) => ({ power: p, lines: centreLines(p, centres, provinceNames) }))

  // After a retreat phase the movement phase's results come first: they say why a power
  // has builds or disbands. The retreats follow for every viewer, so a power that had
  // none still sees that a retreat phase ran (DP3).
  const movement = resolution.movement?.results.length ? resolution.movement : null
  // The movement block of a post-retreat page is history: its dislodged units have
  // already retreated (or not), so it must not say they "must retreat next phase".
  const blocks: {
    title: string | null
    results: OrderResultEntry[]
    retreatPending: boolean
    afterwards?: OrderResultEntry[]
  }[] = movement
    ? [
        { title: 'Movement', results: movement.results, retreatPending: false, afterwards: resolution.results },
        { title: 'Retreats', results: resolution.results, retreatPending: true },
      ]
    : [{ title: null, results: resolution.results, retreatPending: true }]

  return (
    <section className="mb-6">
      <h2 className="text-lg font-medium mb-2">What happened last turn</h2>
      {resolution.unordered && resolution.unordered.powers.length > 0 && (
        <p className="mb-3 text-sm text-muted-foreground" data-testid="unordered-note">
          {unorderedText(resolution.unordered)}
        </p>
      )}
      {Object.keys(centres).length > 0 && (
        <div className="mb-3 text-sm" data-testid="centre-changes">
          {myCentreLines.length > 0 && (
            <p className="font-medium">Centres this year: {myCentreLines.join(', ')}</p>
          )}
          {otherCentres.length > 0 && (
            <p className="text-muted-foreground">
              {myCentreLines.length > 0 ? 'Others: ' : 'Centres this year: '}
              {otherCentres.map((o) => `${titleCase(o.power)} ${o.lines.join(', ')}`).join('; ')}
            </p>
          )}
        </div>
      )}
      {blocks.map(({ title, results, retreatPending, afterwards }, index) => {
        const mine = myPower ? results.filter((r) => r.power === myPower) : []
        const others = results
          .filter((r) => r.power !== myPower)
          .sort((a, b) => a.power.localeCompare(b.power) || a.order_str.localeCompare(b.order_str))
        return (
          <div key={title ?? 'last'} className="mb-3">
            {title && <h3 className="text-sm font-medium mb-1">{title}</h3>}
            {myPower ? (
              mine.length > 0 ? (
                <ResultList entries={mine} allResults={results} provinceNames={provinceNames} retreatPending={retreatPending} inRetreatPhase={retreatPending && phaseType === 'RETREAT'} afterwards={afterwards} />
              ) : title === 'Retreats' ? null : (
                // A retreat phase the viewer took no part in needs no sentence of its own:
                // the others' retreats below already say that one ran.
                <p className="text-sm text-muted-foreground mb-2">
                  {noResultsText(myPower, results)}
                </p>
              )
            ) : index === 0 ? (
              // Said once per section, not under every phase heading.
              <p className="text-sm text-muted-foreground mb-2">
                Join a power to see how its orders resolved.
              </p>
            ) : null}
            {others.length > 0 && (
              <details className="mt-3">
                <summary className="cursor-pointer py-3 text-sm font-medium text-muted-foreground sm:py-0">
                  Other powers&apos; results ({others.length})
                </summary>
                <div className="mt-2">
                  <ResultList entries={others} allResults={results} showPower provinceNames={provinceNames} retreatPending={retreatPending} inRetreatPhase={retreatPending && phaseType === 'RETREAT'} afterwards={afterwards} />
                </div>
              </details>
            )}
          </div>
        )
      })}
    </section>
  )
}

/** The longest message, broadcast or rumour the API accepts, in UTF-16 code units
 *  (`MAX_MESSAGE_LENGTH` in `routes/messages.py`). A JS string's `length` and a
 *  textarea's `maxLength` count the same units, so the two limits agree exactly. */
const MAX_MESSAGE_LENGTH = 3500
/** The composer shows how many characters are left once a message is this long. */
const MESSAGE_COUNTER_FROM = MAX_MESSAGE_LENGTH - 500

/** Who sent a message: the power, and the player's name in a public game. */
function senderLabel(m: Message): string {
  if (m.anonymous) return m.sender_power ? `🕵️ Rumour (you, ${m.sender_power})` : '🕵️ Rumour'
  const power = m.sender_power ?? 'Unknown'
  return m.sender_name ? `${power} (${m.sender_name})` : power
}

/** Background refresh period; GET /games/{id}/state is cached server-side for 30 s. */
const POLL_INTERVAL_MS = 30_000

/** The final supply-centre count per power, most centres first: "France 9 · Germany 5 · ...". */
export function finalCentresLine(ownership: Record<string, string> | undefined): string {
  const counts: Record<string, number> = Object.fromEntries(POWERS.map((p) => [p, 0]))
  for (const owner of Object.values(ownership ?? {})) {
    if (owner in counts) counts[owner] += 1
  }
  return POWERS.map((p) => [p, counts[p]] as const)
    .sort((a, b) => b[1] - a[1])
    .map(([p, n]) => `${p.charAt(0)}${p.slice(1).toLowerCase()} ${n}`)
    .join(' · ')
}

/** The result line for a finished game; wording matches the bot's `game_end_line`. */
export function gameEndLine(winners: string[] | null | undefined): string {
  const names = (winners ?? []).map((w) => w.charAt(0).toUpperCase() + w.slice(1).toLowerCase())
  if (names.length === 0) return 'Game over — no winner'
  if (names.length === 1) return `Game over — ${names[0]} wins`
  return `Game over — draw between ${names.join(', ')}`
}

export default function GameView() {
  const { gameId } = useParams<{ gameId: string }>()
  const { user } = useAuth()
  const [state, setState] = useState<GameState | null>(null)
  const [players, setPlayers] = useState<Player[]>([])
  const [messages, setMessages] = useState<Message[]>([])
  /** The messages section, held in state (a callback ref) so effects re-run when it mounts or
   *  remounts: it only exists once the game has loaded, and unmounts while it reloads. */
  const [messagesEl, setMessagesEl] = useState<HTMLElement | null>(null)
  /** The newest message id the viewer had seen when the page opened (BR5); newer ones are
   *  marked. Re-read when the game changes. */
  const [baseline, setBaseline] = useState(() => ({ gameId, id: readSeenMessageId(gameId) }))
  if (baseline.gameId !== gameId) setBaseline({ gameId, id: readSeenMessageId(gameId) })
  const seenBaseline = baseline.gameId === gameId ? baseline.id : 0
  const [mapUrl, setMapUrl] = useState<string | null>(null)
  /** Which map mode `mapUrl` shows: the pending-orders image arrives later than the mode
   * switch, and until then the old mode's image must not sit under the new title. */
  const [mapUrlMode, setMapUrlMode] = useState<MapMode | null>(null)
  /** The default render of the same map, for the full-screen viewer, when `mapUrl` is the
   * phone variant (larger labels); null when `mapUrl` already is the default render. */
  const [mapFullUrl, setMapFullUrl] = useState<string | null>(null)
  /** Bumped to re-fetch the map images (after joining); also busts the browser's cache. */
  const [mapNonce, setMapNonce] = useState(() => Date.now())
  /** The pending-orders map could not be fetched. */
  const [mapFailed, setMapFailed] = useState(false)
  /** The phone's floating "Map" button opened the full-screen viewer over the Orders block. */
  const [mapPeek, setMapPeek] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  /** The first load's 404: no such game, or a private one the viewer is not in (EU-M3). */
  const [notFound, setNotFound] = useState(false)
  const [joinPower, setJoinPower] = useState('')
  const [joinPassword, setJoinPassword] = useState('')
  const [joining, setJoining] = useState(false)
  /** The join attempt's refusal, shown at the Join form (the page banner is off screen there). */
  const [joinError, setJoinError] = useState('')
  const joinErrorRef = useRef<HTMLParagraphElement>(null)
  useEffect(() => {
    // The form can be off screen on a phone: bring the refusal into view.
    if (!joinError) return
    joinErrorRef.current?.scrollIntoView?.({ block: 'center' })
    joinErrorRef.current?.focus()
  }, [joinError])
  /** One order string per unit (unit id e.g. "A PAR"); used for Movement and Retreat. */
  const [orderByUnit, setOrderByUnit] = useState<Record<string, string>>({})
  /** The orders the server holds for this phase (as loaded / last accepted); null while
   * unknown: before the load, after a failed load, and from a phase change until its load. */
  const [savedOrders, setSavedOrders] = useState<string[] | null>(null)
  /** Build/Adjustment phase: selected build or destroy order per slot. */
  const [buildOrderSlots, setBuildOrderSlots] = useState<string[]>([])
  /** When legal_orders API is unavailable (e.g. game not in memory), fall back to textarea. */
  const [ordersFallbackText, setOrdersFallbackText] = useState('')
  const [useOrdersFallback, setUseOrdersFallback] = useState(false)
  /** Single GET /games/{id}/legal_orders/{power} response for the current phase. */
  const [legalOrders, setLegalOrders] = useState<LegalOrdersView | null>(null)
  const [legalOrdersLoading, setLegalOrdersLoading] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [processing, setProcessing] = useState(false)
  const [messageText, setMessageText] = useState('')
  const [messageRecipient, setMessageRecipient] = useState('')
  const [broadcast, setBroadcast] = useState(false)
  const [anonymousBroadcast, setAnonymousBroadcast] = useState(false)
  const [sendingMsg, setSendingMsg] = useState(false)
  const [drawStatus, setDrawStatus] = useState<DrawVoteStatus | null>(null)
  const [votingDraw, setVotingDraw] = useState(false)
  const [ordersStatus, setOrdersStatus] = useState<OrdersStatus | null>(null)
  const [deadlineIso, setDeadlineIso] = useState<string | null>(null)
  /** The weekly schedule that arms each phase's deadline, e.g. "Mon, Wed, Fri at 16:00 (UTC)". */
  const [scheduleText, setScheduleText] = useState<string | null>(null)
  const [deadlineProposal, setDeadlineProposal] = useState<DeadlineProposal | null>(null)
  const [leaving, setLeaving] = useState(false)
  /** Units with an order type but no target yet (from OrderEntry), for the order helper. */
  const [incompleteUnits, setIncompleteUnits] = useState<string[]>([])
  /** The last processed turn's per-order outcomes (GET .../last_resolution), so "what
   * happened to my orders" survives a reload, not just the inline process_turn response. */
  const [resolution, setResolution] = useState<LastResolution | null>(null)
  /** Which board overlay is showing: plain board, currently pending orders, or the last
   * resolution's outcome-coloured arrows. */
  const [mapMode, setMapMode] = useState<MapMode>('board')
  /** Once the viewer picks a map mode themselves, stop overriding it for the rest of the
   * phase (see the auto-default effect below). */
  const [mapModeTouched, setMapModeTouched] = useState(false)
  /** Ticks every 30s so the deadline countdown doesn't go stale while the tab sits open. */
  const [now, setNow] = useState(() => Date.now())
  /** EM1: on a phone the turn-status card is one line until this is opened. */
  const [statusOpen, setStatusOpen] = useState(false)
  /** Province code -> full name, so the UI can read `Berlin (BER)` instead of `BER` (G2).
   * Static per map, so it is fetched once and never refreshed; `{}` until it arrives, which
   * every consumer renders correctly by falling back to the code. */
  const [provinceNames, setProvinceNames] = useState<ProvinceNames>({})
  /** Static province pixel positions in the served PNG (EM2b-1); {} until loaded. */
  const [provincePositions, setProvincePositions] = useState<Record<string, [number, number]>>({})
  /** The viewer's own power from GET /users/me/games: an anonymous game's player list
   * has no user ids to find it by. */
  const [ownPower, setOwnPower] = useState<string | null>(null)
  /** Whether the viewer created this anonymous game (its public state names no creator). */
  const [ownIsCreator, setOwnIsCreator] = useState(false)

  const load = useCallback(() => {
    if (!gameId) return
    // The full-page spinner is for the first load only; a refresh after a submit or poll
    // keeps the page (and the scroll position) in place.
    setLoading(true)
    setError('')
    setNotFound(false)
    Promise.all([
      apiJson<GameState>(`/games/${gameId}/state`),
      apiJson<Player[]>(`/games/${gameId}/players`),
    ])
      .then(([s, p]) => {
        setState(s)
        setPlayers(Array.isArray(p) ? p : [])
      })
      .catch((e) => {
        if (e instanceof ApiError && e.status === 404) setNotFound(true)
        setError(e instanceof Error ? e.message : 'Failed to load')
      })
      .finally(() => setLoading(false))
  }, [gameId])

  /** Quiet background re-fetch: no spinner, no `error` reset, and state is replaced only
   * when the payload differs, so unsaved order entry is not reset by an unchanged poll.
   * Everything lives in the effect so a game change cancels a request still in flight. */
  useEffect(() => {
    if (!gameId) return
    let cancelled = false
    let inFlight = false
    let last = ''
    const refresh = async () => {
      if (inFlight || document.visibilityState !== 'visible') return
      inFlight = true
      try {
        const [s, p] = await Promise.all([
          apiJson<GameState>(`/games/${gameId}/state`),
          apiJson<Player[]>(`/games/${gameId}/players`),
        ])
        if (cancelled) return
        const key = JSON.stringify([s, p])
        if (key !== last) {
          last = key
          setState(s)
          setPlayers(Array.isArray(p) ? p : [])
        }
        if (s.status === 'ACTIVE') {
          // The deadline too: one set or changed mid-phase (a vote, the schedule, /deadline)
          // does not change the phase, so the phase-keyed fetch below would never show it.
          const [os, d, ds] = await Promise.all([
            apiJson<OrdersStatus>(`/games/${gameId}/orders_status`),
            apiJson<DeadlineInfo>(`/games/${gameId}/deadline`),
            // Draw votes by the other powers: nothing else on the page re-reads them.
            apiJson<DrawVoteStatus>(`/games/${gameId}/draw_vote_status`),
          ])
          if (!cancelled) {
            setOrdersStatus(os)
            setDrawStatus(ds)
            setDeadlineIso(d.deadline ?? null)
            setScheduleText(d.schedule?.description ?? null)
            setDeadlineProposal(d.pending_proposal ?? null)
          }
        }
      } catch (e) {
        // A game that does not exist will not start to: stop polling it (DW2).
        if (e instanceof ApiError && e.status === 404) stop()
        // Any other failure keeps what is on screen; the next tick retries.
      } finally {
        inFlight = false
      }
    }
    const id = setInterval(() => void refresh(), POLL_INTERVAL_MS)
    function stop() {
      cancelled = true
      clearInterval(id)
      document.removeEventListener('visibilitychange', onVisible)
    }
    const onVisible = () => void refresh()
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      cancelled = true
      clearInterval(id)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [gameId])

  const myPower = user ? (players.find((p) => p.user_id === user.id)?.power ?? ownPower) : null
  const unreadIds = useMemo(
    () => unreadMessageIds(messages, seenBaseline, myPower ?? null),
    [messages, seenBaseline, myPower]
  )
  const newestMessageId = messages.reduce((max, m) => Math.max(max, m.id ?? 0), 0)
  const newestMessageRef = useRef(newestMessageId)
  newestMessageRef.current = newestMessageId
  // The log counts as seen when it scrolls into view while the tab is visible. One observer
  // per mounted section, kept across message refreshes: a new observer reports its initial
  // state at once, which would mark a message that arrived off-screen as seen.
  useEffect(() => {
    if (!messagesEl || typeof IntersectionObserver === 'undefined') return
    const obs = new IntersectionObserver((entries) => {
      if (
        entries.some((e) => e.isIntersecting) &&
        document.visibilityState !== 'hidden' &&
        newestMessageRef.current > 0
      ) {
        writeSeenMessageId(gameId, newestMessageRef.current)
      }
    })
    obs.observe(messagesEl)
    return () => obs.disconnect()
  }, [gameId, messagesEl])
  const [dummyTarget, setDummyTarget] = useState<string[] | null>(null)
  const [dummyBusy, setDummyBusy] = useState(false)
  const isCreator =
    !!user &&
    (state?.anonymous
      ? ownIsCreator
      : state?.created_by_user_id != null && state.created_by_user_id === user.id)
  const isSeated = (p: Player | undefined) => !!p && (p.seated ?? p.user_id != null)
  const takenPowers = new Set(players.filter(isSeated).map((p) => p.power))
  const dummyPowers = new Set(state?.dummy_powers ?? [])
  const availablePowers = POWERS.filter((p) => !takenPowers.has(p) && !dummyPowers.has(p))
  // The API exposes no "started" flag. A game is in its lobby until every power has a seat
  // row or is a dummy (`/players` lists only seat rows) and while still on the opening
  // phase; once a turn has run it has started whatever seat was reopened since.
  const rowPowers = new Set(players.map((p) => p.power))
  const unseatedPowers = POWERS.filter((p) => !rowPowers.has(p) && !dummyPowers.has(p))
  const notStarted =
    state?.status === 'ACTIVE' && state.phase === 'S1901M' && unseatedPowers.length > 0

  useEffect(() => { load() }, [load])

  useEffect(() => {
    if (!gameId || !user || !state?.anonymous) {
      setOwnPower(null)
      setOwnIsCreator(false)
      return
    }
    apiJson<{ games?: { game_id: number | string; power: string; is_creator?: boolean }[] }>('/users/me/games')
      .then((d) => {
        const mine = d.games?.find((g) => String(g.game_id) === String(gameId))
        setOwnPower(mine?.power ?? null)
        setOwnIsCreator(!!mine?.is_creator)
      })
      .catch(() => {
        setOwnPower(null)
        setOwnIsCreator(false)
      })
  }, [gameId, user, state?.anonymous, players])

  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 30000)
    return () => clearInterval(id)
  }, [])

  useEffect(() => {
    if (!gameId) return
    setMapFailed(false)
    // Every map is fetched with the Bearer token, which a plain <img src> would not
    // send: pending orders are secret (the server draws only the caller's own), and a
    // group or password game's board answers only its players (EU-M3).
    const made: string[] = []
    let cancelled = false
    const phone = isPhoneWidth()
    const path = `/games/${gameId}/map${mapMode === 'board' ? '' : `/${mapMode}`}`
    // Every blob URL made is tracked here, so a cancelled effect or a half-failed pair
    // revokes them all instead of leaking the ones nobody will show.
    const fetchBlob = async (variant: string | null): Promise<string> => {
      const query = new URLSearchParams({ t: String(mapNonce), ...(variant ? { variant } : {}) })
      const res = await apiFetch(`${path}?${query}`)
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const url = URL.createObjectURL(await res.blob())
      made.push(url)
      return url
    }
    const revokeAll = () => made.splice(0).forEach((u) => URL.revokeObjectURL(u))
    Promise.all([fetchBlob(phone ? 'phone' : null), phone ? fetchBlob(null) : Promise.resolve(null)])
      .then(([inline, full]) => {
        if (cancelled) return revokeAll()
        setMapUrl(inline)
        setMapFullUrl(full)
        setMapUrlMode(mapMode)
      })
      .catch(() => {
        revokeAll()
        if (!cancelled) setMapFailed(true)
      })
    return () => {
      cancelled = true
      revokeAll()
    }
  }, [gameId, state?.phase, mapMode, mapNonce])

  // A phase change means the previously chosen overlay may no longer be the most useful
  // default (e.g. "pending orders" from a phase that's now resolved) -- reset to board and
  // let the auto-default effect below pick "resolution" again if there's something to show.
  useEffect(() => {
    setMapMode('board')
    setMapModeTouched(false)
  }, [state?.phase])

  // Fetch the last processed turn's outcomes for the "what happened" panel. Unauthenticated
  // (like orders_status/deadline below) so any viewer, not just a logged-in power, can see
  // it. `{"results": []}` before any turn has processed is not an error.
  // Province display names are the same for every game on a given map, so this runs
  // once on mount rather than per phase. A failure is non-fatal: every consumer falls
  // back to the bare province code, which is what the UI showed before G2.
  const mapName = state?.map_name || 'standard'
  useEffect(() => {
    apiJson<{ positions?: Record<string, [number, number]> }>(`/maps/${encodeURIComponent(mapName)}/province_positions`)
      .then((body) => setProvincePositions(body.positions ?? {}))
      .catch(() => setProvincePositions({}))
  }, [mapName])

  useEffect(() => {
    apiJson<{ provinces?: Record<string, ProvinceInfo> }>('/maps/standard/provinces')
      .then((body) => setProvinceNames(provinceNamesFromResponse(body)))
      .catch(() => setProvinceNames({}))
  }, [])

  useEffect(() => {
    if (!gameId || !state) {
      setResolution(null)
      return
    }
    apiJson<LastResolution>(`/games/${gameId}/last_resolution`)
      .then(setResolution)
      .catch(() => setResolution(null))
  }, [gameId, state?.phase])

  // Once the resolution for this phase is known to have something to show, default the
  // map to the resolution overlay -- "what happened" is the more useful first view than a
  // bare board -- unless the viewer already picked a mode themselves this phase.
  useEffect(() => {
    // Retreat and adjustment phases need the current board (dislodged units, owned
    // centres), not the previous turn's arrows.
    if (
      !mapModeTouched &&
      state?.status !== 'COMPLETED' &&
      state?.phase_type === 'MOVEMENT' &&
      resolution &&
      resolution.results.length > 0
    ) {
      setMapMode('resolution')
    }
  }, [resolution, mapModeTouched, state?.phase_type, state?.status])

  useEffect(() => {
    if (!gameId || !user) return
    apiJson<{ messages?: Message[] }>(`/games/${gameId}/messages`)
      .then((d) => setMessages(d.messages || []))
      .catch(() => {})
  }, [gameId, user, state?.phase])

  useEffect(() => {
    if (!gameId || !myPower || !state || state.status !== 'ACTIVE') {
      setDrawStatus(null)
      return
    }
    apiJson<DrawVoteStatus>(`/games/${gameId}/draw_vote_status`)
      .then(setDrawStatus)
      .catch(() => setDrawStatus(null))
  }, [gameId, myPower, state?.status, state?.phase, notStarted])

  // orders_status and deadline are unauthenticated status reads (same as draw_vote_status) --
  // fetch them for every viewer, not just the logged-in power, so anyone watching the game
  // can see who's still expected to submit and how long is left.
  useEffect(() => {
    if (!gameId || !state || state.status !== 'ACTIVE') {
      setOrdersStatus(null)
      setDeadlineIso(null)
      setScheduleText(null)
      return
    }
    apiJson<OrdersStatus>(`/games/${gameId}/orders_status`)
      .then(setOrdersStatus)
      .catch(() => setOrdersStatus(null))
    apiJson<DeadlineInfo>(`/games/${gameId}/deadline`)
      .then((d) => {
        setDeadlineIso(d.deadline ?? null)
        setScheduleText(d.schedule?.description ?? null)
        setDeadlineProposal(d.pending_proposal ?? null)
      })
      .catch(() => {
        setDeadlineIso(null)
        setScheduleText(null)
        setDeadlineProposal(null)
      })
  }, [gameId, state?.status, state?.phase, notStarted])

  /** Re-read the deadline, schedule and proposal after a DeadlineCard action. */
  const refreshDeadline = useCallback(() => {
    apiJson<DeadlineInfo>(`/games/${gameId}/deadline`)
      .then((d) => {
        setDeadlineIso(d.deadline ?? null)
        setScheduleText(d.schedule?.description ?? null)
        setDeadlineProposal(d.pending_proposal ?? null)
      })
      .catch(() => undefined)
  }, [gameId])

  // Depends on state.phase (not just gameId/myPower) so that: (a) a phase change refetches
  // and resets selections instead of letting a previous phase's picks survive into the new
  // one, and (b) reloading mid-phase restores whatever was already submitted -- including
  // Adjustment build/disband slots, which otherwise only ever came from local UI state and
  // looked "lost" on refresh even though the server still had them.
  useEffect(() => {
    if (!gameId || !myPower || !state) return
    setSavedOrders(null)
    apiJson<{ orders?: string[] }>(`/games/${gameId}/orders/${myPower}`)
      .then((d) => {
        const orders = d.orders || []
        const byUnit: Record<string, string> = {}
        for (const order of orders) {
          const unitId = extractUnitFromOrderString(order)
          if (unitId) byUnit[unitId] = order
        }
        setOrderByUnit(byUnit)
        setSavedOrders(orders)
        setOrdersFallbackText(orders.join('\n'))
        setBuildOrderSlots(state.phase_type === 'ADJUSTMENT' ? orders : [])
      })
      .catch(() => {})
  }, [gameId, myPower, state?.phase])

  const phase = state ? PHASE_LABEL[state.phase_type] : ''
  const seasonLabel = state ? state.season.charAt(0) + state.season.slice(1).toLowerCase() : ''
  const myUnits: UnitOut[] =
    state && myPower
      ? [
          ...(state.units_by_power[myPower] ?? []).map((u) => toUnitOut(u)),
          ...state.dislodged
            .filter((d) => d.unit.power === myPower)
            .map((d) => toUnitOut(d.unit, true)),
        ]
      : []

  useEffect(() => {
    if (!gameId || !myPower || !state || useOrdersFallback) {
      setLegalOrders(null)
      return
    }
    setLegalOrdersLoading(true)
    const path = `/games/${gameId}/legal_orders/${encodeURIComponent(myPower)}`
    apiFetch(path)
      .then(async (res) => {
        if (res.status === 404) {
          setUseOrdersFallback(true)
          setLegalOrders(null)
          return
        }
        if (!res.ok) {
          setLegalOrders(null)
          return
        }
        setLegalOrders((await res.json()) as LegalOrdersView)
      })
      .catch(() => setLegalOrders(null))
      .finally(() => setLegalOrdersLoading(false))
  }, [gameId, myPower, state?.phase_type, state?.phase, useOrdersFallback])

  /** Per-unit legal orders derived from `legalOrders.orders_by_unit`: unitId -> { orders, grouped }. */
  const legalOrdersByUnit = useMemo(() => {
    const next: Record<string, { orders: string[]; grouped: GroupedByType }> = {}
    if (legalOrders) {
      for (const [key, orders] of Object.entries(legalOrders.orders_by_unit)) {
        next[key] = { orders, grouped: groupLegalOrdersByType(orders) }
      }
    }
    return next
  }, [legalOrders])

  /** The viewer's power conceded or was eliminated: the API refuses its orders, draw votes,
   * quit and concede with 409, so none of those controls are offered. */
  // Image-pixel positions of my units, for the phone map viewer's opening view (EM2b-2).
  const ownUnitPoints = useMemo(() => {
    const pts: Array<readonly [number, number]> = []
    for (const u of state && myPower ? (state.units_by_power[myPower] ?? []) : []) {
      const pos = provincePositions[u.location] ?? provincePositions[u.location.split('/')[0]]
      if (pos) pts.push([pos[0], pos[1]] as const)
    }
    return pts
  }, [state, myPower, provincePositions])
  const iAmOut = !!myPower && players.find((p) => p.power === myPower)?.out === true
  const iHaveSubmitted = !!(myPower && ordersStatus?.submitted.includes(myPower))
  const iHaveNothingToDo = !!(myPower && ordersStatus?.nothing_to_do?.includes(myPower))
  /** A retreat phase where the viewer's dislodged units all lack a retreat: nothing to
   * order, but not a quiet turn. */
  /** Powers in the shown resolution that are out of the game now: its map still draws their units. */
  const outInResolution = [...new Set((resolution?.results ?? []).map((r) => r.power))]
    .filter((p) => players.some((pl) => pl.power === p && (pl.out || pl.eliminated)))
    .sort()
  const stuckDislodged =
    iHaveNothingToDo && state?.phase_type === 'RETREAT'
      ? (state.dislodged ?? []).filter((d) => d.unit.power.toLowerCase() === myPower?.toLowerCase() && d.retreats.length === 0)
      : []
  /** The Orders panel is shown (the power has something to order this phase): on a
   * phone it goes above the map. Not tied to "not yet submitted", so it stays put on Submit. */
  const hasOrdersPanel = !!(
    myPower && !iAmOut && !iHaveNothingToDo && state?.status === 'ACTIVE' && !notStarted
  )

  async function handleJoin() {
    if (!gameId || !(joinPower || state?.random_powers)) return
    setJoining(true)
    setError('')
    setJoinError('')
    try {
      await apiJson(`/games/${gameId}/join`, {
        method: 'POST',
        body: JSON.stringify({
          game_id: parseInt(gameId, 10),
          ...(state?.random_powers ? {} : { power: joinPower }),
          ...(joinPassword ? { join_password: joinPassword } : {}),
        }),
      })
      setJoinPower('')
      setJoinPassword('')
      load()
      setMapNonce(Date.now())
    } catch (e) {
      setJoinError(describeActionError(e, 'Join failed'))
    } finally {
      setJoining(false)
    }
  }

  /** DG2: the order panel promises "a unit with no order holds" (a dislodged one is
   *  disbanded), but the server counts a power as done -- and auto-processes the turn --
   *  only once every unit that must act has an explicit order. So a submission from the
   *  panel sends that default for each unit left blank. */
  function withDefaultOrders(orders: string[]): string[] {
    const ordered = new Set(
      orders.map((o) => extractUnitFromOrderString(o.replace(/^\s*D\s+/i, ''))).filter(Boolean)
    )
    const retreat = state?.phase_type === 'RETREAT'
    const defaults = myUnits
      .filter((u) => Boolean(u.is_dislodged) === retreat && !ordered.has(unitKey(u)))
      .map((u) => (retreat ? `D ${unitKey(u)}` : `${unitKey(u)} H`))
    return [...orders, ...defaults]
  }

  async function handleSubmitOrders() {
    if (!gameId || !myPower) return
    const orders: string[] = useOrdersFallback
      ? ordersFallbackText.split('\n').map((s) => s.trim()).filter(Boolean)
      : (() => {
          if (state?.phase_type === 'ADJUSTMENT') {
            return buildOrderSlots.filter(Boolean)
          }
          return withDefaultOrders(Object.values(orderByUnit).filter(Boolean))
        })()
    // Every slot cleared while the server still holds orders: submitting clears them there.
    const clearing = orders.length === 0 && !useOrdersFallback && !!savedOrders?.length
    if (orders.length === 0 && !clearing) return
    setSubmitting(true)
    setError('')
    try {
      if (clearing) {
        await apiJson(`/games/${gameId}/orders/${myPower}/clear`, {
          method: 'POST',
          body: JSON.stringify({ expected_phase_code: state?.phase }),
        })
        setSavedOrders([])
        toast.success('Orders cleared')
        load()
        void apiJson<OrdersStatus>(`/games/${gameId}/orders_status`)
          .then(setOrdersStatus)
          .catch(() => undefined)
        return
      }
      const r = await apiJson<{ results?: SetOrderResult[] }>('/games/set_orders', {
        method: 'POST',
        // EF1: pinned to the phase on screen. If the deadline processed it before the
        // next poll, the server refuses (409 phase_moved) instead of storing these
        // picks as the next phase's orders.
        body: JSON.stringify({ game_id: gameId, power: myPower, orders, expected_phase_code: state?.phase }),
      })
      // The request succeeds even when orders in it are refused (each is
      // validated on its own); saying "submitted" for those hid the refusal.
      // `load()` clears `error` first, so it runs before the message is set.
      load()
      void apiJson<OrdersStatus>(`/games/${gameId}/orders_status`)
        .then(setOrdersStatus)
        .catch(() => undefined)
      const results = r.results ?? []
      const refused = results.filter((x) => !x.success)
      // Accepted orders can still carry a note (e.g. one replaced by a later order);
      // show those even when another order in the submission was refused.
      const noteLines = results
        .filter((x) => x.success && x.note)
        .map((x) => `${x.order}: ${x.note!.charAt(0).toUpperCase()}${x.note!.slice(1)}`)
      if (refused.length > 0) {
        // A submission refused in full leaves the stored orders alone; the server says so.
        const note = refused.map((x) => x.note).find((n) => n)
        const lost = note ? ` ${note}` : ''
        setError(`Not accepted: ${refused.map((x) => `${x.order} (${x.error ?? 'invalid'})`).join('; ')}${lost}`)
      }
      if (noteLines.length > 0) {
        toast.warning(refused.length > 0 ? 'Some orders were accepted' : 'Orders submitted', {
          description: noteLines.join('\n'),
          classNames: { description: 'whitespace-pre-line' },
        })
      } else if (refused.length === 0) {
        toast.success('Orders submitted')
      }
      if (refused.length === 0) setSavedOrders(orders)
    } catch (e) {
      // A 409 means the board moved under this screen: reload it (the phase change
      // resets the picks) before the message is set, since `load()` clears `error`.
      if (e instanceof ApiError && e.status === 409) load()
      setError(describeActionError(e, 'Submit orders failed'))
    } finally {
      setSubmitting(false)
    }
  }

  /** DM2: leave open seats to civil disorder (creator only). One POST per power; the
   * last one fills the table and the server starts the game, which `load()` shows. */
  async function handleLeaveToDummies(powers: string[]) {
    if (!gameId || !isCreator) return
    setDummyBusy(true)
    setError('')
    try {
      for (const power of powers) {
        await apiJson(`/games/${gameId}/dummies`, {
          method: 'POST',
          body: JSON.stringify({ power, dummy: true }),
        })
      }
      toast.success(
        powers.length === 1 ? `${powers[0]} left to civil disorder` : 'Open seats left to civil disorder'
      )
    } catch (e) {
      load() // clears `error`, so it runs before the message is set
      setError(e instanceof ApiError ? e.message : describeActionError(e, 'Could not change the seat'))
      setDummyBusy(false)
      setDummyTarget(null)
      return
    }
    setDummyBusy(false)
    setDummyTarget(null)
    load()
  }

  async function handleProcessTurn() {
    if (!gameId || !isCreator) return
    setProcessing(true)
    setError('')
    try {
      // Pin the phase this screen shows: if it was processed meanwhile (the
      // deadline), the server answers 409 rather than processing the next one.
      await apiJson(`/games/${gameId}/process_turn`, {
        method: 'POST',
        body: JSON.stringify({ expected_phase_code: state?.phase }),
      })
      toast.success('Turn processed')
      load()
    } catch (e) {
      // `load()` clears `error` as its first step, so on a 409 it must run
      // *before* the friendly message is set, not after -- otherwise the
      // reload silently wipes the message we just showed the user.
      if (e instanceof ApiError && e.status === 409) load()
      // BA6: a game with empty seats is refused (409, `X-Error-Code:
      // seats_unfilled`) with a message naming them. That message is the
      // answer; the generic "someone else updated" one is not.
      const unseated = e instanceof ApiError && e.code === 'seats_unfilled'
      setError(unseated ? e.message : describeActionError(e, 'Process turn failed'))
    } finally {
      setProcessing(false)
    }
  }

  /** W10: switch "process as soon as all orders are in" on or off (any player). */
  async function handleAutoProcess(enabled: boolean) {
    if (!gameId) return
    setError('')
    try {
      const r = await apiJson<{ auto_processed: number }>(`/games/${gameId}/auto_process`, {
        method: 'POST',
        body: JSON.stringify({ enabled }),
      })
      toast.success(
        r.auto_processed > 0
          ? 'Auto-processing on — every order was in, so the turn has been processed.'
          : enabled
            ? 'Turns now process as soon as all orders are in.'
            : 'Auto-processing off.'
      )
      load()
    } catch (e) {
      setError(describeActionError(e, 'Could not change auto-processing'))
    }
  }

  /** W10: raise ("still negotiating") or lower this power's wait flag. */
  async function handleWaitFlag(waiting: boolean) {
    if (!gameId || !myPower) return
    setError('')
    try {
      const r = await apiJson<{ auto_processed: number }>(`/games/${gameId}/wait`, {
        method: 'POST',
        body: JSON.stringify({ power: myPower, waiting }),
      })
      toast.success(
        waiting
          ? 'The table will wait for you before processing this turn.'
          : r.auto_processed > 0
            ? 'Ready — the turn has been processed.'
            : 'Ready.'
      )
      load()
    } catch (e) {
      setError(describeActionError(e, 'Could not update your wait flag'))
    }
  }

  /** Cast (`vote: true`) or withdraw (`vote: false`) this power's draw vote.
   * Distinct from a concede: a draw only ends the game once every surviving
   * power has voted yes -- it never removes anyone's units on its own. */
  async function handleDrawVote(vote: boolean) {
    if (!gameId || !myPower) return
    setVotingDraw(true)
    setError('')
    try {
      const result = await apiJson<{ quorum_reached: boolean; winners?: string[] }>(
        `/games/${gameId}/draw_vote`,
        {
          method: 'POST',
          body: JSON.stringify({ power: myPower, vote }),
        }
      )
      if (result.quorum_reached) {
        toast.success('Draw vote reached quorum — the game has ended in a draw.')
        setDrawStatus(null)
      } else {
        toast.success(vote ? 'Draw vote cast' : 'Draw vote withdrawn')
        const ds = await apiJson<DrawVoteStatus>(`/games/${gameId}/draw_vote_status`)
        setDrawStatus(ds)
      }
      load()
    } catch (e) {
      // See handleProcessTurn: load() must run before setError on a 409, since
      // load() itself clears `error` first.
      if (e instanceof ApiError && e.status === 409) load()
      setError(describeActionError(e, 'Draw vote failed'))
    } finally {
      setVotingDraw(false)
    }
  }

  /** Unassign this user from `myPower`; units stay on the board and the slot becomes
   * open for a replacement. Does not end the game or touch anyone else's units. */
  async function handleQuit() {
    if (!gameId || !myPower) return
    setLeaving(true)
    setError('')
    try {
      await apiJson(`/games/${gameId}/quit`, {
        method: 'POST',
        body: JSON.stringify({ power: myPower }),
      })
      toast.success(`You have quit as ${myPower}`)
      load()
    } catch (e) {
      setError(describeActionError(e, 'Quit failed'))
    } finally {
      setLeaving(false)
    }
  }

  /** Voluntarily leave the game as `myPower`: removes all its units immediately.
   * Unlike a draw, the other six powers keep playing -- this never ends the game. */
  async function handleConcede() {
    if (!gameId || !myPower) return
    setLeaving(true)
    setError('')
    try {
      await apiJson(`/games/${gameId}/concede`, {
        method: 'POST',
        body: JSON.stringify({ power: myPower }),
      })
      toast.success(`${myPower} has conceded`)
      // Players (the `out` flag), the board and who is waited on all changed at once.
      load()
      apiJson<OrdersStatus>(`/games/${gameId}/orders_status`)
        .then(setOrdersStatus)
        .catch(() => setOrdersStatus(null))
    } catch (e) {
      setError(describeActionError(e, 'Concede failed'))
    } finally {
      setLeaving(false)
    }
  }

  async function handleSendMessage() {
    if (!gameId || !messageText.trim()) return
    setSendingMsg(true)
    setError('')
    try {
      if (broadcast) {
        await apiJson(`/games/${gameId}/broadcast`, {
          method: 'POST',
          body: JSON.stringify(
            anonymousBroadcast ? { text: messageText.trim(), anonymous: true } : { text: messageText.trim() }
          ),
        })
      } else {
        if (!messageRecipient) return
        await apiJson(`/games/${gameId}/message`, {
          method: 'POST',
          body: JSON.stringify({ recipient_power: messageRecipient, text: messageText.trim() }),
        })
      }
      setMessageText('')
      setAnonymousBroadcast(false)
      toast.success('Message sent')
      const res = await apiJson<{ messages?: Message[] }>(`/games/${gameId}/messages`)
      setMessages(res.messages || [])
    } catch (e) {
      setError(describeActionError(e, 'Send failed'))
    } finally {
      setSendingMsg(false)
    }
  }

  if (loading && !error && !state) return <div className="p-5">Loading...</div>
  if (notFound && !state && gameId) return <PrivateGameGate gameId={gameId} onJoined={load} />
  if (error && !state) {
    return (
      <div className="max-w-xl mx-auto">
        <Alert variant="destructive" className="mb-4">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
        <p><Link to="/games" className={TAP_LINK}>Back to games</Link></p>
      </div>
    )
  }
  if (!state) return <div className="p-5">Loading...</div>

  return (
    <div className="mx-auto">
      <p className="mb-2 flex flex-nowrap items-center justify-between gap-x-3 text-sm sm:mb-4 sm:flex-wrap sm:justify-start sm:gap-x-4 sm:gap-y-1 sm:text-base">
        <Link to="/games" className={TAP_LINK}>Back to games</Link>
        <Link
          to={`/sandbox?game=${encodeURIComponent(gameId ?? '')}`}
          className={TAP_LINK}
        >
          Try orders in the sandbox
        </Link>
      </p>

      <div className="mb-4">
        <div className="flex flex-wrap items-center gap-2 mb-1">
          <h1 className="text-2xl font-semibold">Game {gameId}</h1>
          {state.status !== 'COMPLETED' && notStarted && (
            <span
              data-testid="lobby-badge"
              className="inline-flex items-center rounded-full bg-muted px-2.5 py-0.5 text-xs font-semibold text-muted-foreground"
            >
              Waiting for players
            </span>
          )}
          {state.status !== 'COMPLETED' && !notStarted && (
            <span
              className={cn(
                'inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-semibold',
                PHASE_BADGE_CLASS[state.phase_type]
              )}
            >
              {phase}
            </span>
          )}
          {state.status === 'COMPLETED' && (
            <span className="inline-flex items-center rounded-full bg-muted px-2.5 py-0.5 text-xs font-semibold text-muted-foreground">
              Game over
            </span>
          )}
          {state.anonymous && (
            <span
              className="inline-flex items-center rounded-full bg-muted px-2.5 py-0.5 text-xs font-semibold text-muted-foreground"
              title="Players are known only by their power"
            >
              Anonymous
            </span>
          )}
        </div>
        {state.status !== 'COMPLETED' && (
          <p className="text-sm text-muted-foreground">
            {notStarted ? 'Opening position · ' : ''}{seasonLabel} {state.year} · {state.phase}
          </p>
        )}
        {state.status === 'COMPLETED' && (
          <div
            role="status"
            className="mt-2 w-full rounded-md border border-primary/40 bg-primary/10 px-3 py-2 text-sm font-semibold break-words"
          >
            <p data-testid="game-end-line">{gameEndLine(state.winners)}</p>
            <p className="mt-1 text-xs font-normal" data-testid="final-centres">
              Final centres: {finalCentresLine(state.ownership)}
            </p>
          </div>
        )}
        {messages.length > 0 && (
          <a
            href="#messages"
            className={
              unreadIds.size > 0
                ? 'mt-2 inline-flex min-h-11 items-center rounded-full bg-primary px-4 text-sm font-semibold text-primary-foreground shadow'
                : 'mt-1 inline-block text-sm text-primary underline'
            }
            onClick={(e) => {
              e.preventDefault()
              messagesEl?.scrollIntoView?.({ behavior: 'smooth' })
              writeSeenMessageId(gameId, newestMessageId)
            }}
          >
            Messages
            {unreadIds.size > 0 ? ` (${unreadIds.size} new)` : ` (${messages.length})`}
          </a>
        )}
      </div>

      {error && (
        <Alert variant="destructive" className="mb-4">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      {notStarted && (
        <Card className="mb-6" data-testid="lobby-card">
          <CardHeader>
            <CardTitle>
              Waiting for {unseatedPowers.length} more{' '}
              {unseatedPowers.length === 1 ? 'player' : 'players'}
            </CardTitle>
            <CardDescription>
              The game starts once every power has a player. Still open:{' '}
              {unseatedPowers.join(', ')}. Orders open then.
            </CardDescription>
          </CardHeader>
          {isCreator && (
            <CardContent className="space-y-2">
              <p className="text-sm text-muted-foreground">
                Or leave a seat to civil disorder (its units hold, it never plays):
              </p>
              <div className="flex flex-wrap gap-2">
                {unseatedPowers.map((p) => (
                  <Button
                    key={p}
                    variant="outline"
                    size="sm"
                    className="min-h-11 sm:min-h-0"
                    disabled={dummyBusy}
                    onClick={() => setDummyTarget([p])}
                  >
                    Leave {p} to civil disorder
                  </Button>
                ))}
                {unseatedPowers.length > 1 && (
                  <Button
                    variant="outline"
                    size="sm"
                    className="min-h-11 sm:min-h-0"
                    disabled={dummyBusy}
                    onClick={() => setDummyTarget(unseatedPowers)}
                  >
                    Leave all {unseatedPowers.length} open seats to civil disorder
                  </Button>
                )}
              </div>
            </CardContent>
          )}
          <AlertDialog open={dummyTarget !== null} onOpenChange={(o) => { if (!o) setDummyTarget(null) }}>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>
                  Leave {dummyTarget?.join(', ')} to civil disorder?
                </AlertDialogTitle>
                <AlertDialogDescription>
                  No player will control {dummyTarget && dummyTarget.length > 1 ? 'these powers' : 'this power'}.
                  If every power then has a player or civil disorder, the game starts.
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel>Cancel</AlertDialogCancel>
                <AlertDialogAction onClick={() => dummyTarget && void handleLeaveToDummies(dummyTarget)}>
                  Confirm
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
        </Card>
      )}

      {/* DP4: from a landscape phone up, the map sits beside the turn status, the orders
          and the results (`.game-columns` in index.css), and stays in view while that
          column scrolls. A portrait phone keeps one column, reordered with
          `max-sm:order-*`: status, map, orders (the side column), results. */}
      <div
        className={mapUrl ? 'game-columns max-sm:flex max-sm:flex-col' : undefined}
        data-testid="game-columns"
      >
      <div className="game-status max-sm:order-1">
      {state.status === 'ACTIVE' && !notStarted && (
        <Card className="mb-6">
          <button
            type="button"
            className="flex min-h-11 w-full items-center gap-2 px-4 text-left text-sm font-medium sm:hidden"
            aria-expanded={statusOpen}
            aria-controls="turn-status-details"
            data-testid="turn-status-toggle"
            onClick={() => setStatusOpen((o) => !o)}
          >
            <span aria-hidden="true" className={cn('inline-block transition-transform', statusOpen && 'rotate-90')}>▸</span>
            <span className="min-w-0 flex-1">
              {formatDeadline(deadlineIso, now)}
              {ordersStatus && ordersStatus.missing.length > 0 && ` · waiting for ${ordersStatus.missing.join(', ')}`}
              {deadlineProposal && ' · deadline vote open'}
            </span>
          </button>
          <div id="turn-status-details" className={statusOpen ? undefined : 'max-sm:hidden'} data-testid="turn-status-details">
          <CardHeader>
            <CardTitle>Turn status</CardTitle>
            <CardDescription>{formatDeadline(deadlineIso, now)}</CardDescription>
            {scheduleText && (
              <CardDescription>Deadlines every {scheduleText}.</CardDescription>
            )}
          </CardHeader>
          <CardContent className="space-y-2">
            {myPower && !iAmOut && (
              <p
                className={cn(
                  'text-sm font-medium',
                  iHaveSubmitted || iHaveNothingToDo
                    ? 'text-emerald-600 dark:text-emerald-400'
                    : 'text-amber-600 dark:text-amber-400'
                )}
              >
                {iHaveNothingToDo
                  ? stuckDislodged.length > 0
                    ? stuckDislodged
                        .map((d) => `Your ${d.unit.kind} ${provinceLabel(d.unit.location, provinceNames)} was dislodged and has no legal retreat; it will be disbanded.`)
                        .join(' ')
                    : `${myPower} has nothing to order this phase.`
                  : iHaveSubmitted
                    ? `Your orders are in for ${myPower}.`
                    : (
                      <button
                        type="button"
                        className="underline underline-offset-2 text-left min-h-11 sm:min-h-0"
                        onClick={() => {
                          const panel = document.getElementById('orders-panel')
                          panel?.scrollIntoView({ behavior: 'smooth', block: 'start' })
                          document.getElementById('orders-heading')?.focus({ preventScroll: true })
                        }}
                      >
                        {`You still need to submit orders for ${myPower} — enter orders ↓`}
                      </button>
                    )}
              </p>
            )}
            {ordersStatus && (
              <p className="text-sm text-muted-foreground">
                {ordersStatus.submitted.length}/{ordersStatus.active_powers.length} powers have
                submitted orders this phase
                {ordersStatus.missing.length > 0
                  ? ` — waiting on ${ordersStatus.missing
                      .map((p) => {
                        const o = ordersStatus.owed?.[p]
                        if (state.phase_type !== 'ADJUSTMENT' || !o) return p
                        const [n, what] = o.build ? [o.build, 'build'] : [o.disband ?? 0, 'disband']
                        return n > 0 ? `${p} (${n} ${what}${n === 1 ? '' : 's'})` : p
                      })
                      .join(', ')}.`
                  : '.'}
                {(ordersStatus.incomplete ?? []).length > 0 &&
                  ` ${(ordersStatus.incomplete ?? []).join(', ')} still ${
                    (ordersStatus.incomplete ?? []).length === 1 ? 'has' : 'have'
                  } ${incompleteWhat(state.phase_type)}.`}
              </p>
            )}
            {ordersStatus?.auto_process && (
              <p className="text-sm text-muted-foreground">
                The turn is processed automatically once {autoProcessCondition(state.phase_type)}
                {ordersStatus.waiting && ordersStatus.waiting.length > 0
                  ? ` — ${ordersStatus.waiting.join(', ')} asked to wait.`
                  : '.'}
              </p>
            )}
            {myPower && !iAmOut && ordersStatus && (
              <div className="flex flex-wrap items-center gap-2 pt-1">
                <span className="text-sm font-medium">
                  Auto-process: {ordersStatus.auto_process ? 'on' : 'off'}
                </span>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => handleAutoProcess(!ordersStatus.auto_process)}
                >
                  {ordersStatus.auto_process ? 'Turn off' : 'Turn on'}
                </Button>
                {ordersStatus.auto_process && (
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => handleWaitFlag(!ordersStatus.waiting?.includes(myPower))}
                  >
                    {ordersStatus.waiting?.includes(myPower) ? "I'm ready" : 'Wait — still negotiating'}
                  </Button>
                )}
              </div>
            )}
            {myPower && !iAmOut && gameId && (
              <DeadlineCard
                gameId={gameId}
                power={myPower}
                proposal={deadlineProposal}
                hasSchedule={!!scheduleText}
                onChanged={refreshDeadline}
              />
            )}
          </CardContent>
          </div>
        </Card>
      )}
      </div>

      <div className="game-results max-sm:order-4">
        <ResultsSection
          resolution={resolution}
          myPower={myPower ?? null}
          provinceNames={provinceNames}
          phaseType={state?.phase_type}
        />
        {gameId && state && (
          <PreviousTurns gameId={gameId} phase={state.phase} myPower={myPower ?? null} provinceNames={provinceNames} />
        )}
      </div>

      {mapUrl && (
        <div className={`game-map mb-6 ${hasOrdersPanel ? 'max-sm:order-3' : 'max-sm:order-2'}`}>
          <div className="flex flex-wrap items-center gap-2 mb-2">
            {(Object.entries(MAP_MODE_LABELS) as [MapMode, string][])
              .filter(([mode]) => mode !== 'orders' || myPower)
              .map(([mode, label]) => (
              <Button
                key={mode}
                type="button"
                size="sm"
                variant={mapMode === mode ? 'default' : 'outline'}
                onClick={() => {
                  setMapMode(mode)
                  setMapModeTouched(true)
                }}
              >
                {label}
              </Button>
            ))}
          </div>
          {mapMode === 'resolution' && (resolution?.results.length ?? 0) === 0 ? (
            <p className="text-sm text-muted-foreground py-8 text-center" role="status">
              No turn has been resolved yet.
            </p>
          ) : mapUrlMode !== mapMode ? (
            <p className="text-sm text-muted-foreground py-8 text-center" role={mapFailed ? 'alert' : 'status'}>
              {mapFailed
                ? 'This map could not be loaded. Try again or pick another view.'
                : 'Loading the map…'}
            </p>
          ) : (
            <>
              {mapMode === 'resolution' && outInResolution.length > 0 && (
                <p className="mb-2 text-sm text-muted-foreground" data-testid="resolution-out-note">
                  {joinNames(outInResolution)} {outInResolution.length === 1 ? 'is' : 'are'} out of the game now; the units shown here are from before.
                </p>
              )}
              <MapViewer focus={ownUnitPoints} src={mapUrl} fullSrc={mapFullUrl ?? undefined} alt={`${MAP_MODE_LABELS[mapMode]} — ${state.phase}`} />
            </>
          )}
        </div>
      )}

      <div className="game-side max-sm:contents max-sm:[&>*]:order-3">
      {!myPower && (
        <section className="mb-6">
          <h2 className="text-lg font-medium mb-2">Join game</h2>
          {availablePowers.length > 0 ? (
            <>
              <p className="text-sm text-muted-foreground mb-2">
                {state.private ? '🔒 Private game — ask its creator for the password. ' : ''}
                {state.random_powers ? '🎲 Powers are dealt at random — you get one of the open powers. ' : ''}
                {takenPowers.size} / {POWERS.length - dummyPowers.size} powers claimed
                {dummyPowers.size > 0 ? ` (${[...dummyPowers].join(', ')} in civil disorder)` : ''}
              </p>
              <div className="flex flex-wrap items-center gap-2">
                {!state.random_powers && (
                  <select
                    value={joinPower}
                    onChange={(e) => setJoinPower(e.target.value)}
                    aria-label="Power to join as"
                    className={cn(
                      'h-10 rounded-lg border border-input bg-transparent px-2.5 py-1 text-sm',
                      'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring'
                    )}
                  >
                    <option value="">Select power</option>
                    {availablePowers.map((p) => (
                      <option key={p} value={p}>{p}</option>
                    ))}
                  </select>
                )}
                {state.private && (
                  <input
                    type="password"
                    value={joinPassword}
                    onChange={(e) => setJoinPassword(e.target.value)}
                    placeholder="Game password"
                    aria-label="Game password"
                    autoComplete="off"
                    className={cn(
                      'h-10 rounded-lg border border-input bg-transparent px-2.5 py-1 text-sm',
                      'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring'
                    )}
                  />
                )}
                <Button onClick={handleJoin} disabled={(!joinPower && !state.random_powers) || joining}>
                  {joining ? 'Joining...' : state.random_powers ? 'Join (random power)' : 'Join'}
                </Button>
              </div>
              {joinError && (
                <p ref={joinErrorRef} tabIndex={-1} role="alert" className="mt-2 text-sm text-red-600">
                  {joinError}
                </p>
              )}
            </>
          ) : (
            <p className="text-sm text-muted-foreground">
              This game is full — every seat is claimed
              {dummyPowers.size > 0 ? ' or left to civil disorder' : ''}. You can still follow
              its progress here.
            </p>
          )}
        </section>
      )}

      {myPower && iAmOut && (
        <p className="font-medium mb-4" role="status">
          {myPower} is out of the game (conceded or eliminated). You can still follow the game,
          but no longer give orders or send messages.
        </p>
      )}

      {myPower && !iAmOut && (
        <>
          <p className="font-medium mb-4">Your power: {myPower}</p>
          {state.status === 'ACTIVE' && !notStarted && !iHaveNothingToDo && (
          <section id="orders-panel" className="mb-6 scroll-mt-4 max-sm:!order-2">
            <h2 id="orders-heading" tabIndex={-1} className="text-lg font-medium mb-2 outline-none">
              Orders
            </h2>
            {useOrdersFallback ? (
              <>
                <p className="text-sm text-muted-foreground mb-2">
                  Game state not in memory — enter orders as text (one per line, e.g. A PAR - BUR, F LON H).
                </p>
                <Textarea
                  value={ordersFallbackText}
                  onChange={(e) => setOrdersFallbackText(e.target.value)}
                  rows={4}
                  className="max-w-md mb-2"
                  placeholder="A PAR - BUR&#10;F LON H"
                />
                <div className="flex gap-2 items-center">
                  <Button onClick={handleSubmitOrders} disabled={submitting}>
                    {submitting ? 'Submitting...' : 'Submit orders'}
                  </Button>
                  <button
                    type="button"
                    className="text-sm text-muted-foreground underline"
                    onClick={() => setUseOrdersFallback(false)}
                  >
                    Try dropdowns again
                  </button>
                </div>
              </>
            ) : phase === 'Adjustment' ? (
              <BuildOrdersSection
                adjustment={legalOrders?.adjustment}
                provinceNames={provinceNames}
                orders={legalOrders?.orders ?? []}
                buildOrderSlots={buildOrderSlots}
                setBuildOrderSlots={setBuildOrderSlots}
                loading={legalOrdersLoading}
                onSubmit={handleSubmitOrders}
                submitting={submitting}
                savedOrders={savedOrders ?? undefined}
              />
            ) : (
              <UnitOrdersSection
                phase={phase}
                myUnits={myUnits}
                orderByUnit={orderByUnit}
                setOrderByUnit={setOrderByUnit}
                legalOrdersByUnit={legalOrdersByUnit}
                loading={legalOrdersLoading}
                onSubmit={handleSubmitOrders}
                submitting={submitting}
                provinceNames={provinceNames}
                dislodged={state?.dislodged ?? []}
                phaseCode={state?.phase}
                savedOrders={savedOrders ?? undefined}
                onIncompleteChange={setIncompleteUnits}
                unitOwners={Object.fromEntries(
                  Object.entries(state?.units_by_power ?? {}).flatMap(([pw, us]) =>
                    us.map((u) => [u.location.split('/')[0], pw] as const)
                  )
                )}
              />
            )}
            {gameId && (
              <OrderNotes
                gameId={gameId}
                power={myPower}
                incomplete={incompleteUnits}
                orders={
                  useOrdersFallback
                    ? ordersFallbackText.split('\n').map((o) => o.trim()).filter(Boolean)
                    : phase === 'Adjustment'
                      ? buildOrderSlots.filter(Boolean)
                      : Object.values(orderByUnit).filter(Boolean)
                }
              />
            )}
            {mapUrl && mapUrlMode === mapMode && (
              // Phone only: the map sits below the (tall) Orders block, so a button that
              // stays at the bottom of the screen while the block is on view opens the
              // same full-screen viewer, and closing it leaves the scroll position alone.
              // The bar itself is transparent and click-through: only the pill takes taps, so
              // the Submit button at the left of the form is never hidden behind it.
              <div
                data-testid="map-pill-bar"
                className="pointer-events-none sticky bottom-0 z-30 -mx-4 mt-2 px-4 py-1 sm:hidden"
              >
              <button
                type="button"
                onClick={() => setMapPeek(true)}
                className="pointer-events-auto ml-auto flex h-10 min-w-[5.5rem] items-center justify-center rounded-full bg-primary px-5 text-sm font-medium text-primary-foreground shadow-lg"
              >
                Map
              </button>
              </div>
            )}
          </section>
          )}
        </>
      )}
      {mapPeek && mapUrl && (
        <MapLightbox
          src={mapFullUrl ?? mapUrl}
          alt={`${MAP_MODE_LABELS[mapMode]} — ${state.phase}`}
          focus={ownUnitPoints}
          onClose={() => setMapPeek(false)}
        />
      )}

      </div>
      </div>

      <section id="messages" ref={setMessagesEl} className="mb-6 scroll-mt-4">
        <h2 className="text-lg font-medium mb-2">Messages</h2>
        <ul className="list-none p-2 max-h-48 overflow-auto border border-border rounded-lg space-y-1">
          {messages.length === 0 && <li className="text-muted-foreground text-sm">No messages yet.</li>}
          {messages.map((m, i) => {
            const isNew = unreadIds.has(m.id as number)
            const when = formatMessageTime(m.timestamp)
            return (
              <li
                key={m.id ?? i}
                className={cn('text-sm', isNew && 'rounded bg-primary/10 px-1')}
              >
                <span className="text-xs text-muted-foreground">
                  {[m.phase_code, when].filter(Boolean).join(' · ')}
                  {isNew && <strong className="ml-1 text-primary">NEW</strong>}
                </span>
                <br />
                {senderLabel(m)} → {m.recipient_power ?? 'ALL'}: {m.text}
              </li>
            )
          })}
        </ul>
        {state.status === 'COMPLETED' && (
          <p className="mt-2 text-sm text-muted-foreground">The game has ended: messages can no longer be sent.</p>
        )}
        {!myPower && state.status !== 'COMPLETED' && (
          <p className="mt-2 text-sm text-muted-foreground">Take a power to send messages.</p>
        )}
        {!!myPower && !iAmOut && state.status !== 'COMPLETED' && (
        <div className="mt-2 space-y-2">
          <Label className={`flex items-center gap-2 ${TAP_ROW}`}>
            <input type="checkbox" className={TAP_CHECKBOX} checked={broadcast} onChange={(e) => setBroadcast(e.target.checked)} />
            Broadcast to all
          </Label>
          {broadcast && (
            <div className="pl-6">
              <Label className={`flex items-start gap-2 leading-snug ${TAP_ROW}`}>
                <input
                  type="checkbox"
                  className={`mt-0.5 ${TAP_CHECKBOX}`}
                  aria-describedby="rumour-hint"
                  checked={anonymousBroadcast}
                  onChange={(e) => setAnonymousBroadcast(e.target.checked)}
                />
                <span className="min-w-0">Send anonymously (rumour)</span>
              </Label>
              <p id="rumour-hint" className="text-xs text-muted-foreground mt-0.5">Nobody is told who sent it.</p>
            </div>
          )}
          {!broadcast && (
            <select
              value={messageRecipient}
              onChange={(e) => setMessageRecipient(e.target.value)}
              aria-label="Message recipient power"
              className={cn(
                "block h-10 w-full max-w-xs rounded-lg border border-input bg-transparent px-2.5 py-1 text-sm",
                "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              )}
            >
              <option value="">To power...</option>
              {POWERS.filter(
                (p) => p !== myPower && takenPowers.has(p) && players.find((x) => x.power === p)?.out !== true
              ).map((p) => (
                <option key={p} value={p}>{p}</option>
              ))}
            </select>
          )}
          <Textarea
            value={messageText}
            onChange={(e) => setMessageText(e.target.value)}
            rows={2}
            className="max-w-md"
            placeholder="Type a message..."
            maxLength={MAX_MESSAGE_LENGTH}
            aria-describedby={messageText.length >= MESSAGE_COUNTER_FROM ? 'message-counter' : undefined}
          />
          {messageText.length >= MESSAGE_COUNTER_FROM && (
            <p id="message-counter" className="text-xs text-muted-foreground" aria-live="polite">
              {MAX_MESSAGE_LENGTH - messageText.length} characters left
            </p>
          )}
          {!!messageText.trim() && !broadcast && !messageRecipient && (
            <p id="recipient-hint" className="text-xs text-muted-foreground">
              Choose a recipient power or tick Broadcast to all before sending.
            </p>
          )}
          <Button
            onClick={handleSendMessage}
            disabled={!messageText.trim() || messageText.length > MAX_MESSAGE_LENGTH || sendingMsg || (!broadcast && !messageRecipient)}
          >
            {sendingMsg ? 'Sending...' : 'Send'}
          </Button>
        </div>
        )}
      </section>

      <section className="mb-6">
        <h2 className="text-lg font-medium mb-2">Players</h2>
        <ul className="grid grid-cols-1 gap-x-6 gap-y-1 text-sm sm:grid-cols-2">
          {POWERS.map((p) => {
            const pl = players.find((x) => x.power === p)
            const seated = isSeated(pl)
            const label = pl?.out || pl?.eliminated
              ? 'Out (conceded or eliminated)'
              : seated
              ? pl?.nickname || (pl?.user_id != null ? 'Player' : 'Taken')
              : dummyPowers.has(p)
                ? 'Civil disorder'
                : 'Open'
            return (
              <li
                key={p}
                className="flex items-center justify-between border-b border-border/50 py-1"
              >
                <span className="font-medium">
                  {p}
                  {p === myPower ? ' (you)' : ''}
                </span>
                <span className={cn('text-muted-foreground', (!seated || pl?.out || pl?.eliminated) && 'italic')}>
                  {label}
                </span>
              </li>
            )
          })}
        </ul>
        {myPower && user && !user.nickname && (
          <div className="mt-3">
            <p className="text-sm text-muted-foreground mb-1">
              You have no nickname, so other players see only {myPower}. Set one here:
            </p>
            <NicknameForm />
          </div>
        )}
      </section>

      {myPower && gameId && <TelegramGroupCard gameId={gameId} />}

      {myPower && !iAmOut && state.status === 'ACTIVE' && !notStarted && (
        <section className="mb-6">
          <h2 className="text-lg font-medium mb-2">Draw vote</h2>
          {drawStatus ? (
            <>
              {drawStatus.votes.length > 0 && (
                <p className="text-sm text-muted-foreground mb-2">
                  {drawStatus.votes.length}/{drawStatus.required.length} powers have voted for a draw
                  {`: ${drawStatus.votes.join(', ')}`}
                </p>
              )}
              {drawStatus.votes.includes(myPower) ? (
                <Button variant="outline" onClick={() => handleDrawVote(false)} disabled={votingDraw}>
                  {votingDraw ? 'Updating...' : 'Withdraw draw vote'}
                </Button>
              ) : (
                <AlertDialog>
                  <AlertDialogTrigger asChild>
                    <Button disabled={votingDraw}>
                      {votingDraw ? 'Voting...' : 'Vote for draw'}
                    </Button>
                  </AlertDialogTrigger>
                  <AlertDialogContent>
                    <AlertDialogHeader>
                      <AlertDialogTitle>Vote for a draw as {myPower}?</AlertDialogTitle>
                      <AlertDialogDescription>
                        If every remaining power votes for a draw, the game ends at once with
                        the surviving powers sharing it. You can withdraw your vote until then.
                      </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                      <AlertDialogCancel>Cancel</AlertDialogCancel>
                      <AlertDialogAction onClick={() => handleDrawVote(true)}>
                        Vote for draw
                      </AlertDialogAction>
                    </AlertDialogFooter>
                  </AlertDialogContent>
                </AlertDialog>
              )}
            </>
          ) : (
            <p className="text-sm text-muted-foreground">Loading draw-vote status…</p>
          )}
        </section>
      )}

      {myPower && !iAmOut && state.status === 'ACTIVE' && (
        <section className="mb-6">
          <h2 className="text-lg font-medium mb-2">Leave game</h2>
          <p className="text-sm text-muted-foreground mb-2">
            Quitting hands your slot back for someone else to take over — your units stay on
            the board. Conceding removes {myPower}&apos;s units immediately; the other powers
            keep playing either way.
          </p>
          <div className="flex flex-wrap gap-2">
            <AlertDialog>
              <AlertDialogTrigger asChild>
                <Button variant="outline" disabled={leaving}>Quit (step away)</Button>
              </AlertDialogTrigger>
              <AlertDialogContent>
                <AlertDialogHeader>
                  <AlertDialogTitle>Quit as {myPower}?</AlertDialogTitle>
                  <AlertDialogDescription>
                    You&apos;ll be unassigned from {myPower} and its slot will be open for a
                    replacement. Your units stay on the board exactly as they are — this does
                    not end the game or remove anything.
                  </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                  <AlertDialogCancel>Cancel</AlertDialogCancel>
                  <AlertDialogAction onClick={handleQuit}>Quit</AlertDialogAction>
                </AlertDialogFooter>
              </AlertDialogContent>
            </AlertDialog>

            {!notStarted && (
            <AlertDialog>
              <AlertDialogTrigger asChild>
                <Button variant="destructive" disabled={leaving}>Concede</Button>
              </AlertDialogTrigger>
              <AlertDialogContent>
                <AlertDialogHeader>
                  <AlertDialogTitle>Concede as {myPower}?</AlertDialogTitle>
                  <AlertDialogDescription>
                    All of {myPower}&apos;s units are removed from the board immediately and
                    its supply centres become neutral. The other six powers keep playing —
                    this is not a draw and does not end the game. This cannot be undone.
                  </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                  <AlertDialogCancel>Cancel</AlertDialogCancel>
                  <AlertDialogAction onClick={handleConcede}>Concede</AlertDialogAction>
                </AlertDialogFooter>
              </AlertDialogContent>
            </AlertDialog>
            )}
          </div>
        </section>
      )}

      {myPower && !isCreator && state.status === 'ACTIVE' && !notStarted && (
        <p className="text-sm text-muted-foreground mb-6">
          The turn is processed at the deadline, or as soon as every order is in if
          auto-processing is on. Only the game&apos;s creator can process it early.
        </p>
      )}

      {isCreator && state.status === 'ACTIVE' && !notStarted && (
        <section className="mb-6">
          <h2 className="text-lg font-medium mb-2">Process turn</h2>
          <p className="text-sm text-muted-foreground mb-2">
            You created this game, so you can resolve every power&apos;s orders for{' '}
            {state.phase} right now and advance it. {unorderedConsequence(state.phase_type)}{' '}
            This affects all seven powers and cannot be undone.
          </p>
          <AlertDialog>
            <AlertDialogTrigger asChild>
              <Button variant="destructive" disabled={processing}>
                {processing ? 'Processing...' : 'Resolve orders and advance the game'}
              </Button>
            </AlertDialogTrigger>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>Resolve {state.phase} for all powers?</AlertDialogTitle>
                <AlertDialogDescription>
                  This adjudicates every power&apos;s orders for this phase right now, not just
                  yours. {unorderedConsequence(state.phase_type, true)}{' '}
                  This cannot be undone.
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel>Cancel</AlertDialogCancel>
                <AlertDialogAction onClick={handleProcessTurn}>Process turn</AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
        </section>
      )}
    </div>
  )
}

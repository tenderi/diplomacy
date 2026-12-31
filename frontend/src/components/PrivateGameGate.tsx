import { useEffect, useState } from 'react'
import { Link } from 'react-router'
import { apiJson } from '@/api/client'
import { Button } from '@/components/ui/button'
import { TAP_LINK } from '@/lib/touch'
import { cn } from '@/lib/utils'

/** The part of a `GET /games` entry this page needs. Group games are never listed. */
type ListedGame = {
  id: number
  private?: boolean
  random_powers?: boolean
  dummy_powers?: string[]
  players?: { power: string; seated: boolean }[]
}

const POWERS = ['AUSTRIA', 'ENGLAND', 'FRANCE', 'GERMANY', 'ITALY', 'RUSSIA', 'TURKEY']

const FIELD = cn(
  'h-10 rounded-lg border border-input bg-transparent px-2.5 py-1 text-sm',
  'focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring'
)

/**
 * What `/games/:id` shows when the game's reads answer 404 (EU-M3). A game linked
 * to a Telegram group or with a join password is readable only by its players, and
 * to everyone else it looks exactly like a game that does not exist. A password
 * game is still in the public game list, though, so this offers its join form
 * (open powers and the password); after joining, `onJoined` reloads the page.
 */
export function PrivateGameGate({ gameId, onJoined }: { gameId: string; onJoined: () => void }) {
  const [listed, setListed] = useState<ListedGame | null | undefined>(undefined)
  const [power, setPower] = useState('')
  const [password, setPassword] = useState('')
  const [joining, setJoining] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    apiJson<{ games: ListedGame[] }>('/games')
      .then((r) => {
        if (!cancelled) setListed(r.games.find((g) => String(g.id) === gameId && g.private) ?? null)
      })
      .catch(() => {
        if (!cancelled) setListed(null)
      })
    return () => {
      cancelled = true
    }
  }, [gameId])

  async function join() {
    if (!listed) return
    setJoining(true)
    setError('')
    try {
      await apiJson(`/games/${gameId}/join`, {
        method: 'POST',
        body: JSON.stringify({
          ...(listed.random_powers ? {} : { power }),
          join_password: password,
        }),
      })
      onJoined()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Join failed')
    } finally {
      setJoining(false)
    }
  }

  if (listed === undefined) return <div className="p-5">Loading...</div>

  const back = <p><Link to="/games" className={TAP_LINK}>Back to games</Link></p>
  if (listed === null) {
    return (
      <div className="max-w-xl mx-auto">
        <h1 className="text-xl font-semibold mb-2">Game not found</h1>
        <p className="mb-4 text-muted-foreground">
          There is no game {gameId}, or it is private: only its players can see a game that
          belongs to a Telegram group or has a password.
        </p>
        {back}
      </div>
    )
  }

  const taken = new Set((listed.players ?? []).filter((p) => p.seated).map((p) => p.power))
  const dummies = new Set(listed.dummy_powers ?? [])
  const open = POWERS.filter((p) => !taken.has(p) && !dummies.has(p))
  return (
    <div className="max-w-xl mx-auto">
      <h1 className="text-xl font-semibold mb-2">🔒 Private game {gameId}</h1>
      <p className="mb-4 text-muted-foreground">
        Only its players can see this game. Ask its creator for the password to join.
      </p>
      {open.length === 0 ? (
        <p className="mb-4">Every seat is taken.</p>
      ) : (
        <div className="flex flex-wrap items-center gap-2 mb-4">
          {!listed.random_powers && (
            <select value={power} onChange={(e) => setPower(e.target.value)} aria-label="Power to join as" className={FIELD}>
              <option value="">Select power</option>
              {open.map((p) => (
                <option key={p} value={p}>{p}</option>
              ))}
            </select>
          )}
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="Game password"
            aria-label="Game password"
            autoComplete="off"
            className={FIELD}
          />
          <Button onClick={join} disabled={(!power && !listed.random_powers) || !password || joining}>
            {joining ? 'Joining...' : listed.random_powers ? 'Join (random power)' : 'Join'}
          </Button>
        </div>
      )}
      {error && <p role="alert" className="mb-4 text-sm text-red-600">{error}</p>}
      {back}
    </div>
  )
}

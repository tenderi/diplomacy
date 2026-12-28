import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, within, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter, Routes, Route } from 'react-router'
import { AuthContext } from '@/contexts/AuthContext'
import GameList from './GameList'
import { toast } from 'sonner'

vi.mock('sonner', async (orig) => {
  const mod = await orig<typeof import('sonner')>()
  return { ...mod, toast: Object.assign(vi.fn(), mod.toast, { success: vi.fn(), warning: vi.fn() }) }
})

/** Pick the power the creator joins as (DV4c): Create stays disabled until then. */
function choosePower(container: HTMLElement, power = 'FRANCE') {
  fireEvent.change(within(container).getByRole('combobox', { name: 'Your power' }), { target: { value: power } })
}

const mockUser = {
  id: 1,
  email: 'a@b.com',
  nickname: 'Test',
  telegram_id: null,
  telegram_linked: false,
}

const mockAuth = {
  user: mockUser,
  loading: false,
  login: vi.fn(),
  register: vi.fn(),
  logout: vi.fn(),
  refreshUser: vi.fn(), logoutAll: vi.fn(),
}

describe('GameList', () => {
  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() =>
        Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ games: [] }),
          text: () => Promise.resolve('{"games":[]}'),
        } as Response)
      )
    )
  })

  it('shows Loading initially then content', async () => {
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(within(container).getByText(/loading/i)).toBeInTheDocument()
    await waitFor(() => {
      expect(within(container).getByRole('heading', { name: 'Games', level: 1 })).toBeInTheDocument()
    })
  })

  it('shows empty state and Create new game button when loaded', async () => {
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    await waitFor(() => {
      expect(within(container).getByText(/you are not in any games/i)).toBeInTheDocument()
    })
    expect(within(container).getByRole('button', { name: /create new game/i })).toBeInTheDocument()
  })

  it('says so under All games when there are none', async () => {
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    await waitFor(() => {
      expect(within(container).getByText('No games yet. Create one above.')).toBeInTheDocument()
    })
  })

  it('lists My games before the create form', async () => {
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    const mine = await within(container).findByRole('heading', { name: 'My games' })
    const create = within(container).getByRole('heading', { name: 'Create a game' })
    const button = within(container).getByRole('button', { name: /create new game/i })
    expect(mine.compareDocumentPosition(create) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(mine.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('toggles a create-form checkbox from its label text, and the box is a phone-size target', async () => {
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    const box = await within(container).findByRole('checkbox', { name: /Process each turn as soon as all orders are in/ })
    expect(box).not.toBeChecked()
    fireEvent.click(within(container).getByText(/Process each turn as soon as all orders are in/))
    expect(box).toBeChecked()
    expect(box.className).toContain('size-8')
    expect(box.className).toContain('sm:size-5')
    expect(box.closest('label')?.className).toContain('!min-h-11')
  })

  it('shows my games when API returns data', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        if (url.includes('/users/me/games'))
          return Promise.resolve({
            ok: true,
            json: () =>
              Promise.resolve({
                games: [
                  {
                    game_id: 1,
                    map_name: 'standard',
                    power: 'FRANCE',
                    current_turn: 2,
                    phase_code: 'S1901M',
                    status: 'active',
                  },
                ],
              }),
            text: () => Promise.resolve('{"games":[{"game_id":1,"map_name":"standard","power":"FRANCE","current_turn":2,"status":"active"}]}'),
          } as Response)
        if (url.includes('/games') && !url.includes('/users/me'))
          return Promise.resolve({
            ok: true,
            json: () => Promise.resolve({ games: [] }),
            text: () => Promise.resolve('{"games":[]}'),
          } as Response)
        return Promise.resolve({ ok: false, status: 401 })
      })
    )
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    await waitFor(() => {
      expect(within(container).getByRole('link', { name: 'Game 1 — FRANCE — Spring 1901' })).toBeInTheDocument()
    })
  })

  it('creating a game opens it', async () => {
    vi.stubGlobal('fetch', vi.fn((url: string, opts?: RequestInit) =>
      Promise.resolve({
        ok: true,
        json: () => Promise.resolve(opts?.method === 'POST' && url.includes('/games/create') ? { game_id: '99' } : { games: [] }),
      } as Response)
    ))
    const { container } = render(
      <MemoryRouter initialEntries={['/games']}>
        <AuthContext.Provider value={mockAuth}>
          <Routes>
            <Route path="/games" element={<GameList />} />
            <Route path="/games/:gameId" element={<p>game page</p>} />
          </Routes>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    await within(container).findByRole('button', { name: /create new game/i })
    choosePower(container)
    fireEvent.click(within(container).getByRole('button', { name: /create new game/i }))
    expect(await within(container).findByText('game page')).toBeInTheDocument()
  })

  it.each([
    ['Public', false],
    ['Anonymous', true],
  ])('creates a %s game when that naming is picked', async (label, anonymous) => {
    const posts: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn((url: string, opts?: RequestInit) => {
      if (opts?.method === 'POST' && url.includes('/games/create')) posts.push(JSON.parse(String(opts.body)))
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve(opts?.method === 'POST' ? { game_id: '99' } : { games: [] }),
      } as Response)
    }))
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    fireEvent.click(await within(container).findByRole('radio', { name: new RegExp(`^${label}`) }))
    choosePower(container)
    fireEvent.click(within(container).getByRole('button', { name: /create new game/i }))
    await waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0].anonymous).toBe(anonymous)
  })

  it.each([
    [false, false],
    [true, true],
  ])('ticked=%s sends random_powers=%s', async (tick, randomPowers) => {
    const posts: Record<string, unknown>[] = []
    vi.stubGlobal('fetch', vi.fn((url: string, opts?: RequestInit) => {
      if (opts?.method === 'POST' && url.includes('/games/create')) posts.push(JSON.parse(String(opts.body)))
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve(opts?.method === 'POST' ? { game_id: '99' } : { games: [] }),
      } as Response)
    }))
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    const box = await within(container).findByRole('checkbox', { name: /assign powers at random/i })
    if (tick) fireEvent.click(box)
    else choosePower(container)
    fireEvent.click(within(container).getByRole('button', { name: /create new game/i }))
    await waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0].random_powers).toBe(randomPowers)
  })

  describe('the creator joins the game they create (DV4c)', () => {
    function renderCreating(seat: unknown) {
      const posts: Record<string, unknown>[] = []
      vi.stubGlobal('fetch', vi.fn((url: string, opts?: RequestInit) => {
        if (opts?.method === 'POST' && url.includes('/games/create')) posts.push(JSON.parse(String(opts.body)))
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve(opts?.method === 'POST' ? { game_id: '99', seat } : { games: [] }),
        } as Response)
      }))
      const { container } = render(
        <MemoryRouter>
          <AuthContext.Provider value={mockAuth}>
            <GameList />
          </AuthContext.Provider>
        </MemoryRouter>
      )
      return { container, posts }
    }

    it('cannot create until the creator chooses their power, and sends it', async () => {
      const { container, posts } = renderCreating({ status: 'ok', power: 'ITALY', reason: null })
      const create = await within(container).findByRole('button', { name: /create new game/i })
      expect(create).toBeDisabled()
      expect(within(container).getByText('Choose your power to create the game.')).toBeInTheDocument()
      choosePower(container, 'ITALY')
      expect(create).toBeEnabled()
      fireEvent.click(create)
      await waitFor(() => expect(posts).toHaveLength(1))
      expect(posts[0].power).toBe('ITALY')
      await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Game created: you play ITALY'))
    })

    it('offers no power to choose in a random-powers game, and names the one dealt', async () => {
      const { container, posts } = renderCreating({ status: 'ok', power: 'TURKEY', reason: null })
      fireEvent.click(await within(container).findByRole('checkbox', { name: /assign powers at random/i }))
      expect(within(container).queryByRole('combobox', { name: 'Your power' })).toBeNull()
      fireEvent.click(within(container).getByRole('button', { name: /create new game/i }))
      await waitFor(() => expect(posts).toHaveLength(1))
      expect('power' in posts[0]).toBe(false)
      await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Game created: you play TURKEY'))
    })

    it('a power left to civil disorder is not offered, and unticks the choice', async () => {
      const { container } = renderCreating(null)
      await within(container).findByRole('button', { name: /create new game/i })
      choosePower(container, 'TURKEY')
      fireEvent.click(within(container).getByLabelText('TURKEY'))
      const select = within(container).getByRole('combobox', { name: 'Your power' }) as HTMLSelectElement
      expect(select.value).toBe('')
      expect([...select.options].map((o) => o.value)).toEqual(['', 'AUSTRIA', 'ENGLAND', 'FRANCE', 'GERMANY', 'ITALY', 'RUSSIA'])
    })

    it('a creator who was not seated is told why', async () => {
      const { container } = renderCreating({ status: 'not_seated', power: null, reason: 'Power already taken' })
      await within(container).findByRole('button', { name: /create new game/i })
      choosePower(container)
      fireEvent.click(within(container).getByRole('button', { name: /create new game/i }))
      await waitFor(() =>
        expect(toast.warning).toHaveBeenCalledWith("Game created, but you weren't seated: Power already taken"),
      )
    })
  })

  it('a refused create says why and stays on the list', async () => {
    vi.stubGlobal('fetch', vi.fn((_url: string, opts?: RequestInit) =>
      Promise.resolve(opts?.method === 'POST'
        ? ({ ok: false, status: 400, text: () => Promise.resolve('{"detail":"Leave at least one power to a human"}') } as Response)
        : ({ ok: true, json: () => Promise.resolve({ games: [] }) } as Response))
    ))
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    await within(container).findByRole('button', { name: /create new game/i })
    choosePower(container)
    fireEvent.click(within(container).getByRole('button', { name: /create new game/i }))
    expect(await within(container).findByText('Leave at least one power to a human')).toBeInTheDocument()
  })

  it('lists every open game with its seats and a lock on private ones', async () => {
    vi.stubGlobal('fetch', vi.fn((url: string) =>
      Promise.resolve({
        ok: true,
        json: () => Promise.resolve(url.includes('/users/me/games') ? { games: [] } : {
          games: [
            { id: 5, map_name: 'standard', player_count: 3, max_players: 5, current_turn: 0, private: true },
            { id: 6, map_name: 'standard', player_count: 7, current_turn: 4, phase_code: 'F1902M', private: false },
          ],
        }),
      } as Response)
    ))
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(await within(container).findByRole('link', { name: '🔒 Game 5 — standard — 3/5 — turn 0' })).toHaveAttribute('href', '/games/5')
    expect(within(container).getByRole('link', { name: 'Game 6 — standard — 7/7 — Fall 1902' })).toBeInTheDocument()
  })

  it('sends the powers ticked for civil disorder with the create request (W9)', async () => {
    const fetchMock = vi.fn((url: string, opts?: RequestInit) => {
      if (opts?.method === 'POST' && url.includes('/games/create'))
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ game_id: '99' }),
          text: () => Promise.resolve('{"game_id":"99"}'),
        } as Response)
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ games: [] }),
        text: () => Promise.resolve('{"games":[]}'),
      } as Response)
    })
    vi.stubGlobal('fetch', fetchMock)
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    const turkey = await within(container).findByLabelText('TURKEY')
    fireEvent.click(turkey)
    fireEvent.click(within(container).getByLabelText('ITALY'))
    choosePower(container)
    fireEvent.click(within(container).getByRole('button', { name: /create new game/i }))
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([u, o]) => String(u).includes('/games/create') && o?.method === 'POST')
      expect(call).toBeDefined()
      expect(JSON.parse(String(call![1]!.body)).dummy_powers).toEqual(['TURKEY', 'ITALY'])
    })
  })

  it('has 44px tap targets for Home and the create-form rows', async () => {
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    const box = await within(container).findByRole('checkbox', { name: /assign powers at random/i })
    expect(within(container).getByRole('link', { name: 'Home' }).className).toContain('min-h-11')
    expect(box.closest('label')?.className).toContain('min-h-11')
    expect(within(container).getByRole('radio', { name: /anonymous/i }).closest('label')?.className).toContain('min-h-11')
    fireEvent.click(within(container).getByText(/assign powers at random/i))
    expect(box).toBeChecked()
  })

  it('makes each whole game card the link, and tapping label text toggles its checkbox (EL2)', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        const games = url.includes('/users/me/games')
          ? [{ game_id: 1, map_name: 'standard', power: 'FRANCE', current_turn: 2, phase_code: 'S1901M', status: 'active' }]
          : [{ id: 2, map_name: 'standard', player_count: 1, max_players: 7, current_turn: 0, phase_code: 'S1901M', status: 'active' }]
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ games }),
          text: () => Promise.resolve(JSON.stringify({ games })),
        } as Response)
      })
    )
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    const mine = await within(container).findByRole('link', { name: /Game 1 — FRANCE/ })
    expect(mine.getAttribute('href')).toBe('/games/1')
    expect(mine.querySelector('[data-slot="card"]')).not.toBeNull()
    const all = await within(container).findByRole('link', { name: /Game 2 — standard/ })
    expect(all.getAttribute('href')).toBe('/games/2')
    expect(all.querySelector('[data-slot="card"]')).not.toBeNull()
    expect(within(container).getByLabelText('Private game password').className).toContain('h-10')
    const turkey = within(container).getByRole('checkbox', { name: 'TURKEY' })
    fireEvent.click(turkey.closest('label') as HTMLElement)
    expect(turkey).toBeChecked()
    expect(turkey.closest('label')?.className).toContain('min-h-11')
  })

  it('tags a completed game Finished in both lists (EX3)', async () => {
    const mine = [
      { game_id: 14, map_name: 'standard', power: 'FRANCE', current_turn: 9, phase_code: 'F1902M', status: 'completed' },
      { game_id: 15, map_name: 'standard', power: 'ITALY', current_turn: 2, phase_code: 'F1901M', status: 'active' },
    ]
    const all = [{ id: 14, map_name: 'standard', current_turn: 9, phase_code: 'F1902M', status: 'completed', player_count: 7 }]
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        const body = url.includes('/users/me/games') ? { games: mine } : { games: all }
        return Promise.resolve({ ok: true, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body)) } as Response)
      })
    )
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <GameList />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    const c = within(container)
    expect(await c.findByText('Game 14 — FRANCE — Fall 1902 — Finished')).toBeInTheDocument()
    expect(c.getByText('Game 15 — ITALY — Fall 1901')).toBeInTheDocument()
    expect(c.getByText('Game 14 — standard — 7/7 — Fall 1902 — Finished')).toBeInTheDocument()
  })
})

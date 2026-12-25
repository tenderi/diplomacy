import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { PrivateGameGate } from './PrivateGameGate'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

function jsonResponse(body: unknown, status = 200): Promise<Response> {
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(JSON.stringify(body)),
  } as Response)
}

const PRIVATE_GAME = {
  id: 7,
  private: true,
  dummy_powers: ['TURKEY'],
  players: [
    { power: 'FRANCE', seated: true },
    { power: 'ENGLAND', seated: false },
  ],
}

function renderGate(onJoined = vi.fn()) {
  const { container } = render(
    <MemoryRouter>
      <PrivateGameGate gameId="7" onJoined={onJoined} />
    </MemoryRouter>
  )
  return { container, onJoined }
}

describe('PrivateGameGate', () => {
  it('says a game that is not in the list is missing or private, and links back', async () => {
    vi.stubGlobal('fetch', vi.fn(() => jsonResponse({ games: [{ id: 8, private: false }] })))
    const { container } = renderGate()
    expect(await within(container).findByText('Game not found')).toBeInTheDocument()
    expect(within(container).getByText(/There is no game 7, or it is private/)).toBeInTheDocument()
    expect(within(container).getByRole('link', { name: 'Back to games' })).toHaveAttribute('href', '/games')
    expect(within(container).queryByRole('button', { name: 'Join' })).toBeNull()
  })

  it('offers a listed password game\'s open powers and joins it with the password', async () => {
    const posts: { url: string; body: unknown }[] = []
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string, init?: RequestInit) => {
        if (init?.method === 'POST') {
          posts.push({ url, body: JSON.parse(String(init.body)) })
          return jsonResponse({ status: 'ok' })
        }
        return jsonResponse({ games: [PRIVATE_GAME] })
      })
    )
    const { container, onJoined } = renderGate()
    const select = await within(container).findByRole('combobox', { name: 'Power to join as' })
    const options = within(select).getAllByRole('option').map((o) => o.textContent)
    expect(options).toEqual(['Select power', 'AUSTRIA', 'ENGLAND', 'GERMANY', 'ITALY', 'RUSSIA'])
    const join = within(container).getByRole('button', { name: 'Join' })
    fireEvent.change(select, { target: { value: 'ENGLAND' } })
    expect(join).toBeDisabled()
    fireEvent.change(within(container).getByLabelText('Game password'), { target: { value: 'secret' } })
    fireEvent.click(join)
    await waitFor(() => expect(onJoined).toHaveBeenCalledTimes(1))
    expect(posts).toEqual([{ url: '/api/games/7/join', body: { power: 'ENGLAND', join_password: 'secret' } }])
  })

  it('shows the refusal when the password is wrong', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((_url: string, init?: RequestInit) =>
        init?.method === 'POST'
          ? jsonResponse({ detail: 'Wrong join password' }, 403)
          : jsonResponse({ games: [{ ...PRIVATE_GAME, random_powers: true }] })
      )
    )
    const { container, onJoined } = renderGate()
    fireEvent.change(await within(container).findByLabelText('Game password'), { target: { value: 'nope' } })
    fireEvent.click(within(container).getByRole('button', { name: 'Join (random power)' }))
    expect(await within(container).findByRole('alert')).toHaveTextContent('Wrong join password')
    expect(onJoined).not.toHaveBeenCalled()
  })

  it('treats a failed list read as a missing game', async () => {
    vi.stubGlobal('fetch', vi.fn(() => jsonResponse({ detail: 'down' }, 500)))
    const { container } = renderGate()
    expect(await within(container).findByText('Game not found')).toBeInTheDocument()
  })
})

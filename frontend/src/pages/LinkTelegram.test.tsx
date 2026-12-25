import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, within, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { AuthContext } from '@/contexts/AuthContext'
import LinkTelegram from './LinkTelegram'

describe('LinkTelegram', () => {
  const mockUser = {
    id: 1,
    email: 'a@b.com',
    nickname: 'Test',
    telegram_id: null,
    telegram_linked: false,
  }

  const mockAuth = (overrides?: Partial<{ telegram_linked: boolean }>) => ({
    user: { ...mockUser, ...overrides },
    loading: false,
    login: vi.fn(),
    register: vi.fn(),
    logout: vi.fn(),
    refreshUser: vi.fn(), logoutAll: vi.fn(),
  })

  beforeEach(() => {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.resolve({ ok: false, status: 401 }))
    )
  })

  it('shows code after generate success', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        if (url.includes('/auth/me/link_code'))
          return Promise.resolve({
            ok: true,
            json: () => Promise.resolve({ code: 'ABC123', expires_in_seconds: 300 }),
            text: () => Promise.resolve('{"code":"ABC123","expires_in_seconds":300}'),
          } as Response)
        return Promise.resolve({ ok: false, status: 401 })
      })
    )
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth()}>
          <LinkTelegram />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    fireEvent.click(within(container).getByRole('button', { name: /generate link code/i }))
    await waitFor(() => {
      expect(within(container).getByText('ABC123')).toBeInTheDocument()
    })
  })

  function mockLinkCode(body: Record<string, unknown>) {
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        if (url.includes('/auth/me/link_code'))
          return Promise.resolve({
            ok: true,
            json: () => Promise.resolve(body),
            text: () => Promise.resolve(JSON.stringify(body)),
          } as Response)
        return Promise.resolve({ ok: false, status: 401 })
      })
    )
  }

  async function generate() {
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth()}>
          <LinkTelegram />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    fireEvent.click(within(container).getByRole('button', { name: /generate link code/i }))
    await waitFor(() => expect(within(container).getByText('ABC123')).toBeInTheDocument())
    return container
  }

  it('links t.me/<bot> from the bot_username in the link-code response', async () => {
    mockLinkCode({ code: 'ABC123', expires_in_seconds: 300, bot_username: 'TestBot' })
    const container = await generate()
    expect(within(container).getAllByRole('link', { name: '@TestBot' })[0]).toHaveAttribute('href', 'https://t.me/TestBot')
  })

  it('says just "the bot" when the response has no bot_username', async () => {
    mockLinkCode({ code: 'ABC123', expires_in_seconds: 300 })
    const container = await generate()
    expect(within(container).queryByRole('link', { name: /@/ })).toBeNull()
    expect(within(container).getAllByText(/with the bot/).length).toBeGreaterThan(0)
  })

  it('shows already linked when user has telegram_linked', () => {
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth({ telegram_linked: true })}>
          <LinkTelegram />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(within(container).getByText(/already linked to telegram/i)).toBeInTheDocument()
    expect(within(container).getByRole('button', { name: /unlink telegram/i })).toBeInTheDocument()
  })

  it('unlinking calls the API and refreshes who you are', async () => {
    const auth = mockAuth({ telegram_linked: true })
    const fetchMock = vi.fn(() =>
      Promise.resolve({ ok: true, json: () => Promise.resolve({ status: 'ok', message: 'Unlinked' }) } as Response)
    )
    vi.stubGlobal('fetch', fetchMock)
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={auth}>
          <LinkTelegram />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    fireEvent.click(within(container).getByRole('button', { name: /unlink telegram/i }))
    await waitFor(() => expect(auth.refreshUser).toHaveBeenCalledTimes(1))
    expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining('/auth/me/unlink_telegram'), expect.objectContaining({ method: 'POST' }))
  })

  it.each([
    [true, /unlink telegram/i, 'Could not unlink right now'],
    [false, /generate link code/i, 'Too many codes requested'],
  ])('a failure says why (linked: %s)', async (linked, button, detail) => {
    vi.stubGlobal('fetch', vi.fn(() =>
      Promise.resolve({ ok: false, status: 429, text: () => Promise.resolve(JSON.stringify({ detail })) } as Response)
    ))
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth({ telegram_linked: linked })}>
          <LinkTelegram />
        </AuthContext.Provider>
      </MemoryRouter>
    )
    fireEvent.click(within(container).getByRole('button', { name: button }))
    expect(await within(container).findByText(detail)).toBeInTheDocument()
  })
})

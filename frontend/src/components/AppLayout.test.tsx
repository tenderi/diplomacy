import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, within, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { AuthContext, AuthProvider } from '@/contexts/AuthContext'
import { AppLayout, SOURCE_URL } from './AppLayout'
import { clearTokens } from '@/api/client'

describe('AppLayout', () => {
  beforeEach(() => {
    clearTokens()
    const store: Record<string, string> = {}
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => store[k] ?? null,
      setItem: (k: string, v: string) => {
        store[k] = v
      },
      removeItem: (k: string) => {
        delete store[k]
      },
      length: 0,
      key: () => null,
      clear: () => {},
    })
    vi.stubGlobal(
      'fetch',
      vi.fn(() => Promise.resolve({ ok: false, status: 401 }))
    )
  })

  it('shows Login and Register links when user is null', async () => {
    const { container } = render(
      <MemoryRouter>
        <AuthProvider>
          <AppLayout>
            <div>Content</div>
          </AppLayout>
        </AuthProvider>
      </MemoryRouter>
    )
    await waitFor(() => {
      expect(within(container).getByRole('link', { name: /login/i })).toBeInTheDocument()
      expect(within(container).getByRole('link', { name: /register/i })).toBeInTheDocument()
    })
  })

  it('shows Games, Link Telegram, Logout when user is set', () => {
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
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <AppLayout>
            <div>Content</div>
          </AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(within(container).getByRole('link', { name: /games/i })).toBeInTheDocument()
    expect(within(container).getByRole('link', { name: /link telegram/i })).toBeInTheDocument()
    expect(within(container).getByRole('button', { name: /logout/i })).toBeInTheDocument()
  })

  it('keeps the phone header to one row: links sit behind a Menu button', () => {
    const mockAuth = {
      user: { id: 1, email: 'a@b.com', nickname: 'Test', telegram_id: null, telegram_linked: false },
      loading: false,
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
      refreshUser: vi.fn(), logoutAll: vi.fn(),
    }
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <AppLayout>
            <div>Content</div>
          </AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    const c = within(container)
    expect(c.getByTestId('header-links')).toHaveClass('hidden', 'sm:flex')
    expect(c.queryByTestId('mobile-menu')).toBeNull()
    const menu = c.getByRole('button', { name: 'Menu' })
    expect(menu).toHaveClass('sm:hidden')
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(menu)
    expect(menu).toHaveAttribute('aria-expanded', 'true')
    const panel = within(c.getByTestId('mobile-menu'))
    expect(panel.getByRole('link', { name: 'Games' })).toHaveAttribute('href', '/games')
    expect(panel.getByRole('link', { name: 'Sandbox' })).toHaveAttribute('href', '/sandbox')
    expect(panel.getByRole('link', { name: 'Link Telegram' })).toHaveAttribute('href', '/link-telegram')
    fireEvent.click(panel.getByRole('link', { name: 'Games' }))
    expect(c.queryByTestId('mobile-menu')).toBeNull()
    expect(c.getByRole('link', { name: /source code/i })).toHaveAttribute('href', SOURCE_URL)
  })

  it('shows Loading in nav when loading is true', () => {
    const mockAuth = {
      user: null,
      loading: true,
      login: vi.fn(),
      register: vi.fn(),
      logout: vi.fn(),
      refreshUser: vi.fn(), logoutAll: vi.fn(),
    }
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={mockAuth}>
          <AppLayout>
            <div>Content</div>
          </AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(within(container).getByText(/loading/i)).toBeInTheDocument()
  })

  it('links to the source code in the footer (AGPL section 13)', () => {
    const auth = {
      user: null, loading: false, login: vi.fn(), register: vi.fn(), logout: vi.fn(), refreshUser: vi.fn(), logoutAll: vi.fn(),
    }
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={auth}>
          <AppLayout><p>page</p></AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(within(container).getByRole('link', { name: /source code/i })).toHaveAttribute('href', SOURCE_URL)
    expect(within(container).getByText(/GNU AGPL v3 or later/i)).toBeInTheDocument()
  })

  it('offers feedback to a signed-in user, about the game on screen', () => {
    const auth = {
      user: { id: 1, email: 'a@b.com', nickname: 'Test', telegram_id: null, telegram_linked: false },
      loading: false, login: vi.fn(), register: vi.fn(), logout: vi.fn(), refreshUser: vi.fn(), logoutAll: vi.fn(),
    }
    const onGame = render(
      <MemoryRouter initialEntries={['/games/42']}>
        <AuthContext.Provider value={auth}>
          <AppLayout><p>page</p></AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(within(onGame.container).getByRole('link', { name: /send feedback/i })).toHaveAttribute('href', '/feedback?game=42')
    onGame.unmount()
    const elsewhere = render(
      <MemoryRouter initialEntries={['/games']}>
        <AuthContext.Provider value={auth}>
          <AppLayout><p>page</p></AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(within(elsewhere.container).getByRole('link', { name: /send feedback/i })).toHaveAttribute('href', '/feedback')
  })

  it('shows no feedback link when signed out', () => {
    const auth = {
      user: null, loading: false, login: vi.fn(), register: vi.fn(), logout: vi.fn(), refreshUser: vi.fn(), logoutAll: vi.fn(),
    }
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={auth}>
          <AppLayout><p>page</p></AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(within(container).queryByRole('link', { name: /send feedback/i })).toBeNull()
  })

  it.each([
    ['Test', 'Test'],
    [null, 'Set a nickname'],
  ])('header shows nickname %s as the link "%s" to the form', (nickname, label) => {
    const auth = {
      user: { id: 1, email: 'a@b.com', nickname, telegram_id: null, telegram_linked: false },
      loading: false, login: vi.fn(), register: vi.fn(), logout: vi.fn(), refreshUser: vi.fn(), logoutAll: vi.fn(),
    }
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={auth}>
          <AppLayout><p>page</p></AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    expect(within(container).getByRole('link', { name: label })).toHaveAttribute('href', '/')
  })

  it('Log out everywhere calls logoutAll, from the header and the phone menu', () => {
    const logoutAll = vi.fn(() => Promise.resolve())
    const auth = {
      user: { id: 1, email: 'a@b.com', nickname: 'Test', telegram_id: null, telegram_linked: false },
      loading: false, login: vi.fn(), register: vi.fn(), logout: vi.fn(), refreshUser: vi.fn(), logoutAll,
    }
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={auth}>
          <AppLayout><p>page</p></AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    const c = within(container)
    fireEvent.click(within(c.getByTestId('header-links')).getByRole('button', { name: 'Log out everywhere' }))
    expect(logoutAll).toHaveBeenCalledTimes(1)
    fireEvent.click(c.getByRole('button', { name: 'Menu' }))
    fireEvent.click(within(c.getByTestId('mobile-menu')).getByRole('button', { name: 'Log out everywhere' }))
    expect(logoutAll).toHaveBeenCalledTimes(2)
    expect(auth.logout).not.toHaveBeenCalled()
  })

  it('Log out everywhere says so when the server could not be reached', async () => {
    const alert = vi.fn()
    vi.stubGlobal('alert', alert)
    const auth = {
      user: { id: 1, email: 'a@b.com', nickname: 'Test', telegram_id: null, telegram_linked: false },
      loading: false, login: vi.fn(), register: vi.fn(), logout: vi.fn(), refreshUser: vi.fn(),
      logoutAll: vi.fn(() => Promise.reject(new Error('offline'))),
    }
    const { container } = render(
      <MemoryRouter>
        <AuthContext.Provider value={auth}>
          <AppLayout><p>page</p></AppLayout>
        </AuthContext.Provider>
      </MemoryRouter>
    )
    fireEvent.click(within(within(container).getByTestId('header-links')).getByRole('button', { name: 'Log out everywhere' }))
    await waitFor(() =>
      expect(alert).toHaveBeenCalledWith('Could not reach the server: you are logged out here, but other devices may still be signed in.')
    )
  })
})


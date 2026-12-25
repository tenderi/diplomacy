import { useState } from 'react'
import { Link, useLocation } from 'react-router'
import { useAuth } from '@/contexts/AuthContext'
import { Button } from '@/components/ui/button'
import { LinkTelegramButton } from '@/components/LinkTelegramButton'

export const SOURCE_URL = 'https://github.com/tenderi/diplomacy'

export function AppLayout({ children }: { children: React.ReactNode }) {
  const { user, loading, logout, logoutAll } = useAuth()
  const logoutEverywhere = (
    <Button
      variant="ghost"
      size="sm"
      title="End every session of this account, on all devices"
      onClick={() => {
        logoutAll().catch(() =>
          window.alert('Could not reach the server: you are logged out here, but other devices may still be signed in.')
        )
      }}
    >
      Log out everywhere
    </Button>
  )
  const [menuOpen, setMenuOpen] = useState(false)
  // On a game page, feedback is about that game.
  const gameMatch = useLocation().pathname.match(/^\/games\/([^/]+)/)
  // The game page puts the map beside the orders, so it uses the whole window (DP4).
  const width = gameMatch ? 'max-w-[90rem]' : 'max-w-4xl'
  const feedbackTo = gameMatch ? `/feedback?game=${encodeURIComponent(gameMatch[1])}` : '/feedback'

  return (
    <div className="min-h-screen flex flex-col">
      <header className="border-b border-border bg-card px-4 py-3">
        <div className={`${width} mx-auto flex flex-wrap items-center justify-between gap-3`}>
          <Link to="/" className="inline-flex min-h-10 items-center text-lg font-semibold text-foreground hover:text-primary sm:min-h-0">
            Diplomacy
          </Link>
          <nav className="contents">
            {loading ? (
              <span className="text-muted-foreground text-sm">Loading...</span>
            ) : user ? (
              <>
                <div data-testid="header-links" className="order-2 hidden items-center gap-2 sm:flex">
                  <Button variant="ghost" size="sm" asChild>
                    <Link to="/games">Games</Link>
                  </Button>
                  <Button variant="ghost" size="sm" asChild>
                    <Link to="/sandbox">Sandbox</Link>
                  </Button>
                  <Button variant="ghost" size="sm" asChild>
                    {user.nickname ? (
                      <Link to="/" title="Change your nickname" className="max-w-[10rem] truncate">{user.nickname}</Link>
                    ) : (
                      <Link to="/">Set a nickname</Link>
                    )}
                  </Button>
                  <LinkTelegramButton variant="ghost" size="sm" />
                  {logoutEverywhere}
                </div>
                <Button
                  variant="outline"
                  size="sm"
                  className="order-3 ml-auto sm:hidden"
                  aria-label="Menu"
                  aria-expanded={menuOpen}
                  aria-controls="mobile-menu"
                  onClick={() => setMenuOpen((o) => !o)}
                >
                  {menuOpen ? 'Close' : 'Menu'}
                </Button>
                {menuOpen && (
                  <div id="mobile-menu" data-testid="mobile-menu" className="order-last flex w-full flex-col items-start gap-1 sm:hidden" onClick={() => setMenuOpen(false)}>
                  <Button variant="ghost" size="sm" asChild>
                    <Link to="/games">Games</Link>
                  </Button>
                  <Button variant="ghost" size="sm" asChild>
                    <Link to="/sandbox">Sandbox</Link>
                  </Button>
                  <Button variant="ghost" size="sm" asChild>
                    {user.nickname ? (
                      <Link to="/" title="Change your nickname" className="max-w-[10rem] truncate">{user.nickname}</Link>
                    ) : (
                      <Link to="/">Set a nickname</Link>
                    )}
                  </Button>
                  <LinkTelegramButton variant="ghost" size="sm" />
                  {logoutEverywhere}
                  </div>
                )}
                <Button variant="outline" size="sm" onClick={logout} className="order-4">
                  Logout
                </Button>
              </>
            ) : (
              <>
                <Button variant="ghost" size="sm" asChild>
                  <Link to="/login">Login</Link>
                </Button>
                <Button variant="default" size="sm" asChild>
                  <Link to="/register">Register</Link>
                </Button>
              </>
            )}
          </nav>
        </div>
      </header>
      <main className={`flex-1 ${width} w-full mx-auto px-4 py-6`}>
        {children}
      </main>
      {/* The AGPL (section 13) requires offering the source to everyone who uses
          the program over a network. A modified deployment must point this at
          its own source. */}
      <footer className="border-t border-border px-4 py-3 text-xs text-muted-foreground [&_a]:inline-flex [&_a]:min-h-10 [&_a]:items-center sm:[&_a]:min-h-0">
        <div className={`${width} mx-auto flex flex-wrap items-center gap-x-3 gap-y-0 sm:gap-y-1`}>
          {user && (
            <Link to={feedbackTo} className="underline underline-offset-2 hover:text-foreground">
              Send feedback
            </Link>
          )}
          <span>Free software under the GNU AGPL v3 or later</span>
          <a href={SOURCE_URL} className="underline underline-offset-2 hover:text-foreground">
            Source code
          </a>
          <span>
            Based on{' '}
            <a
              href="https://github.com/diplomacy/diplomacy"
              className="underline underline-offset-2 hover:text-foreground"
            >
              diplomacy/diplomacy
            </a>
          </span>
        </div>
      </footer>
    </div>
  )
}

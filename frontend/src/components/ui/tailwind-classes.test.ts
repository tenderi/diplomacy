// @vitest-environment node
import { compile } from 'tailwindcss'
import preflight from 'tailwindcss/preflight.css?raw'
import tailwind from 'tailwindcss/index.css?raw'
import theme from 'tailwindcss/theme.css?raw'
import utilities from 'tailwindcss/utilities.css?raw'
import { beforeAll, describe, expect, it } from 'vitest'
import indexCss from '../../index.css?raw'

// Tailwind silently drops any class it cannot generate (no ring, no destructive
// colour, no focus style). Run it with the app's own stylesheet on the ui sources and
// require a rule for every variant/opacity/arbitrary class they use.
const raw = import.meta.glob<string>(['./*.tsx', '!./sonner.tsx', '!./*.test.tsx'], {
  query: '?raw',
  import: 'default',
  eager: true,
})
const sources = Object.values(raw)
const stylesheets: Record<string, string> = {
  tailwindcss: tailwind,
  './preflight.css': preflight,
  './theme.css': theme,
  './utilities.css': utilities,
}

const esc = (c: string): string => c.replace(/[^a-zA-Z0-9_-]/g, (ch) => `\\${ch}`)

function utilityTokens(): string[] {
  const out = new Set<string>()
  for (const src of sources) {
    for (const m of src.matchAll(/"([^"\n]*)"/g)) {
      for (const t of m[1].split(/\s+/)) {
        if (/^(group|peer)\//.test(t) || t.startsWith('@')) continue
        if (/[:/[(]/.test(t)) out.add(t)
      }
    }
  }
  return [...out]
}

/** The generated rule for one class, from its selector to the closing brace ('' if none). */
function rule(css: string, name: string): string {
  const selector = `.${esc(name)}`
  let start = css.indexOf(selector)
  // `.p-1` is also the start of `.p-10`.
  while (start >= 0 && /[\w\\-]/.test(css[start + selector.length])) start = css.indexOf(selector, start + 1)
  return start < 0 ? '' : css.slice(start, css.indexOf('\n  }\n', start))
}

let css = ''
beforeAll(async () => {
  const compiler = await compile(indexCss, {
    loadStylesheet: async (id, base) => ({ path: id, base, content: stylesheets[id] ?? '' }),
  })
  css = compiler.build([...utilityTokens(), 'bg-no-such-colour/50'])
})

describe('shadcn ui classes under Tailwind', () => {
  it('generates a rule for every variant, opacity and arbitrary class', () => {
    const tokens = utilityTokens()
    expect(tokens.length).toBeGreaterThan(100)
    expect(tokens.filter((t) => !rule(css, t))).toEqual([])
    expect(rule(css, 'bg-no-such-colour/50')).toBe('')
  })

  it('draws a visible focus ring on inputs and buttons', () => {
    expect(rule(css, 'focus-visible:ring-ring/50')).toContain(':focus-visible {')
    expect(rule(css, 'focus-visible:ring-ring/50')).toContain('color-mix(in oklab, var(--ring) 50%, transparent)')
    expect(rule(css, 'focus-visible:ring-[3px]')).toContain('3px')
  })

  it('colours the destructive and invalid states', () => {
    expect(rule(css, 'bg-destructive/10')).toContain('color-mix(in oklab, var(--destructive) 10%, transparent)')
    expect(rule(css, 'aria-[invalid=true]:border-destructive')).toMatch(/\[aria-invalid="?true"?\] \{/)
  })
})

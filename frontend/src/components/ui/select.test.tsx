import { describe, it, expect, afterEach } from 'vitest'
import { render, cleanup } from '@testing-library/react'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from './select'

afterEach(() => cleanup())

// jsdom has no scrollIntoView, which Radix calls when it opens.
Element.prototype.scrollIntoView = () => {}

describe('SelectContent (EM2)', () => {
  it('is capped to the viewport so a long option cannot clip at the right edge', () => {
    render(
      <Select open value="a">
        <SelectTrigger><SelectValue /></SelectTrigger>
        <SelectContent>
          <SelectItem value="a">A very long order option that would overflow a phone</SelectItem>
        </SelectContent>
      </Select>,
    )
    const content = document.querySelector('[data-slot="select-content"]')
    expect(content?.className).toContain('max-w-[calc(100vw-1rem)]')
  })
})

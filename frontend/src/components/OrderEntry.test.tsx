import { useState } from 'react'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeAll, describe, expect, it } from 'vitest'
import { type OrderResultEntry } from '@/lib/resultText'
import { groupLegalOrdersByType, parseLegalOrder } from '@/lib/orderParsing'
import { adjustmentSlotLabel, BuildOrdersSection, ResultList, UnitOrdersSection, describeTarget } from './OrderEntry'

function disband(unit: string, civil_disorder: boolean): OrderResultEntry {
  return {
    order: { type: 'DISBAND', power: 'GERMANY', unit },
    result: 'DISBAND',
    dislodged: false,
    retreat_options: [],
    civil_disorder,
    power: 'GERMANY',
    order_str: `D A ${unit}`,
  }
}

describe('ResultList', () => {
  it('tells a civil-disorder disband from an ordered one', () => {
    const { container } = render(
      <ResultList entries={[disband('MUN', true), disband('BER', false)]} showPower />
    )
    const items = within(container).getAllByRole('listitem')
    expect(items).toHaveLength(2)
    expect(items[0].textContent).toBe(
      'GERMANY: D A MUNDisbanded by civil disorder: too few disbands were ordered, so the unit farthest from its home centres was removed.'
    )
    expect(items[1].textContent).toBe('GERMANY: D A BERUnit was disbanded.')
  })

  const NAMES = { MUN: 'Munich', STP: 'St Petersburg' }
  it('reads a dislodged hold as held, not holds', () => {
    const entry: OrderResultEntry = {
      order: { type: 'HOLD', power: 'GERMANY', unit: 'MUN' },
      result: 'DISLODGED',
      dislodged: true,
      retreat_options: [],
      power: 'GERMANY',
      order_str: 'A MUN H',
    }
    const { container } = render(<ResultList entries={[entry]} provinceNames={NAMES} />)
    const text = within(container).getByRole('listitem').textContent
    expect(text).toContain('A MUN HUnit was dislodged.Army Munich held')
    expect(text).not.toContain('holds')
  })

  it('keeps the coast on a build result', () => {
    const entry: OrderResultEntry = {
      order: { type: 'BUILD', power: 'RUSSIA', location: 'STP/SC', kind: 'F' },
      result: 'BUILD',
      dislodged: false,
      retreat_options: [],
      power: 'RUSSIA',
      order_str: 'BUILD F STP/SC',
    }
    const { container } = render(<ResultList entries={[entry]} provinceNames={NAMES} />)
    expect(within(container).getByRole('listitem').textContent).toBe(
      'BUILD F STP/SCBuild succeeded.Build fleet St Petersburg (south coast)'
    )
  })
})

const GROUPED_ORDERS = [
  'F EDI H',
  'F EDI - CLY',
  'F EDI - NTH',
  'F EDI S F LON - NTH',
  'F EDI S A LVP H',
]

function Harness({
  names = {},
  phaseCode,
  onIncompleteChange,
  saved,
}: {
  saved?: string[]
  names?: Record<string, string>
  phaseCode?: string
  onIncompleteChange?: (units: string[]) => void
}) {
  const [orders, setOrders] = useState<Record<string, string>>({})
  return (
    <UnitOrdersSection
      phase="Movement"
      myUnits={[{ unit_type: 'F', province: 'EDI' }]}
      orderByUnit={orders}
      setOrderByUnit={setOrders}
      legalOrdersByUnit={{
        'F EDI': { orders: GROUPED_ORDERS, grouped: groupLegalOrdersByType(GROUPED_ORDERS) },
      }}
      loading={false}
      onSubmit={() => {}}
      provinceNames={names}
      phaseCode={phaseCode}
      onIncompleteChange={onIncompleteChange}
      savedOrders={saved}
    />
  )
}

afterEach(cleanup)

beforeAll(() => {
  Element.prototype.hasPointerCapture ??= () => false
  Element.prototype.setPointerCapture ??= () => {}
  Element.prototype.releasePointerCapture ??= () => {}
  Element.prototype.scrollIntoView ??= () => {}
})

function open(name: string) {
  fireEvent.keyDown(screen.getByRole('combobox', { name }), { key: 'Enter' })
}

function submitDisabled(): boolean {
  return (screen.getByRole('button', { name: 'Submit orders' }) as HTMLButtonElement).disabled
}

describe('UnitOrdersSection', () => {
  it('shows an unordered unit as holding', () => {
    render(<Harness />)
    expect(screen.getByRole('combobox', { name: 'Order type for F EDI' }).textContent).toBe(
      'No order (holds)'
    )
  })

  it('says nothing is submitted yet when the server holds no orders', () => {
    render(<Harness saved={[]} />)
    expect(screen.getByText('No orders submitted yet')).toBeTruthy()
    expect(screen.queryByText('All orders saved')).toBeNull()
    expect(screen.getByRole('button', { name: 'Submit orders' })).toBeTruthy()
  })

  it('marks unsaved changes, and "All orders saved" only when the saved set is what a submit sends', async () => {
    // F EDI is saved as moving; the form (empty) would send the default hold: unsaved.
    render(<Harness saved={['F EDI - CLY']} />)
    expect(screen.getByRole('button', { name: 'Submit orders (unsaved changes)' })).toBeTruthy()
    expect(screen.queryByText('All orders saved')).toBeNull()
    cleanup()
    // Saved hold equals the default hold a blank row submits.
    render(<Harness saved={['F EDI H']} />)
    expect(screen.getByText('All orders saved')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Submit orders' })).toBeTruthy()
    // Choosing another order makes it dirty.
    open('Order type for F EDI')
    fireEvent.click(await screen.findByRole('option', { name: 'Move' }))
    open('Target for F EDI order')
    fireEvent.click(await screen.findByRole('option', { name: 'CLY' }))
    expect(screen.getByRole('button', { name: 'Submit orders (unsaved changes)' })).toBeTruthy()
  })

  it('compares order strings ignoring case and spacing', () => {
    render(<Harness saved={['  f edi   h ']} />)
    expect(screen.getByText('All orders saved')).toBeTruthy()
  })

  it('shows no saved/unsaved cue where there is no saved baseline', () => {
    render(<Harness />)
    expect(screen.queryByText('All orders saved')).toBeNull()
  })

  it('leaves the target empty after choosing Move and blocks Submit with a reason', async () => {
    render(<Harness />)
    open('Order type for F EDI')
    fireEvent.click(await screen.findByRole('option', { name: 'Move' }))
    expect(screen.getByRole('combobox', { name: 'Target for F EDI order' }).textContent).toBe(
      'Choose target'
    )
    expect(submitDisabled()).toBe(true)
    expect(screen.getByText('Choose a target for F EDI before submitting.')).toBeTruthy()
  })

  it('shows the missing-target warning above the Submit button (DW3)', async () => {
    render(<Harness />)
    open('Order type for F EDI')
    fireEvent.click(await screen.findByRole('option', { name: 'Move' }))
    const warning = screen.getByText('Choose a target for F EDI before submitting.')
    const button = screen.getByRole('button', { name: 'Submit orders' })
    expect(warning.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('reports the half-filled units to onIncompleteChange (DW3)', async () => {
    const seen: string[][] = []
    render(<Harness onIncompleteChange={(u) => seen.push(u)} />)
    open('Order type for F EDI')
    fireEvent.click(await screen.findByRole('option', { name: 'Move' }))
    expect(seen[seen.length - 1]).toEqual(['F EDI'])
  })

  it('clears the reported units when the section unmounts (DW3)', async () => {
    const seen: string[][] = []
    const { unmount } = render(<Harness onIncompleteChange={(u) => seen.push(u)} />)
    open('Order type for F EDI')
    fireEvent.click(await screen.findByRole('option', { name: 'Move' }))
    expect(seen[seen.length - 1]).toEqual(['F EDI'])
    unmount()
    expect(seen[seen.length - 1]).toEqual([])
  })

  it('enables Submit once a target is chosen, and names the province', async () => {
    render(<Harness names={{ NTH: 'North Sea', CLY: 'Clyde' }} />)
    open('Order type for F EDI')
    fireEvent.click(await screen.findByRole('option', { name: 'Move' }))
    open('Target for F EDI order')
    const options = (await screen.findAllByRole('option')).map((o) => o.textContent)
    expect(options).toEqual(['CLY – Clyde', 'NTH – North Sea'])
    fireEvent.click(screen.getByRole('option', { name: 'NTH – North Sea' }))
    expect(submitDisabled()).toBe(false)
  })

  it('forgets a half-made choice when the phase changes', async () => {
    const { rerender } = render(<Harness phaseCode="S1901M" />)
    open('Order type for F EDI')
    fireEvent.click(await screen.findByRole('option', { name: 'Move' }))
    expect(submitDisabled()).toBe(true)
    rerender(<Harness phaseCode="F1901M" />)
    expect(screen.getByRole('combobox', { name: 'Order type for F EDI' }).textContent).toBe(
      'No order (holds)'
    )
    expect(submitDisabled()).toBe(false)
  })

  it('does not require a target for Hold', async () => {
    render(<Harness />)
    open('Order type for F EDI')
    fireEvent.click(await screen.findByRole('option', { name: 'Hold' }))
    expect(submitDisabled()).toBe(false)
  })
})

describe('describeTarget', () => {
  const names = { NTH: 'North Sea', LON: 'London', LVP: 'Liverpool' }
  const owners = { LON: 'ENGLAND', LVP: 'ENGLAND' }
  it('names the supported unit owner and destination', () => {
    const opt = parseLegalOrder('F EDI S F LON - NTH')!
    expect(describeTarget(opt, names, owners)).toBe('F LON – London (England) → NTH – North Sea')
    const hold = parseLegalOrder('F EDI S A LVP H')!
    expect(describeTarget(hold, names, owners)).toBe('A LVP – Liverpool (England) (hold)')
  })
  it('keeps a bare code when the name is unknown', () => {
    expect(describeTarget(parseLegalOrder('F EDI - CLY')!, {})).toBe('CLY')
  })
})


const RETREAT_ORDERS = ['A MUN R BOH', 'A MUN R TYR', 'D A MUN']

function RetreatHarness({ orders = RETREAT_ORDERS }: { orders?: string[] }) {
  const [sel, setSel] = useState<Record<string, string>>({})
  return (
    <>
      <UnitOrdersSection
        phase="Retreat"
        myUnits={[{ unit_type: 'A', province: 'MUN', is_dislodged: true }]}
        orderByUnit={sel}
        setOrderByUnit={setSel}
        legalOrdersByUnit={{ 'A MUN': { orders, grouped: groupLegalOrdersByType(orders) } }}
        loading={false}
        onSubmit={() => {}}
      />
      <output data-testid="sel">{JSON.stringify(sel)}</output>
    </>
  )
}

describe('retreat phase', () => {
  it('says an unordered dislodged unit is disbanded', () => {
    render(<RetreatHarness />)
    expect(screen.getByRole('combobox', { name: 'Order type for A MUN' }).textContent).toBe(
      'No order (disbands)'
    )
    expect(screen.getByText(/One row per unit/).textContent).toBe(
      'One row per unit. Choose order type, then target. A dislodged unit with no order is disbanded.'
    )
  })

  it('warns on the row that no retreat means disbanding, until one is chosen', async () => {
    render(<RetreatHarness />)
    expect(screen.getByText('Will be disbanded unless you choose a retreat')).toBeTruthy()
    open('Order type for A MUN')
    fireEvent.click(await screen.findByRole('option', { name: 'Retreat' }))
    expect(screen.queryByText('Will be disbanded unless you choose a retreat')).toBeNull()
  })

  it.each([
    [{ unit: { kind: 'A', power: 'GERMANY', location: 'MUN' }, attacker_origin: 'BUR', retreats: ['BOH', 'KIE', 'RUH'] },
      'Dislodged by the attack from Burgundy. Can retreat to Bohemia, Kiel or Ruhr.'],
    [{ unit: { kind: 'A', power: 'GERMANY', location: 'MUN' }, attacker_origin: null, retreats: ['BOH'] },
      'Dislodged by a convoyed attack. Can retreat to Bohemia.'],
    [{ unit: { kind: 'A', power: 'GERMANY', location: 'MUN' }, attacker_origin: 'BUR', retreats: ['SPA/NC', 'SPA/SC', 'GAS'] },
      'Dislodged by the attack from Burgundy. Can retreat to Spain (north coast), Spain (south coast) or Gascony.'],
  ] as const)('says who dislodged the unit and where it can go', (d, text) => {
    const names = { BUR: 'Burgundy', BOH: 'Bohemia', KIE: 'Kiel', RUH: 'Ruhr', MUN: 'Munich', SPA: 'Spain', GAS: 'Gascony' }
    render(
      <UnitOrdersSection
        phase="Retreat"
        myUnits={[{ unit_type: 'A', province: 'MUN', is_dislodged: true }]}
        orderByUnit={{}}
        setOrderByUnit={() => {}}
        legalOrdersByUnit={{ 'A MUN': { orders: RETREAT_ORDERS, grouped: groupLegalOrdersByType(RETREAT_ORDERS) } }}
        loading={false}
        provinceNames={names}
        dislodged={[{ ...d, retreats: [...d.retreats] }]}
      />
    )
    expect(screen.getByText(text)).toBeTruthy()
    expect(screen.getByText('Will be disbanded unless you choose a retreat')).toBeTruthy()
  })

  it('says plainly when no retreat is open, without the amber line', () => {
    render(
      <UnitOrdersSection
        phase="Retreat"
        myUnits={[{ unit_type: 'A', province: 'MUN', is_dislodged: true }]}
        orderByUnit={{}}
        setOrderByUnit={() => {}}
        legalOrdersByUnit={{ 'A MUN': { orders: ['D A MUN'], grouped: groupLegalOrdersByType(['D A MUN']) } }}
        loading={false}
        dislodged={[{ unit: { kind: 'A', power: 'GERMANY', location: 'MUN' }, attacker_origin: 'BUR', retreats: [] }]}
      />
    )
    expect(screen.getByText('No retreat is open: this unit will be disbanded.')).toBeTruthy()
    expect(screen.queryByText('Will be disbanded unless you choose a retreat')).toBeNull()
  })

  it.each([[RETREAT_ORDERS], [['D A MUN']]])('offers Disband and submits the legal string', async (orders) => {
    render(<RetreatHarness orders={orders} />)
    open('Order type for A MUN')
    const names = (await screen.findAllByRole('option')).map((o) => o.textContent)
    expect(names).toEqual(orders.length > 1 ? ['Retreat', 'Disband'] : ['Disband'])
    fireEvent.click(screen.getByRole('option', { name: 'Disband' }))
    expect(screen.getByTestId('sel').textContent).toBe('{"A MUN":"D A MUN"}')
    expect(submitDisabled()).toBe(false)
  })
})

describe('BuildOrdersSection', () => {
  describe('saved / unsaved cue', () => {
    const props = {
      adjustment: { action: 'build', delta: 2, slots: 2 } as never,
      orders: ['BUILD A MOS', 'BUILD F STP/SC', 'WAIVE'],
      setBuildOrderSlots: () => {},
      loading: false,
      onSubmit: () => {},
    }
    it('says nothing is submitted yet when the server holds none', () => {
      render(<BuildOrdersSection {...props} buildOrderSlots={['BUILD A MOS', '']} savedOrders={[]} />)
      expect(screen.getByText('No orders submitted yet')).toBeTruthy()
      expect(screen.getByRole('button', { name: 'Submit orders' })).toBeTruthy()
    })
    it('marks unsaved changes when the slots differ from the server', () => {
      render(<BuildOrdersSection {...props} buildOrderSlots={['BUILD A MOS', 'WAIVE']} savedOrders={['BUILD A MOS']} />)
      expect(screen.getByRole('button', { name: 'Submit orders (unsaved changes)' })).toBeTruthy()
      expect(screen.queryByText('All orders saved')).toBeNull()
    })
    it('says all saved when the filled slots equal the stored orders, ignoring order, case and spacing', () => {
      render(
        <BuildOrdersSection
          {...props}
          buildOrderSlots={['BUILD F STP/SC', 'waive', '']}
          savedOrders={['WAIVE', 'build  f stp/sc']}
        />
      )
      expect(screen.getByText('All orders saved')).toBeTruthy()
      expect(screen.getByRole('button', { name: 'Submit orders' })).toBeTruthy()
    })
    it('says what is still owed when saved orders leave a build slot empty', () => {
      render(<BuildOrdersSection {...props} buildOrderSlots={['WAIVE', '']} savedOrders={['WAIVE']} />)
      expect(screen.getByText('Saved \u2014 1 build still to choose or waive')).toBeTruthy()
      expect(screen.queryByText('All orders saved')).toBeNull()
    })
    it('says what is still owed for unchosen disbands', () => {
      render(
        <BuildOrdersSection
          {...props}
          adjustment={{ action: 'disband', delta: -2, slots: 2 } as never}
          buildOrderSlots={['D A MOS', '']}
          savedOrders={['D A MOS']}
        />
      )
      expect(screen.getByText('Saved \u2014 1 disband still to choose')).toBeTruthy()
    })
    it('shows no cue while the server baseline is unknown', () => {
      render(<BuildOrdersSection {...props} buildOrderSlots={['BUILD A MOS', '']} />)
      expect(screen.queryByText('All orders saved')).toBeNull()
      expect(screen.queryByText('No orders submitted yet')).toBeNull()
      expect(screen.getByRole('button', { name: 'Submit orders' })).toBeTruthy()
    })
  })

  it('warns that unfilled build slots are waived, and not when all are filled', () => {
    const props = {
      adjustment: { action: 'build', delta: 2, slots: 2 } as never,
      orders: ['BUILD A MOS'],
      setBuildOrderSlots: () => {},
      loading: false,
    }
    const { rerender } = render(<BuildOrdersSection {...props} buildOrderSlots={['BUILD A MOS', '']} />)
    expect(screen.getByTestId('unused-slots-note').textContent).toBe('1 build left unused \u2014 it will be waived at a deadline; until then the turn waits (choose Waive to skip).')
    rerender(<BuildOrdersSection {...props} buildOrderSlots={['BUILD A MOS', 'WAIVE']} />)
    expect(screen.queryByTestId('unused-slots-note')).toBeNull()
  })

  it('shows neutral guidance, not the waive warning, before anything is chosen', () => {
    render(
      <BuildOrdersSection
        adjustment={{ action: 'build', delta: 2, slots: 2 } as never}
        orders={['BUILD A MOS']}
        buildOrderSlots={['', '']}
        setBuildOrderSlots={() => {}}
        loading={false}
        onSubmit={() => {}}
      />
    )
    expect(screen.getByTestId('slots-guidance').textContent).toBe(
      'You may build 2 units. The turn waits until every build is ordered or waived; at a deadline unused builds are waived.'
    )
    expect(screen.queryByTestId('unused-slots-note')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Submit orders' }))
    expect(screen.getByTestId('unused-slots-note').textContent).toBe('2 builds left unused \u2014 they will be waived at a deadline; until then the turn waits (choose Waive to skip).')
    expect(screen.queryByTestId('slots-guidance')).toBeNull()
  })

  it('words the disband requirement firmly but neutrally before interaction', () => {
    render(
      <BuildOrdersSection
        adjustment={{ action: 'disband', delta: -2, slots: 2 } as never}
        orders={['D A MUN']}
        buildOrderSlots={['', '']}
        setBuildOrderSlots={() => {}}
        loading={false}
      />
    )
    expect(screen.getByTestId('slots-guidance').textContent).toMatch(/^You must disband 2 units\./)
    expect(screen.queryByTestId('unused-slots-note')).toBeNull()
  })

  it('offers no submit button when the power owes nothing', () => {
    render(
      <BuildOrdersSection
        adjustment={{ action: 'none', delta: 0, slots: 0 } as never}
        orders={[]}
        buildOrderSlots={[]}
        setBuildOrderSlots={() => {}}
        loading={false}
        onSubmit={() => {}}
      />
    )
    expect(screen.getByText('No builds or disbands this turn.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Submit orders' })).toBeNull()
  })

  it('says civil disorder removes unchosen disbands', () => {
    render(
      <BuildOrdersSection
        adjustment={{ action: 'disband', delta: -2, slots: 2 } as never}
        orders={['D A MUN']}
        buildOrderSlots={['D A MUN', '']}
        setBuildOrderSlots={() => {}}
        loading={false}
      />
    )
    expect(screen.getByTestId('unused-slots-note').textContent).toBe(
      '1 disband left unchosen \u2014 civil disorder will remove a unit for you.'
    )
  })

  it('does not offer a province already chosen in another slot, on any coast', async () => {
    const orders = ['BUILD F STP/SC', 'BUILD F STP/NC', 'BUILD A MOS']
    render(
      <BuildOrdersSection
        adjustment={{ action: 'build', slots: 2 } as never}
        orders={orders}
        buildOrderSlots={['BUILD F STP/SC', '']}
        setBuildOrderSlots={() => {}}
        loading={false}
      />
    )
    open('Build or destroy order for slot 2')
    const names = (await screen.findAllByRole('option')).map((o) => o.textContent)
    expect(names).toEqual(['Build army – MOS'])
  })

  it('says how many builds and why, and labels options with verb, name and coast', async () => {
    const names = { STP: 'St Petersburg', MOS: 'Moscow' }
    render(
      <BuildOrdersSection
        adjustment={{ action: 'build', delta: 2, slots: 2, centers: 6, units: 4 }}
        orders={['BUILD F STP/SC', 'BUILD A MOS', 'WAIVE']}
        provinceNames={names}
        buildOrderSlots={['', '']}
        setBuildOrderSlots={() => {}}
        loading={false}
      />
    )
    expect(screen.getByText(/^2 builds: 6 centres, 4 units/).textContent).toBe(
      '2 builds: 6 centres, 4 units. Select one order per slot, or waive.'
    )
    open('Build or destroy order for slot 1')
    const labels = (await screen.findAllByRole('option')).map((o) => o.textContent)
    expect(labels).toEqual([
      'Build fleet – St Petersburg (south coast)',
      'Build army – Moscow',
      'Waive (build nothing)',
    ])
  })

  it('uses the singular for one centre or one unit', () => {
    render(
      <BuildOrdersSection
        adjustment={{ action: 'disband', delta: -1, slots: 1, centers: 1, units: 2 }}
        orders={['D A MUN']}
        provinceNames={{ MUN: 'Munich' }}
        buildOrderSlots={['']}
        setBuildOrderSlots={() => {}}
        loading={false}
      />
    )
    expect(screen.getByText(/^1 disband:/).textContent).toBe(
      '1 disband: 1 centre, 2 units. Select a unit to remove per slot.'
    )
  })

  it('names a disband count and labels disbands', async () => {
    render(
      <BuildOrdersSection
        adjustment={{ action: 'disband', delta: -1, slots: 1, centers: 3, units: 4 }}
        orders={['D A MUN']}
        provinceNames={{ MUN: 'Munich' }}
        buildOrderSlots={['']}
        setBuildOrderSlots={() => {}}
        loading={false}
      />
    )
    expect(screen.getByText(/^1 disband:/).textContent).toBe(
      '1 disband: 3 centres, 4 units. Select a unit to remove per slot.'
    )
    open('Build or destroy order for slot 1')
    expect((await screen.findAllByRole('option')).map((o) => o.textContent)).toEqual([
      'Disband A MUN – Munich',
    ])
  })
})

describe('adjustmentSlotLabel', () => {
  it('labels an empty slot by what the power owes', () => {
    expect(adjustmentSlotLabel({ action: 'disband', delta: -1, slots: 1 })).toBe('Choose a unit to disband…')
    expect(adjustmentSlotLabel({ action: 'build', delta: 1, slots: 1 })).toBe('Choose a build…')
  })
  it('shows it as the select placeholder', () => {
    render(
      <BuildOrdersSection
        adjustment={{ action: 'disband', delta: -1, slots: 1 }}
        orders={['D A MUN']}
        provinceNames={{ MUN: 'Munich' }}
        buildOrderSlots={['']}
        setBuildOrderSlots={() => {}}
        loading={false}
      />
    )
    expect(screen.getByRole('combobox').textContent).toBe('Choose a unit to disband…')
  })
})

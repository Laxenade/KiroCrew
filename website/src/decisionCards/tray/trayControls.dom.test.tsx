/** The tray's settings, its icon in the top bar, and going from an open card to the next. */
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Provider } from 'react-redux'
import { MemoryRouter } from 'react-router-dom'

const get = vi.fn((_url: string) => Promise.resolve(new Response('{}')))
const post = vi.fn((_url: string, _body?: object) => Promise.resolve(new Response('{}')))
vi.mock('../../api/apiTransport', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../api/apiTransport')>()),
  apiTransport: { get: (url: string) => get(url), getWithSignal: (url: string) => get(url), post: (url: string, body?: object) => post(url, body), j: (r: Response) => r.json() },
}))
vi.mock('../../hooks/usePreviewFlag', () => ({ usePreviewFlag: () => true }))
vi.mock('../../hooks/usePreviewFlagServerSync', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../hooks/usePreviewFlagServerSync')>()),
  whenPreviewFlagSaved: () => Promise.resolve(),
}))
vi.mock('../../hooks/useReducedMotion', () => ({ useReducedMotion: () => true }))

import DecisionTray from './DecisionTray'
import { DecisionBarSlot } from './barSlot'
import { TrayBarIcon } from './TrayBarIcon'
import { TRAY_SETTINGS_KEY, readTraySettings, type TraySettings } from './traySettings'
import { applyDecisionCardsFrame, type DecisionCard } from '../../api/decisionCards'
import * as focusMode from '../../hooks/useFocusMode'
import { store } from '../../store'
import { TrayCard, type TrayCardProps } from './TrayCard'
import { RowShift } from './rowShift'
import { TraySlide } from './traySlide'

const MIN_KEY = 'kirocrew.decisionTray.minimized'

const card = (n: number): DecisionCard => ({
  card_id: String(n).repeat(32), open_id: `open-${n}`, slot: 'member-ada', owner_kind: 'bot', owner_name: 'ada', kind: 'choose',
  title: `Card ${n}`, subtitle: 'Why.', answers: [{ id: 'a', label: 'Use A', send: 'A' }, { id: 'b', label: 'Use B', send: 'B' }],
  has_later: false,
})
const body = (cards: DecisionCard[], seq: number) => ({ epoch: 1, seq, cards })

/** A window *width* wide, to every rule that asks for a widest. */
function phone(width = 390) {
  vi.stubGlobal('matchMedia', (q: string) => ({ matches: width <= Number(/max-width: (\d+)px/.exec(q)?.[1] ?? -1), media: q, addEventListener: () => {}, removeEventListener: () => {} }))
}

async function mount({ cards = [card(1), card(2), card(3)], settings = {}, slot }: { cards?: DecisionCard[]; settings?: Partial<TraySettings>; slot?: 'focus' | 'phone' } = {}) {
  localStorage.setItem(TRAY_SETTINGS_KEY, JSON.stringify(settings))
  get.mockImplementation(() => Promise.resolve(new Response(JSON.stringify(body(cards, 1)))))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <Provider store={store}><QueryClientProvider client={qc}><MemoryRouter>
      <header>{slot && <DecisionBarSlot place={slot} />}</header>
      <DecisionTray />
    </MemoryRouter></QueryClientProvider></Provider>,
  )
  await waitFor(() => expect(screen.getByTestId('decision-tray')).toBeInTheDocument())
  return qc
}

const titles = () => screen.getAllByRole('article').map(a => a.getAttribute('aria-label'))
const openTitle = () => document.querySelector('[data-testid=decision-card][data-stage=open]')?.getAttribute('aria-label') ?? null
const openCard = (title: string) => fireEvent.click(screen.getByRole('button', { name: title }))
const minimize = () => fireEvent.click(screen.getByRole('button', { name: 'Minimize decisions' }))
const settingsPanel = () => {
  fireEvent.click(screen.getByRole('button', { name: 'Decision settings' }))
  return within(screen.getByTestId('decision-settings-panel'))
}

describe('the tray\'s controls', () => {
  beforeEach(() => { get.mockReset(); post.mockReset(); post.mockImplementation(() => Promise.resolve(new Response('{}'))) })
  afterEach(() => { vi.unstubAllGlobals(); localStorage.removeItem(TRAY_SETTINGS_KEY); localStorage.removeItem(MIN_KEY) })

  it('takes the place picked in its settings and keeps it', async () => {
    await mount()
    const tray = screen.getByTestId('decision-tray').querySelector('[data-align]')
    expect(tray).toHaveAttribute('data-align', '0.5')
    fireEvent.click(settingsPanel().getByRole('radio', { name: 'Left' }))
    expect(tray).toHaveAttribute('data-align', '0')
    expect(readTraySettings().position).toBe('left')
  })

  it('says it can be moved only while it rests with no card open', async () => {
    await mount()
    const tray = screen.getByTestId('decision-tray').querySelector('[data-align]')
    expect(tray).toHaveAttribute('data-movable')
    openCard('Card 3')
    await waitFor(() => expect(tray).not.toHaveAttribute('data-movable'))
    fireEvent.keyDown(document.body, { key: 'Escape' })
    await waitFor(() => expect(tray).toHaveAttribute('data-movable'))
    minimize()
    await waitFor(() => expect(tray).not.toHaveAttribute('data-movable'))
  })

  it('keeps room for as many cards when it is measured while it unfolds, drawn smaller than it is', async () => {
    let scale = 1
    const isBox = (e: Element) => e.querySelector(':scope > [data-testid=decision-tray-row]') !== null
    const wide = (e: Element) => e.getAttribute('data-testid') === 'decision-tray-area' ? 1000 : e.hasAttribute('data-align') ? 906 : isBox(e) ? 730 : 0
    vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) { return wide(this) })
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) { return new DOMRect(0, 0, wide(this) * (isBox(this) ? scale : 1), 100) })
    onTestFinished(() => { vi.restoreAllMocks() })
    await mount({ cards: [1, 2, 3, 4, 5, 6, 7, 8, 9].map(card) })
    const box = screen.getByTestId('decision-tray-row').parentElement!
    const cap = box.style.maxWidth
    expect(parseFloat(cap)).toBeGreaterThan(600)
    scale = 0.3
    act(() => { window.dispatchEvent(new Event('resize')) })
    expect(box.style.maxWidth).toBe(cap)
  })

  it('shows the newest card first, or last when its settings say so', async () => {
    await mount()
    expect(titles()).toEqual(['Card 3', 'Card 2', 'Card 1'])
    fireEvent.click(settingsPanel().getByRole('radio', { name: 'Last' }))
    expect(titles()).toEqual(['Card 1', 'Card 2', 'Card 3'])
  })

  it('offers a phone the top bar and no position', async () => {
    phone()
    await mount({ slot: 'phone' })
    const panel = settingsPanel()
    expect(panel.queryByRole('radio', { name: 'Left' })).toBeNull()
    expect(panel.getByRole('radio', { name: 'Top bar' })).toBeChecked()
    expect(panel.getByRole('radio', { name: 'Where it is' })).toBeInTheDocument()
  })

  it('goes to a phone\'s top bar also where the cards are laid out as on a wide page', async () => {
    phone(600)
    await mount({ slot: 'phone' })
    const panel = settingsPanel()
    expect(panel.getByRole('radio', { name: 'Left' })).toBeInTheDocument()
    expect(panel.getByRole('radio', { name: 'Top bar' })).toBeChecked()
    minimize()
    expect(screen.getByTestId('decision-bar-icon')).toBeInTheDocument()
  })

  it('marks no place to minimize to when the page does not offer the saved one, and saves the one picked', async () => {
    vi.spyOn(focusMode, 'useFocusModeOffered').mockReturnValue(false)
    onTestFinished(() => { vi.restoreAllMocks() })
    await mount({ settings: { minimizeTo: 'focus' } })
    const place = settingsPanel().getByRole('radio', { name: 'Where it is' })
    expect(place).not.toBeChecked()
    fireEvent.click(place)
    expect(readTraySettings().minimizeTo).toBe('place')
    expect(place).toBeChecked()
  })

  it('is dragged by its own empty part, and never by the settings panel over it', async () => {
    await mount()
    const tray = screen.getByTestId('decision-tray').querySelector<HTMLElement>('[data-align]')!
    const drag = (from: Element) => {
      fireEvent.pointerDown(from, { pointerId: 1, isPrimary: true, button: 0, clientX: 100 })
      fireEvent.pointerMove(window, { pointerId: 1, clientX: 160 })
      const on = tray.dataset.dragging !== undefined
      fireEvent.pointerCancel(window, { pointerId: 1, clientX: 160 })
      return on
    }
    expect(drag(settingsPanel().getByText('Minimize to'))).toBe(false)
    expect(drag(tray)).toBe(true)
  })

  it.each([['focus', false], ['phone', true]] as const)('minimizes to an icon in the top bar (%s) that says how many wait, and opens the row again', async (slot, narrow) => {
    if (narrow) phone()
    const qc = await mount({ slot })
    expect(screen.queryByTestId('decision-bar-group')).toBeNull()
    minimize()
    const icon = screen.getByRole('button', { name: 'Decisions waiting for you: 3' })
    expect(screen.getByTestId('decision-bar-line')).toBeInTheDocument()
    expect(screen.getByTestId('decision-tray').style.display).toBe('none')
    act(() => applyDecisionCardsFrame(qc, body([card(1), card(2), card(3), card(4)], 2)))
    await waitFor(() => expect(icon).toHaveAccessibleName('Decisions waiting for you: 4'))
    fireEvent.click(icon)
    expect(titles()).toHaveLength(4)
    expect(openTitle()).toBeNull()
    await waitFor(() => expect(screen.queryByTestId('decision-bar-group')).toBeNull())
  })

  it.each([[false, '0'], [true, '1']])('keeps the line beside the icon unseen until the tray is nearly there (reduced motion: %s)', (reduced, opacity) => {
    const slot = document.body.appendChild(document.createElement('span'))
    onTestFinished(() => slot.remove())
    render(<TrayBarIcon slot={slot} shown count={3} reduced={reduced} coming onOpen={() => {}} />)
    expect(screen.getByTestId('decision-bar-line').style.opacity).toBe(opacity)
  })

  /** A bar whose icon takes 36px with 6px between things, and the icon in it. */
  function barWithIcon(place: 'focus' | 'phone', reduced: boolean) {
    const bar = document.body.appendChild(document.createElement('header')), slot = document.createElement('span')
    bar.style.columnGap = '6px'
    bar.append(slot)
    slot.dataset.place = place
    Object.defineProperty(slot, 'offsetWidth', { configurable: true, value: 36 })
    onTestFinished(() => bar.remove())
    const icon = (shown: boolean) => <TrayBarIcon slot={slot} shown={shown} count={3} reduced={reduced} coming={shown} onOpen={() => {}} />
    const view = render(icon(true))
    return { show: (on: boolean) => view.rerender(icon(on)), margin: () => parseFloat(slot.style.marginLeft || '0') }
  }

  it('takes the icon\'s room from the search box bit by bit, and gives it back from where it is', async () => {
    const { show, margin } = barWithIcon('focus', false)
    // Its first frame moves nothing: the icon's own width is pulled back.
    expect(margin()).toBe(-42)
    await waitFor(() => expect(margin()).toBeGreaterThan(-30))
    const at = margin()
    show(false)
    expect(margin()).toBe(at)
    await waitFor(() => expect(margin()).toBeLessThan(at))
    show(true)
    await waitFor(() => expect(margin()).toBe(0))
  })

  it.each([['focus', true], ['phone', false]] as const)('gives the icon its room at once with reduced motion, and on a phone (%s)', (place, reduced) => {
    expect(barWithIcon(place, reduced).margin()).toBe(0)
  })

  // The icon leaves the page once every motion of its own is over: one it has no use for keeps a phone's title cut for longer.
  it.each([['focus', true], ['phone', false]] as const)('moves room only in a bar that has it to give (%s: %s)', (place, moves) => {
    barWithIcon(place, false)
    expect(screen.getByTestId('decision-bar-group').style.getPropertyValue('--bar-room') !== '').toBe(moves)
  })

  it('keeps the icon in the bar while the page it was on goes after the one that came', async () => {
    localStorage.setItem(MIN_KEY, '1')
    await mount()
    const page = (key: string) => <DecisionBarSlot key={key} place="focus" />
    const first = render(page('a')), next = render(page('b'))
    first.unmount()
    await waitFor(() => expect(next.container).toContainElement(screen.getByTestId('decision-bar-icon')))
    next.unmount()
    expect(screen.queryByTestId('decision-bar-icon')).toBeNull()
  })

  // A sideways finger is the row's on the open card and the one a swipe goes to, and the browser's nowhere it need not be.
  it('leaves a phone\'s sideways finger to the row on the cards beside the open one, and on none at rest', async () => {
    phone()
    await mount({ cards: [1, 2, 3, 4, 5].map(card), settings: { newCards: 'last' } })
    const free = () => screen.getAllByRole('article').filter(a => a.classList.contains('touch-pan-y')).map(a => a.getAttribute('aria-label'))
    expect(free()).toEqual([])
    openCard('Card 3')
    expect(free()).toEqual(['Card 2', 'Card 4'])
  })

  it('fades in what takes the tray\u2019s place with reduced motion', async () => {
    const animate = vi.fn()
    Object.defineProperty(HTMLElement.prototype, 'animate', { configurable: true, value: animate })
    onTestFinished(() => { delete (HTMLElement.prototype as { animate?: unknown }).animate })
    await mount()
    animate.mockClear()
    minimize()
    expect(animate).toHaveBeenCalledWith([{ opacity: 0 }, { opacity: 1 }], 150)
  })

  it('minimizes where it stands on a page whose top bar has no place for it', async () => {
    await mount()
    minimize()
    expect(screen.getByTestId('decision-tray-pill')).toBeInTheDocument()
    expect(screen.getByTestId('decision-tray').style.display).toBe('')
  })

  it('minimizes to the corner', async () => {
    await mount({ settings: { minimizeTo: 'corner', position: 'left' }, slot: 'focus' })
    minimize()
    expect(screen.getByTestId('decision-tray-pill').closest('[data-align]')).toHaveAttribute('data-align', '1')
  })

  it.each([[true, 0], [false, 1]] as const)('a new card opens the minimized tray only when asked to (%s)', async (expandOnNew, icons) => {
    localStorage.setItem(MIN_KEY, '1')
    const qc = await mount({ settings: { expandOnNew }, slot: 'focus' })
    // The cards already waiting when the page loads are not news.
    expect(screen.getByTestId('decision-bar-icon')).toBeInTheDocument()
    act(() => applyDecisionCardsFrame(qc, body([card(1), card(2), card(3), card(4)], 2)))
    // The new card is in the list either way: in the row it opened, or in the icon's count.
    if (expandOnNew) await waitFor(() => expect(screen.queryAllByTestId('decision-card')).toHaveLength(4))
    else await waitFor(() => expect(screen.getByTestId('decision-bar-icon')).toHaveAccessibleName('Decisions waiting for you: 4'))
    await waitFor(() => expect(screen.queryAllByTestId('decision-bar-icon')).toHaveLength(icons))
    expect(screen.queryAllByTestId('decision-card')).toHaveLength(expandOnNew ? 4 : 0)
  })

  it('goes to the card beside with an arrow key, says which one, stops at the end and sends nothing', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'], shouldAdvanceTime: true })
    onTestFinished(() => { vi.useRealTimers() })
    await mount({ settings: { newCards: 'last' } })
    openCard('Card 2')
    fireEvent.keyDown(document.body, { key: 'ArrowRight' })
    expect(openTitle()).toBe('Card 3')
    expect(screen.getByTestId('decision-tray-said')).toHaveTextContent('Card 3 of 3')
    // Past the gap between two presses, so the second one is taken and finds no card there.
    await act(async () => { vi.advanceTimersByTime(1000) })
    fireEvent.keyDown(document.body, { key: 'ArrowRight' })
    await act(async () => { vi.advanceTimersByTime(1000) })
    expect(openTitle()).toBe('Card 3')
    expect(post).not.toHaveBeenCalled()
  })

  it('keeps an answer picked and not sent from card to card, until no card is open', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'], shouldAdvanceTime: true })
    onTestFinished(() => { vi.useRealTimers() })
    await mount({ settings: { newCards: 'last' } })
    const pick = () => within(screen.getByTestId('decision-card-open')).getByRole('radio', { name: /Use B/ })
    openCard('Card 1')
    fireEvent.click(pick())
    fireEvent.keyDown(document.body, { key: 'ArrowRight' })
    expect(openTitle()).toBe('Card 2')
    expect(pick()).toHaveAttribute('aria-checked', 'false')
    await act(async () => { vi.advanceTimersByTime(1000) })
    fireEvent.keyDown(document.body, { key: 'ArrowLeft' })
    expect(openTitle()).toBe('Card 1')
    expect(pick()).toHaveAttribute('aria-checked', 'true')
    fireEvent.keyDown(document.body, { key: 'Escape' })
    openCard('Card 1')
    expect(pick()).toHaveAttribute('aria-checked', 'false')
    expect(post).not.toHaveBeenCalled()
  })

  it('draws a card anew once the tray let its pick go, also one whose open face stayed mounted', async () => {
    const picks = new Map<string, string>(), none = () => {}
    const props: TrayCardProps = {
      card: card(1), botName: 'Ada', smallW: 96, stage: 'rest', showLarge: true, raised: false, openW: 300, room: 400, roomAll: 400, titleId: 't', done: null,
      picks, reduced: true, parts: none, onOpen: none, onAnswer: none, onAsk: none,
    }
    const qc = new QueryClient()
    const view = (p: Partial<TrayCardProps>) => <QueryClientProvider client={qc}><TrayCard {...props} {...p} /></QueryClientProvider>
    const { rerender } = render(view({ stage: 'open', raised: true }))
    const chosen = () => document.querySelector('[role=radio][aria-checked=true]')?.textContent ?? null
    fireEvent.click(screen.getByRole('radio', { name: /Use B/ }))
    // Another card is open: the pick stays.
    rerender(view({}))
    expect(chosen()).toContain('Use B')
    picks.clear()
    rerender(view({ rowAtRest: true }))
    expect(chosen()).toBeNull()
  })

  it('reads where the row stands again once the tray stands at another place', async () => {
    const note = vi.spyOn(RowShift.prototype, 'note'), arrive = vi.spyOn(TraySlide.prototype, 'arrive')
    onTestFinished(() => { vi.restoreAllMocks() })
    await mount()
    const panel = settingsPanel()
    note.mockClear()
    arrive.mockClear()
    fireEvent.click(panel.getByRole('radio', { name: 'Left' }))
    expect(arrive).toHaveBeenCalled()
    expect(note.mock.invocationCallOrder.at(-1)).toBeGreaterThan(arrive.mock.invocationCallOrder[0])
  })
})

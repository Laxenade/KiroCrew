/**
 * The resting row making place: a card that comes, or an order picked in the settings, moves the
 * cards from where they stood to where they stand now, and the new card fades in. The tray, wider by
 * a card, goes to its new place from its old left edge. With a card open or a motion running the row
 * has its own clock (`rowMotion`) and nothing here runs.
 */
import { EASE_GROW, OPEN_MS } from './constants'
import type { TraySlide } from './traySlide'

/** The page's left edges of the tray and of each card's place in the row, by card id. */
export interface RowPlaces { tray: number; slots: ReadonlyMap<string, number> }

const slotsOf = (strip: HTMLElement) => [...strip.querySelectorAll<HTMLElement>('[data-testid=decision-card-slot]')]
const idOf = (s: HTMLElement) => s.dataset.cardId ?? ''

export class RowShift {
  /** The row as it last stood at rest; null while it is not on the page. */
  last: RowPlaces | null = null

  note(tray: HTMLElement, strip: HTMLElement): void {
    this.last = { tray: tray.getBoundingClientRect().left, slots: new Map(slotsOf(strip).map(s => [idOf(s), s.getBoundingClientRect().left])) }
  }

  /** The row is laid out anew: it moves there from *was*. *slide* moves the tray, on a page where it does not fill its area. */
  run(was: RowPlaces | null, tray: HTMLElement, strip: HTMLElement, slide: TraySlide | null, reduced: boolean): void {
    if (reduced || !was || !was.slots.size || !strip.animate) return
    const slots = slotsOf(strip), before = [...was.slots.keys()]
    const came = slots.some(s => !was.slots.has(idOf(s)))
    const kept = slots.map(idOf).filter(id => was.slots.has(id))
    const turned = kept.join('\n') !== before.filter(id => kept.includes(id)).join('\n')
    if (!came && !turned) return
    // Drawn from the old left edge first, so the cards' own way is read from there.
    if (slide && came) slide.keep(tray, was.tray)
    const timing = { duration: OPEN_MS, easing: `cubic-bezier(${EASE_GROW.join(',')})` }
    for (const s of slots) {
      const from = was.slots.get(idOf(s))
      if (from === undefined) { s.animate([{ opacity: 0 }, { opacity: 1 }], { duration: OPEN_MS, easing: 'ease-out' }); continue }
      const dx = from - s.getBoundingClientRect().left
      if (Math.abs(dx) > 0.5) s.animate([{ translate: `${dx.toFixed(2)}px 0` }, { translate: '0 0' }], timing)
    }
  }
}

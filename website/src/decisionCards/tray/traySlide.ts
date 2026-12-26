/**
 * Where the tray stands on a wide page, and how it gets there.
 *
 * It rests at the left, in the middle or at the right of its area (`traySettings`). An empty part of
 * it can be dragged: it follows the pointer along the area's bottom, gives a little past the area's
 * ends, and on release goes to the nearest of the three, from where it is and how fast it moves.
 * Both this drag and a position picked in the settings draw the tray by its pin, its offset from the
 * place it rests at, which the row's own motions read and take over (`rowMotion`).
 */
import { SWITCH_MS, TRAY_SIDE } from './constants'
import { at, path, speed, type Path } from './motionFrame'
import { readPage, type PageRead } from './openFit'
import { TRAY_POSITIONS, type TrayPosition } from './traySettings'

/** The share of the area's free width that stands left of the tray. */
export const ALIGN: Readonly<Record<TrayPosition, number>> = { left: 0, center: 0.5, right: 1 }
/** How far the tray goes past the area's end, at most, while a pointer pulls it there. */
const GIVE_PX = 14
/** Where a released tray would come to rest is read this far ahead of its speed, in ms. */
const AHEAD_MS = 120

/** *v* kept in [*lo*, *hi*], giving up to *give* past either end. */
export function soften(v: number, lo: number, hi: number, give: number): number {
  const past = v < lo ? v - lo : v > hi ? v - hi : 0
  if (!past) return v
  const g = (give * Math.abs(past)) / (Math.abs(past) + 3 * give)
  return past < 0 ? lo - g : hi + g
}

/** The range of the tray's left edge in its area; both ends the same when it fills the area. */
export function trayRange(p: Pick<PageRead, 'areaLeft' | 'areaRight' | 'trayWidth'>): { lo: number; hi: number } {
  const lo = p.areaLeft + TRAY_SIDE
  return { lo, hi: Math.max(lo, p.areaRight - TRAY_SIDE - p.trayWidth) }
}

/** The position a tray let go at *left*, moving at *v* px per ms, goes to. */
export function nearestPosition(left: number, v: number, lo: number, hi: number): TrayPosition {
  const to = Math.max(lo, Math.min(hi, left + v * AHEAD_MS))
  const off = (q: TrayPosition) => Math.abs(lo + ALIGN[q] * (hi - lo) - to)
  return TRAY_POSITIONS.reduce((a, b) => (off(b) < off(a) ? b : a), 'center' as TrayPosition)
}

export function drawPin(tray: HTMLElement, pin: number): void {
  tray.dataset.pin = String(pin)
  tray.style.transform = Math.abs(pin) > 0.01 ? `translateX(${pin.toFixed(2)}px)` : ''
}

/** The tray going back to the place it rests at, unless something takes it on the way (`stop`). */
export class TraySlide {
  private raf = 0
  private run: Path | null = null
  /** What to start from once the tray is laid out at its new place: where it was drawn, and its speed. */
  private from: { left: number; v: number } | null = null

  /** The tray is about to be laid out at another place: it is drawn on from here. */
  leave(tray: HTMLElement, v = this.run ? speed(this.run, performance.now()) : 0): void {
    this.from = { left: tray.getBoundingClientRect().left, v }
    this.stop()
  }

  /** Told each time it stands at its place. */
  atRest: (() => void) | null = null

  /** It is laid out there: it goes to it from where it was drawn. */
  arrive(tray: HTMLElement, reduced: boolean): void {
    const f = this.from
    this.from = null
    if (!f) { if (!this.run) this.atRest?.(); return }
    const page = readPage(tray, false), pin = f.left - (page.trayLeft - page.pin)
    if (reduced || Math.abs(pin) < 0.5) { drawPin(tray, 0); this.atRest?.(); return }
    this.run = path(performance.now(), SWITCH_MS, pin, 0, f.v)
    drawPin(tray, pin)
    const step = () => {
      const T = performance.now(), r = this.run
      if (!r) return
      drawPin(tray, at(r, T))
      if (T < r.t0 + r.ms) this.raf = requestAnimationFrame(step)
      else { this.run = null; drawPin(tray, 0); this.atRest?.() }
    }
    this.raf = requestAnimationFrame(step)
  }

  /** The tray is wider now and laid out at its place: it is drawn with its left edge still at *left*, and goes there. */
  keep(tray: HTMLElement, left: number): void {
    this.stop()
    this.from = { left, v: 0 }
    this.arrive(tray, false)
  }

  /** It stays where it is drawn: a drag or the row's own motion has it now. */
  stop(): void {
    cancelAnimationFrame(this.raf)
    this.raf = 0
    this.run = null
  }

  get moving(): boolean { return this.run !== null }
}

/** What in the tray a drag never starts on: a card, a button, anything else that takes a press. */
const takesPress = (el: Element) => el.closest('[data-testid=decision-card], button, a, input, [role=button], [role=radio]') !== null
/** A press that moves less than this is not a drag. */
const START_PX = 4

/**
 * One drag of *tray* from *e*, the press that may start it. *onDrop* gets the position it was let go
 * nearest to. Ended by the pointer's release, or by the page taking the pointer (the tray goes back).
 */
export function dragTray(tray: HTMLElement, e: PointerEvent, slide: TraySlide, onDrop: (p: TrayPosition | null, v: number) => void): void {
  if (e.button !== 0 || !e.isPrimary || takesPress(e.target as Element)) return
  const x0 = e.clientX, id = e.pointerId
  let on: { pin: number; rest: number; lo: number; hi: number } | null = null
  let last = { x: x0, t: e.timeStamp }, v = 0
  const move = (m: PointerEvent) => {
    if (m.pointerId !== id) return
    if (!on) {
      if (Math.abs(m.clientX - x0) < START_PX) return
      slide.stop()
      const page = readPage(tray, false), { lo, hi } = trayRange(page)
      on = { pin: page.pin, rest: page.trayLeft - page.pin, lo, hi }
      tray.setPointerCapture?.(id)
      tray.dataset.dragging = ''
    }
    const dt = m.timeStamp - last.t
    if (dt > 0) { v = 0.4 * v + 0.6 * ((m.clientX - last.x) / dt); last = { x: m.clientX, t: m.timeStamp } }
    drawPin(tray, soften(on.rest + on.pin + m.clientX - x0, on.lo, on.hi, GIVE_PX) - on.rest)
  }
  // The press selects no text on its way, in the tray or on the page.
  const still = (s: Event) => s.preventDefault()
  const end = (m: PointerEvent) => {
    if (m.pointerId !== id) return
    window.removeEventListener('pointermove', move)
    window.removeEventListener('pointerup', end)
    window.removeEventListener('pointercancel', end)
    window.removeEventListener('selectstart', still)
    if (!on) return
    delete tray.dataset.dragging
    const speedNow = m.type === 'pointerup' && m.timeStamp - last.t < 60 ? v : 0
    onDrop(m.type === 'pointerup' ? nearestPosition(tray.getBoundingClientRect().left, speedNow, on.lo, on.hi) : null, speedNow)
  }
  window.addEventListener('pointermove', move)
  window.addEventListener('pointerup', end)
  window.addEventListener('pointercancel', end)
  window.addEventListener('selectstart', still)
}

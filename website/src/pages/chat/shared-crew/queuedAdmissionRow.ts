import type { ChatMessage } from '../../../types'

/** The user row that owns the turn waiting in admission. A parked follow-up is
 *  a `queued` row after it, so only the newest `user` row can carry Start now. */
const cache = new WeakMap<readonly ChatMessage[], number>()

export function queuedAdmissionRow(messages: readonly ChatMessage[], admissionQueued: boolean): number {
  if (!admissionQueued) return -1
  const cached = cache.get(messages)
  if (cached !== undefined) return cached
  let found = -1
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === 'user') { found = i; break }
  }
  cache.set(messages, found)
  return found
}

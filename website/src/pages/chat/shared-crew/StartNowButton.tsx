/** The machine owner's Start now on a chat turn that waits in fair admission.
 *  It names the turn the row shows, so a stale click cannot start its successor.
 *  A teammate never sees it: the gateway keeps `start_now.use` for the owner. */
import { useState, type SyntheticEvent } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../../api/client'
import { Btn } from '../../../components/ui'
import ErrorNotice from '../../../components/ErrorNotice'
import { useOwnerOnlyAction } from '../../../hooks/sharedCrew/useOwnerOnlyAction'
import { sharedCrewKeys } from '../../../hooks/sharedCrew/sharedCrewSocket'
import { i18nT } from '../../../i18n/t'

const REFUSAL_LINE = {
  start_now_limit: 'sharedCrew.start_now_limit',
  memory_floor: 'sharedCrew.start_now_memory',
} as const

type Refusal = keyof typeof REFUSAL_LINE

/** Whether this viewer may use Start now: the machine owner, once the gateway said so. */
export function useStartNowAllowed(): boolean {
  return !useOwnerOnlyAction('start_now.use')
}

// The sidebar row is itself a button: a press here must not also open the chat.
const stop = (e: SyntheticEvent) => e.stopPropagation()

export function StartNowButton({
  slotKey,
  workId,
  feedbackOverlay = false,
}: {
  slotKey: string
  workId: string | undefined
  feedbackOverlay?: boolean
}) {
  const allowed = useStartNowAllowed()
  const queryClient = useQueryClient()
  const [busy, setBusy] = useState(false)
  const [refusal, setRefusal] = useState<Refusal | null>(null)
  const [error, setError] = useState('')
  const feedback = refusal ? i18nT(REFUSAL_LINE[refusal]) : error
  if (!allowed || !workId) return null
  const start = async () => {
    if (busy) return
    setBusy(true)
    setRefusal(null)
    setError('')
    try {
      const result = await api.chatSlotStartNow(slotKey, workId)
      if (!result.ok && result.code !== 'not_queued') setRefusal(result.code)
      void queryClient.invalidateQueries({ queryKey: sharedCrewKeys.work(slotKey) })
      void queryClient.invalidateQueries({ queryKey: sharedCrewKeys.capacity })
    } catch (e) {
      setError(e instanceof Error ? e.message : i18nT('sharedCrew.start_now_failed'))
    } finally {
      setBusy(false)
    }
  }
  return (
    <span className={`inline-flex items-end min-w-0 ${feedbackOverlay ? 'relative' : 'flex-col gap-0.5'}`}>
      <Btn
        className="h-6 px-2 text-[12px]"
        busy={busy}
        aria-label={i18nT('sharedCrew.start_now_label')}
        data-testid="start-now"
        onMouseDown={stop}
        onKeyDown={stop}
        onClick={e => { stop(e); void start() }}
      >
        {i18nT('sharedCrew.start_now')}
      </Btn>
      {feedback && (
        <span
          role="presentation"
          onMouseDown={stop}
          onKeyDown={stop}
          onClick={stop}
          className={feedbackOverlay
            ? 'absolute right-0 top-full z-20 mt-1 w-64 max-w-[calc(100vw-2rem)] rounded-md border border-border bg-card p-2 shadow-lg'
            : 'min-w-0'}
          data-testid="start-now-feedback"
        >
          <ErrorNotice
            message={feedback}
            variant="inline"
            askAgent
            testId={refusal ? 'start-now-refusal' : 'start-now-error'}
          />
        </span>
      )}
    </span>
  )
}

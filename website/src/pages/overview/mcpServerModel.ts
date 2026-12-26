/**
 * What the MCP Servers page knows about one row, as pure functions: the status
 * word it shows, the group it sits in, the one reason line under its name, and
 * the staged-edit bookkeeping. No React and no request here, so every rule is
 * testable from a plain row.
 */
import { i18nT } from '../../i18n/t'
import { fmtNumber } from '../../i18n/format'
import type { McpScopePresence, McpServer, McpTempRefusal } from '../../types'
import { timeAgo } from '../../utils/timeAgo'

/** A scope key: the core scopes 'kirocrew' / 'kiroGlobal', or a provider scope
 *  id like 'ccGlobal' contributed at runtime via the extra_mcp_scopes() seam. */
export type ScopeKey = string

/** Per-server staged switches, keyed by server name. */
export type PendingChange = {
  scopes?: Partial<McpScopePresence>
  uninstall?: boolean
}

export const DEFAULT_PRESENCE: McpScopePresence = { kirocrew: true, kiroGlobal: false }

export function effectivePresence(s: McpServer, pending: PendingChange | undefined): McpScopePresence {
  // Spread so provider scopes (e.g. ccGlobal) carried on the server's presence
  // survive; DEFAULT_PRESENCE guarantees the core scopes are always defined.
  const base = s.presence || DEFAULT_PRESENCE
  return { ...DEFAULT_PRESENCE, ...base, ...(pending?.scopes || {}) } as McpScopePresence
}

export function hasPendingScopeChange(s: McpServer, pending: PendingChange | undefined): boolean {
  if (!pending?.scopes) return false
  const base = s.presence || DEFAULT_PRESENCE
  return Object.entries(pending.scopes).some(([k, v]) => base[k as ScopeKey] !== v)
}

/**
 * Staged entries that stage nothing: the server is gone, or its saved config
 * already matches. Dropped whenever the list loads, so a draft restored from the
 * browser tab (#25962) cannot resubmit what a later Apply already wrote. A
 * draft saved by an older page may also hold an uninstall, which this page no
 * longer stages (Remove asks and acts at once): it is dropped, never resubmitted.
 * Each returns `prev` itself when nothing is dropped, so an unchanged draft
 * causes no re-render and no save.
 */
export function pruneStagedScopes(servers: McpServer[], prev: Record<string, PendingChange>): Record<string, PendingChange> {
  const byName = new Map(servers.map(s => [s.name, s]))
  const next: Record<string, PendingChange> = {}
  let dropped = false
  for (const [name, entry] of Object.entries(prev)) {
    const s = byName.get(name)
    let p = entry
    if (p.uninstall) {
      p = { scopes: p.scopes ?? {} }
      dropped = true
    }
    // One of Kiro Crew's own servers cannot be turned off, so a restored draft
    // that stages that is dropped, not resubmitted.
    if (s?.builtin === true && p.scopes?.kirocrew === false) {
      const { kirocrew: _off, ...scopes } = p.scopes
      p = { scopes }
      dropped = true
    }
    if (s && hasPendingScopeChange(s, p)) next[name] = p
    else dropped = true
  }
  return dropped ? next : prev
}

export function pruneStagedTools(
  servers: McpServer[],
  prev: Record<string, Record<string, boolean>>,
): Record<string, Record<string, boolean>> {
  const byName = new Map(servers.map(s => [s.name, s]))
  const next: Record<string, Record<string, boolean>> = {}
  let dropped = false
  for (const [name, tools] of Object.entries(prev)) {
    const s = byName.get(name)
    const kept = Object.fromEntries(
      Object.entries(tools).filter(([t, on]) => s && (s.disabledTools || []).includes(t) === on),
    )
    if (Object.keys(kept).length !== Object.keys(tools).length) dropped = true
    if (Object.keys(kept).length > 0) next[name] = kept
  }
  return dropped ? next : prev
}

/**
 * Disabled in a config this page does not write: the shared Kiro MCP config
 * (`~/.kiro/settings/mcp.json`, the file the Kiro IDE edits) or a provider
 * global. The row stays through every sync and probe, never started, and with
 * no switch to click, because re-enabling it means writing that shared file,
 * which is a separate decision (#13075).
 *
 * A row disabled in Kiro Crew's OWN store is a different state and keeps its
 * switch. The two are told apart by `disabledIn`, which the backend stamps, and
 * never by `enabled` + `kirocrewManaged`: a store-managed server that the SHARED
 * config disables is `kirocrewManaged` too.
 */
export function disabledInSharedConfig(s: McpServer): boolean {
  return s.disabledIn === 'shared'
}

/**
 * A row the backend refused to launch because its `disabled` value is neither
 * `true` nor `false` (read fail-closed). That is a config ERROR to repair, not a
 * switch someone turned off, so it needs attention instead of reading as off.
 */
export function disabledByInvalidValue(s: McpServer): boolean {
  return disabledInSharedConfig(s) && s.disabledReason === 'invalid'
}

/** Which wording the probe's authorization evidence actually supports. */
export type McpAuthState = 'sign_in_required' | 'signed_in' | 'unknown'

/**
 * The `needs_auth` row's authorization state, from evidence rather than inference.
 *
 * The status probe runs WITHOUT the OAuth token kiro-cli holds, so a remote OAuth
 * server answers it with 401 while the agent runtime calls the same server fine
 * (#1853). Both branches test an EXPLICIT boolean: `authGrantPresent` is absent
 * whenever the probe could not answer, and a falsy check would turn that silence
 * into "no grant", telling the owner of a working server to sign in again.
 */
export function mcpAuthState(s: McpServer): McpAuthState {
  // A server that answers an anonymous handshake can still ask for OAuth on tool
  // calls, and refuse the grant Crew holds there.
  if (s.status === 'ok' && s.authCrewHeld && s.authGrantRefused) return 'sign_in_required'
  if (s.status !== 'needs_auth' || !s.authChallenge) return 'unknown'
  // A grant Crew holds that the provider refused is stored but signs nothing in.
  if (s.authGrantPresent === true) return s.authCrewHeld && s.authGrantRefused ? 'sign_in_required' : 'signed_in'
  if (s.authGrantPresent === false) return 'sign_in_required'
  return 'unknown'
}

/** The words a server's status can read, and nothing else. */
export type McpStatusKind =
  | 'connected' | 'signed_in' | 'sign_in_needed' | 'cant_connect' | 'cant_start'
  | 'not_checked' | 'blocked' | 'off' | 'checking'

/** A last reading too old to stand by: the gateway keeps one for 30 minutes. A
 *  quarantined row and one the probe refused before any start are also
 *  `outdated`, but a new check is not what they wait for. */
export function readingIsAged(s: McpServer): boolean {
  if (s.enabled === false || s.policyBlocked) return false
  return (s.status === 'outdated' && !s.probeFailing && !s.error) || (s.status === 'unknown' && !s.probedAt)
}

/** A failure to reach a server that runs elsewhere, or to start one that runs
 *  here. A local program that started and never answered did start. */
function failureKind(s: McpServer): McpStatusKind {
  return s.url || s.lastErrorHint === 'timeout' ? 'cant_connect' : 'cant_start'
}

/** `signInUnsupported`: chats run on a harness that cannot use this server's
 *  sign-in, so one another harness holds does not make it signed in here. */
export function mcpStatusKind(s: McpServer, checking = false, signInUnsupported = false): McpStatusKind {
  if (s.policyBlocked) return 'blocked'
  if (disabledByInvalidValue(s)) return 'cant_start'
  if (s.enabled === false || s.status === 'disabled') return 'off'
  if (checking) return 'checking'
  if (s.agentDropped) return 'cant_start'
  const auth = mcpAuthState(s)
  if (auth === 'sign_in_required' || (auth === 'signed_in' && signInUnsupported)) return 'sign_in_needed'
  switch (s.status) {
    case 'ok':
      // A "declared" row's tool list is the package's own static declaration:
      // nothing started the server, so it is not reported as connected.
      return s.probeMode === 'declared' ? 'not_checked' : 'connected'
    case 'error':
      return failureKind(s)
    case 'needs_auth':
      return auth === 'signed_in' ? 'signed_in' : 'not_checked'
    case 'outdated':
      return s.probeFailing ? failureKind(s) : 'not_checked'
    // A registry pointer, a `secret://` server the gateway starts, and a state a
    // newer gateway may report: nothing here can check them.
    default:
      return 'not_checked'
  }
}

/** One of the page's own servers, or one an app brings, cannot be removed here:
 *  the agent rebuild would write it back. */
export const isRemovable = (s: McpServer) => s.builtin !== true && !s.app
/** Only an entry in Kiro Crew's own mcp.json can be edited here. */
export const isEditable = (s: McpServer) => s.kirocrewManaged === true && isRemovable(s)

/** A failure the sign-in may explain: the server advertised OAuth and was sent no
 *  key of its own, or it refused the sign-in Crew holds. */
export const signInMayFix = (s: McpServer) => s.status === 'error'
  && ((!!s.authCrewHeld && !!s.authGrantRefused) || (!!s.authChallenge && !s.headers))
/** A saved key was sent to a server that advertised OAuth, and it failed. */
export const keyOnOAuthServer = (s: McpServer) => s.status === 'error' && !!s.authChallenge && !!s.headers

/** The one step that fixes a row, or null when nothing on this page does. */
export type McpFix = 'copy_path' | 'sign_in' | 'fix_key' | 'edit' | 'reconnect'

/** `canSignIn`: this page can start the server's sign-in. Where it cannot, the
 *  details say where the sign-in happens, so no button claims it. */
export function mcpFix(s: McpServer, kind: McpStatusKind, canSignIn: boolean): McpFix | null {
  if (disabledInSharedConfig(s)) return s.disabledInFile ? 'copy_path' : null
  if (kind === 'sign_in_needed') return canSignIn ? 'sign_in' : null
  if (kind !== 'cant_connect' && kind !== 'cant_start') return null
  if (canSignIn && signInMayFix(s)) return 'sign_in'
  if (!isEditable(s)) return 'reconnect'
  // No new key can satisfy a server that wants OAuth: the saved one has to go.
  if (keyOnOAuthServer(s)) return 'edit'
  if (s.lastErrorHint === 'env_missing' || s.lastErrorHint === 'auth_rejected') return 'fix_key'
  return kind === 'cant_start' ? 'edit' : 'reconnect'
}

/** Whether a check can run for the row now. */
export const canCheck = (kind: McpStatusKind) => kind !== 'off' && kind !== 'blocked' && kind !== 'checking'

export type McpGroup = 'attention' | 'ready' | 'off'
export const MCP_GROUPS: readonly McpGroup[] = ['attention', 'ready', 'off']

export function mcpGroup(kind: McpStatusKind): McpGroup {
  if (kind === 'off') return 'off'
  return kind === 'sign_in_needed' || kind === 'cant_connect' || kind === 'cant_start' || kind === 'blocked' ? 'attention' : 'ready'
}

export const MCP_STATUS_KINDS: readonly McpStatusKind[] = [
  'connected', 'signed_in', 'sign_in_needed', 'cant_connect', 'cant_start', 'not_checked', 'blocked', 'off',
]

/** The status word. Named keys, not a built one, so the catalog scan sees each. */
export function mcpStatusLabel(kind: McpStatusKind): string {
  switch (kind) {
    case 'connected': return i18nT('pages.mcpServers.status_connected')
    case 'signed_in': return i18nT('pages.mcpServers.status_signed_in')
    case 'sign_in_needed': return i18nT('pages.mcpServers.status_sign_in_needed')
    case 'cant_connect': return i18nT('pages.mcpServers.status_cant_connect')
    case 'cant_start': return i18nT('pages.mcpServers.status_cant_start')
    case 'not_checked': return i18nT('pages.mcpServers.status_not_checked')
    case 'blocked': return i18nT('pages.mcpServers.status_blocked')
    case 'off': return i18nT('pages.mcpServers.status_off')
    case 'checking': return i18nT('pages.mcpServers.status_checking')
  }
}

/** What a status word means, for the legend and the word's own tip. */
export function mcpStatusMeaning(kind: McpStatusKind): string {
  switch (kind) {
    case 'connected': return i18nT('pages.mcpServers.means_connected')
    case 'signed_in': return i18nT('pages.mcpServers.means_signed_in')
    case 'sign_in_needed': return i18nT('pages.mcpServers.means_sign_in_needed')
    case 'cant_connect': return i18nT('pages.mcpServers.means_cant_connect')
    case 'cant_start': return i18nT('pages.mcpServers.means_cant_start')
    case 'not_checked': return i18nT('pages.mcpServers.means_not_checked')
    case 'blocked': return i18nT('pages.mcpServers.means_blocked')
    case 'off': return i18nT('pages.mcpServers.means_off')
    case 'checking': return i18nT('pages.mcpServers.means_checking')
  }
}

/** Where the server came from, in the reader's words. */
export function mcpSourceLabel(s: McpServer): string {
  if (s.builtin === true) return i18nT('pages.mcpServers.source_builtin')
  if (s.app) return i18nT('pages.mcpServers.source_app', { app: s.app })
  if (s.status === 'registry') return i18nT('pages.mcpServers.source_organization')
  if (s.kirocrewManaged) return i18nT('pages.mcpServers.source_you')
  return i18nT('pages.mcpServers.source_kiro_config')
}

/**
 * The row's one line under its name: why it needs someone, or else how many
 * tools it has. A failure with a known shape says that shape in words; any
 * other says only that the details are one click away, since the raw error is a
 * log line. The full text is always in the row's details.
 */
export function mcpReasonLine(s: McpServer, kind: McpStatusKind, opts: { signInUnsupported?: boolean; canSignIn?: boolean } = {}): string {
  if (kind === 'blocked') return i18nT('pages.mcpServers.reason_blocked')
  if (disabledByInvalidValue(s)) return i18nT('pages.mcpServers.reason_invalid_value')
  if (disabledInSharedConfig(s)) return i18nT('pages.mcpServers.reason_off_in_kiro_config')
  if (s.agentDropped) return i18nT('pages.mcpServers.reason_not_installed', { command: s.agentDropped.command })
  if (kind === 'sign_in_needed') {
    if (opts.signInUnsupported) return i18nT('pages.mcpServers.reason_sign_in_unavailable')
    if (s.authGrantRefused) return i18nT('pages.mcpServers.reason_sign_in_expired')
    return opts.canSignIn === false ? i18nT('pages.mcpServers.reason_sign_in_elsewhere') : ''
  }
  if (kind === 'cant_connect' || kind === 'cant_start') {
    switch (s.lastErrorHint) {
      case 'command_not_found': return i18nT('pages.mcpServers.reason_program_missing')
      case 'auth_rejected': return i18nT('pages.mcpServers.reason_key_rejected')
      case 'env_missing': return i18nT('pages.mcpServers.reason_key_missing')
      case 'timeout': return i18nT('pages.mcpServers.reason_timeout')
      default: return i18nT(kind === 'cant_connect' ? 'pages.mcpServers.reason_no_answer' : 'pages.mcpServers.reason_start_failed')
    }
  }
  if (kind === 'not_checked') {
    if (s.status === 'needs_auth') return i18nT('pages.mcpServers.reason_sign_in_unknown')
    if (s.status === 'registry') return i18nT('pages.mcpServers.reason_managed_by_org')
    if (s.status === 'routed' || (s.status === 'outdated' && s.error)) return i18nT('pages.mcpServers.reason_starts_with_chat')
    if (s.probedAt && readingIsAged(s)) return i18nT('pages.mcpServers.reason_last_checked', { when: timeAgo(s.probedAt) })
  }
  return s.tools?.length ? i18nT('pages.mcpServers.tools_count', { count: s.tools.length, n: fmtNumber(s.tools.length) }) : ''
}

/** The row's sentence for a declared-temp refusal the probe reported, one per cause. */
export function tempRefusalNote(r: McpTempRefusal): string {
  const vars = { key: r.key, path: r.path }
  if (r.cause === 'sealed') return i18nT('pages.overview.mcpTab.temp_refusal_sealed', vars)
  if (r.cause === 'unclassifiable') return i18nT('pages.overview.mcpTab.temp_refusal_unclassifiable', vars)
  return i18nT('pages.overview.mcpTab.temp_refusal_check_failed', vars)
}

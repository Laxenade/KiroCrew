/**
 * Reading what someone pastes to add an MCP server, and turning the form back
 * into a config entry. Pure functions: a web address, a command line, or the
 * JSON block a README shows all become the same draft, so one form serves all
 * three and editing a saved server.
 */
import { i18nT } from '../../i18n/t'
import type { McpCustomSpec } from '../../types'

/** One header or environment variable in the form. */
export interface KeyRow {
  /** Stable while the row is edited, so typing a name never remounts its input. */
  id: string
  name: string
  value: string
  /** The marker a read returned in place of the stored value. Sent back when the
   *  value is left empty, which keeps the stored one. */
  saved?: string
}

export interface OwnServerDraft {
  name: string
  remote: boolean
  /** The address, or the whole command line. */
  target: string
  keys: KeyRow[]
  /** The entry's other fields (`scopes`, `disabledTools`, ...), kept as they are. */
  rest: Record<string, unknown>
}

export interface OwnServerInput {
  drafts: OwnServerDraft[]
  /** Settings in the pasted JSON that Kiro Crew has no place for. */
  ignored: string[]
  error?: string
}

let rowSeq = 0
export const newKeyRow = (name = '', value = '', saved?: string): KeyRow => ({ id: `k${++rowSeq}`, name, value, saved })

/**
 * Split a command line on spaces, keeping quoted parts whole. A backslash is an
 * ordinary character, so a Windows path survives; inside double quotes it
 * escapes a double quote only.
 */
export function splitCommand(line: string): string[] {
  const out: string[] = []
  let word = ''
  let started = false
  let quote = ''
  for (let i = 0; i < line.length; i++) {
    const c = line[i]
    if (quote) {
      if (c === '\\' && quote === '"' && line[i + 1] === '"') { word += '"'; i++ }
      else if (c === quote) quote = ''
      else word += c
    } else if (c === '"' || c === "'") { quote = c; started = true }
    else if (/\s/.test(c)) {
      if (started) out.push(word)
      word = ''
      started = false
    } else { word += c; started = true }
  }
  if (started) out.push(word)
  return out
}

function quoteWord(word: string): string {
  if (word && !/[\s'"]/.test(word)) return word
  return word.includes("'") ? `"${word.replace(/"/g, '\\"')}"` : `'${word}'`
}

export const joinCommand = (words: string[]) => words.map(quoteWord).join(' ')

/** A value a README leaves for the reader to fill in, which is not a value. */
const isPlaceholder = (v: string) => /^(<.*>|\$\{input:.*\}|\$\{[A-Z0-9_]+\}|\{[^}]*\}|your[-_ ].*|xxx+|\.\.\.)$/i.test(v.trim())

const cleanName = (raw: string) => raw.replace(/[^a-zA-Z0-9_.-]+/g, '-').replace(/^[-.]+|[-.]+$/g, '')

function nameFromUrl(url: string): string {
  let host: string
  try { host = new URL(url).hostname } catch { return '' }
  if (host === 'localhost' || /^[\d.]+$|:/.test(host)) return 'local-server'
  return cleanName(host.replace(/^(mcp|www|api)\./, '').split('.')[0])
}

/** File names that say nothing about which server it is; its folder does. */
const GENERIC = /^(index|main|server|run|cli|app|start|dist|build|src|bin|out)$/i

function nameFromCommand(words: string[]): string {
  const [program = '', ...args] = words
  const runner = program.split(/[\\/]/).pop()?.replace(/\.(exe|cmd)$/i, '') ?? ''
  const plain = args.filter(a => !a.startsWith('-'))
  // `docker run -e KEY image`: options take values, so the image is the last word.
  let pick = runner === 'docker' || runner === 'podman' ? plain[plain.length - 1]
    : plain.filter(a => !(a === 'dlx' || a === 'run' || a === 'exec' || a === 'tool')).pop()
  if (/^(npx|bunx|uvx|pnpm|yarn|pipx)$/.test(runner)) pick = plain.find(a => !/^(dlx|run|exec|tool)$/.test(a))
  if (!pick) return cleanName(runner)
  const parts = pick.replace(/^@[^/]+\//, '').replace(/(.)[@:=].*$/, '$1').split(/[\\/]/).filter(Boolean)
  while (parts.length > 1 && GENERIC.test(parts[parts.length - 1].replace(/\.\w+$/, ''))) parts.pop()
  return cleanName((parts.pop() ?? '').replace(/\.(m?js|cjs|ts|py|sh)$/, ''))
}

const keyRows = (map: unknown): KeyRow[] =>
  map && typeof map === 'object' && !Array.isArray(map)
    ? Object.entries(map).map(([k, v]) => newKeyRow(k, isPlaceholder(String(v)) ? '' : String(v)))
    : []

/** Fields other tools write that Kiro Crew works out itself, so dropping them
 *  changes nothing. `disabled` is one: adding a server here turns it on. */
const REDUNDANT = new Set(['type', 'transport', 'disabled', 'enabled', 'name', 'description'])
const KNOWN = new Set(['command', 'args', 'env', 'url', 'serverUrl', 'httpUrl', 'headers', 'scopes', 'clientId'])

function draftFromEntry(name: string, entry: Record<string, unknown>, ignored: Set<string>): OwnServerDraft | null {
  // `serverUrl` and `httpUrl` are what two other tools call `url`.
  const url = [entry.url, entry.serverUrl, entry.httpUrl].find(v => typeof v === 'string') as string | undefined
  const command = typeof entry.command === 'string' ? entry.command : undefined
  if (!url && !command) return null
  for (const k of Object.keys(entry)) if (!KNOWN.has(k) && !REDUNDANT.has(k)) ignored.add(k)
  if (url) {
    const rest: Record<string, unknown> = {}
    if (entry.scopes !== undefined) rest.scopes = entry.scopes
    if (entry.clientId !== undefined) rest.clientId = entry.clientId
    return { name: name || nameFromUrl(url), remote: true, target: url, keys: keyRows(entry.headers), rest }
  }
  const args = Array.isArray(entry.args) ? entry.args.map(String) : []
  // Some guides put the whole line in `command`; a path with a space keeps its args.
  const words = args.length === 0 && /\s/.test(command!) ? splitCommand(command!) : [command!, ...args]
  return { name: name || nameFromCommand(words), remote: false, target: joinCommand(words), keys: keyRows(entry.env), rest: {} }
}

const isObject = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v)

function readJson(text: string): OwnServerInput {
  const none = { drafts: [], ignored: [] }
  let parsed: unknown
  // A README often shows only the inner `"name": { ... }`.
  const body = text.startsWith('"') ? `{${text.replace(/,\s*$/, '')}}` : text
  try { parsed = JSON.parse(body) } catch (e) {
    return { ...none, error: i18nT('pages.mcpServers.json_invalid', { reason: e instanceof Error ? e.message : String(e) }) }
  }
  if (!isObject(parsed)) return { ...none, error: i18nT('pages.mcpServers.json_no_server') }
  const ignored = new Set<string>()
  const nested = isObject(parsed.mcp) && isObject(parsed.mcp.servers) ? parsed.mcp.servers : undefined
  const map = parsed.mcpServers ?? parsed.servers ?? nested
    ?? (['command', 'url', 'serverUrl', 'httpUrl'].some(k => typeof parsed[k] === 'string') ? { '': parsed } : parsed)
  if (!isObject(map)) return { ...none, error: i18nT('pages.mcpServers.json_no_server') }
  const drafts: OwnServerDraft[] = []
  for (const [name, entry] of Object.entries(map)) {
    const draft = isObject(entry) ? draftFromEntry(name, entry, ignored) : null
    if (!draft) return { ...none, error: name ? i18nT('pages.mcpServers.json_entry_incomplete', { name }) : i18nT('pages.mcpServers.json_no_server') }
    drafts.push(draft)
  }
  if (drafts.length === 0) return { ...none, error: i18nT('pages.mcpServers.json_no_server') }
  return { drafts, ignored: [...ignored] }
}

/** What the pasted text adds: a web address, a command, or a JSON block. */
export function readOwnServers(input: string): OwnServerInput {
  const text = input.trim().replace(/^\$\s+/, '')
  if (!text) return { drafts: [], ignored: [] }
  if (/^[{["]/.test(text) && !/^"[^"]*"\s+\S/.test(text.replace(/^"[^"]*"\s*:/, '"":'))) return readJson(text)
  if (/^https?:\/\/\S+$/i.test(text)) {
    return { drafts: [{ name: nameFromUrl(text), remote: true, target: text, keys: [], rest: {} }], ignored: [] }
  }
  const words = splitCommand(text.replace(/\\\r?\n/g, ' '))
  const keys: KeyRow[] = []
  while (/^[A-Za-z_][A-Za-z0-9_]*=/.test(words[0] ?? '')) {
    const [name, ...value] = words.shift()!.split('=')
    keys.push(newKeyRow(name, isPlaceholder(value.join('=')) ? '' : value.join('=')))
  }
  if (words.length === 0) return { drafts: [], ignored: [], error: i18nT('pages.mcpServers.command_missing') }
  return { drafts: [{ name: nameFromCommand(words), remote: false, target: joinCommand(words), keys, rest: {} }], ignored: [] }
}

/**
 * A saved server as a draft, or null when the form cannot show it exactly, and
 * the JSON is edited instead. A read hides every stored header and environment
 * value behind one marker, so each comes back as a saved row with no value.
 */
export function draftFromSaved(name: string, spec: McpCustomSpec): OwnServerDraft | null {
  const { command, args = [], env, url, headers, ...rest } = spec
  const saved = (map?: Record<string, string>) => Object.entries(map ?? {}).map(([k, v]) => (v ? newKeyRow(k, '', v) : newKeyRow(k)))
  if (url) return { name, remote: true, target: url, keys: saved(headers), rest }
  if (!command) return null
  const words = [command, ...args]
  const target = joinCommand(words)
  const back = splitCommand(target)
  if (back.length !== words.length || back.some((w, i) => w !== words[i])) return null
  return { name, remote: false, target, keys: saved(env), rest }
}

/** The config entry a draft saves as. */
export function draftToSpec(d: OwnServerDraft): McpCustomSpec {
  const map: Record<string, string> = {}
  for (const k of d.keys) if (k.name.trim()) map[k.name.trim()] = k.value || k.saved || ''
  const keys = Object.keys(map).length > 0
  if (d.remote) return { ...d.rest, url: d.target.trim(), ...(keys ? { headers: map } : {}) }
  const [command = '', ...args] = splitCommand(d.target)
  return { ...d.rest, command, ...(args.length > 0 ? { args } : {}), ...(keys ? { env: map } : {}) }
}

/** Whether a value should be typed hidden, by the name it is stored under. */
export const isSecretName = (name: string) => /key|token|secret|pass|auth|credential|cookie/i.test(name)

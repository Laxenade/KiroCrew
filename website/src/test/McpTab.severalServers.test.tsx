/** What the MCP list keeps apart when more than one server is in play. */
import { StrictMode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { api } from '../api/client'
import { NavigationLeaveGuardProvider } from '../components/NavigationLeaveGuard'
import SidePanelLayout from '../components/SidePanelLayout'
import McpRowSignIn from '../pages/overview/McpRowSignIn'
import type { McpServer } from '../types'
import { findRow, openDetails, reasonOf, renderMcpTab } from './McpTabTestUtils'
import McpTab from '../pages/overview/McpTab'

vi.mock('../api/client', () => ({
  api: {
    mcpServers: vi.fn(), mcpProbe: vi.fn(), mcpProbeOne: vi.fn(), mcpGlobalScopes: vi.fn(), kirocrewConfig: vi.fn(), acpBackends: vi.fn(),
    mcpToolGrants: vi.fn(), connectionsMintServer: vi.fn(), connectionsMintServerState: vi.fn(),
  },
}))
const mocked = vi.mocked(api)
const broken = (name: string): McpServer => ({
  name, command: 'npx', args: [name], status: 'error', error: 'boom', enabled: true, tools: [], probedAt: 1_790_000_000, presence: { kirocrew: true, kiroGlobal: false },
} as unknown as McpServer)

beforeEach(() => {
  sessionStorage.clear()
  mocked.mcpServers.mockReset().mockResolvedValue([])
  mocked.mcpProbe.mockReset().mockResolvedValue([])
  mocked.mcpProbeOne.mockReset()
  mocked.mcpGlobalScopes.mockReset().mockResolvedValue({ scopes: [] })
  mocked.kirocrewConfig.mockReset().mockResolvedValue({})
  mocked.acpBackends.mockReset().mockResolvedValue({ backends: [] } as never)
  mocked.mcpToolGrants.mockReset().mockResolvedValue({ grants: [], refusal: null } as never)
  mocked.connectionsMintServer.mockReset()
  mocked.connectionsMintServerState.mockReset()
})

describe('several servers at once', () => {
  it('says it on each of two servers whose Reconnect could not run', async () => {
    mocked.mcpServers.mockResolvedValue([broken('alpha'), broken('beta')])
    mocked.mcpProbeOne.mockRejectedValue(new Error('MCP config is busy; retry'))
    renderMcpTab()
    for (const name of ['alpha', 'beta']) fireEvent.click(within(await findRow(name)).getByRole('button', { name: 'Reconnect' }))
    await waitFor(() => {
      expect(reasonOf('alpha')).toContain('The check could not run.')
      expect(reasonOf('beta')).toContain('The check could not run.')
    })
  })

  it('asks before opening another server drops a client secret typed in this one', async () => {
    const withSecret = { ...broken('alpha'), command: undefined, url: 'https://alpha.example/mcp', clientId: 'c', clientSecret: 'none', clientSecretTarget: 't' } as unknown as McpServer
    mocked.mcpServers.mockResolvedValue([withSecret, broken('beta')])
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter><NavigationLeaveGuardProvider>
          <SidePanelLayout title="Customize" tabs={[{ key: 'mcp-servers', label: 'MCP Servers', icon: null }]}>{() => <McpTab />}</SidePanelLayout>
        </NavigationLeaveGuardProvider></MemoryRouter>
      </QueryClientProvider>,
    )
    await findRow('alpha')
    const details = within(await openDetails('alpha'))
    fireEvent.click(within(details.getByTestId('mcp-client-secret')).getByRole('button', { name: 'Add' }))
    const field = details.getByLabelText('Client secret for alpha')
    fireEvent.change(field, { target: { value: 'typed' } })

    fireEvent.click(screen.getByRole('button', { name: 'Details of beta' }))
    const question = within(await screen.findByRole('dialog'))
    expect(screen.getByRole('complementary', { name: 'Details of alpha' })).toBeInTheDocument()
    fireEvent.click(question.getByRole('button', { name: /cancel/i }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(field).toHaveValue('typed')

    fireEvent.click(screen.getByRole('button', { name: 'Details of beta' }))
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: /discard/i }))
    expect(await screen.findByRole('complementary', { name: 'Details of beta' })).toBeInTheDocument()
  })

  it('still takes back an Always allow of a server the policy blocks', async () => {
    mocked.mcpServers.mockResolvedValue([{ ...broken('shady'), status: 'ok', tools: ['read'], policyBlocked: 'Not on the list.' } as McpServer])
    mocked.mcpToolGrants.mockResolvedValue({ grants: [{ ref: '@shady/read' }], refusal: null } as never)
    renderMcpTab()
    await findRow('shady')
    expect(within(await screen.findByTestId('mcp-other-tool-grants')).getByRole('switch')).toBeEnabled()
  })

  it('starts the sign-in the row asked for even when React mounts the control twice', async () => {
    mocked.connectionsMintServer.mockResolvedValue({ ok: true, slug: 'wiki', state: 'minting', token: 't' } as never)
    mocked.connectionsMintServerState.mockResolvedValue({ slug: 'wiki', state: 'waiting', oauth_url: 'https://wiki.example/authorize' } as never)
    const onStarted = vi.fn()
    render(
      <StrictMode><QueryClientProvider client={new QueryClient()}><MemoryRouter>
        <McpRowSignIn target={{ server: 'wiki' }} serverName="wiki" autoStart onStarted={onStarted} />
      </MemoryRouter></QueryClientProvider></StrictMode>,
    )
    expect(await screen.findByRole('link', { name: /Authorize/ }, { timeout: 5000 })).toHaveAttribute('href', 'https://wiki.example/authorize')
    expect(mocked.connectionsMintServer).toHaveBeenCalledTimes(1)
    expect(onStarted).toHaveBeenCalledTimes(1)
  })
})

/**
 * A rejected campaign read is shown as the error it is, never as "no campaigns".
 *
 * The list read feeds the welcome screen and the History section, so folding a
 * failure into an empty list tells the person their research is gone. The detail
 * read has the same shape: a rejected read left "Loading…" up for good.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { screen, fireEvent, waitFor } from '@testing-library/react'

import { renderWithProviders } from './helpers'
import { i18nT } from '../src/i18n'
import ResearchLabPage from '../src/ResearchLabPage'
import { api } from '../src/api'

vi.mock('../src/api', async (importOriginal) => {
  const mod = await importOriginal<typeof import('../src/api')>()
  return {
    ...mod,
    api: {
      ...mod.api,
      researchCampaigns: vi.fn(),
      researchCampaign: vi.fn(),
      researchReportStatus: vi.fn(),
      researchKnowledgeStatus: vi.fn(),
    },
  }
})

class StubEventSource {
  onmessage: (() => void) | null = null
  onerror: (() => void) | null = null
  close() {}
}

const CAMPAIGN = {
  id: 'camp-1',
  name: 'API rate limiting',
  question: 'How do other teams handle API rate limiting?',
  sub_questions: '[]',
  sources: '',
  max_cycles: 10,
  idle_secs: 60,
  status: 'complete',
  total_cycles: 3,
  findings: [],
}

const WELCOME = () => i18nT('apps.autoResearch.researchLabPage.run_autonomous_research_campaigns')
const LOADING = () => i18nT('apps.autoResearch.researchLabPage.loading')

describe('ResearchLabPage failed reads', () => {
  beforeEach(() => {
    vi.stubGlobal('EventSource', StubEventSource)
    vi.mocked(api.researchReportStatus).mockResolvedValue({ slug: null })
    vi.mocked(api.researchKnowledgeStatus).mockResolvedValue({ in_library: false })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('shows the error, not the welcome screen, when the campaign list read fails', async () => {
    vi.mocked(api.researchCampaigns).mockRejectedValue(new Error('campaigns store unavailable'))
    renderWithProviders(<ResearchLabPage />)

    expect((await screen.findByRole('alert')).textContent).toMatch(/campaigns store unavailable/)
    expect(screen.queryByText(WELCOME())).toBeNull()
  })

  it('shows the error, not "Loading", when the opened campaign read fails', async () => {
    vi.mocked(api.researchCampaigns).mockResolvedValue([CAMPAIGN])
    vi.mocked(api.researchCampaign).mockRejectedValue(new Error('campaign file unreadable'))
    renderWithProviders(<ResearchLabPage />)
    fireEvent.click(await screen.findByText(CAMPAIGN.question))

    expect((await screen.findByRole('alert')).textContent).toMatch(/campaign file unreadable/)
    expect(screen.queryByText(LOADING())).toBeNull()
  })

  it('still shows the welcome screen for a successful empty list', async () => {
    vi.mocked(api.researchCampaigns).mockResolvedValue([])
    renderWithProviders(<ResearchLabPage />)

    expect(await screen.findByText(WELCOME())).toBeTruthy()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('still lists campaigns after a successful read', async () => {
    vi.mocked(api.researchCampaigns).mockResolvedValue([CAMPAIGN])
    renderWithProviders(<ResearchLabPage />)

    await waitFor(() => expect(screen.getByText(CAMPAIGN.question)).toBeTruthy())
    expect(screen.queryByText(WELCOME())).toBeNull()
  })

  it('keeps the listed campaigns when a later re-read fails', async () => {
    vi.mocked(api.researchCampaigns).mockResolvedValueOnce([CAMPAIGN])
    const { queryClient } = renderWithProviders(<ResearchLabPage />)
    await screen.findByText(CAMPAIGN.question)

    vi.mocked(api.researchCampaigns).mockRejectedValue(new Error('campaigns store unavailable'))
    await queryClient.invalidateQueries({ queryKey: ['research-campaigns'] })

    await waitFor(() =>
      expect(queryClient.getQueryState(['research-campaigns'])?.status).toBe('error'),
    )
    expect(screen.getByText(CAMPAIGN.question)).toBeTruthy()
    expect(screen.queryByText(/campaigns store unavailable/)).toBeNull()
  })
})

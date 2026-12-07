/**
 * An open report follows the campaign it belongs to.
 *
 * The agent appends to the report after every cycle, and the page re-reads the
 * campaign (an SSE message, or the 5 s fallback poll) so the finding cards
 * update. The report body is a separate read, so it has to be re-read when the
 * campaign changes, or the open report keeps showing the first copy it fetched.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { screen, fireEvent, act, waitFor } from '@testing-library/react'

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
      researchReport: vi.fn(),
      researchReportStatus: vi.fn(),
      researchKnowledgeStatus: vi.fn(),
    },
  }
})

const sources: StubEventSource[] = []
class StubEventSource {
  onmessage: (() => void) | null = null
  onerror: (() => void) | null = null
  constructor() {
    sources.push(this)
  }
  close() {}
}

const FINDING = (cycle: number) => ({
  cycle,
  summary: `s${cycle}`,
  sources_checked: [],
  sources_empty: [],
  new_findings_count: 1,
  evidence_strength: 'moderate',
  key_insight: `k${cycle}`,
})

const CAMPAIGN = {
  id: 'camp-1',
  name: 'API rate limiting',
  question: 'How do other teams handle API rate limiting?',
  sub_questions: '[]',
  sources: '',
  max_cycles: 10,
  idle_secs: 60,
  status: 'running',
  total_cycles: 1,
  findings: [FINDING(1)],
}

const VIEW = () => i18nT('apps.autoResearch.researchLabPage.view_report')

describe('ResearchLabPage open report', () => {
  beforeEach(() => {
    sources.length = 0
    vi.clearAllMocks()
    vi.stubGlobal('EventSource', StubEventSource)
    vi.mocked(api.researchCampaigns).mockResolvedValue([CAMPAIGN])
    vi.mocked(api.researchCampaign).mockResolvedValue(CAMPAIGN)
    vi.mocked(api.researchReportStatus).mockResolvedValue({ slug: null })
    vi.mocked(api.researchKnowledgeStatus).mockResolvedValue({ in_library: false })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  async function openReport() {
    // The host's per-app query client never ages a read.
    renderWithProviders(<ResearchLabPage />, { queryDefaults: { staleTime: Infinity } })
    fireEvent.click(await screen.findByText(CAMPAIGN.question))
    fireEvent.click(await screen.findByRole('button', { name: VIEW() }))
  }

  it('shows the cycle the agent just added after the campaign updates', async () => {
    vi.mocked(api.researchReport).mockResolvedValue({ report: 'Cycle one' })
    await openReport()
    expect(await screen.findByText('Cycle one')).toBeTruthy()

    const next = { ...CAMPAIGN, total_cycles: 2, findings: [FINDING(1), FINDING(2)] }
    vi.mocked(api.researchCampaign).mockResolvedValue(next)
    vi.mocked(api.researchReport).mockResolvedValue({ report: 'Cycle one, Cycle two' })
    await act(async () => {
      sources[0].onmessage?.()
    })

    expect(await screen.findByText(/Cycle two/)).toBeTruthy()
  })

  it('shows the final report when the campaign completes', async () => {
    vi.mocked(api.researchReport).mockResolvedValue({ report: 'Draft' })
    await openReport()
    expect(await screen.findByText('Draft')).toBeTruthy()

    vi.mocked(api.researchCampaign).mockResolvedValue({ ...CAMPAIGN, status: 'complete' })
    vi.mocked(api.researchReport).mockResolvedValue({ report: 'Final' })
    await act(async () => {
      sources[0].onmessage?.()
    })

    expect(await screen.findByText('Final')).toBeTruthy()
  })

  it('follows the campaign through the fallback poll when the event stream fails', async () => {
    vi.mocked(api.researchReport).mockResolvedValue({ report: 'Cycle one' })
    await openReport()
    expect(await screen.findByText('Cycle one')).toBeTruthy()

    vi.useFakeTimers({ shouldAdvanceTime: false })
    try {
      await act(async () => {
        sources[0].onerror?.()
      })
      vi.mocked(api.researchReport).mockResolvedValue({ report: 'Cycle one, Cycle two' })
      const readsBefore = vi.mocked(api.researchReport).mock.calls.length
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000)
      })
      expect(vi.mocked(api.researchReport).mock.calls.length).toBe(readsBefore + 1)
      // react-query hands the read's result to the page on a 0 ms timer.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1)
      })
      expect(screen.getByText(/Cycle two/)).toBeTruthy()
    } finally {
      vi.useRealTimers()
    }
  })

  it('reads no report while the report is closed', async () => {
    vi.mocked(api.researchReport).mockResolvedValue({ report: 'Cycle one' })
    renderWithProviders(<ResearchLabPage />, { queryDefaults: { staleTime: Infinity } })
    fireEvent.click(await screen.findByText(CAMPAIGN.question))
    await screen.findByRole('button', { name: VIEW() })

    await act(async () => {
      sources[0].onmessage?.()
    })
    await waitFor(() => expect(api.researchCampaign).toHaveBeenCalled())

    expect(api.researchReport).not.toHaveBeenCalled()
  })

  it('reads no report on the fallback poll while the report is closed', async () => {
    vi.mocked(api.researchReport).mockResolvedValue({ report: 'Cycle one' })
    renderWithProviders(<ResearchLabPage />, { queryDefaults: { staleTime: Infinity } })
    fireEvent.click(await screen.findByText(CAMPAIGN.question))
    await screen.findByRole('button', { name: VIEW() })

    vi.useFakeTimers({ shouldAdvanceTime: false })
    try {
      await act(async () => {
        sources[0].onerror?.()
      })
      const campaignReads = vi.mocked(api.researchCampaign).mock.calls.length
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000)
      })
      // The campaign poll ran, so the report would have been read if it polled too.
      expect(vi.mocked(api.researchCampaign).mock.calls.length).toBe(campaignReads + 1)
      expect(api.researchReport).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })
})

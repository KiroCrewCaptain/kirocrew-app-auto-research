/**
 * The campaign view follows the campaign through its event stream, and polls
 * every 5 s only while that stream is down.
 *
 * The browser re-opens a dropped EventSource by itself (a gateway restart, a
 * laptop waking, a network change). Once it is open again the view goes back
 * to the stream, re-reads once what a missed message left stale, and stops
 * the 5 s poll. A stream the browser gave up on (CLOSED) keeps the poll.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { screen, fireEvent, act } from '@testing-library/react'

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
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSED = 2
  readyState = StubEventSource.CONNECTING
  closed = false
  onopen: (() => void) | null = null
  onmessage: (() => void) | null = null
  onerror: (() => void) | null = null
  constructor() {
    sources.push(this)
  }
  close() {
    this.closed = true
    this.readyState = StubEventSource.CLOSED
  }
  // What the browser does: open, drop (it then retries by itself), re-open.
  open() {
    this.readyState = StubEventSource.OPEN
    this.onopen?.()
  }
  drop(givenUp = false) {
    this.readyState = givenUp ? StubEventSource.CLOSED : StubEventSource.CONNECTING
    this.onerror?.()
  }
}

const CAMPAIGN = {
  id: 'camp-1',
  name: 'API rate limiting',
  question: 'How do other teams handle API rate limiting?',
  sub_questions: '[]',
  sources: '',
  max_cycles: 30,
  idle_secs: 60,
  status: 'running',
  total_cycles: 1,
  findings: [],
}

const reads = () => vi.mocked(api.researchCampaign).mock.calls.length
const reportReads = () => vi.mocked(api.researchReport).mock.calls.length

describe('ResearchLabPage campaign stream after a dropped connection', () => {
  beforeEach(() => {
    sources.length = 0
    vi.clearAllMocks()
    vi.stubGlobal('EventSource', StubEventSource)
    vi.mocked(api.researchCampaigns).mockResolvedValue([CAMPAIGN])
    vi.mocked(api.researchCampaign).mockResolvedValue(CAMPAIGN)
    vi.mocked(api.researchReport).mockResolvedValue({ report: '' })
    vi.mocked(api.researchReportStatus).mockResolvedValue({ slug: null })
    vi.mocked(api.researchKnowledgeStatus).mockResolvedValue({ in_library: false })
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  async function openCampaign() {
    // The host's per-app query client never ages a read.
    renderWithProviders(<ResearchLabPage />, { queryDefaults: { staleTime: Infinity } })
    fireEvent.click(await screen.findByText(CAMPAIGN.question))
    await screen.findByText(CAMPAIGN.name)
    expect(sources).toHaveLength(1)
    vi.useFakeTimers({ shouldAdvanceTime: false })
    const beforeOpen = reads()
    await act(async () => {
      sources[0].open()
    })
    // The first open has missed nothing, so it reads nothing extra.
    expect(reads()).toBe(beforeOpen)
  }

  it('leaves the stream to the browser to re-open when it drops', async () => {
    await openCampaign()
    await act(async () => {
      sources[0].drop()
    })
    expect(sources[0].closed).toBe(false)
  })

  it('stops the 5 s poll and re-reads once when the stream is open again', async () => {
    await openCampaign()
    await act(async () => {
      sources[0].drop()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000)
    })
    const whileDown = reads()

    await act(async () => {
      sources[0].open()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000)
    })
    // One catch-up read for what a missed message left stale, then nothing
    // for a minute with nothing pushed (a poll that kept going would add 12).
    expect(reads()).toBe(whileDown + 1)
  })

  it('polls every 5 s while the stream is down', async () => {
    await openCampaign()
    await act(async () => {
      sources[0].drop()
    })
    const before = reads()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000)
    })
    expect(reads()).toBe(before + 1)
  })

  it('keeps polling when the browser gives up on the stream', async () => {
    await openCampaign()
    await act(async () => {
      sources[0].drop(true)
    })
    const before = reads()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000)
    })
    expect(reads()).toBe(before + 2)
    // The page does not open a stream of its own in place of the one given up on.
    expect(sources).toHaveLength(1)
  })

  it('an open report follows the stream the same way', async () => {
    await openCampaign()
    vi.useRealTimers()
    fireEvent.click(await screen.findByRole('button', { name: i18nT('apps.autoResearch.researchLabPage.view_report') }))
    await vi.waitFor(() => expect(reportReads()).toBeGreaterThan(0))
    vi.useFakeTimers({ shouldAdvanceTime: false })
    const beforeDrop = reportReads()
    await act(async () => {
      sources[0].drop()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000)
    })
    // While the stream is down the open report polls with the campaign.
    const whileDown = reportReads()
    expect(whileDown).toBe(beforeDrop + 1)

    await act(async () => {
      sources[0].open()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000)
    })
    expect(reportReads()).toBe(whileDown + 1)
  })
})

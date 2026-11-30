/**
 * A clarifier's recommendation and answer lines are each one catalog message
 * with the value inside it. Gluing a translated label to the value with a
 * space fixed the label in front and kept its colon, so no language could
 * put the value where its own grammar needs it.
 */
import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import GrillTree from '../src/GrillTree'
import type { GrillNode } from '../src/grillTreeModel'
import { stubLocale } from './stubs/app-sdk'

// A stand-in catalog whose wording puts each value first.
vi.mock('../i18n/de.json', () => ({
  default: { apps: { autoResearch: { grillTree: { recommended_value: '<value/> empfohlen', answered_value: '{{answer}} gewählt' } } } },
}))

const open: GrillNode = { id: 'c1', parent: null, kind: 'clarifier', text: 'Which market?', recommended: 'EU', answer: '', origin: 'grill', status: 'open' }
const answered: GrillNode = { ...open, id: 'c2', text: 'Which tier?', recommended: '', answer: 'Enterprise', status: 'answered' }

const renderTree = () => render(<GrillTree tree={[open, answered]} dispatch={vi.fn()} onExpand={vi.fn()} />)

describe('GrillTree clarifier lines', () => {
  it('reads each line as one message, the recommendation set in italics', () => {
    renderTree()
    const rec = screen.getByText('EU')
    expect(rec.tagName).toBe('EM')
    expect(rec.parentElement).toHaveTextContent(/^rec: EU$/)
    expect(screen.getByText('answered: Enterprise')).toBeInTheDocument()
  })

  it('lets a translation place the value', () => {
    stubLocale('de')
    renderTree()
    expect(screen.getByText('EU').parentElement).toHaveTextContent(/^EU empfohlen$/)
    expect(screen.getByText('Enterprise gewählt')).toBeInTheDocument()
  })
})

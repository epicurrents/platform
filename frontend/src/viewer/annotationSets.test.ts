/**
 * Tests for putting a recording's stored annotation sets on its viewer resource.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { DataResource } from '@epicurrents/core/dist/types'

const getRecordingAnnotationSets = vi.fn()
vi.mock('#api/annotations', () => ({
    getRecordingAnnotationSets: (...args: unknown[]) => getRecordingAnnotationSets(...args),
}))

import { loadAnnotationSets } from './annotationSets'

const SETS = [
    {
        set: 'rater-a',
        name: 'Rater A',
        events: [
            { timestamp: 5, duration: 12, codes: { hed: 'X' } },
            { timestamp: 40, duration: null, codes: { hed: 'X' } },
        ],
    },
    { set: 'rater-b', name: 'Rater B', events: [] },
]

const resourceStub = (fields: Record<string, unknown> = {}) => {
    const addAnnotationSets = vi.fn(() => true)
    return { addAnnotationSets, resource: { addAnnotationSets, state: 'ready', ...fields } as unknown as DataResource }
}

beforeEach(() => {
    getRecordingAnnotationSets.mockReset().mockResolvedValue(SETS)
})

describe('loadAnnotationSets', () => {
    it('adds every set, an empty one included, with unlabelled coded events', async () => {
        const { addAnnotationSets, resource } = resourceStub()
        await loadAnnotationSets(resource, 'HASH', 'token')
        expect(getRecordingAnnotationSets).toHaveBeenCalledWith('HASH', 'token')
        const event = { class: 'event', codes: { hed: 'X' }, label: '', priority: 400, value: null }
        expect(addAnnotationSets).toHaveBeenCalledWith(
            {
                events: [{ ...event, duration: 12, start: 5 }, { ...event, duration: 0, start: 40 }],
                id: 'rater-a',
                label: 'Rater A',
            },
            { events: [], id: 'rater-b', label: 'Rater B' },
        )
    })

    it('adds nothing for a recording without sets', async () => {
        getRecordingAnnotationSets.mockResolvedValue([])
        const { addAnnotationSets, resource } = resourceStub()
        await loadAnnotationSets(resource, 'HASH')
        expect(addAnnotationSets).not.toHaveBeenCalled()
    })

    it('leaves a resource destroyed while the sets were read', async () => {
        const { addAnnotationSets, resource } = resourceStub({ state: 'destroyed' })
        await loadAnnotationSets(resource, 'HASH')
        expect(addAnnotationSets).not.toHaveBeenCalled()
    })

    it('asks for nothing when the resource takes no sets', async () => {
        await loadAnnotationSets({ state: 'ready' } as unknown as DataResource, 'HASH')
        expect(getRecordingAnnotationSets).not.toHaveBeenCalled()
    })
})

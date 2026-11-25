/**
 * The dicom plugin's OHIF configuration marking the segments of named contacts when the platform viewer around the
 * frame asks it to. The configuration is a plain script OHIF loads before itself, so it is run here against a window of
 * its own with a stand-in for OHIF's segmentation service.
 */

import { describe, expect, it } from 'vitest'
import SOURCE from '../../../../plugins/dicom/ohif-app-config.js?raw'

const ORIGIN = 'https://platform.example'
const DEFAULT_STYLE = { fillAlpha: 0.5, outlineOpacity: 1 }

type Segment = { label: string, segmentIndex: number }
type Specifier = { segmentIndex: number, segmentationId: string, type: string, viewportId: string }

/**
 * A segmentation of four contacts shown in an axial viewport and a 3D one, where RB2 is already hidden, and a second
 * segmentation without contacts shown in the axial viewport.
 */
const segmentationService = () => {
    const segments = (labels: string[]) => Object.fromEntries(
        labels.map((label, i) => [i + 1, { label, segmentIndex: i + 1 } as Segment])
    )
    const segmentations = [
        { segmentationId: 'contacts', segments: segments(['LA1', 'LA2', 'RB1', 'RB2']) },
        { segmentationId: 'lesion', segments: segments(['Lesion']) },
    ]
    const representations: Record<string, Record<string, unknown>[]> = {
        'ax|contacts': [{ type: 'Labelmap', viewportId: 'ax' }],
        '3d|contacts': [{ segments: { 4: { visible: false } }, type: 'Surface', viewportId: '3d' }],
        'ax|lesion': [{ type: 'Labelmap', viewportId: 'ax' }],
    }
    const styles = new Map<string, Record<string, unknown>>()
    const key = (s: Specifier) => `${s.viewportId}|${s.segmentationId}|${s.segmentIndex}`
    const hidden = new Set(['3d|contacts|4'])
    const calls = [] as unknown[][]
    return {
        calls,
        hidden,
        style: (viewportId: string, segmentationId: string, segmentIndex: number) =>
            styles.get(`${viewportId}|${segmentationId}|${segmentIndex}`) ?? DEFAULT_STYLE,
        service: {
            getSegmentationRepresentations: (viewportId: string, { segmentationId }: { segmentationId: string }) =>
                representations[`${viewportId}|${segmentationId}`] ?? [],
            getSegmentations: () => segmentations,
            getStyle: (specifier: Specifier) => styles.get(key(specifier)) ?? DEFAULT_STYLE,
            getViewportIdsWithSegmentation: (segmentationId: string) =>
                segmentationId === 'contacts' ? ['ax', '3d'] : ['ax'],
            setSegmentVisibility: (
                viewportId: string, segmentationId: string, segmentIndex: number, visible: boolean, type: string
            ) => {
                calls.push(['visibility', viewportId, segmentationId, segmentIndex, visible, type])
                const name = `${viewportId}|${segmentationId}|${segmentIndex}`
                if (visible) {
                    hidden.delete(name)
                } else {
                    hidden.add(name)
                }
            },
            setStyle: (specifier: Specifier, style: Record<string, unknown>, merge = true) => {
                calls.push(['style', key(specifier), merge])
                const current = styles.get(key(specifier)) ?? DEFAULT_STYLE
                styles.set(key(specifier), merge ? { ...current, ...style } : style)
            },
        },
    }
}

/** Run the configuration in a window of its own, framed unless told otherwise, and return its message listeners. */
const load = (options: { framed?: boolean, withService?: boolean } = {}) => {
    const fake = segmentationService()
    const parent = {}
    const listeners = [] as ((event: unknown) => void)[]
    const window = {
        addEventListener: (type: string, listener: (event: unknown) => void) => {
            if (type === 'message') {
                listeners.push(listener)
            }
        },
        location: { origin: ORIGIN },
        parent: undefined as unknown,
        services: options.withService === false ? undefined : { segmentationService: fake.service },
    }
    window.parent = options.framed === false ? window : parent
    new Function('window', SOURCE)(window)
    /** Deliver a message from the parent window at the configuration's origin, unless told otherwise. */
    const post = (data: unknown, from: { origin?: string, source?: unknown } = {}) => {
        for (const listener of listeners) {
            listener({ data, origin: from.origin ?? ORIGIN, source: 'source' in from ? from.source : parent })
        }
    }
    return { ...fake, listeners, post }
}

const HIGHLIGHT = 'epicurrents:radiology:highlight'
const CLEAR = 'epicurrents:radiology:clear'

describe('marking the segments of named contacts', () => {
    it('fills the named segments and dims the others in a 2D viewport', () => {
        const { post, style } = load()
        post({ contacts: ['LA1', 'la2 '], type: HIGHLIGHT })
        expect(style('ax', 'contacts', 1)).toMatchObject({ fillAlpha: 0.9, renderOutline: true })
        expect(style('ax', 'contacts', 2)).toMatchObject({ fillAlpha: 0.9, renderOutline: true })
        expect(style('ax', 'contacts', 3)).toMatchObject({ fillAlpha: 0.1 })
        expect(style('ax', 'contacts', 4)).toMatchObject({ fillAlpha: 0.1 })
    })

    it('hides the other surfaces in a 3D viewport, leaving a hidden one as it is', () => {
        const { calls, hidden, post } = load()
        post({ contacts: ['LA1', 'LA2'], type: HIGHLIGHT })
        expect(calls.filter(call => call[0] === 'visibility')).toEqual([
            ['visibility', '3d', 'contacts', 3, false, 'Surface'],
        ])
        expect([...hidden].sort()).toEqual(['3d|contacts|3', '3d|contacts|4'])
    })

    it('leaves a segmentation without a named segment alone', () => {
        const { calls, post } = load()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        expect(calls.some(call => String(call[1]).includes('lesion') || call[2] === 'lesion')).toBe(false)
    })

    it('takes the marks back, restoring each style and visibility it changed', () => {
        const { hidden, post, style } = load()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        post({ type: CLEAR })
        for (const index of [1, 2, 3, 4]) {
            expect(style('ax', 'contacts', index)).toEqual(DEFAULT_STYLE)
        }
        expect([...hidden]).toEqual(['3d|contacts|4'])
    })

    it('replaces the marks in place with those of the next contacts', () => {
        const { hidden, post, style } = load()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        post({ contacts: ['RB1'], type: HIGHLIGHT })
        expect(style('ax', 'contacts', 1)).toMatchObject({ fillAlpha: 0.1 })
        expect(style('ax', 'contacts', 3)).toMatchObject({ fillAlpha: 0.9 })
        expect([...hidden].sort()).toEqual(['3d|contacts|1', '3d|contacts|2', '3d|contacts|4'])
    })

    it('ignores a message from another window or another origin, and any other message', () => {
        const { calls, post } = load()
        post({ contacts: ['LA1'], type: HIGHLIGHT }, { source: {} })
        post({ contacts: ['LA1'], type: HIGHLIGHT }, { origin: 'https://elsewhere.example' })
        post({ contacts: 'LA1', type: HIGHLIGHT })
        post({ type: 'epicurrents:radiology:return' })
        post(null)
        expect(calls).toEqual([])
    })

    it('does nothing before OHIF has published its services', () => {
        const { post } = load({ withService: false })
        expect(() => post({ contacts: ['LA1'], type: HIGHLIGHT })).not.toThrow()
    })

    it('listens only when framed', () => {
        expect(load({ framed: false }).listeners).toEqual([])
        expect(load().listeners).toHaveLength(1)
    })
})

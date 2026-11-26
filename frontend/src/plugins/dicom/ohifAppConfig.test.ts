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
 * A segmentation of four contacts shown in an axial viewport and a 3D one, where RB2 is already hidden, a second
 * segmentation without contacts, and a third drawn per shaft with one contact of its own, both shown in the axial
 * viewport.
 */
const segmentationService = () => {
    const segments = (labels: string[]) => Object.fromEntries(
        labels.map((label, i) => [i + 1, { label, segmentIndex: i + 1 } as Segment])
    )
    const segmentations = [
        { segmentationId: 'contacts', segments: segments(['LA1', 'LA2', 'RB1', 'RB2']) },
        { segmentationId: 'lesion', segments: segments(['Lesion']) },
        { segmentationId: 'shafts', segments: segments(['LA', 'RB', 'LA2']) },
    ]
    const representations: Record<string, Record<string, unknown>[]> = {
        'ax|contacts': [{ type: 'Labelmap', viewportId: 'ax' }],
        '3d|contacts': [{ segments: { 4: { visible: false } }, type: 'Surface', viewportId: '3d' }],
        'ax|lesion': [{ type: 'Labelmap', viewportId: 'ax' }],
        'ax|shafts': [{ type: 'Labelmap', viewportId: 'ax' }],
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
    return { ...fake, frameWindow: window as Record<string, unknown>, listeners, post }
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

    it('marks the segment of a contact\'s shaft where a segmentation has none for the contact', () => {
        const { post, style } = load()
        post({ contacts: ['la1', 'RB2'], type: HIGHLIGHT })
        expect(style('ax', 'shafts', 1)).toMatchObject({ fillAlpha: 0.9 })
        expect(style('ax', 'shafts', 2)).toMatchObject({ fillAlpha: 0.9 })
        expect(style('ax', 'shafts', 3)).toMatchObject({ fillAlpha: 0.1 })
    })

    it('marks a contact\'s own segment rather than its shaft\'s', () => {
        const { post, style } = load()
        post({ contacts: ['LA2'], type: HIGHLIGHT })
        expect(style('ax', 'shafts', 3)).toMatchObject({ fillAlpha: 0.9 })
        expect(style('ax', 'shafts', 1)).toMatchObject({ fillAlpha: 0.1 })
        expect(style('ax', 'contacts', 2)).toMatchObject({ fillAlpha: 0.9 })
        expect(style('ax', 'contacts', 1)).toMatchObject({ fillAlpha: 0.1 })
    })

    it('takes the marks back, restoring each style and visibility it changed', () => {
        const { hidden, post, style } = load()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        post({ type: CLEAR })
        for (const index of [1, 2, 3, 4]) {
            expect(style('ax', 'contacts', index)).toEqual(DEFAULT_STYLE)
        }
        for (const index of [1, 2, 3]) {
            expect(style('ax', 'shafts', index)).toEqual(DEFAULT_STYLE)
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

/** A stand-in for Cornerstone's core module: a configuration and a rendering engine that sizes its pool from it. */
const cornerstoneCore = () => {
    let configuration = { rendering: { preferSizeOverAccuracy: false, webGlContextCount: 7 } }
    class ContextPoolRenderingEngine {
        contextPool: number | null = null
        ensureContextPool () {
            this.contextPool ??= configuration.rendering.webGlContextCount
            return this.contextPool
        }
    }
    return {
        ContextPoolRenderingEngine,
        getConfiguration: () => configuration,
        setConfiguration: (value: typeof configuration) => {
            configuration = value
        },
    }
}

describe('the rendering pool', () => {
    it('keeps one WebGL context in the frame, and the rest of the rendering configuration', () => {
        const { frameWindow } = load()
        const core = cornerstoneCore()
        frameWindow.cornerstone = core
        expect(new core.ContextPoolRenderingEngine().ensureContextPool()).toBe(1)
        expect(core.getConfiguration().rendering.preferSizeOverAccuracy).toBe(false)
    })

    it('leaves a pool already built as it is', () => {
        const { frameWindow } = load()
        const core = cornerstoneCore()
        frameWindow.cornerstone = core
        const engine = new core.ContextPoolRenderingEngine()
        engine.contextPool = 7
        expect(engine.ensureContextPool()).toBe(7)
        expect(core.getConfiguration().rendering.webGlContextCount).toBe(7)
    })

    it('keeps Cornerstone\'s pool standalone', () => {
        const { frameWindow } = load({ framed: false })
        const core = cornerstoneCore()
        frameWindow.cornerstone = core
        expect(new core.ContextPoolRenderingEngine().ensureContextPool()).toBe(7)
    })
})

/** A stand-in for Cornerstone's worker manager, answering each task with what `answer` returns for its arguments. */
const workerManager = (answer: (args: Record<string, unknown>) => unknown) => {
    const tasks = [] as [string, string, Record<string, unknown>][]
    const manager = {
        executeTask (workerName: string, methodName: string, args: Record<string, unknown>) {
            tasks.push([workerName, methodName, args])
            return Promise.resolve().then(() => answer(args))
        },
    }
    return { manager, tasks }
}

/** The arguments of a labelmap conversion of one segment of a two-voxel labelmap. */
const conversion = (scalarData: Uint8Array, segmentIndex = 1) => ({
    dimensions: [2, 1, 1], direction: [1, 0, 0, 0, 1, 0, 0, 0, 1], origin: [5, 6, 7], scalarData, segmentIndex,
    spacing: [1, 1, 1],
})

/** Run the configuration standalone with a core module publishing the given worker manager. */
const withManager = (manager: object) => {
    const { frameWindow } = load({ framed: false })
    frameWindow.cornerstone = { getWebWorkerManager: () => manager }
    return manager as { executeTask: (w: string, m: string, a: Record<string, unknown>) => Promise<unknown> }
}

describe('the labelmap-to-surface conversions', () => {
    const surface = { points: [0, 0, 0, 1, 0, 0, 0, 1, 0], polys: [3, 0, 1, 2] }

    it('runs one conversion for repeated requests of the same segment and labelmap', async () => {
        const { manager, tasks } = workerManager(() => surface)
        const shared = withManager(manager)
        const first = shared.executeTask('polySeg', 'convertLabelmapToSurface', conversion(new Uint8Array([1, 0])))
        const second = shared.executeTask('polySeg', 'convertLabelmapToSurface', conversion(new Uint8Array([1, 0])))
        expect(await first).toEqual(surface)
        expect(await second).toEqual(surface)
        expect(await shared.executeTask('polySeg', 'convertLabelmapToSurface', conversion(new Uint8Array([1, 0]))))
            .toEqual(surface)
        expect(tasks).toHaveLength(1)
    })

    it('converts again when the labelmap changes, and converts each segment of its own', async () => {
        const { manager, tasks } = workerManager(() => surface)
        const shared = withManager(manager)
        await shared.executeTask('polySeg', 'convertLabelmapToSurface', conversion(new Uint8Array([1, 0])))
        await shared.executeTask('polySeg', 'convertLabelmapToSurface', conversion(new Uint8Array([1, 1])))
        await shared.executeTask('polySeg', 'convertLabelmapToSurface', conversion(new Uint8Array([1, 1]), 2))
        expect(tasks).toHaveLength(3)
    })

    it('gives an empty segment one triangle of no area at the volume\'s origin', async () => {
        const { manager } = workerManager(() => ({ points: [], polys: [] }))
        const shared = withManager(manager)
        expect(await shared.executeTask('polySeg', 'convertLabelmapToSurface', conversion(new Uint8Array([0, 0]))))
            .toEqual({ points: [5, 6, 7, 5, 6, 7, 5, 6, 7], polys: [3, 0, 1, 2] })
    })

    it('tries a failed conversion again', async () => {
        let fail = true
        const { manager, tasks } = workerManager(() => {
            if (fail) {
                fail = false
                throw new Error('Array buffer allocation failed')
            }
            return surface
        })
        const shared = withManager(manager)
        const args = () => conversion(new Uint8Array([1, 0]))
        await expect(shared.executeTask('polySeg', 'convertLabelmapToSurface', args())).rejects.toThrow()
        expect(await shared.executeTask('polySeg', 'convertLabelmapToSurface', args())).toEqual(surface)
        expect(tasks).toHaveLength(2)
    })

    it('passes every other task through', async () => {
        const { manager, tasks } = workerManager(() => 'done')
        const shared = withManager(manager)
        await shared.executeTask('polySeg', 'getSurfacesAABBs', {})
        await shared.executeTask('polySeg', 'getSurfacesAABBs', {})
        expect(tasks).toHaveLength(2)
    })
})

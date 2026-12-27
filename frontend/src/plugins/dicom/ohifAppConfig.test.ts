/**
 * The dicom plugin's OHIF configuration marking the segments and the positions of named contacts when the platform
 * viewer around the frame asks it to. The configuration is a plain script OHIF loads before itself, so it is run here
 * against a window of its own with stand-ins for OHIF's segmentation service and Cornerstone's viewports.
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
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
const load = (options: { framed?: boolean, search?: string, withService?: boolean } = {}) => {
    const fake = segmentationService()
    /** What the page posts to the parent window. */
    const toParent = [] as [unknown, string][]
    const parent = { postMessage: (message: unknown, origin: string) => toParent.push([message, origin]) }
    const listeners = [] as ((event: unknown) => void)[]
    const window = {
        addEventListener: (type: string, listener: (event: unknown) => void) => {
            if (type === 'message') {
                listeners.push(listener)
            }
        },
        location: { origin: ORIGIN, search: options.search ?? '' },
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
    return { ...fake, frameWindow: window as Record<string, unknown>, listeners, post, toParent }
}

const HIGHLIGHT = 'epicurrents:radiology:highlight'
const CLEAR = 'epicurrents:radiology:clear'
const SHOW = 'epicurrents:radiology:show-contacts'

describe('the study the page was opened on', () => {
    const COPY = 'ab'.repeat(32)
    type Source = { configuration: Record<string, unknown>, sourceName: string }

    /** The roots the `platform` source asks for studies, metadata and pixels under. */
    const roots = (search: string) => {
        const config = load({ search }).frameWindow.config as { dataSources: Source[] }
        const { qidoRoot, wadoRoot, wadoUriRoot } = config.dataSources
            .find(source => source.sourceName === 'platform')!.configuration
        return [qidoRoot, wadoRoot, wadoUriRoot]
    }

    it('is named by hash in every address where the page\'s address names it', () => {
        expect(roots(`?StudyInstanceUIDs=1.2.3&copy=${COPY}`)).toEqual([
            `/plugin/dicom/api/v1/dicomweb/copies/${COPY}`,
            `/plugin/dicom/api/v1/dicomweb/copies/${COPY}`,
            `/plugin/dicom/api/v1/dicom/copies/${COPY}/wado/`,
        ])
    })

    it.each(['', '?StudyInstanceUIDs=1.2.3', `?copy=../${COPY}`, '?copy=abc'])('is left to its UID for %j', search => {
        expect(roots(search)).toEqual([
            '/plugin/dicom/api/v1/dicomweb',
            '/plugin/dicom/api/v1/dicomweb',
            '/plugin/dicom/api/v1/dicom/wado/',
        ])
    })

    it('is the one whose contacts are asked for', async () => {
        const fetched = vi.fn(async () => new Response(JSON.stringify({ contacts: [] })))
        vi.stubGlobal('fetch', fetched)
        const { post } = load({ search: `?StudyInstanceUIDs=1.2.3&copy=${COPY}` })
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await vi.waitFor(() => expect(fetched).toHaveBeenCalled())
        expect((fetched.mock.calls as unknown[][])[0][0]).toBe(
            `/plugin/dicom/api/v1/dicom/contacts/?studyUID=1.2.3&copy_hash=${COPY}`
        )
        vi.unstubAllGlobals()
    })
})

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

    it('ignores a message from another origin or from no window, and any other message', () => {
        const { calls, post } = load()
        post({ contacts: ['LA1'], type: HIGHLIGHT }, { source: null })
        post({ contacts: ['LA1'], type: HIGHLIGHT }, { origin: 'https://elsewhere.example' })
        post({ contacts: 'LA1', type: HIGHLIGHT })
        post({ type: 'epicurrents:radiology:return' })
        post(null)
        expect(calls).toEqual([])
    })

    it('takes a message from the window that opened a Picture-in-Picture window holding the frame', () => {
        const { post, style } = load()
        post({ contacts: ['LA1'], type: HIGHLIGHT }, { source: {} })
        expect(style('ax', 'contacts', 1)).toMatchObject({ fillAlpha: 0.9 })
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

type Point = [number, number, number]
type FakeViewport = ReturnType<typeof fakeViewport>

/** Answer the contacts endpoint with *contacts*, once *answered* resolves, recording each address requested. */
const contactsEndpoint = (contacts: unknown[], answered: Promise<unknown> = Promise.resolve()) => {
    const requests = [] as string[]
    vi.stubGlobal('fetch', (url: string) => {
        requests.push(url)
        return answered.then(() => ({ json: () => Promise.resolve({ contacts }), ok: true }))
    })
    return requests
}

/**
 * A viewport of *type* looking along z at the plane its `plane` names, drawing two canvas pixels per millimetre from
 * an origin at (100, 100), and rendering by announcing a render on its element as Cornerstone does.
 */
const fakeViewport = (type: string) => {
    const element = document.createElement('div')
    const actors = new Map<string, { getProperty: () => { opacity: number } }>()
    const viewport = {
        actors,
        element,
        plane: 0,
        type,
        addActor: ({ actor, uid }: { actor: { getProperty: () => { opacity: number } }, uid: string }) => {
            actors.set(uid, actor)
        },
        getCamera: () => ({ focalPoint: [0, 0, viewport.plane], viewPlaneNormal: [0, 0, 1], viewUp: [0, -1, 0] }),
        removeActors: (uids: string[]) => {
            for (const uid of uids) {
                actors.delete(uid)
            }
        },
        render: () => {
            element.dispatchEvent(new Event('CORNERSTONE_IMAGE_RENDERED'))
        },
        worldToCanvas: (point: Point) => [2 * point[0] + 100, 2 * point[1] + 100],
    }
    return viewport
}

/** A core module rendering *viewports*, whose mesh loader records each mesh it loads and builds an actor for it. */
const markerCore = (viewports: FakeViewport[]) => {
    const meshes = [] as { id: string, text: string }[]
    const blobs = new Map<string, Blob>()
    let count = 0
    vi.spyOn(URL, 'createObjectURL').mockImplementation(blob => {
        const url = `blob:${ORIGIN}/${++count}`
        blobs.set(url, blob as Blob)
        return url
    })
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined)
    const core = {
        Enums: {
            Events: {
                ELEMENT_ENABLED: 'CORNERSTONE_ELEMENT_ENABLED',
                IMAGE_RENDERED: 'CORNERSTONE_IMAGE_RENDERED',
                VOLUME_VIEWPORT_NEW_VOLUME: 'CORNERSTONE_VOLUME_VIEWPORT_NEW_VOLUME',
            },
        },
        eventTarget: new EventTarget(),
        geometryLoader: {
            loadAndCacheGeometry: async (id: string) => {
                meshes.push({ id, text: await blobs.get(id.slice('mesh:'.length))!.text() })
                const property = { opacity: 1, setAmbient: () => undefined, setDiffuse: () => undefined,
                    setOpacity: (value: number) => {
                        property.opacity = value
                    } }
                return { data: { defaultActor: { getProperty: () => property } } }
            },
        },
        getRenderingEngines: () => [{ getViewports: () => viewports }],
    }
    return { core, meshes }
}

/** Let the requests and drawings under way settle. */
const settle = async () => {
    for (let i = 0; i < 10; i++) {
        await new Promise(resolve => setTimeout(resolve, 0))
    }
}

/** The circles of the contact overlay of *viewport*. */
const circles = (viewport: FakeViewport) => [...viewport.element.querySelectorAll('.epicurrents-contact-markers circle')]

const PLACED = [
    { name: 'LA1', position: [10, 0, 1] },
    { name: 'LA2', position: [20, 0, 5], radius: 4, type: 'seeg' },
    { name: 'RB1', position: [-10, 0, 0] },
    { name: 'NOWHERE', position: [1, 2] },
]

/** Run the framed configuration on a page opened by a study UID, with *contacts* placed, and two viewports. */
/** The pages loaded with markers, so a test's pages can be kept from adding a toggle during a later test. */
const markerPages = [] as ReturnType<typeof load>[]

const withMarkers = (contacts: unknown[] = PLACED, answered?: Promise<unknown>) => {
    const requests = contactsEndpoint(contacts, answered)
    const loaded = load({ search: '?StudyInstanceUIDs=1.2.3%2C4.5.6' })
    markerPages.push(loaded)
    const axial = fakeViewport('orthographic')
    const volume = fakeViewport('volume3d')
    const viewports = [axial, volume]
    const { core, meshes } = markerCore(viewports)
    loaded.frameWindow.cornerstone = core
    return { ...loaded, axial, core, meshes, requests, viewports, volume }
}

const toggle = () => document.querySelector<HTMLButtonElement>('.epicurrents-contacts-toggle')

describe('the contact markers', () => {
    afterEach(() => {
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
        for (const page of markerPages.splice(0)) {
            page.post({ shown: false, type: 'epicurrents:radiology:show-contacts' })
        }
        document.querySelectorAll('.epicurrents-contacts-toggle').forEach(button => button.remove())
    })

    it('requests the positions of the first study the page opened, once', async () => {
        const { post, requests } = withMarkers()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        post({ contacts: ['LA2'], type: HIGHLIGHT })
        await settle()
        expect(requests).toEqual(['/plugin/dicom/api/v1/dicom/contacts/?studyUID=1.2.3'])
    })

    it('draws a disc where a 2D plane cuts a named contact, and nothing where it misses one', async () => {
        const { axial, post } = withMarkers()
        post({ contacts: ['la1', 'LA2'], type: HIGHLIGHT })
        await settle()
        const [disc, ...others] = circles(axial)
        expect(others).toEqual([])
        expect([disc.getAttribute('cx'), disc.getAttribute('cy')]).toEqual(['120', '100'])
        expect(Number(disc.getAttribute('r'))).toBeCloseTo(2 * Math.sqrt(2.5 ** 2 - 1), 6)
        expect(disc.getAttribute('fill')).not.toBe('none')
    })

    it('draws a disc no smaller than a few pixels', async () => {
        const { axial, post } = withMarkers([{ name: 'LA1', position: [0, 0, 2.45] }])
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        expect(circles(axial).map(c => c.getAttribute('r'))).toEqual(['3'])
    })

    it('redraws the discs as the plane moves', async () => {
        const { axial, post } = withMarkers()
        post({ contacts: ['LA2'], type: HIGHLIGHT })
        await settle()
        expect(circles(axial)).toEqual([])
        axial.plane = 5
        axial.render()
        expect(circles(axial).map(c => c.getAttribute('r'))).toEqual(['8'])
    })

    it('adds a sphere with a ring over it to a 3D viewport for every named contact', async () => {
        const { post, volume } = withMarkers()
        post({ contacts: ['LA1', 'LA2', 'NOWHERE'], type: HIGHLIGHT })
        await settle()
        expect([...volume.actors.keys()]).toEqual(['epicurrents-contact:la1', 'epicurrents-contact:la2'])
        expect([...volume.actors.values()].map(actor => actor.getProperty().opacity)).toEqual([0.6, 0.6])
        expect(circles(volume)).toHaveLength(2)
    })

    it('writes each sphere as a mesh of its radius around its contact', async () => {
        const { meshes, post } = withMarkers()
        post({ contacts: ['LA2'], type: HIGHLIGHT })
        await settle()
        const [{ id, text }] = meshes
        expect(id).toMatch(/^mesh:blob:/)
        const vertices = text.split('\n').filter(line => line.startsWith('v ')).map(line => line.split(' ').slice(1).map(Number))
        const faces = text.split('\n').filter(line => line.startsWith('f '))
        expect(vertices).toHaveLength(2 + 9 * 16)
        for (const [x, y, z] of vertices) {
            expect(Math.hypot(x - 20, y, z - 5)).toBeCloseTo(4, 6)
        }
        expect(faces).toHaveLength(16 * 10)
        expect(Math.max(...faces.flatMap(f => f.split(' ').slice(1).map(Number)))).toBe(vertices.length)
    })

    it('builds a contact\'s sphere once', async () => {
        const { meshes, post } = withMarkers()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        expect(meshes).toHaveLength(1)
    })

    it('takes the markers away on a clear', async () => {
        const { axial, post, volume } = withMarkers()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        post({ type: CLEAR })
        await settle()
        expect(volume.actors.size).toBe(0)
        expect(axial.element.querySelector('.epicurrents-contact-markers')).toBeNull()
        expect(volume.element.querySelector('.epicurrents-contact-markers')).toBeNull()
    })

    it('draws nothing for a highlight cleared before the positions arrive', async () => {
        let answer = () => undefined as unknown
        const { axial, post, volume } = withMarkers(PLACED, new Promise(resolve => {
            answer = resolve
        }))
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        post({ type: CLEAR })
        answer()
        await settle()
        expect(volume.actors.size).toBe(0)
        expect(circles(axial)).toEqual([])
    })

    /** Wait out the time the frame gives the parent window to offer the toggle. */
    const graced = async () => {
        await new Promise(resolve => setTimeout(resolve, 550))
        await settle()
    }

    it('tells the parent window how many contacts the study places', async () => {
        const { toParent } = withMarkers()
        await settle()
        expect(toParent).toEqual([[{ count: 3, type: 'epicurrents:radiology:contacts' }, ORIGIN]])
    })

    it('shows every placed contact while the parent asks, and shows no toggle of its own', async () => {
        const { post, volume } = withMarkers()
        await settle()
        post({ shown: true, type: SHOW })
        await settle()
        expect(volume.actors.size).toBe(3)
        await graced()
        expect(toggle()).toBeNull()
        post({ shown: false, type: SHOW })
        await settle()
        expect(volume.actors.size).toBe(0)
        post({ shown: 'yes', type: SHOW })
        await settle()
        expect(volume.actors.size).toBe(0)
    })

    it('takes its own toggle away once the parent offers one', async () => {
        const { post } = withMarkers()
        await graced()
        expect(toggle()).not.toBeNull()
        post({ shown: false, type: SHOW })
        expect(toggle()).toBeNull()
    })

    it('shows every placed contact with the toggle, the named ones filled, until it is pressed again', async () => {
        const { axial, post, volume } = withMarkers()
        await graced()
        expect(toggle()?.textContent).toBe('Show contacts')
        toggle()!.click()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        expect(volume.actors.size).toBe(3)
        expect(volume.actors.get('epicurrents-contact:la1')!.getProperty().opacity).toBe(0.6)
        expect(volume.actors.get('epicurrents-contact:rb1')!.getProperty().opacity).toBe(0.25)
        expect(circles(axial).map(c => c.getAttribute('fill') === 'none')).toEqual([false, true])
        expect(toggle()?.getAttribute('aria-pressed')).toBe('true')
        post({ type: CLEAR })
        await settle()
        expect(volume.actors.size).toBe(3)
        toggle()!.click()
        await settle()
        expect(volume.actors.size).toBe(0)
        expect(toggle()?.textContent).toBe('Show contacts')
    })

    it('adds no toggle where the study places no contacts, or standalone', async () => {
        const { toParent } = withMarkers([])
        await graced()
        expect(toggle()).toBeNull()
        expect(toParent).toEqual([])
        contactsEndpoint(PLACED)
        load({ framed: false, search: '?StudyInstanceUIDs=1.2.3' })
        await graced()
        expect(toggle()).toBeNull()
    })

    /** Wait out the delay the configuration lets viewport changes settle for. */
    const reapplied = async () => {
        await new Promise(resolve => setTimeout(resolve, 350))
        await settle()
    }

    it('marks the contacts again in the viewports a new layout builds, once they are enabled', async () => {
        const { core, post, viewports } = withMarkers()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        const [axial, volume] = [fakeViewport('orthographic'), fakeViewport('volume3d')]
        viewports.splice(0, viewports.length, axial, volume)
        for (const viewport of viewports) {
            core.eventTarget.dispatchEvent(
                new CustomEvent('CORNERSTONE_ELEMENT_ENABLED', { detail: { element: viewport.element } })
            )
        }
        await reapplied()
        expect(circles(axial)).toHaveLength(1)
        expect([...volume.actors.keys()]).toEqual(['epicurrents-contact:la1'])
    })

    it('marks them again when a volume is loaded into a viewport it watches', async () => {
        const { core, post, volume } = withMarkers()
        core.eventTarget.dispatchEvent(
            new CustomEvent('CORNERSTONE_ELEMENT_ENABLED', { detail: { element: volume.element } })
        )
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        volume.actors.clear()
        volume.element.dispatchEvent(new CustomEvent('CORNERSTONE_VOLUME_VIEWPORT_NEW_VOLUME'))
        await reapplied()
        expect([...volume.actors.keys()]).toEqual(['epicurrents-contact:la1'])
    })

    it('marks nothing again once the highlight is cleared', async () => {
        const { core, post, volume } = withMarkers()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        post({ type: CLEAR })
        core.eventTarget.dispatchEvent(
            new CustomEvent('CORNERSTONE_ELEMENT_ENABLED', { detail: { element: volume.element } })
        )
        await reapplied()
        expect(volume.actors.size).toBe(0)
    })

    it('marks the segments of a segmentation loaded after the highlight', async () => {
        const { core, post, calls } = withMarkers()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        const before = calls.length
        core.eventTarget.dispatchEvent(new CustomEvent('CORNERSTONE_TOOLS_SEGMENTATION_REPRESENTATION_ADDED'))
        await reapplied()
        expect(calls.length).toBeGreaterThan(before)
    })

    it('requests nothing on a page opened by no study UID', async () => {
        const requests = contactsEndpoint(PLACED)
        const { post } = load()
        post({ contacts: ['LA1'], type: HIGHLIGHT })
        await settle()
        expect(requests).toEqual([])
    })
})

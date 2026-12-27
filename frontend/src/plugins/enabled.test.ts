/**
 * The enabled plugins, as the server names them at startup.
 * @package    epicurrents/platform
 * @copyright  2026 Sampsa Lohi
 * @license    Apache-2.0
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
    CACHE_KEY,
    PLUGINS_URL,
    RETRY_LIMIT,
    RETRY_MS,
    TIMEOUT_MS,
    enabledPlugins,
    fetchEnabledPlugins,
    isPluginEnabled,
    setEnabledPlugins,
    watchForEnabledPlugins,
} from './enabled'

/** A `fetch` answering with `body` and `status`. */
const answering = (body: unknown, status = 200) => vi.fn(async () => new Response(JSON.stringify(body), { status }))

beforeEach(() => {
    localStorage.clear()
    setEnabledPlugins([])
})

afterEach(() => {
    vi.restoreAllMocks()
})

describe('setEnabledPlugins', () => {
    it('trims the names, drops empty entries and keeps the first of a repeated one', () => {
        setEnabledPlugins([' dicom ', 'seeg', '', 'dicom'])
        expect(enabledPlugins()).toEqual(['dicom', 'seeg'])
    })
})

describe('isPluginEnabled', () => {
    it('matches a whole name only', () => {
        setEnabledPlugins(['hedscore', 'seeg'])
        expect(isPluginEnabled('seeg')).toBe(true)
        expect(isPluginEnabled('see')).toBe(false)
        expect(isPluginEnabled('dicom')).toBe(false)
    })
})

describe('fetchEnabledPlugins', () => {
    it('reads the list the server enables and remembers it', async () => {
        const fetcher = answering({ plugins: ['hedscore', 'dicom'] })
        expect(await fetchEnabledPlugins(fetcher)).toEqual(['hedscore', 'dicom'])
        expect(fetcher).toHaveBeenCalledWith(PLUGINS_URL, expect.objectContaining({ cache: 'no-store' }))
        expect(JSON.parse(localStorage.getItem(CACHE_KEY) ?? 'null')).toEqual(['hedscore', 'dicom'])
    })

    it('falls back to the remembered list when the server cannot be reached', async () => {
        // An installed app opened offline still has the plugins it had, rather than losing their routes.
        localStorage.setItem(CACHE_KEY, JSON.stringify(['dicom']))
        const fetcher = vi.fn(async () => {
            throw new TypeError('offline')
        })
        expect(await fetchEnabledPlugins(fetcher)).toEqual(['dicom'])
    })

    it('falls back to the remembered list on an error answer', async () => {
        localStorage.setItem(CACHE_KEY, JSON.stringify(['dicom']))
        expect(await fetchEnabledPlugins(answering({ detail: 'maintenance' }, 503))).toEqual(['dicom'])
    })

    it('gives up on a server that does not answer, and uses the remembered list', async () => {
        // A stalled request would otherwise hold the whole app on a blank page.
        vi.useFakeTimers()
        try {
            localStorage.setItem(CACHE_KEY, JSON.stringify(['dicom']))
            const fetcher = vi.fn((_url: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
                init?.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
            }))
            const pending = fetchEnabledPlugins(fetcher as unknown as typeof fetch)
            await vi.advanceTimersByTimeAsync(TIMEOUT_MS)
            expect(await pending).toEqual(['dicom'])
        } finally {
            vi.useRealTimers()
        }
    })

    it('is empty with nothing remembered and no answer', async () => {
        expect(await fetchEnabledPlugins(answering({}, 404))).toEqual([])
    })

    it('ignores an answer or a remembered value that is not a list of names', async () => {
        localStorage.setItem(CACHE_KEY, '{"not": "a list"}')
        expect(await fetchEnabledPlugins(answering({ plugins: 'dicom' }))).toEqual([])
        expect(await fetchEnabledPlugins(answering({ plugins: ['dicom', 3] }))).toEqual([])
    })
})

describe('PLUGINS_URL', () => {
    it('follows the API base the rest of the app uses', async () => {
        // A deployment serving its API under a prefix would otherwise start with no plugins and no word of it.
        vi.stubEnv('VITE_API_BASE_URL', '/preview/')
        vi.resetModules()
        try {
            expect((await import('./enabled')).PLUGINS_URL).toBe('/preview/api/v1/plugins')
        } finally {
            vi.unstubAllEnvs()
            vi.resetModules()
        }
    })
})

describe('watchForEnabledPlugins', () => {
    /** A `fetch` that fails `failures` times and then answers with `plugins`. */
    const recovering = (failures: number, plugins: string[]) => {
        let calls = 0
        return vi.fn(async () => {
            calls += 1
            if (calls <= failures) {
                throw new TypeError('offline')
            }
            return new Response(JSON.stringify({ plugins }))
        })
    }

    beforeEach(() => {
        vi.useFakeTimers()
    })

    afterEach(() => {
        vi.useRealTimers()
    })

    it('does nothing after a start the server answered', async () => {
        await fetchEnabledPlugins(answering({ plugins: ['dicom'] }))
        const fetcher = answering({ plugins: ['hedscore'] })
        const onChange = vi.fn()
        watchForEnabledPlugins(onChange, fetcher)
        await vi.advanceTimersByTimeAsync(RETRY_MS * 2)
        expect(fetcher).not.toHaveBeenCalled()
        expect(onChange).not.toHaveBeenCalled()
    })

    it('keeps asking after a start without an answer, and reports a list that differs', async () => {
        // The app started on the remembered list; the plugin enabled since is not in it.
        localStorage.setItem(CACHE_KEY, JSON.stringify(['dicom']))
        const fetcher = recovering(2, ['dicom', 'hedscore'])
        setEnabledPlugins(await fetchEnabledPlugins(fetcher))
        const onChange = vi.fn()
        watchForEnabledPlugins(onChange, fetcher)
        await vi.advanceTimersByTimeAsync(RETRY_MS)
        expect(onChange).not.toHaveBeenCalled()
        await vi.advanceTimersByTimeAsync(RETRY_MS)
        expect(onChange).toHaveBeenCalledTimes(1)
        // Answered: nothing further is asked.
        await vi.advanceTimersByTimeAsync(RETRY_MS * 3)
        expect(fetcher).toHaveBeenCalledTimes(3)
    })

    it('says nothing when the server confirms the list in use', async () => {
        localStorage.setItem(CACHE_KEY, JSON.stringify(['dicom']))
        const fetcher = recovering(1, ['dicom'])
        setEnabledPlugins(await fetchEnabledPlugins(fetcher))
        const onChange = vi.fn()
        watchForEnabledPlugins(onChange, fetcher)
        await vi.advanceTimersByTimeAsync(RETRY_MS)
        expect(fetcher).toHaveBeenCalledTimes(2)
        expect(onChange).not.toHaveBeenCalled()
    })

    it('gives up on a server that stays away', async () => {
        const fetcher = recovering(Infinity, [])
        setEnabledPlugins(await fetchEnabledPlugins(fetcher))
        watchForEnabledPlugins(vi.fn(), fetcher)
        await vi.advanceTimersByTimeAsync(RETRY_MS * (RETRY_LIMIT + 5))
        expect(fetcher).toHaveBeenCalledTimes(1 + RETRY_LIMIT)
    })
})

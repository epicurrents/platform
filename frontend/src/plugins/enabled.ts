/**
 * Which plugins the server enables, as `/api/v1/plugins` names them when the app starts.
 *
 * The frontend carries every plugin and loads the ones named here (`active.ts`), so the deployment's
 * `EPICURRENTS_PLUGINS` is the one list that decides, for the backend and the frontend alike. A plugin with no
 * frontend half (`acc`, `emg`, `seeg`) still changes what the base UI may offer, which `isPluginEnabled` answers.
 *
 * The last list the server gave is remembered in the browser, so an installed app opened while the server cannot be
 * reached keeps the plugins it had rather than losing their routes. A start made without the server's answer is not
 * left at that: `watchForEnabledPlugins` keeps asking, and says so when the answer differs from what the app
 * started with.
 * @package    epicurrents/platform
 * @copyright  2026 Sampsa Lohi
 * @license    Apache-2.0
 */

/** Browser storage key of the last list the server gave. */
export const CACHE_KEY = 'epicurrents.enabled-plugins'

/**
 * Where the server names the enabled plugins. Built from `VITE_API_BASE_URL` as [`#lib/http`](../lib/http.ts) is,
 * since this is asked with a plain `fetch` before the app exists and a deployment may serve its API under a prefix.
 */
export const PLUGINS_URL = `${(import.meta.env.VITE_API_BASE_URL ?? '/').replace(/\/$/, '')}/api/v1/plugins`

/** How many times the server is asked again after a start it did not answer. */
export const RETRY_LIMIT = 20

/** How long to wait between those attempts, in milliseconds. */
export const RETRY_MS = 15000

/** How long the server has to answer before the remembered list is used, in milliseconds. */
export const TIMEOUT_MS = 5000

let enabled: string[] = []

/** Whether the list the app started with is the server's answer, not the remembered one. */
let answered = false

/** Whether `value` is a list of plugin names. */
const isNameList = (value: unknown): value is string[] => {
    return Array.isArray(value) && value.every(name => typeof name === 'string')
}

/** The remembered list, or an empty one when there is none or it cannot be read. */
const remembered = (): string[] => {
    try {
        const value: unknown = JSON.parse(localStorage.getItem(CACHE_KEY) ?? 'null')
        return isNameList(value) ? value : []
    } catch {
        return []
    }
}

/** `names` trimmed, with empty entries dropped and the first of a repeated name kept. */
const normalised = (names: string[]): string[] => {
    const seen = new Set<string>()
    const result: string[] = []
    for (const raw of names) {
        const name = raw.trim()
        if (name && !seen.has(name)) {
            seen.add(name)
            result.push(name)
        }
    }
    return result
}

/**
 * Ask the server once. An answer is remembered in the browser.
 * @param fetcher - The `fetch` to ask with.
 * @returns - The names the server enables, or `null` when it gave no answer: unreachable, too slow or an error.
 */
const askServer = async (fetcher: typeof fetch): Promise<string[] | null> => {
    // The app mounts only after the first answer, so a server that accepts the request and never replies would
    // otherwise leave a blank page.
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), TIMEOUT_MS)
    try {
        const response = await fetcher(PLUGINS_URL, {
            cache: 'no-store',
            credentials: 'same-origin',
            signal: controller.signal,
        })
        if (!response.ok) {
            return null
        }
        const body: unknown = await response.json()
        const names = (body as { plugins?: unknown } | null)?.plugins
        if (!isNameList(names)) {
            return []
        }
        try {
            localStorage.setItem(CACHE_KEY, JSON.stringify(names))
        } catch {
            // Storage may be blocked or full; the list still applies to this load.
        }
        return names
    } catch {
        return null
    } finally {
        clearTimeout(timer)
    }
}

/** The enabled plugin names, in the server's order. */
export function enabledPlugins (): string[] {
    return [...enabled]
}

/**
 * Ask the server which plugins it enables, falling back to the list it gave last time.
 * @param fetcher - The `fetch` to ask with (optional, defaults to the global one).
 * @returns - Plugin names, in the server's order; empty when neither the server nor the browser knows.
 */
export async function fetchEnabledPlugins (fetcher: typeof fetch = fetch): Promise<string[]> {
    const names = await askServer(fetcher)
    answered = names !== null
    return names ?? remembered()
}

/**
 * Whether *name* is enabled.
 * @param name - The plugin name as it appears in `EPICURRENTS_PLUGINS` (e.g. `seeg`).
 */
export function isPluginEnabled (name: string) {
    return enabled.includes(name)
}

/**
 * Record the enabled plugins: trimmed, empty entries dropped, the first of a repeated name kept.
 * @param names - Plugin names, in the server's order.
 */
export function setEnabledPlugins (names: string[]) {
    enabled = normalised(names)
}

/**
 * After a start the server did not answer, keep asking until it does, and report a list that differs from the one
 * the app started with. The plugins are merged before the app mounts and cannot be swapped under a running one, so
 * the difference is the caller's to announce; a reload applies it. Does nothing after a start the server answered.
 * @param onChange - Called once, when the server's list differs from the list in use.
 * @param fetcher - The `fetch` to ask with (optional, defaults to the global one).
 */
export function watchForEnabledPlugins (onChange: () => void, fetcher: typeof fetch = fetch) {
    if (answered) {
        return
    }
    let attempts = 0
    const ask = async () => {
        attempts += 1
        const names = await askServer(fetcher)
        if (names === null) {
            if (attempts < RETRY_LIMIT) {
                setTimeout(() => void ask(), RETRY_MS)
            }
            return
        }
        answered = true
        const current = normalised(names)
        if (current.length !== enabled.length || current.some((name, index) => name !== enabled[index])) {
            onChange()
        }
    }
    setTimeout(() => void ask(), RETRY_MS)
}

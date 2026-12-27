/**
 * Loading the frontend halves of the plugins the server enables, and nothing else.
 * @package    epicurrents/platform
 * @copyright  2026 Sampsa Lohi
 * @license    Apache-2.0
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ViewerPlugin } from '#projects/types'
import { loadPlugins, plugin } from './active'
import { enabledPlugins, setEnabledPlugins } from './enabled'

/** Loaders that record which plugin was imported, each contributing one route. */
const loaders = () => {
    const loaded: string[] = []
    const make = (name: string) => async (): Promise<ViewerPlugin> => {
        loaded.push(name)
        return { routes: [{ path: `/${name}`, component: {} }] } as ViewerPlugin
    }
    return { loaded, table: { dicom: make('dicom'), hedscore: make('hedscore') } }
}

beforeEach(() => {
    setEnabledPlugins([])
})

afterEach(() => {
    vi.restoreAllMocks()
})

describe('loadPlugins', () => {
    it('imports only the enabled plugins and merges them in the server order', async () => {
        const { loaded, table } = loaders()
        await loadPlugins(['hedscore', 'seeg', 'dicom'], table)
        expect(loaded.sort()).toEqual(['dicom', 'hedscore'])
        expect(plugin.routes?.map(route => route.path)).toEqual(['/hedscore', '/dicom'])
        // A plugin with no frontend half still counts as enabled for the base UI to ask about.
        expect(enabledPlugins()).toEqual(['hedscore', 'seeg', 'dicom'])
    })

    it('imports nothing when nothing is enabled', async () => {
        const { loaded, table } = loaders()
        expect(await loadPlugins([], table)).toEqual([])
        expect(loaded).toEqual([])
        expect(plugin.routes ?? []).toEqual([])
    })

    it('starts without a plugin whose chunk fails to load, and says so', async () => {
        const warn = vi.spyOn(console, 'error').mockImplementation(() => undefined)
        const { table } = loaders()
        const failed = await loadPlugins(['dicom', 'hedscore'], {
            ...table,
            dicom: async () => {
                throw new Error('chunk missing')
            },
        })
        // Named to the caller, which tells the user: a console line alone leaves only a missing link.
        expect(failed).toEqual(['dicom'])
        expect(plugin.routes?.map(route => route.path)).toEqual(['/hedscore'])
        expect(warn).toHaveBeenCalledWith(expect.stringContaining('dicom'), expect.any(Error))
    })

    it('warns about a name no plugin answers to', async () => {
        const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
        await loadPlugins(['dicmo'], loaders().table)
        expect(warn).toHaveBeenCalledWith(expect.stringContaining('dicmo'))
    })
})

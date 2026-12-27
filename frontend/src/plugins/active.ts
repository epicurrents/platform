/**
 * The merged viewer plugin of every enabled frontend plugin, loaded when the app starts.
 *
 * The bundle carries every plugin's frontend half as its own chunk, and `main.ts` loads the ones the server's
 * `EPICURRENTS_PLUGINS` names before it mounts the app. One build therefore serves every plugin set, and enabling a
 * plugin needs no frontend rebuild.
 *
 * `plugin` is empty while the modules of the app are evaluated, which happens before the load, and is filled in
 * place by it. Read it inside a component's setup, a route guard or a function called after the mount, never at the
 * top level of a module, where the read would see no plugin and nothing would say so. The same holds for
 * `isPluginEnabled`.
 *
 * Unlike a project — of which exactly one is active — zero or more plugins may be enabled, so their contributions
 * are merged (see `mergePlugins`) in the server's order.
 *
 * Registering a new plugin: add its loader to `LOADERS` and its name to `KNOWN_PLUGINS`. A plugin with no frontend
 * half (`acc`, `emg`, `seeg`) is listed in `KNOWN_PLUGINS` alone.
 * @package    epicurrents/platform
 * @copyright  2026 Sampsa Lohi
 * @license    Apache-2.0
 */
import type { ViewerPlugin } from '#projects/types'
import { mergePlugins } from './base'
import { setEnabledPlugins } from './enabled'

/** Loads one plugin's frontend half. */
export type PluginLoader = () => Promise<ViewerPlugin>

/** The plugins with a frontend half, each a lazily imported chunk. */
const LOADERS: Record<string, PluginLoader> = {
    dicom: async () => (await import('./dicom/index')).plugin,
    hedscore: async () => (await import('./hedscore/index')).plugin,
}

/** Every plugin the backend may enable, with or without a frontend half. */
export const KNOWN_PLUGINS = ['acc', 'dicom', 'emg', 'hedscore', 'seeg']

/** The merged contributions of the loaded plugins; empty until `loadPlugins` has run. */
export const plugin: ViewerPlugin = {}

/**
 * Load the frontend halves of the enabled plugins and merge them into `plugin`.
 *
 * A plugin whose chunk fails to load is left out and reported, and the app starts without it: its backend half is
 * still enabled, so the rest of the platform works, and a reload tries again.
 * @param names - Enabled plugin names, in the server's order.
 * @param loaders - Loader by plugin name (optional, defaults to the bundled plugins).
 * @returns - The names of the plugins whose frontend failed to load, for the caller to tell the user.
 */
export async function loadPlugins (names: string[], loaders: Record<string, PluginLoader> = LOADERS) {
    setEnabledPlugins(names)
    for (const name of names) {
        if (!KNOWN_PLUGINS.includes(name) && !(name in loaders)) {
            console.warn(`The server enables the plugin '${name}', which this frontend does not know.`)
        }
    }
    const withFrontend = names.filter(name => name in loaders)
    const results = await Promise.allSettled(withFrontend.map(name => loaders[name]()))
    const loaded: ViewerPlugin[] = []
    const failed: string[] = []
    results.forEach((result, index) => {
        if (result.status === 'fulfilled') {
            loaded.push(result.value)
        } else {
            failed.push(withFrontend[index])
            console.error(`The frontend of the plugin '${withFrontend[index]}' failed to load.`, result.reason)
        }
    })
    for (const key of Object.keys(plugin)) {
        delete (plugin as Record<string, unknown>)[key]
    }
    Object.assign(plugin, mergePlugins(loaded))
    return failed
}

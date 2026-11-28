/**
 * Which plugins this frontend was built with, read from `VITE_PLUGINS`.
 *
 * For a plugin with no frontend half (`seeg`), whose presence still changes what the base UI may offer. A plugin
 * that contributes code is selected through its `__PLUGIN_<NAME>__` flag in `active.ts` instead, so
 * that a disabled one tree-shakes out; a lookup here folds nothing.
 *
 * The list mirrors the backend's `EPICURRENTS_PLUGINS` only as far as the two `.env` files agree, so a backend that
 * relies on a plugin refuses what the plugin is missing for, and this decides only what is offered.
 * @package    epicurrents/platform
 * @copyright  2026 Sampsa Lohi
 * @license    Apache-2.0
 */

/** The plugin names listed in `VITE_PLUGINS`, trimmed, with empty entries dropped. */
export function enabledPlugins (): string[] {
    return ((import.meta.env.VITE_PLUGINS as string | undefined) ?? '')
        .split(',')
        .map(name => name.trim())
        .filter(Boolean)
}

/**
 * Whether *name* is listed in `VITE_PLUGINS`.
 * @param name - The plugin name as it appears in `EPICURRENTS_PLUGINS` (e.g. `seeg`).
 */
export function isPluginEnabled (name: string) {
    return enabledPlugins().includes(name)
}

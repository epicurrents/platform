/**
 * Reading the enabled plugins out of `VITE_PLUGINS`.
 * @package    epicurrents/platform
 * @copyright  2026 Sampsa Lohi
 * @license    Apache-2.0
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { enabledPlugins, isPluginEnabled } from './enabled'

afterEach(() => {
    vi.unstubAllEnvs()
})

describe('enabledPlugins', () => {
    it('trims the names and drops empty entries', () => {
        vi.stubEnv('VITE_PLUGINS', ' dicom , seeg,,')
        expect(enabledPlugins()).toEqual(['dicom', 'seeg'])
    })

    it('is empty when the variable is unset', () => {
        vi.stubEnv('VITE_PLUGINS', '')
        expect(enabledPlugins()).toEqual([])
    })
})

describe('isPluginEnabled', () => {
    it('matches a whole name only', () => {
        vi.stubEnv('VITE_PLUGINS', 'hedscore,seeg')
        expect(isPluginEnabled('seeg')).toBe(true)
        expect(isPluginEnabled('see')).toBe(false)
        expect(isPluginEnabled('dicom')).toBe(false)
    })
})

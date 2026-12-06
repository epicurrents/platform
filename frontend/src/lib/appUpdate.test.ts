/**
 * Tests for the checks that find a new build of the app: hourly, and when a tab that was hidden is shown.
 */

import { vi, describe, it, expect, beforeEach, afterEach } from 'vitest'
import { UPDATE_CHECK_GAP_MS, UPDATE_CHECK_INTERVAL_MS, watchForAppUpdate } from '#lib/appUpdate'

function show (state: 'visible' | 'hidden') {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => state })
    document.dispatchEvent(new Event('visibilitychange'))
}

describe('watchForAppUpdate', () => {
    let stop: () => void = () => undefined

    beforeEach(() => {
        vi.useFakeTimers()
        show('visible')
    })

    afterEach(() => {
        stop()
        vi.useRealTimers()
    })

    it('checks every hour', async () => {
        const update = vi.fn().mockResolvedValue(undefined)
        stop = watchForAppUpdate({ update })
        expect(update).not.toHaveBeenCalled()
        await vi.advanceTimersByTimeAsync(UPDATE_CHECK_INTERVAL_MS)
        expect(update).toHaveBeenCalledTimes(1)
    })

    it('checks when a hidden tab is shown, which is when an update may have passed unseen', async () => {
        const update = vi.fn().mockResolvedValue(undefined)
        stop = watchForAppUpdate({ update })
        await vi.advanceTimersByTimeAsync(UPDATE_CHECK_GAP_MS)
        show('hidden')
        expect(update).not.toHaveBeenCalled()
        show('visible')
        expect(update).toHaveBeenCalledTimes(1)
    })

    it('does not check on every flick between tabs', async () => {
        const update = vi.fn().mockResolvedValue(undefined)
        stop = watchForAppUpdate({ update })
        await vi.advanceTimersByTimeAsync(UPDATE_CHECK_GAP_MS)
        show('hidden')
        show('visible')
        show('hidden')
        show('visible')
        expect(update).toHaveBeenCalledTimes(1)
        await vi.advanceTimersByTimeAsync(UPDATE_CHECK_GAP_MS)
        show('hidden')
        show('visible')
        expect(update).toHaveBeenCalledTimes(2)
    })

    it('survives a check that fails, as one does offline', async () => {
        const update = vi.fn().mockRejectedValue(new Error('offline'))
        stop = watchForAppUpdate({ update })
        await vi.advanceTimersByTimeAsync(UPDATE_CHECK_INTERVAL_MS * 2)
        expect(update).toHaveBeenCalledTimes(2)
    })

    it('stops when asked', async () => {
        const update = vi.fn().mockResolvedValue(undefined)
        watchForAppUpdate({ update })()
        await vi.advanceTimersByTimeAsync(UPDATE_CHECK_INTERVAL_MS)
        show('hidden')
        show('visible')
        expect(update).not.toHaveBeenCalled()
    })
})

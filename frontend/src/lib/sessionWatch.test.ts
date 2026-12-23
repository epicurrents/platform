/**
 * Tests for the check for another account's session: when it asks, and what it does with the answer.
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { SESSION_CHECK_GAP_MS, watchForSessionChange } from './sessionWatch'

let stop: (() => void) | null = null

function watching (answer: boolean) {
    const changed = vi.fn(async () => answer)
    const onChanged = vi.fn()
    stop = watchForSessionChange(changed, onChanged)
    return { changed, onChanged }
}

describe('watchForSessionChange', () => {
    afterEach(() => {
        stop?.()
        stop = null
        vi.useRealTimers()
    })

    it('acts when the session changed hands, asking once for a tab that is shown and focused together', async () => {
        const { changed, onChanged } = watching(true)
        document.dispatchEvent(new Event('visibilitychange'))
        window.dispatchEvent(new Event('focus'))
        await vi.waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
        expect(changed).toHaveBeenCalledTimes(1)
    })

    it('does nothing while the session is the same, and asks again after a while', async () => {
        vi.useFakeTimers()
        const { changed, onChanged } = watching(false)
        window.dispatchEvent(new Event('focus'))
        await vi.advanceTimersByTimeAsync(SESSION_CHECK_GAP_MS)
        expect(changed).toHaveBeenCalledTimes(1)
        window.dispatchEvent(new Event('focus'))
        expect(changed).toHaveBeenCalledTimes(2)
        expect(onChanged).not.toHaveBeenCalled()
    })

    it('makes up a check that came too soon, once, for a tab that keeps the focus', async () => {
        vi.useFakeTimers()
        const { changed, onChanged } = watching(false)
        window.dispatchEvent(new Event('focus'))
        await vi.advanceTimersByTimeAsync(5_000)
        changed.mockResolvedValue(true)
        window.dispatchEvent(new Event('focus'))
        window.dispatchEvent(new Event('focus'))
        expect(changed).toHaveBeenCalledTimes(1)
        await vi.advanceTimersByTimeAsync(SESSION_CHECK_GAP_MS * 60)
        expect(changed).toHaveBeenCalledTimes(2)
        expect(onChanged).toHaveBeenCalledTimes(1)
    })

    it('makes up no check once it is stopped', async () => {
        vi.useFakeTimers()
        const { changed } = watching(false)
        window.dispatchEvent(new Event('focus'))
        await vi.advanceTimersByTimeAsync(1)
        window.dispatchEvent(new Event('focus'))
        stop?.()
        await vi.advanceTimersByTimeAsync(SESSION_CHECK_GAP_MS)
        expect(changed).toHaveBeenCalledTimes(1)
    })

    it('acts on a page the browser put back whole', () => {
        const { onChanged } = watching(false)
        window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: false }))
        expect(onChanged).not.toHaveBeenCalled()
        window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }))
        expect(onChanged).toHaveBeenCalledTimes(1)
    })
})

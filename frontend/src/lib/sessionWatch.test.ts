/**
 * Tests for the check for another account's session: when it asks, and what it does with the answer.
 */

import { afterEach, describe, expect, it, vi } from 'vitest'
import { watchForSessionChange } from './sessionWatch'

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
    })

    it('acts when the session changed hands, asking once for a tab that is shown and focused together', async () => {
        const { changed, onChanged } = watching(true)
        document.dispatchEvent(new Event('visibilitychange'))
        window.dispatchEvent(new Event('focus'))
        await vi.waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
        expect(changed).toHaveBeenCalledTimes(1)
    })

    it('does nothing while the session is the same, and asks again the next time', async () => {
        const { changed, onChanged } = watching(false)
        window.dispatchEvent(new Event('focus'))
        await new Promise(resolve => setTimeout(resolve))
        window.dispatchEvent(new Event('focus'))
        expect(changed).toHaveBeenCalledTimes(2)
        expect(onChanged).not.toHaveBeenCalled()
    })

    it('acts on a page the browser put back whole', () => {
        const { onChanged } = watching(false)
        window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: false }))
        expect(onChanged).not.toHaveBeenCalled()
        window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }))
        expect(onChanged).toHaveBeenCalledTimes(1)
    })
})

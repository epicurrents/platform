/**
 * Regression tests for the auth store's refresh()/init() interaction.
 *
 * A project's session join logs the browser in server-side, then navigates to the
 * viewer. If init() had cached an unauthenticated state, the viewer route guard
 * would read isAuthenticated as false and redirect to login. refresh() forces a
 * re-fetch after such an out-of-band auth change, and classifies failures so a
 * transient /me error does not strand the user as permanently logged out.
 */

import { vi, describe, it, expect, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'

// Mock the API and webpush layers before the store module is imported.
vi.mock('#api/user', () => ({
    fetchMe: vi.fn(),
    login: vi.fn(),
    logout: vi.fn(),
}))
vi.mock('#lib/webpush', () => ({
    isPushSupported: () => false,
    subscribeToPush: vi.fn(),
    unsubscribeFromPush: vi.fn(),
}))

import { resetSessionTaken, sessionTaken } from '#lib/sessionTaken'
import { useAuthStore } from '#stores/auth'
import { fetchMe, login, type AuthUser } from '#api/user'

const mockFetchMe = vi.mocked(fetchMe)

const STUDENT: AuthUser = {
    id: 1,
    username: 'student',
    email: '',
    first_name: 'Shared',
    last_name: 'Student',
    is_staff: false,
    is_superuser: false,
    is_2fa_enabled: false,
}

/** An axios-shaped HTTP error carrying a response status. */
function httpError (status: number) {
    return Object.assign(new Error(`HTTP ${status}`), { response: { status } })
}

describe('auth store', () => {
    beforeEach(() => {
        resetSessionTaken()
        setActivePinia(createPinia())
        vi.clearAllMocks()
    })

    it('init() is memoised after a resolved logged-out state: a second call does not re-fetch', async () => {
        mockFetchMe.mockResolvedValueOnce(null)
        const store = useAuthStore()
        await store.init()
        await store.init()
        expect(mockFetchMe).toHaveBeenCalledTimes(1)
        expect(store.isAuthenticated).toBe(false)
        expect(store.initialized).toBe(true)
    })

    it('refresh() re-fetches after init() resolved an unauthenticated state', async () => {
        mockFetchMe.mockResolvedValueOnce(null)
        const store = useAuthStore()
        await store.init()
        expect(store.isAuthenticated).toBe(false)

        // The join logs the browser in server-side; refresh picks it up even
        // though initialized is already true.
        mockFetchMe.mockResolvedValueOnce(STUDENT)
        const ok = await store.refresh()
        expect(ok).toBe(true)
        expect(mockFetchMe).toHaveBeenCalledTimes(2)
        expect(store.isAuthenticated).toBe(true)
        expect(store.user).toEqual(STUDENT)
    })

    it('a transient failure does not strand the user: init() retries on the next call', async () => {
        mockFetchMe.mockRejectedValueOnce(httpError(503))
        const store = useAuthStore()
        await store.init()
        expect(store.isAuthenticated).toBe(false)
        // Not cached — a 5xx is not an authoritative "logged out".
        expect(store.initialized).toBe(false)

        mockFetchMe.mockResolvedValueOnce(STUDENT)
        await store.init()
        expect(mockFetchMe).toHaveBeenCalledTimes(2)
        expect(store.isAuthenticated).toBe(true)
    })

    it('refresh() reports false and clears the user on failure', async () => {
        mockFetchMe.mockResolvedValueOnce(STUDENT)
        const store = useAuthStore()
        expect(await store.refresh()).toBe(true)

        mockFetchMe.mockRejectedValueOnce(httpError(500))
        expect(await store.refresh()).toBe(false)
        expect(store.isAuthenticated).toBe(false)
    })

    describe('a document left over from another session', () => {
        const OTHER: AuthUser = { ...STUDENT, id: 2, username: 'other' }

        async function signedIn () {
            mockFetchMe.mockResolvedValueOnce(STUDENT)
            const store = useAuthStore()
            await store.init()
            expect(store.documentStale).toBe(false)
            return store
        }

        it('is marked on logout', async () => {
            const store = await signedIn()
            await store.logout()
            expect(store.documentStale).toBe(true)
        })

        it('is marked when someone else signs in after the session ended', async () => {
            const store = await signedIn()
            mockFetchMe.mockResolvedValueOnce(null)
            await store.refresh()
            vi.mocked(login).mockResolvedValueOnce({ authenticated: true, user: OTHER } as never)
            await store.login('other', 'pw')
            expect(store.documentStale).toBe(true)
        })

        it('is not marked when the same person signs in again', async () => {
            const store = await signedIn()
            mockFetchMe.mockResolvedValueOnce(null)
            await store.refresh()
            vi.mocked(login).mockResolvedValueOnce({ authenticated: true, user: { ...STUDENT } } as never)
            await store.login('student', 'pw')
            expect(store.documentStale).toBe(false)
        })

        it('is found when another tab changed the session', async () => {
            const store = await signedIn()
            mockFetchMe.mockResolvedValueOnce(OTHER)
            expect(await store.sessionChangedUser()).toBe(true)
            expect(store.documentStale).toBe(true)
            // The page still shows the first account's data, so it still names that account and may not write.
            expect(store.user).toEqual(STUDENT)
            expect(sessionTaken()).toBe(true)
            // Answered once: a page that declined to reload is not asked again on every focus.
            expect(await store.sessionChangedUser()).toBe(false)
        })

        it('is found after a failed refresh cleared the user', async () => {
            const store = await signedIn()
            mockFetchMe.mockRejectedValueOnce(httpError(503))
            await store.refresh()
            mockFetchMe.mockResolvedValueOnce(OTHER)
            expect(await store.sessionChangedUser()).toBe(true)
        })

        it('is not suspected of a session that ended or a request that failed', async () => {
            const store = await signedIn()
            mockFetchMe.mockResolvedValueOnce(null)
            expect(await store.sessionChangedUser()).toBe(false)
            mockFetchMe.mockRejectedValueOnce(httpError(503))
            expect(await store.sessionChangedUser()).toBe(false)
            expect(store.user).toEqual(STUDENT)
        })
    })
})

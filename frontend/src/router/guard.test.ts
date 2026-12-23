/**
 * Tests for the navigation guard, focused on the re-validation that keeps a
 * just-authenticated participant (or one recovering from a transient /me error)
 * out of the login redirect.
 */

import { vi, describe, it, expect, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import type { RouteLocationNormalized } from 'vue-router'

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

import { authGuard, loadDocument, staleDocumentGuard } from './guard'
import { useAuthStore } from '#stores/auth'
import { fetchMe, type AuthUser } from '#api/user'

const mockFetchMe = vi.mocked(fetchMe)

const STUDENT: AuthUser = {
    id: 1,
    username: 'student',
    email: '',
    first_name: 'Shared',
    last_name: 'Student',
    is_staff: false,
    is_superuser: false,
}

function route (meta: Record<string, unknown> = {}, query: Record<string, string> = {}): RouteLocationNormalized {
    return {
        meta,
        query,
        fullPath: '/target',
        path: '/target',
        name: 'target',
        hash: '',
        params: {},
        matched: [],
        redirectedFrom: undefined,
    } as unknown as RouteLocationNormalized
}

describe('authGuard', () => {
    beforeEach(() => {
        setActivePinia(createPinia())
        vi.clearAllMocks()
    })

    it('allows an unguarded route without touching the server', async () => {
        const result = await authGuard(route())
        expect(result).toBe(true)
        expect(mockFetchMe).not.toHaveBeenCalled()
    })

    it('redirects a genuinely logged-out caller to login without double-fetching', async () => {
        mockFetchMe.mockResolvedValueOnce(null)
        const result = await authGuard(route({ requiresAuth: true }))
        expect(result).toEqual({ name: 'login', query: { redirect: '/target' } })
        // init() fetched once; no redundant re-validate on a fresh fetch.
        expect(mockFetchMe).toHaveBeenCalledTimes(1)
    })

    it('re-validates a stale unauthenticated store and allows the just-joined user', async () => {
        // Earlier visit cached "logged out" (the participant had not joined yet).
        mockFetchMe.mockResolvedValueOnce(null)
        const store = useAuthStore()
        await store.init()
        expect(store.isAuthenticated).toBe(false)

        // The join set a cookie; the next /me now succeeds. The guard must
        // re-check rather than trust the memoised null.
        mockFetchMe.mockResolvedValueOnce(STUDENT)
        const result = await authGuard(route({ requiresAuthUnlessToken: true }, { session: 'abc' }))
        expect(result).toBe(true)
        expect(store.isAuthenticated).toBe(true)
        expect(mockFetchMe).toHaveBeenCalledTimes(2)
    })

    it('sends an authenticated non-staff user away from a staff-only route', async () => {
        mockFetchMe.mockResolvedValueOnce(STUDENT)
        const result = await authGuard(route({ requiresAuth: true, requiresStaff: true }))
        expect(result).toEqual({ name: 'home' })
    })

    it('sends a staff user who is not a superuser away from a superuser-only route', async () => {
        mockFetchMe.mockResolvedValueOnce({ ...STUDENT, is_staff: true })
        const result = await authGuard(route({ requiresAuth: true, requiresStaff: true, requiresSuperuser: true }))
        expect(result).toEqual({ name: 'home' })
    })

    it('lets a superuser through a superuser-only route', async () => {
        mockFetchMe.mockResolvedValueOnce({ ...STUDENT, is_superuser: true })
        const result = await authGuard(route({ requiresAuth: true, requiresSuperuser: true }))
        expect(result).toBe(true)
    })

    it('exempts a share-token URL from the auth check', async () => {
        const result = await authGuard(route({ requiresAuthUnlessToken: true }, { token: 'share' }))
        expect(result).toBe(true)
        expect(mockFetchMe).not.toHaveBeenCalled()
    })

    it('sends an account that has not accepted the user agreement to the agreement page', async () => {
        mockFetchMe.mockResolvedValue({ ...STUDENT, agreement_required: true })
        const result = await authGuard(route({ requiresAuth: true }))
        expect(result).toEqual({ name: 'agreement', query: { redirect: '/target' } })
    })

    it('sends an unaccepted account to the agreement page before a role check', async () => {
        mockFetchMe.mockResolvedValue({ ...STUDENT, agreement_required: true })
        const result = await authGuard(route({ requiresAuth: true, requiresStaff: true }))
        expect(result).toEqual({ name: 'agreement', query: { redirect: '/target' } })
    })

    it('lets an account that has accepted through', async () => {
        mockFetchMe.mockResolvedValue({ ...STUDENT, agreement_required: false })
        const result = await authGuard(route({ requiresAuth: true }))
        expect(result).toBe(true)
    })
})

describe('loadDocument', () => {
    function at (href: string) {
        const { pathname, search } = new URL(href)
        return { href, pathname, search, assign: vi.fn(), reload: vi.fn() }
    }

    it.each([
        ['/library#tags', 1],
        ['/library', 0],
        ['/library?page=2#tags', 0],
        ['/datasets#tags', 0],
    ])('loads %s from /library, reloading %i times', (url, reloads) => {
        const location = at('https://site.example/library')
        loadDocument(url, location as unknown as Location)
        expect(location.assign).toHaveBeenCalledExactlyOnceWith(url)
        expect(location.reload).toHaveBeenCalledTimes(reloads)
    })
})

describe('staleDocumentGuard', () => {
    beforeEach(() => {
        setActivePinia(createPinia())
    })

    it('lets a navigation through while the document belongs to the session', () => {
        const load = vi.fn()
        expect(staleDocumentGuard('/target', load)).toBe(true)
        expect(load).not.toHaveBeenCalled()
    })

    it('loads the target as a new document after a logout', async () => {
        const load = vi.fn()
        await useAuthStore().logout()
        const outcome = staleDocumentGuard('/base/login', load)
        // Pending rather than `false`, which the router answers to Back by going forward again and cancelling the load.
        expect(await Promise.race([outcome, Promise.resolve('pending')])).toBe('pending')
        expect(load).toHaveBeenCalledExactlyOnceWith('/base/login')
    })
})

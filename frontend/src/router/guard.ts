/**
 * Navigation guards: auth- and staff-restricted routes, and a document left over from another session.
 *
 * Extracted from the router so they can be unit-tested without instantiating the
 * full route table. Registered via `router.beforeEach`, `authGuard` first.
 *
 * @package    epicurrents-platform
 */

import type { RouteLocationNormalized } from 'vue-router'
import { useAuthStore } from '#stores/auth'

/**
 * Resolve whether navigation to `to` is allowed.
 *
 * Returns `true` to proceed, or a route location to redirect to. Routes opt in
 * via `meta.requiresAuth`, `meta.requiresAuthUnlessToken` (a `?token=` share
 * credential exempts the auth check), `meta.requiresStaff` and
 * `meta.requiresSuperuser`; the last two mirror the nav-link flags of the same
 * names, so a link hidden from a user is also a URL refused to them. An account
 * that has not accepted the user agreement is sent to the agreement page from
 * every such route, as the API refuses it everything those routes would load.
 *
 * When the memoised auth store reads unauthenticated, the guard re-validates
 * against the server before redirecting to login. The store can be stale in two
 * ways its cached flag cannot distinguish: an out-of-band login (a project's
 * session join logs the browser in server-side) or a transient `/me` failure.
 * Re-checking lets the cookie — the real source of truth — decide, and is
 * skipped when the store fetched fresh during this navigation (`init()` was not
 * a memoised no-op) so a genuinely logged-out caller is not double-fetched.
 */
export async function authGuard (to: RouteLocationNormalized): Promise<true | { name: string, query?: Record<string, string> }> {
    const requiresAuth = to.meta.requiresAuth
    const requiresAuthUnlessToken = to.meta.requiresAuthUnlessToken && !to.query.token
    if (!requiresAuth && !requiresAuthUnlessToken) {
        return true
    }

    const authStore = useAuthStore()
    const wasInitialized = authStore.initialized
    await authStore.init()

    if (!authStore.isAuthenticated && wasInitialized) {
        await authStore.refresh()
    }

    if (!authStore.isAuthenticated) {
        return { name: 'login', query: { redirect: to.fullPath } }
    }

    if (authStore.agreementRequired) {
        return { name: 'agreement', query: { redirect: to.fullPath } }
    }

    if (to.meta.requiresStaff && !authStore.isStaff) {
        return { name: 'home' }
    }

    if (to.meta.requiresSuperuser && !authStore.isSuperuser) {
        return { name: 'home' }
    }

    return true
}

/**
 * Load `url` as a new document, also when it differs from the current address by its fragment alone, which the browser
 * would answer by scrolling.
 *
 * @param url - the target, with the deployment's base path.
 * @param location - the window's location; a seam for tests, which cannot navigate jsdom.
 */
export function loadDocument (url: string, location: Location = window.location) {
    const target = new URL(url, location.href)
    const samePage = target.pathname === location.pathname && target.search === location.search
    location.assign(url)
    if (samePage && target.hash) {
        location.reload()
    }
}

/**
 * Turn a navigation into a page load when the document still holds another session's data.
 *
 * Runs after `authGuard`, which may be what finds that the account changed. Leaving the current view was confirmed
 * by its own leave guard before this, so an open viewer's unload prompt is waived rather than asked a second time.
 *
 * @param href - the target as the address bar spells it, with the deployment's base path.
 * @param load - loads a document; a seam for tests, which cannot navigate jsdom.
 */
export function staleDocumentGuard (href: string, load: (url: string) => void = loadDocument): true | Promise<never> {
    if (!useAuthStore().documentStale) {
        return true
    }
    window.__EPICURRENTS__?.APP?.allowUnload?.()
    load(href)
    // Never settles: answering `false` would have the router undo a Back or Forward, which cancels the load. If the
    // page declines the load, the next navigation supersedes this one.
    return new Promise<never>(() => {})
}

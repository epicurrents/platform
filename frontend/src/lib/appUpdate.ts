/**
 * When the app looks for a new build of itself.
 *
 * The browser checks a service worker for an update about once a day. That is too rare for a page that stays open
 * through a release, so the app asks every hour, and again when a tab that was hidden is shown: an update applied
 * meanwhile passed that tab unseen, and it would otherwise run the previous bundle against the new release until the
 * hourly check came round. A check that finds a new build leads to the reload prompt, never to a reload.
 *
 * @package    epicurrents-platform
 */

/** How often an open page checks. */
export const UPDATE_CHECK_INTERVAL_MS = 60 * 60 * 1000
/** The least time between two checks, so moving between tabs does not ask the server each time. */
export const UPDATE_CHECK_GAP_MS = 60 * 1000

/**
 * Check `registration` for a new build every hour and when the tab is shown again. Returns a function that stops it.
 *
 * @param registration - the service worker registration, or anything with its `update()`.
 */
export function watchForAppUpdate (registration: Pick<ServiceWorkerRegistration, 'update'>) {
    let last = Date.now()

    function check () {
        last = Date.now()
        // Rejects while offline, which the next check makes good.
        registration.update().catch(() => undefined)
    }

    function onVisibilityChange () {
        if (document.visibilityState === 'visible' && Date.now() - last >= UPDATE_CHECK_GAP_MS) {
            check()
        }
    }

    const timer = setInterval(check, UPDATE_CHECK_INTERVAL_MS)
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => {
        clearInterval(timer)
        document.removeEventListener('visibilitychange', onVisibilityChange)
    }
}

/**
 * Notice the browser's session changing hands while the page is open.
 *
 * Every tab shares one session cookie, so a sign-in as someone else in one tab changes who the others write as. The
 * account is read again when a tab is shown or its window takes focus, the two ways a person comes back to it; two
 * windows side by side never change visibility.
 *
 * @package    epicurrents-platform
 */

/** The least time between two checks, in milliseconds; each one is a request the audit trail records. */
export const SESSION_CHECK_GAP_MS = 10_000

/**
 * Call `onChanged` when `changed` answers true after the tab is shown or focused. Returns a function that stops it.
 *
 * @param changed - asks the server whether the session belongs to another account now.
 * @param onChanged - what to do about it; defaults to reloading the page. A page guarding unsaved work still asks.
 */
export function watchForSessionChange (
    changed: () => Promise<boolean>,
    onChanged: () => void = () => window.location.reload(),
) {
    let checking = false
    let last = -Infinity
    let owed: ReturnType<typeof setTimeout> | undefined

    async function check () {
        if (checking || document.visibilityState !== 'visible') {
            return
        }
        const wait = last + SESSION_CHECK_GAP_MS - Date.now()
        if (wait > 0) {
            // The other tab may have signed in since the last check, and a tab that keeps the focus asks no more.
            owed ??= setTimeout(() => {
                owed = undefined
                check()
            }, wait)
            return
        }
        checking = true
        last = Date.now()
        try {
            if (await changed()) {
                onChanged()
            }
        } finally {
            checking = false
        }
    }

    /** A page the browser kept whole and put back on Back holds whatever it held, a signed-out account's included. */
    function onPageShow (event: PageTransitionEvent) {
        if (event.persisted) {
            onChanged()
        }
    }

    document.addEventListener('visibilitychange', check)
    window.addEventListener('pageshow', onPageShow)
    window.addEventListener('focus', check)
    return () => {
        clearTimeout(owed)
        document.removeEventListener('visibilitychange', check)
        window.removeEventListener('focus', check)
        window.removeEventListener('pageshow', onPageShow)
    }
}

/**
 * Whether another account has taken over the browser's session under this page.
 *
 * A page that holds unsaved work may decline the reload that follows, and would then write as the other account: its
 * requests carry that account's cookie. The HTTP layer refuses them instead (#lib/http). Kept apart from the auth
 * store, which imports the HTTP layer.
 *
 * @package    epicurrents-platform
 */

let taken = false

/** Record that the session belongs to another account now. Only a page load clears it. */
export function markSessionTaken () {
    taken = true
}

/** Whether another account has taken the session over since the page was loaded. */
export function sessionTaken (): boolean {
    return taken
}

/** Forget it; for tests, which share one document. */
export function resetSessionTaken () {
    taken = false
}

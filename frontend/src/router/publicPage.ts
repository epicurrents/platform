import type { RouteRecordRaw } from 'vue-router'
import type { ViewerPlugin } from '#projects/types'

/** The address of the project's public page, the same on every deployment so mail and printed material can name it. */
export const PUBLIC_PAGE_PATH = '/about'
export const PUBLIC_PAGE_ROUTE = 'about'

/**
 * The route of the project's public page, or none when the project supplies no page.
 *
 * The route carries no `requiresAuth`, so the guard lets anyone read it, and an account that has not yet accepted the
 * user agreement reaches it as well. The view is imported on demand: a deployment whose project has no page never
 * loads it.
 *
 * @param plugin - the active project's plugin.
 */
export function publicPageRoutes (plugin: ViewerPlugin): RouteRecordRaw[] {
    if (!plugin.publicPage) {
        return []
    }
    return [
        {
            path: PUBLIC_PAGE_PATH,
            name: PUBLIC_PAGE_ROUTE,
            component: () => import('#views/PublicPageView.vue'),
            meta: {
                title: plugin.publicPage.label,
            },
        },
    ]
}

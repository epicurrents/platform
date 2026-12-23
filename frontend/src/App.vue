<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { RouterLink, RouterView, useRoute, useRouter } from 'vue-router'
import ToastStack from '#components/ToastStack.vue'
import AppLogo from '#components/AppLogo.vue'
import StepUpDialog from '#components/StepUpDialog.vue'
import { t } from '#i18n'
import { setAgreementRefusalHandler } from '#lib/agreementGate'
import { watchForSessionChange } from '#lib/sessionWatch'
import { showToast } from '#lib/toast'
import { registerViewScroller, restoreViewScroll } from '#lib/viewScroll'
import { getViewerSetup, setViewerSetup } from '#lib/viewerGlobal'
import type { EpicurrentsGlobal } from '@epicurrents/core/dist/types'
import { plugin } from '#projects/active'
import { plugin as pluginsPlugin } from '#plugins/active'
import type { ProjectNavLink } from '#projects/types'
import { PUBLIC_PAGE_ROUTE } from '#router/publicPage'
import { useAuthStore } from '#stores/auth'
import { useDeploymentStore } from '#stores/deployment'
import { useMaintenanceStore } from '#stores/maintenance'
import { useThemeStore, type ThemeMode } from '#stores/theme'

const SCOPE = 'App'

const authStore = useAuthStore()
const deploymentStore = useDeploymentStore()
const maintenanceStore = useMaintenanceStore()
const themeStore = useThemeStore()
const route = useRoute()
const router = useRouter()

/** Set while a refusal is being handled, so the refusals of a view's parallel requests move to the page once. */
let agreementRedirectPending = false
/** Stops the check for another account having signed in through another tab. */
let stopSessionWatch: (() => void) | null = null

/**
 * Take an account the API refused for want of an accepted user agreement to the agreement page. The guard does this
 * before navigation; this covers a version published while the account was signed in, which a request notices first.
 * The page to return to is read before anything is awaited, while the route is still the one that was refused.
 */
async function onAgreementRefused () {
    if (agreementRedirectPending || route.name === 'agreement') {
        return
    }
    agreementRedirectPending = true
    const redirect = route.fullPath
    try {
        await authStore.refresh()
        await router.push({ name: 'agreement', query: { redirect } })
    } finally {
        agreementRedirectPending = false
    }
}

// Bridge the viewer's callouts into the platform's showToast stack.
//
// The viewer ships as a UMD bundle that embeds its own `scoped-event-log`
// singleton. A `Log.addEventListener` call from here would subscribe on a
// *different* listener registry than the one the viewer dispatches into,
// so it would never fire. The callback hop is the rendezvous point between
// the two singletons — the viewer's interface/App.vue calls it when an
// announce event arrives in its bundle.
//
// Lives under `window.__EPICURRENTS__.announce` so the host-callback contract
// shares the existing viewer namespace; future host hooks (e.g. `confirm`,
// `progress`) belong on the same object.
/** The view area, which scrolls the page; its position is carried across a reload the maintenance store makes. */
const viewArea = ref<HTMLElement | null>(null)

onMounted(() => {
    setAgreementRefusalHandler(onAgreementRefused)
    stopSessionWatch = watchForSessionChange(authStore.sessionChangedUser)
    registerViewScroller(viewArea.value)
    restoreViewScroll()
    deploymentStore.init()
    // Ask the public lock probe once, so a page opened during maintenance says so before a request is refused.
    maintenanceStore.init()
    if (typeof window.__EPICURRENTS__ === 'undefined') {
        // The Epicurrents constructor seeds these fields on viewer startup,
        // but the platform App.vue mounts before any viewer instance exists.
        // Pre-seed defensively so writing `.announce` doesn't throw.
        window.__EPICURRENTS__ = {
            APP: null,
            EVENT_BUS: null,
            RUNTIME: null,
            SETUP: {} as EpicurrentsGlobal['SETUP'],
        }
    }
    // Serve Pyodide's runtime (wasm, stdlib, packages) from our own origin
    // rather than the jsdelivr CDN, so the installed app's compute works offline
    // and the assets are same-origin cacheable by the service worker. Overrides
    // the viewer's SETUP default, which is empty and means "use the interpreter
    // service's own pinned upstream distribution"; the pinned "full" distribution
    // is vendored at deploy under /vendor/pyodide/314.0.2/. A value here also
    // makes every package resolve from that folder's pyodide-lock.json, which the
    // vendoring step extends with mne.
    // Merged (not replaced) so a viewer-seeded SETUP keeps its other fields.
    setViewerSetup({
        ...getViewerSetup(),
        pyodideAssetPath: '/vendor/pyodide/314.0.2/',
    })
    window.__EPICURRENTS__.announce = (message, variant) => {
        showToast(message, variant)
    }
})

onUnmounted(() => {
    setAgreementRefusalHandler(null)
    stopSessionWatch?.()
    registerViewScroller(null)
    // Clear the slot on hot-reload / teardown so a stale closure can't leak
    // a reference to a destroyed component instance.
    if (window.__EPICURRENTS__) {
        window.__EPICURRENTS__.announce = undefined
    }
})

const THEME_OPTIONS: { value: ThemeMode; icon: string; label: string }[] = [
    { value: 'light',  icon: 'sun',     label: 'Light'  },
    { value: 'dark',   icon: 'moon',    label: 'Dark'   },
    { value: 'auto',   icon: 'display', label: 'System' },
]

const themeIcon = computed(() =>
    themeStore.lightOnly
        ? 'sun'
        : THEME_OPTIONS.find(o => o.value === themeStore.mode)?.icon ?? 'display'
)

// While a viewer route holds the interface light, the picker is shown disabled rather than offering a choice that
// would not apply until the user leaves the page.
const themeTitle = computed(() =>
    themeStore.lightOnly
        ? t('The viewer has a light theme only; your choice applies again on other pages.', SCOPE)
        : t('Color theme', SCOPE)
)

const baseNavLinks: ProjectNavLink[] = [
    {
        id: 'home',
        icon: 'home',
        label: 'Home',
        order: 10,
        section: 'home',
        to: '/',
    },
    {
        id: 'library',
        icon: 'folders',
        label: 'Library',
        order: 20,
        section: 'library',
        to: '/library',
    },
    {
        id: 'datasets',
        icon: 'database',
        label: 'Datasets',
        order: 30,
        section: 'datasets',
        to: '/datasets',
    },
    {
        id: 'catalogue',
        icon: 'book-open',
        label: 'Catalogue',
        order: 35,
        section: 'catalogue',
        to: '/catalogue',
    },
    {
        id: 'annotation-export',
        icon: 'download',
        label: 'Export annotations',
        order: 85,
        requiresStaff: true,
        section: 'annotation-export',
        to: '/annotations/export',
    },
    {
        id: 'viewer-config',
        icon: 'sliders',
        label: 'Viewer settings',
        order: 90,
        requiresStaff: true,
        section: 'viewer-config',
        to: '/settings/viewer',
    },
]

const activeSection = computed(() => {
    return String(route.meta.navSection ?? '')
})

const navLinks = computed(() => {
    const merged = [...baseNavLinks, ...(plugin.navLinks ?? []), ...(pluginsPlugin.navLinks ?? [])]
    return merged
        .filter(link => {
            if (link.requiresSuperuser && !authStore.isSuperuser) return false
            if (link.requiresStaff && !authStore.isStaff) return false
            return true
        })
        .sort((a, b) => {
            const aOrder = a.order ?? 100
            const bOrder = b.order ?? 100
            return aOrder - bOrder
        })
})

const showNavigation = computed(() => {
    return authStore.isAuthenticated
        && !authStore.agreementRequired
        && route.name !== 'viewer'
        && !route.meta.fullscreen
})

/** A superuser is exempt while an update awaits confirmation, and is told what that exemption costs. */
const showVerifyingAside = computed(() => maintenanceStore.banner?.phase === 'verifying' && authStore.isSuperuser)

const profileName = computed(() => {
    const firstName = authStore.user?.first_name ?? ''
    const lastName = authStore.user?.last_name ?? ''
    // The username is the fallback so the menu trigger is never a bare caret on
    // an account that has no name set.
    return `${firstName} ${lastName}`.trim() || (authStore.user?.username ?? '')
})

function navLinkClass (section: string) {
    if (activeSection.value === section) {
        return 'nav-link active'
    }
    return 'nav-link'
}

async function logout () {
    await authStore.logout()
    router.push({ name: 'login' })
}

/**
 * Act on a pick from the user menu. Administration is offered to staff and the
 * route guard holds the same line, so a direct URL is refused the same way.
 */
function handleUserMenu (event: Event) {
    const value = (event as CustomEvent<{ item: { value: string } }>).detail.item.value
    if (value === 'profile') {
        router.push({ name: 'profile' })
    } else if (value === 'about') {
        router.push({ name: PUBLIC_PAGE_ROUTE })
    } else if (value === 'admin') {
        router.push({ name: 'admin-accounts' })
    } else if (value === 'logout') {
        logout()
    }
}
</script>

<template>
    <!--
        Maintenance banner. Fed by the maintenance store, which learns of the
        lock from a refused request, a status read or the public lock probe,
        and keeps it until the probe says it has lifted. At the top rather than
        the bottom because it explains why the page is not working, which a
        reader looks for above the content, not below it.
    -->
    <div v-if="maintenanceStore.banner" class="maintenance-banner">
        <wa-icon name="screwdriver-wrench"></wa-icon>
        <span>{{ maintenanceStore.banner.message }}</span>
        <span v-if="showVerifyingAside" class="maintenance-banner__aside">
            {{ t('Update awaiting confirmation. Changes you make now are lost if it is rolled back.', SCOPE) }}
        </span>
        <span v-else-if="maintenanceStore.banner.expected_until" class="maintenance-banner__aside">
            {{ t('Expected back', SCOPE) }}
            <wa-relative-time :date="maintenanceStore.banner.expected_until"></wa-relative-time>
        </span>
    </div>

    <nav v-if="showNavigation" class="app-nav">
        <RouterLink class="nav-brand" to="/">
            <AppLogo class="nav-brand__logo" :stroke-width="12" />
            Epicurrents
        </RouterLink>
        <div class="nav-links">
            <RouterLink v-for="link in navLinks"
                :key="link.id"
                :class="navLinkClass(link.section)"
                :to="link.to"
            >
                <wa-icon v-if="link.icon"
                    class="nav-icon"
                    :name="link.icon"
                ></wa-icon>
                {{ t(link.label, SCOPE) }}
            </RouterLink>
        </div>
        <div class="nav-end">
            <!-- Theme picker -->
            <wa-dropdown>
                <wa-button
                    appearance="plain"
                    :disabled="themeStore.lightOnly"
                    slot="trigger"
                    size="s"
                    :title="themeTitle"
                >
                    <wa-icon :name="themeIcon"></wa-icon>
                </wa-button>
                <wa-dropdown-item
                    v-for="opt in THEME_OPTIONS"
                    :key="opt.value"
                    :checked="themeStore.mode === opt.value"
                    type="checkbox"
                    @click="themeStore.setMode(opt.value)"
                >
                    <wa-icon :name="opt.icon" slot="icon"></wa-icon>
                    {{ opt.label }}
                </wa-dropdown-item>
            </wa-dropdown>
            <!-- User menu -->
            <wa-dropdown placement="bottom-end" @wa-select="handleUserMenu">
                <wa-button
                    appearance="plain"
                    size="s"
                    slot="trigger"
                    with-caret
                >
                    <wa-icon name="user" slot="start"></wa-icon>
                    {{ profileName }}
                </wa-button>
                <wa-dropdown-item value="profile">
                    <wa-icon name="user" slot="icon"></wa-icon>
                    {{ t('Profile', SCOPE) }}
                </wa-dropdown-item>
                <wa-dropdown-item v-if="authStore.isStaff" value="admin">
                    <wa-icon name="user-shield" slot="icon"></wa-icon>
                    {{ t('Administration', SCOPE) }}
                </wa-dropdown-item>
                <wa-dropdown-item v-if="plugin.publicPage" value="about">
                    <wa-icon name="circle-info" slot="icon"></wa-icon>
                    {{ t(plugin.publicPage.label, SCOPE) }}
                </wa-dropdown-item>
                <wa-divider></wa-divider>
                <wa-dropdown-item value="logout" variant="danger">
                    <wa-icon name="right-from-bracket" slot="icon"></wa-icon>
                    {{ t('Sign out', SCOPE) }}
                </wa-dropdown-item>
            </wa-dropdown>
        </div>
    </nav>

    <div
        ref="viewArea"
        class="route-view-wrapper"
        :class="{ 'route-view-wrapper--above-banner': deploymentStore.isDevelopmentMode }"
    >
        <RouterView />
    </div>

    <!--
        Global toast stack — backed by the reactive `toasts` array in lib/toast.ts.

        Wrapped in a viewport-fixed layer rather than dropped in bare. The stack
        positions itself `absolute`, which the viewer resolves against its own
        `position: relative` root so that an embedded viewer's callouts stay
        inside its box. The platform has no such ancestor, so the same rule
        resolved against the document and left a toast pinned where the page
        happened to be scrolled — off-screen entirely on a long page. Giving it
        a fixed containing block keeps it on screen without changing a component
        the viewer shares.
    -->
    <div
        class="toast-viewport"
        :class="{ 'toast-viewport--above-banner': deploymentStore.isDevelopmentMode }"
    >
        <ToastStack icon-library="default" />
    </div>

    <StepUpDialog />

    <!--
        Dev-mode banner. Sourced from /api/v1/health.mode; visible only when
        the backend reports DJANGO_MODE=development. Pinned to the bottom of
        the viewport so it stays in sight without dominating the layout.
    -->
    <div v-if="deploymentStore.isDevelopmentMode" class="dev-mode-banner">
        {{ t('Dev mode — not for production data', SCOPE) }}
    </div>
</template>

<style scoped>
/* Maintenance banner: a warning strip above the nav, in the flow rather than
   fixed, so it pushes the page down instead of covering the nav's controls. */
.maintenance-banner {
    align-items: center;
    background: var(--wa-color-warning-fill-loud);
    color: var(--wa-color-warning-on-loud);
    display: flex;
    flex-wrap: wrap;
    font-size: var(--wa-font-size-s);
    font-weight: 600;
    gap: var(--wa-space-s);
    justify-content: center;
    padding: var(--wa-space-xs) var(--wa-space-m);
}

.maintenance-banner__aside {
    font-weight: 400;
}

.nav-icon {
    /* 0.9em rendered the toolbar icons noticeably smaller than the
     * adjacent text caps — particularly the profile-link icon, which
     * fell below the readable / click-target threshold. Brought up to
     * match the surrounding text size (with a slight bump for
     * legibility). */
    font-size: 1.1em;
    margin-right: 0.35em;
    vertical-align: -0.15em;
}

/* Fills the remaining viewport height so full-bleed layout views
   (e.g. CourseLayout with wa-page) get a real height to work with.
   A .page-view child grows with its content instead (flex: 1 0 auto) and this
   box scrolls it: the scrollbar rides the viewport edge, and the nav and the
   bottom-edge chrome never move. Views that scroll internally fit exactly and
   leave it idle. */
.route-view-wrapper {
    display: flex;
    flex: 1;
    flex-direction: column;
    min-height: 0;
    overflow-y: auto;
}

/* Ends the scrolling area above the fixed dev-mode banner rather than behind it. */
.route-view-wrapper--above-banner {
    margin-bottom: 1.5rem;
}

/* Containing block for the toast stack, which positions itself against its
   nearest positioned ancestor. Inert to the pointer: the stack already sets
   `pointer-events: none` on itself and `auto` on each toast, so a full-viewport
   layer here would otherwise swallow every click on the page behind it. */
.toast-viewport {
    inset: 0;
    pointer-events: none;
    position: fixed;
    z-index: 9999;
}

/* The dev-mode banner is fixed to the bottom edge and the stack sits 1rem above
   it, so on a dev deployment the two share that strip. Lift the layer by the
   banner's height while it is showing. */
.toast-viewport--above-banner {
    bottom: 1.5rem;
}

/* Dev-mode banner: pinned to the bottom of the viewport at 1.5rem max
   height. Uses the WebAwesome warning fill so the colour adapts to
   light / dark / system themes and stays consistent with other
   warning-coloured surfaces in the app. */
.dev-mode-banner {
    align-items: center;
    background: var(--wa-color-warning-fill-loud);
    bottom: 0;
    color: var(--wa-color-warning-on-loud);
    display: flex;
    font-size: 0.75rem;
    font-weight: 600;
    height: 1.5rem;
    justify-content: center;
    left: 0;
    letter-spacing: 0.02em;
    position: fixed;
    right: 0;
    text-transform: uppercase;
    z-index: 9999;
}
</style>

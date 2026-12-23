import { createRouter, createWebHistory } from 'vue-router'
import { t } from '#i18n'
import { authGuard, staleDocumentGuard } from './guard'
import { publicPageRoutes } from './publicPage'
import { syncRouteTheme } from './theme'
import { plugin } from '#projects/active'
import { plugin as pluginsPlugin } from '#plugins/active'
import AdminAccountsView from '#views/AdminAccountsView.vue'
import AdminAccountView from '#views/AdminAccountView.vue'
import AdminGroupsView from '#views/AdminGroupsView.vue'
import AdminGroupView from '#views/AdminGroupView.vue'
import AdminMaintenanceJobView from '#views/AdminMaintenanceJobView.vue'
import AdminMaintenanceView from '#views/AdminMaintenanceView.vue'
import AgreementView from '#views/AgreementView.vue'
import AnnotationExportView from '#views/AnnotationExportView.vue'
import CatalogueView from '#views/CatalogueView.vue'
import CollectionView from '#views/CollectionView.vue'
import DatasetBrowseView from '#views/DatasetBrowseView.vue'
import DatasetView from '#views/DatasetView.vue'
import DatasetsView from '#views/DatasetsView.vue'
import HomeView from '#views/HomeView.vue'
import LibraryView from '#views/LibraryView.vue'
import LoginView from '#views/LoginView.vue'
import NeedsAttentionView from '#views/NeedsAttentionView.vue'
import ProfileView from '#views/ProfileView.vue'
import PublicDatasetsView from '#views/PublicDatasetsView.vue'
import ResetPasswordView from '#views/ResetPasswordView.vue'
import UnassignedRecordingsView from '#views/UnassignedRecordingsView.vue'
import UploadView from '#views/UploadView.vue'
import ViewerConfigView from '#views/ViewerConfigView.vue'
import ViewerView from '#views/ViewerView.vue'

const TITLE_SCOPE = 'Router'

/**
 * Application router configuration.
 *
 * Keeps route definitions in one place so views can be expanded incrementally.
 */
export const router = createRouter({
    history: createWebHistory(import.meta.env.VITE_BASE_URL),
    routes: [
        {
            path: '/',
            name: 'home',
            component: HomeView,
            meta: {
                navSection: 'home',
                requiresAuth: true,
                title: 'Home',
            },
        },
        {
            path: '/login',
            name: 'login',
            component: LoginView,
            meta: {
                title: 'Sign in',
            },
        },
        {
            // Public, so the agreement can be read before signing in, and so the guard's redirect here cannot loop.
            path: '/agreement',
            name: 'agreement',
            component: AgreementView,
            meta: {
                title: 'User agreement',
            },
        },
        {
            path: '/profile',
            name: 'profile',
            component: ProfileView,
            meta: {
                navSection: 'profile',
                requiresAuth: true,
                title: 'Profile',
            },
        },
        {
            path: '/reset-password',
            name: 'reset-password',
            component: ResetPasswordView,
            meta: {
                title: 'Reset password',
            },
        },
        {
            path: '/upload',
            name: 'upload',
            component: UploadView,
            meta: {
                navSection: 'home',
                requiresAuth: true,
                title: 'Upload',
            },
        },
        {
            path: '/viewer',
            name: 'viewer',
            component: ViewerView,
            meta: {
                lightOnly: true,
                navSection: 'home',
                requiresAuthUnlessToken: true,
                title: 'Viewer',
            },
        },
        {
            path: '/library',
            name: 'library',
            component: LibraryView,
            meta: {
                navSection: 'library',
                requiresAuth: true,
                title: 'Library',
            },
        },
        {
            path: '/library/collections/:id',
            name: 'collection',
            component: CollectionView,
            meta: {
                navSection: 'library',
                requiresAuth: true,
                // CollectionView swaps in the collection name once loaded.
                title: 'Collection',
            },
        },
        {
            path: '/library/unassigned',
            name: 'unassigned-recordings',
            component: UnassignedRecordingsView,
            meta: {
                navSection: 'library',
                requiresAuth: true,
                title: 'Unassigned recordings',
            },
        },
        {
            path: '/library/attention',
            name: 'needs-attention',
            component: NeedsAttentionView,
            meta: {
                navSection: 'library',
                requiresAuth: true,
                title: 'Needs attention',
            },
        },
        {
            path: '/datasets',
            name: 'datasets',
            component: DatasetsView,
            meta: {
                navSection: 'datasets',
                requiresAuth: true,
                title: 'Datasets',
            },
        },
        {
            path: '/catalogue',
            name: 'catalogue',
            component: CatalogueView,
            meta: {
                navSection: 'catalogue',
                requiresAuth: true,
                title: 'Catalogue',
            },
        },
        {
            // Read-only, and the page a shared or publicly listed link opens, so a ?token= stands in for an account.
            path: '/datasets/:id/browse',
            name: 'dataset-browse',
            component: DatasetBrowseView,
            meta: {
                navSection: 'datasets',
                requiresAuthUnlessToken: true,
                // DatasetBrowseView swaps in the dataset name once loaded.
                title: 'Dataset',
            },
        },
        {
            // Needs no account: the deployment's public dataset listing, empty unless it serves one.
            path: '/public-datasets',
            name: 'public-datasets',
            component: PublicDatasetsView,
            meta: {
                navSection: 'catalogue',
                title: 'Public datasets',
            },
        },
        {
            path: '/datasets/:id',
            name: 'dataset',
            component: DatasetView,
            meta: {
                navSection: 'datasets',
                requiresAuth: true,
                // DatasetView swaps in the dataset name once loaded.
                title: 'Dataset',
            },
        },
        {
            path: '/settings/viewer',
            name: 'viewer-config',
            component: ViewerConfigView,
            meta: {
                navSection: 'viewer-config',
                requiresAuth: true,
                requiresStaff: true,
                title: 'Viewer settings',
            },
        },
        {
            path: '/annotations/export',
            name: 'annotation-export',
            component: AnnotationExportView,
            meta: {
                navSection: 'annotation-export',
                requiresAuth: true,
                requiresStaff: true,
                title: 'Export annotations',
            },
        },
        {
            path: '/admin/accounts',
            name: 'admin-accounts',
            component: AdminAccountsView,
            meta: {
                navSection: 'admin',
                requiresAuth: true,
                requiresStaff: true,
                title: 'Administration',
            },
        },
        {
            path: '/admin/accounts/:id',
            name: 'admin-account',
            component: AdminAccountView,
            meta: {
                navSection: 'admin',
                requiresAuth: true,
                requiresStaff: true,
                // AdminAccountView swaps in the username once loaded.
                title: 'Account',
            },
        },
        {
            path: '/admin/groups',
            name: 'admin-groups',
            component: AdminGroupsView,
            meta: {
                navSection: 'admin',
                requiresAuth: true,
                requiresStaff: true,
                title: 'Administration',
            },
        },
        {
            path: '/admin/groups/:id',
            name: 'admin-group',
            component: AdminGroupView,
            meta: {
                navSection: 'admin',
                requiresAuth: true,
                requiresStaff: true,
                // AdminGroupView swaps in the group name once loaded.
                title: 'Group',
            },
        },
        {
            path: '/admin/maintenance',
            name: 'admin-maintenance',
            component: AdminMaintenanceView,
            meta: {
                navSection: 'admin',
                requiresAuth: true,
                requiresStaff: true,
                title: 'Maintenance',
            },
        },
        {
            path: '/admin/maintenance/:id',
            name: 'admin-maintenance-job',
            component: AdminMaintenanceJobView,
            meta: {
                navSection: 'admin',
                requiresAuth: true,
                requiresStaff: true,
                // AdminMaintenanceJobView swaps in the operation once loaded.
                title: 'Maintenance job',
            },
        },
        ...publicPageRoutes(plugin),
        ...(plugin.routes ?? []),
        ...(pluginsPlugin.routes ?? []),
    ],
})

router.beforeEach(authGuard)
router.beforeEach(to => staleDocumentGuard(router.resolve(to).href))

/**
 * Set the browser tab title to `"<label> - Epicurrents"`, or just
 * `"Epicurrents"` when `label` is empty. Views that show a named resource
 * (CollectionView, DatasetView) call this once their data has loaded to
 * swap in the actual name; the afterEach hook below sets the static
 * route-level label first.
 */
export function setPageTitle (label: string) {
    document.title = label ? `${label} - Epicurrents` : 'Epicurrents'
}

router.afterEach((to) => {
    const key = (to.meta.title as string | undefined) ?? ''
    setPageTitle(key ? t(key, TITLE_SCOPE) : '')
})

router.afterEach(syncRouteTheme)

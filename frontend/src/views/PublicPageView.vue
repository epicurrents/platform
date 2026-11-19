<script setup lang="ts">
/**
 * The project's public page: what a deployment tells people who hold no account, such as who processes their data.
 *
 * The platform owns the address, the frame and the links that lead here; the project owns everything inside, as the
 * component it names in `publicPage` on its plugin. The route is public, so nothing rendered here may depend on a
 * signed-in user, and the page makes no API call of its own.
 *
 * @package    epicurrents-platform
 */
import { computed, onMounted } from 'vue'
import { RouterLink } from 'vue-router'
import { t } from '#i18n'
import { plugin } from '#projects/active'
import { useAuthStore } from '#stores/auth'

const SCOPE = 'PublicPageView'

const authStore = useAuthStore()

const page = computed(() => plugin.publicPage ?? null)

// Only to choose between "Sign in" and "Back": a visitor without a session stays on the page.
onMounted(() => authStore.init())
</script>

<template>
    <main class="public-page">
        <wa-scroller orientation="vertical">
            <div class="public-page__scroll-wrap">
                <component :is="page.component" v-if="page" />
                <nav class="public-page__footer">
                    <RouterLink v-if="authStore.isAuthenticated" to="/">{{ t('Back to the application', SCOPE) }}</RouterLink>
                    <RouterLink v-else :to="{ name: 'login' }">{{ t('Sign in', SCOPE) }}</RouterLink>
                </nav>
            </div>
        </wa-scroller>
    </main>
</template>

<style scoped>
.public-page {
    /* Fill the remaining vertical space within .route-view-wrapper so the internal wa-scroller
     * resolves its height against a bounded box. */
    display: flex;
    flex: 1;
    flex-direction: column;
    min-height: 0;
    overflow: hidden;
    padding: 2rem 1rem;
    width: 100%;
}

.public-page__scroll-wrap {
    line-height: 1.6;
    margin: 0 auto;
    max-width: 720px;
    width: 100%;
}

.public-page__footer {
    border-top: 1px solid var(--wa-color-surface-border);
    font-size: 0.875rem;
    margin-top: 1.5rem;
    padding-top: 1rem;
}
</style>

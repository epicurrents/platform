# Frontend conventions

Part of the instructions for AI coding assistants; [AGENTS.md](../../AGENTS.md) is the entry point and carries the JavaScript and TypeScript rules that apply outside Vue files as well.

## Vue template style

- Place each tag on its own line; do not place nested tags on the same line.
- Indent nested tags by one level (4 spaces).
- Opening and closing tags with short text content may be written on one line, but the line must stay within 120 characters.
- At most 3 attributes may appear on one line with the opening/closing tags when the line stays short; otherwise, put attributes on separate lines.
- If attributes are on separate lines, place the opening tag closing `>` on its own line at the same indent level as the opening `<tag` line.
- Exception: empty tags (no content) may use `></tag>` on the same line.
- Keep `v-if`, `v-else-if`, `v-else`, `v-for`, and `:key` on the same line as the opening tag.
- Sort attributes alphabetically; treat `v-` attributes (except the directive exceptions above) after regular attributes, and place `@` event attributes last.
- Avoid inline styles; use dedicated CSS classes.
- Do not place inline JavaScript expressions in templates for behaviour. Template event handlers should call named methods/functions.

## Vue i18n

Always wrap user-facing text in `t(key, SCOPE, params?)`. The key string doubles as the English fallback — no translation file entry is required for plain strings.

- **Plain variables**: pass as named params — `t('{count} selected', SCOPE, { count: n })`. The fallback key is the key string itself, interpolated with the same params.
- **Styled text without variables**: strip the HTML element and use plain `t()` — translators cannot reliably preserve inline HTML, so `<em>all</em>` becomes just "all" in the key string.
- **Styled text with variables** (e.g. `<strong>{{ name }}</strong>` inside a sentence): use the `<i18n-t>` component with an explicit `keypath="SCOPE.key_name"` and a named `<template #slot>` for the styled fragment. A translation entry **is required** even for English because the fallback mechanism of the custom `t` wrapper does not apply to `<i18n-t>`. Add the entry under the component scope key in `frontend/src/i18n/index.ts`.

## Colour conventions

The frontend supports light, dark, and system-auto colour modes (see `frontend/src/stores/theme.ts`). The active mode is applied by toggling `wa-dark` / `wa-light` on `document.documentElement`; WebAwesome's CSS custom properties adapt automatically. The viewer is light only, so **any route that mounts it sets `meta.lightOnly: true`**, which holds the whole interface light while it is active; a project's `viewerPanel` is covered by the core `/viewer` route. See [frontend/README.md → Light theme on viewer routes](../../frontend/README.md#light-theme-on-viewer-routes).

**Always use WA semantic colour tokens** — never hardcode hex values, `rgb()`, or `rgba()` in component styles or inline bindings. Hardcoded colours do not adapt to mode switches and will look broken in dark mode.

| Context | Use |
|---|---|
| Backgrounds / surfaces | `--wa-color-surface-default`, `--wa-color-surface-raised`, `--wa-color-surface-lowered` |
| Borders | `--wa-color-surface-border` |
| Text | `--wa-color-text-normal`, `--wa-color-text-quiet` |
| Semantic fills (SVG, bars) | `--wa-color-success-fill-loud`, `--wa-color-brand-fill-loud`, `--wa-color-warning-fill-loud`, `--wa-color-danger-fill-loud` |
| Neutral fills | `--wa-color-neutral-fill-quiet`, `--wa-color-neutral-fill-subtle` |

The only exceptions are colours that are intentionally invariant regardless of mode — for example, white text on a strongly-coloured phase-band background in an SVG.

CSS custom properties work in **CSS rules and `style=""` attribute values** but **not** in SVG presentation attributes (`fill="…"`, `stroke="…"`). When colouring SVG elements dynamically, use Vue's `:style="{ fill: colorVar }"` binding rather than `:fill="colorVar"`.

## Button design conventions

WebAwesome (`wa-button`) buttons follow a three-tier hierarchy based on where they appear and how important their action is:

| Tier | Location | `appearance` | `variant` | Example |
|---|---|---|---|---|
| **Page primary** | Page-header row, rightmost | `filled-outlined` | `brand` | "New session", "Start upload" |
| **Section primary** | Section-header row, primary action for that section | `plain` | `brand` | "Add item", "Run computation" |
| **Section secondary / generic** | Section-header row (secondary), back buttons, ellipsis menus | `plain` | (omitted / neutral) | "Back", "⋯" menu trigger |

Rules of thumb:
- A page has at most one primary action button; all others are secondary or generic.
- "Generic" actions (navigation, menus, close) are always `appearance="plain"` and carry no `variant`.
- Never combine `appearance="filled"` with `variant="neutral"` — that looks identical to the default and signals nothing.

## Toast variant usage

The `showToast(message, variant)` helper from [`#lib/toast`](../../frontend/src/lib/toast.ts) accepts five variants. Pick by the *semantic intent* of the message, not just by tone or emphasis:

| Variant | When to use | Example |
|---|---|---|
| `success` | An *awaited* completion landed positively — the user kicked off a longer task and was waiting for the result. Think of `success` as `brand` specialised for an awaited, positive outcome. | "EOG reprocessing complete." |
| `neutral` | Quick reactive confirmation of a routine state change the user just made — no waiting involved, just acknowledging the action took effect. | "Access revoked.", "Recording moved to trash." |
| `warning` | Recoverable issues or cautionary state changes. Also wired to the global `Log.WARN` stream (see `App.vue`). | "Auto-save failed; retrying." |
| `danger` | Operation failures and error conditions. Also wired to the global `Log.ERROR` stream. | "Failed to load library.", "Upload failed. Please try again." |
| `brand` | **Unprompted** notifications (something the user didn't directly cause), or notifications that **prepare the user to change what they're doing next**. Reserved — most messages do not fit this. | "All files uploaded — processing in the background." (prepares the user to view the processed files soon) |

The three informational variants (`brand`, `success`, `neutral`) all carry positive-or-neutral messages; they differ by the user's state when the toast arrives:

- `neutral` — they just did something instantaneous; here's the confirmation.
- `success` — they kicked off a longer task and were waiting for it; the result is positive.
- `brand` — the toast isn't a direct response to a recent action, or it signals a phase change affecting what the user can do next.

`brand` is not a "more emphatic neutral". For confirmations of an action the user just took, reach for `success` if there was waiting involved, `neutral` if it was instant.

## Icon registration

When adding icons for project-specific frontend features, register them in `frontend/src/projects/<project>/icons.ts` and expose them through that project's plugin (`icons` field in `frontend/src/projects/types.ts`), not in the global `frontend/src/icons.ts` unless the icon is shared by base UI. Base and project icon maps are merged in `frontend/src/main.ts`; if a project icon name already exists in base icons, the base icon wins and the project entry is ignored.

If multiple variants of the same icon name are needed (e.g. regular and solid `users`), use the project's `iconLibraries` plugin field to register named icon libraries and select them with `<wa-icon library="<library-name>" name="...">`. Keep one variant in the default library for backwards compatibility; existing `<wa-icon name="...">` calls (without a `library` attribute) continue to resolve from default.

## Frontend access control

`UserOut` (backend, `user/api/v1/ninja.py`) and `AuthUser` (frontend, `frontend/src/api/user.ts`) both expose `is_staff: bool` and `is_superuser: bool`. The auth store (`frontend/src/stores/auth.ts`) provides two computed properties derived from these:

- `isStaff` — `true` when `is_staff` **or** `is_superuser` (use for read-only admin views).
- `isSuperuser` — `true` only when `is_superuser` (use for write / destructive operations).

Always use these computeds in Vue components rather than reading `authStore.user?.is_staff` directly.

**Nav links.** Set `requiresStaff: true` or `requiresSuperuser: true` on any `ProjectNavLink` entry whose target view requires elevated access. `App.vue` filters the merged nav link list using `authStore.isStaff` / `authStore.isSuperuser` before rendering, so the link is invisible to users who lack the required role. The route guard in [frontend/src/router/guard.ts](../../frontend/src/router/guard.ts) honours the same two flags as route `meta` (`requiresStaff`, `requiresSuperuser`), so set the matching one on the route as well and direct URL access is refused the same way.

**View gating.** Inside a view component, gate write actions with `canSubmit = computed(() => authStore.isSuperuser)` (or `isStaff` for read-only admin sections) and wrap the relevant template block in `v-if="canSubmit"`. Staff users who land on the page without superuser rights should see progress / status information but no submission controls.

**Account administration** is the `/admin/` routes in the SPA, client to `/api/v1/user/admin/`; the Django admin is retired and there is no `admin/` mount. Never add an account-deletion control to any surface — `erase_user` is the sanctioned path because it also unlinks owned recording and media files, which FK cascade never does. See [frontend/README.md → Administration](../../frontend/README.md#administration).

## Project roles render from the wire, never from project frontend code

Core knows the role *mechanism* exists — a registry, an endpoint listing what is registered, a selector on the group form, badges on the account page. Core must never know a role's *meaning*. No role key, value or label may appear anywhere in the frontend, tests and mock fixtures included; use obviously fictional names in fixtures so a real one cannot quietly become load-bearing.

The consequence is that **roles need no project-supplied frontend code and must not grow an extension point** — no entry in [frontend/src/projects/types.ts](../../frontend/src/projects/types.ts), no project component, no registration call. `GET /api/v1/user/admin/roles` is the sole authority for which selectors render and what goes in them, read at runtime, so a deployment running an unknown project gets working role management with no frontend change. Which groups a role applies to comes from there too: a provider's `group_kind` against the group's `dedicated_to.kind`, through `rolesForGroup`, never a role key, which is how an [affiliation](../../user/README.md#affiliations) takes only the roles scoped to it. Wanting a project hook here means something has gone wrong.

**The padded-map clear** is the trap to know before touching the group form. `GroupDetailOut.roles` carries an entry for every registered key including the nulls, and `PATCH /admin/groups/{id}` leaves an absent key untouched while reading an explicit `null` as "clear this role". Seeding a reactive form object from the group payload and submitting it back wholesale sends exactly the padded map that clears every role the form did not render — and it is harmless right up until the roles call fails or returns stale data, which is when a silent clear is least welcome. Build the body from the selectors actually rendered, with `rolesPayload` in [frontend/src/api/admin.ts](../../frontend/src/api/admin.ts); serialise "no role" as `null`, never an empty string, which is not among a provider's declared choices and returns a 400. Regression coverage in [frontend/src/api/admin.test.ts](../../frontend/src/api/admin.test.ts) asserts on the request body, because a test that checks the resulting state passes in the configuration where the bug is dormant.

## WebAwesome shadow-DOM layout gotchas

Several WA components ship default styles where the **host element** has a definite size but the **inner ::part wrapper** is content-driven (`display: block`, no `height: 100%`). When you put a `flex: 1` child inside such a component expecting it to claim the remaining space, the flex child has no bounded parent to grow into and instead inflates to fit its own content — silently overflowing the host's `overflow: hidden` clip on browsers that let absolute-positioned scrollers escape.

Canonical example: `wa-tab-panel`. The host gets `display: block` (or `display: none` when inactive); the inner `.tab-panel` is just `display: block; padding: var(--padding)`. If you add a `flex: 1; min-height: 0` child for a scroller, you also need:

```css
wa-tab-panel::part(base) {
    display: flex;
    flex-direction: column;
    height: 100%;
    overflow: hidden;
}
```

The `height: 100%` is the load-bearing line — without it, the flex child can't size correctly even with `min-height: 0`. The same trap shows up on any WA component that wraps its content in an inner `::part(base)` without forwarding a definite height.

The same trap in a second costume, worth knowing because the symptom does not look like a layout bug. `wa-qr-code`'s host is `display: inline-flex; aspect-ratio: 1` with no intrinsic width, its canvas is `width: 100%`, and the component sets only `max-width` — never a width. The percentage resolves against a content-sized parent and collapses. Because the canvas is rendered at twice the `size` attribute and then downscaled into whatever the layout gave it, the result is not merely small: downsampling a 1-bit pattern greys it out, worst on the largest solid blocks, and a QR code stops scanning. Give the host an explicit `width` and `height` rather than trusting `size`.

Colour on that component has its own trap. `fill` and `background` are deprecated attributes, and the fallback is the host's computed `color` with a transparent background — so in dark mode a code with no explicit colour is drawn light-on-transparent and no camera reads it. A canvas cannot be recoloured from outside (CSS `fill` does not touch raster pixels, and neither does styling its `::part`), so the only levers are those attributes and the host's `color`. The durable fix is a `wa-light` wrapper: every token inside resolves to the light palette, so the fallback lands on a dark colour by construction. See [ProfileView.vue](../../frontend/src/views/ProfileView.vue).

Related: `wa-scroller` with `orientation="vertical"` has internal `height: 100%`, so it must be wrapped in a flex-1 div with `min-height: 0; overflow: hidden` when a sibling shares the same flex parent — otherwise it tries to be 100% of the *whole* parent instead of the leftover space.

## Scroller nesting in a centred content column

When a view scrolls internally *and* holds its content to a centred `max-width` column, the scroller must be the full-width element and the centring must happen **inside** it:

```
<main class="x-view">                    <- flex column, min-height: 0, overflow: hidden, full width
    <wa-scroller orientation="vertical"> <- full width, so its scrollbar rides the viewport edge
        <div class="x-view__scroll-wrap"> <- margin: 0 auto, max-width, width: 100%
```

Nesting them the other way — `max-width` on the host with the scroller inside — puts the scrollbar hard against the content column, where it overlaps the content and steals width from it. The canonical shape is [AnnotationExportView.vue](../../frontend/src/views/AnnotationExportView.vue).

The consequence to plan for is that the host stops centring **all** of its children, not just the scroller. Any non-scrolling sibling — page header, error callout, sticky action bar — needs the same `margin: 0 auto; max-width; width: 100%` treatment, or it stretches to the full viewport. Where several rules have to agree on the column width, name it once as a custom property on the host (`--content-width`) rather than repeating the literal; [UploadView.vue](../../frontend/src/views/UploadView.vue) does this across three rules, and wraps its non-scrolling chrome in a band element that carries the centring. A sibling that fills leftover height with `flex: 1` needs that band to grow too, in the stage where no scroller is present.

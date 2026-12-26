/**
 * What index.html runs before any other script, in a file of its own so that the Content-Security-Policy can refuse
 * inline scripts (epicurrents/settings/production.py). Loaded as a classic script in the head, which blocks parsing, so
 * the viewer library and the application both find it done. Its top-level names are kept out of the global scope.
 *
 * @package    epicurrents-platform
 */
;(function () {
    // Prevent duplicate custom element registration errors when multiple bundles
    // (e.g. the main app and the Epicurrents viewer UMD) both include WebAwesome.
    ;(function () {
        const _define = customElements.define.bind(customElements)
        customElements.define = function (name, constructor, options) {
            if (!customElements.get(name)) {
                _define(name, constructor, options)
            }
        }
    })()

    const setup = Object.assign(
        new Object(null),
        {
            activeModules: [],
            activeViews: ['biosignal', 'media'],
            allowInsecureAuth: true,
            appId: 'app',
            appName: 'Epicurrents',
            assetPath: '/viewer/',
            containerId: 'viewer',
            embedded: false,
            isProduction: true,
            locale: 'en',
            logThreshold: 'WARN',
            modules: {},
            // Same-origin, matching src/App.vue and the public viewer's
            // PUBLIC_VIEWER_MODES setup in epicurrents/settings/common.py. Seeded
            // here as well as in App.vue because a path that reaches the viewer
            // before App.vue's override would otherwise take the interpreter
            // service's own upstream default and fetch the runtime from a third
            // party. The value also selects self-hosted package resolution, so it
            // must name a folder whose pyodide-lock.json the deploy step extended
            // with mne. Kept in step with the other two by hand — the version
            // appears in three files.
            pyodideAssetPath: '/vendor/pyodide/314.0.2/',
            scope: 'local',
            signalCacheMaxSize: 1000,
            usePyodide: false,
            user: null,
            useSAB: true,
        }
    )
    // Create the global Epicurrents object if not available.
    if (typeof window.__EPICURRENTS__ === 'undefined') {
        window.__EPICURRENTS__ = {
            EVENT_BUS: null,
            RUNTIME: null,
            SETUP: setup,
        }
    } else {
        if (typeof window.__EPICURRENTS__.EVENT_BUS === 'undefined') {
            window.__EPICURRENTS__.EVENT_BUS = null
        }
        if (typeof window.__EPICURRENTS__.RUNTIME === 'undefined') {
            window.__EPICURRENTS__.RUNTIME = null
        }
        if (typeof window.__EPICURRENTS__.SETUP === 'undefined') {
            window.__EPICURRENTS__.SETUP = setup
        } else {
            // Merge existing setup with defaults.
            window.__EPICURRENTS__.SETUP = Object.assign(
                new Object(null),
                setup,
                window.__EPICURRENTS__.SETUP
            )
        }
    }
})()

/// <reference types="vite-plugin-pwa/client" />

declare module "vite-plugin-cross-origin-isolation"

interface ImportMetaEnv {
    /**
     * Active project name, mirroring the backend `EPICURRENTS_PROJECT`
     * setting.  Controls which `ViewerPlugin` is bundled into the frontend.
     * Any directory name under `projects/` that ships a `frontend/index.ts`;
     * empty (or unset) selects the base deployment with no project.
     */
    readonly VITE_PROJECT?: string
}

interface ImportMeta {
    readonly env: ImportMetaEnv
}

# Plugins

A **plugin** adds functionality to an Epicurrents deployment without defining
its purpose. Where a [project](../projects) is the single customisation layer
that owns a deployment's landing page and primary UX (`EPICURRENTS_PROJECT=<name>`),
a plugin composes *alongside* whatever project is active — and zero or more may
be enabled at once.

The canonical example is `dicom`: a DICOM upload / WADO / QIDO surface plus an
OHIF viewer. A clinic running a project for ICU EEG may also want
DICOM support for the same patients; the plugin model makes that possible where
the one-project-per-deployment model did not.

## Enabling a plugin

```bash
scripts/enable_plugin.sh dicom
```

This adds `dicom` to `EPICURRENTS_PLUGINS` in `.env`, fetches any plugin-specific submodule in a git checkout (DICOM ships its OHIF viewer source as an `update = none` submodule), and applies the plugin's migrations against PostgreSQL. Restart the stack afterward with the command the script prints. It is spelled for the runtime the host has and names the compose files of the stack, so use it as printed: a plain `docker compose up -d` would recreate a production site in development mode. A host with neither runtime is refused before anything is fetched or edited.

The script drives the compose files `DJANGO_MODE` in `.env` stands for, and says which it chose: the base file when it is `development`, and otherwise the production overlay with the proxy and anchoring overlays the deployment uses. A package's start.sh writes the mode it started the stack in, so a package running locally without a domain is driven as the development stack it is. The same holds for [disable_plugin.sh](../scripts/disable_plugin.sh).

The frontend carries every plugin and loads the ones `EPICURRENTS_PLUGINS` names when it starts, asking the server at `/api/v1/plugins`, so nothing is rebuilt. To enable several plugins, run the script once per plugin, or set the comma-separated list directly and apply the migrations:

```dotenv
EPICURRENTS_PLUGINS=dicom,otherplugin
```

The order sets the plugins' settings precedence and their mount order.

## Disabling a plugin

```bash
scripts/disable_plugin.sh dicom
```

This removes the plugin from the list; the restart stops serving it. It does **not** drop the plugin's database tables — disabling is reversible and a later re-enable expects its data intact.

## On a deployment installed from a package

A distribution package carries every plugin, inactive unless the packager was told to enable it, and the deployment's `EPICURRENTS_PLUGINS` decides which run. The package carries the two scripts above at its root, so they are `./enable_plugin.sh dicom` and `./disable_plugin.sh dicom` there, and they work as in a checkout: the submodule step is skipped, since a package carries the OHIF viewer built. A deployment installed from a package whose start.sh did not yet record the stack's mode, running locally with no `PROXY_DOMAIN`, is refused until `./start.sh` has run once and written `DJANGO_MODE=development` to `.env`; without that record the scripts would drive the local stack through the production overlays. Enable `dicom` with the script rather than by editing `.env`, since the script also generates the `DICOM_UID_KEY` the plugin refuses uploads without. [update.sh](../scripts/update.sh) 9 and later and the Maintenance tab accept a package that carries every plugin the deployment enables, whatever else it carries, and neither writes `EPICURRENTS_PLUGINS`. A package lacking an enabled plugin is refused with the plugin named; disable it first, or build a package that carries it.

On the build checkout, build the frontend and package with `--dist`, which carries every plugin under `plugins/` that git tracks; a directory there with no tracked file is left out, and said to be, unless `--with-plugin` names it. Each `--with-plugin` names a plugin a fresh install enables, and its manifest's `plugins` list:

```bash
cd frontend && npm run build && npm run build:viewer && cd ..
scripts/make-bootstrap-fixture.sh ~/epicurrents-site --dist --with-plugin dicom --with-plugin emg --with-converter converter-emg2edf --tarball --sign-key ~/keys/release.key
```

A deployment that runs a project adds `VITE_PROJECT=NAME` to the build and `--with-project NAME` to the packager, and one with no bundled converter leaves `--with-converter` out.

**A deployment whose update.sh predates 9** holds every package to its exact plugin set, compared with the manifest's `plugins`. The Maintenance tab of a release before the one that carries every plugin does the same. The first such package for that deployment names exactly its enabled plugins with `--with-plugin`, in the deployment's order, and once it is applied the deployment has update.sh 9 and the tab that accepts any subset.

**A package from before plugins were carried** has no `carried_plugins` in its manifest and compiled its plugins into its frontend, so it serves only a deployment enabling exactly its `plugins`. `--adopt-plugins` applies such a package built with another plugin set and writes its list to `EPICURRENTS_PLUGINS` after the snapshot, so `./update.sh --rollback` restores the old list with the old code. For a package that names what it carries, the flag is refused, since `.env` already decides. Do not edit `EPICURRENTS_PLUGINS` before applying a package that changes the list: the snapshot would hold a `.env` enabling a plugin its code lacks, and [update.sh](../scripts/update.sh) refuses a rollback to it.

## What happens at startup

1. **Settings merge.** Each enabled plugin's `settings.py` is merged into Django
   settings between the base `common` settings and the active project's, so
   precedence is `common < plugins < project`. A project always has the
   last word over a plugin it composes with. A plugin or project that assigns a
   setting replaces the value `common` read from `.env` (the list and dict
   settings the loader names, such as `INSTALLED_APPS`, merge instead), so
   `.env` decides it only where the plugin's or project's own settings module
   reads it from the environment.
2. **URL mounting.** Each plugin's `urls.py` mounts at
   `/plugin/<namespace>/api/v1/` and its `public_urls.py` at
   `/plugin/<namespace>/`. The namespace is the plugin's directory name unless
   its config sets `plugin_url_namespace`.
3. **Validation.** Before serving the first request, the platform checks that
   every plugin's declared dependencies are satisfied and that no two plugins
   claim the same URL namespace. A problem raises a clear startup error naming
   the offending plugin and the fix, rather than a 500 later.

Common startup errors and their fixes:

| Message | Cause | Fix |
|---|---|---|
| `plugins/<name>/ does not exist` | `EPICURRENTS_PLUGINS` names a directory that isn't there | Correct the name in `.env` |
| `Plugin 'B' requires 'A', which is neither a loaded core app nor an enabled plugin` | Plugin B depends on plugin A, which is not enabled | Add A to `EPICURRENTS_PLUGINS` |
| `Plugins 'X' and 'Y' both claim the URL namespace '/plugin/z/'` | Two plugins resolve to the same mount segment | Give one an explicit `plugin_url_namespace` |

## Authoring a plugin

Create a directory `plugins/<name>/` with at minimum an `apps.py`:

```python
from epicurrents.plugins import PluginConfig


class MyPluginConfig(PluginConfig):
    default = True  # required — see plugins/README.md
    name = "plugins.myplugin"
    label = "myplugin"
    requires: list[str] = []  # core apps / other plugins this depends on
```

Then add, as needed: `settings.py`, `models.py` + `migrations/`, `urls.py`
(Ninja API; expose `urlpatterns = [path("", api.urls)]`), `public_urls.py`
(plain Django), `signals.py`, `tasks.py`, `management/commands/`. Plugin API
endpoints carry the same platform obligations as core apps: session writes go
through a `_require_auth` helper that calls `enforce_session_csrf`, and every
endpoint annotates its `Activity` row via `log_activity`. The frontend half
lives under `frontend/src/plugins/<name>/` and exports a `ViewerPlugin` (same
contract as a project), registered in `LOADERS` in
[frontend/src/plugins/active.ts](../frontend/src/plugins/active.ts), which
imports it as its own chunk when the server enables the plugin. A plugin with
no frontend half is listed in `KNOWN_PLUGINS` there alone.

See [plugins/README.md](../plugins/README.md) for the in-repo developer contract
and [plugins/dicom/](../plugins/dicom/README.md) as the reference implementation.

## Project vs. plugin — which is it?

The test is: *would the same deployment plausibly want a different one
alongside it?* If yes, it is a plugin; if the thing defines what the deployment
is for, it is a project. A teaching project or a clinical annotation project
owns a deployment's purpose and is a project. `dicom` is an add-on and is a plugin.

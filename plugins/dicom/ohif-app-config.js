/**
 * OHIF runtime configuration for the dicom plugin's standalone viewer.
 *
 * scripts/build_ohif.sh copies this file over the built dist's app-config.js, so the OHIF build itself stays
 * the upstream one and this file is the only place the platform configures it. The viewer is mounted at
 * /plugin/dicom/ohif/, and its routes are /<mode>/<data source>: `viewer` is the longitudinal mode.
 *
 * Two data sources, both same-origin, both carrying the session cookie:
 *
 * - `platform` (the default) is the plugin's DICOMweb surface. Its QIDO-RS search is the study list at the bare
 *   mount, listing the studies the caller may list, and a study opens at /plugin/dicom/ohif/viewer?StudyInstanceUIDs=…
 *   Metadata comes from WADO-RS, pixels from the WADO-URI endpoint (`imageRendering: 'wadouri'`).
 * - `dicomjson` opens one study by hash from the platform's study list:
 *   /plugin/dicom/ohif/viewer/dicomjson?url=<ohif-json endpoint>. It accepts any origin in `?url=` when OHIF has no
 *   authentication of its own, which is the case here; the platform's `connect-src 'self'` is what refuses a link
 *   pointing it elsewhere.
 *
 * The viewer edition's radiology view frames a study's page. Framed, the header's return arrow (which leads to OHIF's
 * own study list) is turned off with the list, and the logo is replaced by a Back button that asks the radiology view
 * to take a step back from the study, to the recording it is attached to or to the dataset, by posting
 * `{ type: 'epicurrents:radiology:return' }` to the parent window at this origin. Standalone, the viewer keeps its
 * list and its logo.
 *
 * OHIF's investigational-use notice is not shown in the frame: the study endpoints serve signed-in users only, and the
 * platform viewer around the frame spares a signed-in user its own disclaimer. Standalone, the notice is shown once
 * and stays hidden for 30 days after it is confirmed, rather than on every new tab, which is OHIF's default.
 *
 * Three changes are made to Cornerstone at runtime, as OHIF's cornerstone extension publishes the core module as
 * `window.cornerstone` (see `onCornerstoneLoaded`): an extra volume rendering preset, a guard against the duplicate
 * segmentation surfaces OHIF 3.13 leaves in a 3D viewport, and a faint shadow in place of a hidden segment's surface.
 * All three rest on that global, which OHIF does not document, so an OHIF upgrade has to be checked against them
 * (plugins/dicom/README.md, Runtime changes to OHIF).
 */
const framed = window.parent !== window;

/**
 * Volume rendering presets added to Cornerstone's own list. OHIF applies a preset by looking its name up in
 * `VIEWPORT_PRESETS`, so one added through the customization service is listed but never applies; the list is also
 * the menu's default, so adding to it does both. `MR-T1-GreyMatter` shows grey matter opaque and white matter faint on
 * a skull-stripped T1: its intensity breakpoints were set on one 3 T T1 TFE protocol and move with the protocol.
 */
const EXTRA_VOLUME_PRESETS = [
  {
    name: 'MR-T1-GreyMatter',
    gradientOpacity: '4 0 1 255 1',
    specularPower: '1',
    scalarOpacity: '16 0 0 220 0 300 0.6 360 0.6 420 0.08 520 0.08 580 0 1300 0',
    specular: '0',
    shade: '1',
    ambient: '0.2',
    colorTransfer: '20 0 0 0 0 300 0.75 0.55 0.5 360 0.8 0.6 0.55 500 0.95 0.95 0.92 1300 1 1 1',
    diffuse: '1',
    interpolation: '1',
  },
];

/** The opacity a hidden segment's surface keeps in a 3D viewport, so that it stays behind as a shadow. */
const HIDDEN_SURFACE_OPACITY = 0.08;

/**
 * Keep a hidden segment's surface in a 3D viewport as a shadow. Cornerstone hides a segment's surface by calling the
 * actor's `setVisibility`; the actor is frozen, as every vtk.js object is, so the viewport is given a proxy that keeps
 * the actor visible and sets its opacity instead. The proxy forwards everything else to the actor; its target is an
 * empty object because a proxy of a frozen object may not answer a property with a value of its own. Returns the
 * actor entry to add, unchanged for any other actor.
 */
const shadowHiddenSurface = (viewport, actorEntry) => {
  const actor = actorEntry?.actor;
  if (
    viewport.type !== 'volume3d' ||
    !String(actorEntry?.representationUID).includes('-Surface-') ||
    typeof actor?.setVisibility !== 'function'
  ) {
    return actorEntry;
  }
  const setVisibility = visible => {
    actor.getProperty().setOpacity(visible ? 1 : HIDDEN_SURFACE_OPACITY);
    return actor.setVisibility(true);
  };
  const shadowed = new Proxy(
    {},
    {
      get: (_, key) => (key === 'setVisibility' ? setVisibility : actor[key]),
      has: (_, key) => key in actor,
    }
  );
  return { ...actorEntry, actor: shadowed };
};

/**
 * Drop segmentation actors that a replaced viewport adds. OHIF replaces a 3D viewport when a segmentation is hydrated
 * into it, and segmentation rendering keeps calling the replaced instance, which shares the live one's renderer but no
 * longer has its actor list. Each of its renders adds a full set of surfaces nothing tracks, so hiding a segment
 * hides only the live copy. An actor carrying a `representationUID`, added by a viewport that is not the live one for
 * its id, is not added; every other actor is.
 */
const guardStaleViewportActors = Viewport => {
  const proto = Viewport?.prototype;
  if (!proto || typeof proto.addActor !== 'function' || proto.addActor.epicurrentsGuarded) {
    return;
  }
  const addActor = proto.addActor;
  const guarded = function (actorEntry) {
    if (actorEntry?.representationUID) {
      const live = this.getRenderingEngine?.()?.getViewport?.(this.id);
      if (live && live !== this) {
        return;
      }
      return addActor.call(this, shadowHiddenSurface(this, actorEntry));
    }
    return addActor.apply(this, arguments);
  };
  guarded.epicurrentsGuarded = true;
  proto.addActor = guarded;
};

/** Apply the runtime changes to the Cornerstone core module OHIF publishes. */
const onCornerstoneLoaded = core => {
  const presets = core?.CONSTANTS?.VIEWPORT_PRESETS;
  if (Array.isArray(presets)) {
    for (const preset of EXTRA_VOLUME_PRESETS) {
      if (!presets.some(p => p.name === preset.name)) {
        presets.push(preset);
      }
    }
  }
  guardStaleViewportActors(core?.Viewport);
};

// OHIF assigns `window.cornerstone` when its cornerstone extension loads, after this file has run.
(() => {
  let core;
  Object.defineProperty(window, 'cornerstone', {
    configurable: true,
    get: () => core,
    set: value => {
      core = value;
      onCornerstoneLoaded(value);
    },
  });
})();

window.config = {
  name: 'epicurrents',
  routerBasename: '/plugin/dicom/ohif',
  extensions: [],
  modes: [],
  customizationService: {},
  showStudyList: !framed,
  whiteLabeling: framed
    ? {
        createLogoComponentFn: React =>
          React.createElement(
            'button',
            {
              type: 'button',
              className: 'text-primary flex items-center gap-1 px-2 text-base hover:opacity-80',
              title: 'Back',
              onClick: event => {
                event.stopPropagation();
                window.parent.postMessage(
                  { type: 'epicurrents:radiology:return' },
                  window.location.origin
                );
              },
            },
            '\u2039 Back'
          ),
      }
    : undefined,
  investigationalUseDialog: framed ? { option: 'never' } : { option: 'configure', days: 30 },
  maxNumberOfWebWorkers: 3,
  // Warns when the page is not cross-origin isolated, which is the visible sign of a missing
  // ENABLE_CROSS_ORIGIN_ISOLATION (see the plugin README).
  showWarningMessageForCrossOrigin: true,
  showCPUFallbackMessage: true,
  showLoadingIndicator: true,
  strictZSpacingForVolumeViewport: true,
  showErrorDetails: 'dev',
  defaultDataSourceName: 'platform',
  dataSources: [
    {
      namespace: '@ohif/extension-default.dataSourcesModule.dicomweb',
      sourceName: 'platform',
      configuration: {
        friendlyName: 'Epicurrents',
        name: 'platform',
        qidoRoot: '/plugin/dicom/api/v1/dicomweb',
        wadoRoot: '/plugin/dicom/api/v1/dicomweb',
        wadoUriRoot: '/plugin/dicom/api/v1/dicom/wado/',
        imageRendering: 'wadouri',
        thumbnailRendering: 'wadouri',
        // The search answers a fixed attribute set and ignores includefield.
        qidoSupportsIncludeField: false,
        enableStudyLazyLoad: true,
        supportsFuzzyMatching: false,
        supportsWildcard: true,
        supportsReject: false,
        supportsStow: false,
        dicomUploadEnabled: false,
        omitQuotationForMultipartRequest: true,
      },
    },
    {
      namespace: '@ohif/extension-default.dataSourcesModule.dicomjson',
      sourceName: 'dicomjson',
      configuration: {
        friendlyName: 'Epicurrents DICOM',
        name: 'json',
      },
    },
  ],
  // OHIF calls this on a failed image request and throws when it is absent, which masks the
  // original failure behind a TypeError in the console.
  httpErrorHandler: error => {
    console.warn('Epicurrents DICOM request failed', error?.status);
  },
};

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
 *   mount, listing the studies the caller may list, and a study opens at /plugin/dicom/ohif/viewer?StudyInstanceUIDs=…,
 *   with `&copy=<hash>` naming the copy where the platform opened it.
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
 * Framed, the viewer also takes three messages from the parent window, honoured from this origin only.
 * `{ type: 'epicurrents:radiology:highlight', contacts: [...] }` marks the segments whose label names one of the
 * contacts, case aside, in every loaded segmentation that has one, or where a segmentation has no segment for a
 * contact, the segment named after its shaft (`LAMY` for `LAMY3`), as a segmentation drawn per shaft labels them: in a
 * 2D viewport they are filled and outlined and the other segments dimmed, in a 3D viewport the other segments' surfaces
 * are hidden to the shadow below. A segmentation with no such segment is left alone.
 * Where the study places contacts (`contact_positions`, plugins/dicom/contacts.py), the contacts named are also marked
 * where they are: a disc where a 2D viewport's plane cuts a contact's sphere, and in a 3D viewport the sphere with a
 * ring drawn over it, which stays visible where the volume rendering hides the sphere. Once the page has loaded, it
 * posts `{ type: 'epicurrents:radiology:contacts', count }` to the parent window when the study places any, and
 * `{ type: 'epicurrents:radiology:show-contacts', shown }` from the parent shows every placed contact, or only the
 * highlighted ones again, so their placement can be checked against the images; a parent that never sends it gets a
 * Show contacts button at the frame's lower left instead. The marks are applied again when OHIF builds its viewports
 * anew, on a change of layout or protocol, and when a segmentation is loaded, so a highlight survives a switch between
 * the 2D and 3D views.
 * `{ type: 'epicurrents:radiology:clear' }` takes the marks back, restoring each style and visibility it changed. The
 * platform viewer posts them while the pointer is over an event of the recording the study is attached to, naming the
 * event's electrodes, so a segmentation whose segments are labelled by contact shows where the event is. The marks are
 * made through OHIF's segmentation service, which its cornerstone extension publishes as `window.services` without
 * documenting it, so an OHIF upgrade checks them as it checks the changes below.
 *
 * OHIF's investigational-use notice is not shown in the frame: the study endpoints serve signed-in users only, and the
 * platform viewer around the frame spares a signed-in user its own disclaimer. Standalone, the notice is shown once
 * and stays hidden for 30 days after it is confirmed, rather than on every new tab, which is OHIF's default.
 *
 * Five changes are made to Cornerstone at runtime, as OHIF's cornerstone extension publishes the core module as
 * `window.cornerstone` (see `onCornerstoneLoaded`): an extra volume rendering preset, a guard against the duplicate
 * segmentation surfaces OHIF 3.13 leaves in a 3D viewport, a faint shadow in place of a hidden segment's surface,
 * framed, a rendering pool of one WebGL context, so the frame leaves the platform viewer's plot its context, and one
 * labelmap-to-surface conversion per segment where a 3D viewport would start one per render. All five rest on that
 * global, which OHIF does not document, so an OHIF upgrade has to be checked against them
 * (plugins/dicom/README.md, Runtime changes to OHIF).
 */
const framed = window.parent !== window;

/**
 * The study the page was opened on, by hash, where its address names one: the platform's own links always do
 * (`GET /dicom/studies/{hash}/viewer/`). DICOMweb asks for a study by UID, which another author's copy may repeat, so
 * every request goes to addresses under this hash, where the UID means this copy. A study opened from OHIF's own list
 * has another UID, which resolves there as it does without a copy.
 */
const openedCopy = /^[0-9a-f]{64}$/.exec(new URLSearchParams(window.location.search).get('copy') ?? '')?.[0] ?? '';
const copyPath = openedCopy ? `/copies/${openedCopy}` : '';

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

/**
 * How many WebGL contexts Cornerstone's rendering pool keeps while framed, where Cornerstone's default is seven. A
 * frame of the application's own origin runs in the platform viewer's renderer process, and Chrome keeps a limited
 * number of live contexts per process, about sixteen, dropping the oldest for every one over and never giving it back.
 * The oldest is the platform viewer's own signal plot, created when its recording opened, so a pool of seven beside
 * Cornerstone's probe contexts, segmentations and thumbnails takes the plot's context as the study opens. One context
 * renders every viewport, as Cornerstone does on a mobile device.
 */
const FRAMED_WEBGL_CONTEXTS = 1;

/**
 * Size Cornerstone's context pool for the frame. The pool reads its size from the configuration once, when the
 * rendering engine first renders a viewport, which is after Cornerstone's initialisation has replaced the
 * configuration, so the size is set at that moment rather than when the module is published.
 */
const limitFramedContextPool = core => {
  const proto = core?.ContextPoolRenderingEngine?.prototype;
  if (!framed || !proto || typeof proto.ensureContextPool !== 'function' || proto.ensureContextPool.epicurrentsSized) {
    return;
  }
  const ensureContextPool = proto.ensureContextPool;
  const sized = function () {
    const configuration = core.getConfiguration?.();
    if (!this.contextPool && configuration?.rendering?.webGlContextCount > FRAMED_WEBGL_CONTEXTS) {
      core.setConfiguration({
        ...configuration,
        rendering: { ...configuration.rendering, webGlContextCount: FRAMED_WEBGL_CONTEXTS },
      });
    }
    return ensureContextPool.apply(this, arguments);
  };
  sized.epicurrentsSized = true;
  proto.ensureContextPool = sized;
};

/** A 32-bit FNV-1a digest of a typed array's bytes, read a word at a time where the array is aligned for it. */
const digestOf = array => {
  const bytes = new Uint8Array(array.buffer, array.byteOffset, array.byteLength);
  const words = array.byteOffset % 4 === 0 ? new Int32Array(array.buffer, array.byteOffset, bytes.length >> 2) : null;
  let hash = 0x811c9dc5;
  const wordCount = words ? words.length : 0;
  for (let i = 0; i < wordCount; i++) {
    hash = Math.imul(hash ^ words[i], 16777619);
  }
  for (let i = wordCount * 4; i < bytes.length; i++) {
    hash = Math.imul(hash ^ bytes[i], 16777619);
  }
  return hash >>> 0;
};

/**
 * Share Cornerstone's labelmap-to-surface conversions. A 3D viewport converts a segmentation on every render that finds
 * it without a surface, and nothing waits for a conversion already running, so a segmentation loaded into a 3D view
 * starts a round per render, each with a full copy of the labelmap for every segment queued for the one worker: 15
 * segments of a 256-cube labelmap held 2.6 GB within a minute. A request for the segment and labelmap of one in flight
 * or done takes its result instead, the copy it was given dropped at once; one per segment and labelmap geometry is
 * kept, replaced when the labelmap changes. An empty segment has no points, which Cornerstone turns into a failure of
 * the whole segmentation and, with no surface stored, into another round; it refuses an empty surface as well, so the
 * segment is given one triangle of no area at the volume's origin, which draws nothing.
 */
const shareSurfaceConversions = core => {
  const manager = core?.getWebWorkerManager?.();
  if (!manager || typeof manager.executeTask !== 'function' || manager.executeTask.epicurrentsShared) {
    return;
  }
  const executeTask = manager.executeTask;
  const conversions = new Map();
  const shared = function (workerName, methodName, args) {
    const converts = workerName === 'polySeg' && methodName === 'convertLabelmapToSurface';
    if (!converts || !ArrayBuffer.isView(args?.scalarData)) {
      return executeTask.apply(this, arguments);
    }
    const { dimensions, direction, origin, scalarData, segmentIndex, spacing } = args;
    const slot = JSON.stringify([segmentIndex, dimensions, spacing, origin, direction]);
    const digest = digestOf(scalarData);
    const known = conversions.get(slot);
    if (known?.digest === digest) {
      return known.result;
    }
    const result = executeTask.apply(this, arguments).then(surface =>
      surface?.points?.length ? surface : { ...surface, points: [...origin, ...origin, ...origin], polys: [3, 0, 1, 2] }
    );
    const entry = { digest, result };
    conversions.set(slot, entry);
    result.catch(() => {
      if (conversions.get(slot) === entry) {
        conversions.delete(slot);
      }
    });
    return result;
  };
  shared.epicurrentsShared = true;
  manager.executeTask = shared;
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
  limitFramedContextPool(core);
  shareSurfaceConversions(core);
  watchViewportChanges(core);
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

/** Types of the messages the parent window posts to mark the segments of named contacts and to take the marks back. */
const HIGHLIGHT_MESSAGE = 'epicurrents:radiology:highlight';
const CLEAR_MESSAGE = 'epicurrents:radiology:clear';
/** Type of the message the parent window posts to show every placed contact, or only the highlighted ones. */
const SHOW_CONTACTS_MESSAGE = 'epicurrents:radiology:show-contacts';
/** Type of the message this page posts to the parent window once it knows how many contacts the study places. */
const CONTACTS_MESSAGE = 'epicurrents:radiology:contacts';

/** The 2D style of a marked segment, and of the other segments of its segmentation. */
const HIGHLIGHTED_STYLE = {
  renderFill: true,
  fillAlpha: 0.9,
  renderOutline: true,
  outlineOpacity: 1,
  outlineWidth: 3,
};
const DIMMED_STYLE = { fillAlpha: 0.1, outlineOpacity: 0.2 };

/** Steps restoring what the marks in place changed, in the order they were made. */
const highlightUndo = [];

/** A segment label or a contact name in the form the two are compared in. */
const comparable = name => String(name ?? '').trim().toLowerCase();

/** The shaft a contact is on, its name without the contact number, or null for a name ending in no number. */
const shaftOf = contact => /^(.*\D)\d+$/.exec(contact)?.[1] ?? null;

/**
 * The indices of the segments of `segments` that mark `contacts`, compared names: for each contact, the segments
 * labelled with its name, and where there are none, those labelled with its shaft.
 */
const markedSegments = (segments, contacts) => {
  const byLabel = new Map();
  for (const { label, segmentIndex } of segments) {
    const key = comparable(label);
    byLabel.set(key, [...(byLabel.get(key) ?? []), segmentIndex]);
  }
  const marked = new Set();
  for (const contact of contacts) {
    for (const index of byLabel.get(contact) ?? byLabel.get(shaftOf(contact)) ?? []) {
      marked.add(index);
    }
  }
  return marked;
};

/** Take back the marks in place, last change first, and the markers of the contacts they named. */
const clearContacts = () => {
  for (const undo of highlightUndo.splice(0).reverse()) {
    try {
      undo();
    } catch (error) {
      console.warn('Epicurrents could not restore a segment', error);
    }
  }
  setHoveredContacts([]);
};

/** Where the positions of the open study's contacts are served, by the UID the page opened it by. */
const CONTACTS_URL = '/plugin/dicom/api/v1/dicom/contacts/';
/** The radius a contact's marker is drawn with when its position gives none, in millimetres. */
const CONTACT_RADIUS_MM = 2.5;
/** The colour of a contact's marker, as Cornerstone's mesh geometry takes it. */
const CONTACT_RGB = [230, 30, 30];
/** The opacity of a marked contact's sphere in a 3D viewport, and of one shown only as one of all the contacts. */
const CONTACT_SPHERE_OPACITY = 0.6;
const CONTACT_SPHERE_OPACITY_QUIET = 0.25;
/** The smallest ring a 3D viewport draws around a contact, in CSS pixels, so a distant one stays findable. */
const CONTACT_RING_MIN_PX = 6;
/** The smallest disc a 2D viewport draws for a contact its plane cuts, in CSS pixels, so a zoomed-out one shows. */
const CONTACT_DISC_MIN_PX = 3;
const SVG_NS = 'http://www.w3.org/2000/svg';

/** The positions of the open study's contacts by compared name, requested once; a failed request is tried again. */
let contactsRequest = null;

/** Whether a contact the server sent has a position of three finite numbers. */
const isPlaced = contact =>
  Array.isArray(contact?.position) && contact.position.length === 3 && contact.position.every(Number.isFinite);

/** The open study's contacts by compared name, for the first study the page's address names. */
const loadContacts = () => {
  if (!contactsRequest) {
    const uid = new URLSearchParams(window.location.search).get('StudyInstanceUIDs')?.split(',')[0];
    if (!uid) {
      return Promise.resolve(new Map());
    }
    const query = new URLSearchParams({ studyUID: uid, ...(openedCopy && { copy_hash: openedCopy }) });
    contactsRequest = fetch(`${CONTACTS_URL}?${query}`, {
      credentials: 'same-origin',
    })
      .then(response => (response.ok ? response.json() : { contacts: [] }))
      .then(body => new Map((body?.contacts ?? []).filter(isPlaced).map(c => [comparable(c.name), c])))
      .catch(error => {
        contactsRequest = null;
        console.warn('Epicurrents could not load the contact positions', error);
        return new Map();
      });
  }
  return contactsRequest;
};

/** The contacts the parent window names, and whether every contact is shown, which together say what is drawn. */
const markerState = { all: false, hovered: new Set() };
/** Steps removing the markers drawn, and the number of the latest drawing, which an older one gives way to. */
const markerUndo = [];
let markerRound = 0;

/**
 * The text of a mesh in OBJ format: a sphere of *radius* millimetres around *centre*, in quadrilaterals between its
 * parallels and triangles at its poles.
 */
const sphereObj = (centre, radius, stacks = 10, slices = 16) => {
  const lines = [`v ${centre[0]} ${centre[1]} ${centre[2] + radius}`];
  for (let i = 1; i < stacks; i++) {
    const polar = (Math.PI * i) / stacks;
    for (let j = 0; j < slices; j++) {
      const azimuth = (2 * Math.PI * j) / slices;
      const x = centre[0] + radius * Math.sin(polar) * Math.cos(azimuth);
      const y = centre[1] + radius * Math.sin(polar) * Math.sin(azimuth);
      lines.push(`v ${x} ${y} ${centre[2] + radius * Math.cos(polar)}`);
    }
  }
  lines.push(`v ${centre[0]} ${centre[1]} ${centre[2] - radius}`);
  const ring = (i, j) => 2 + (i - 1) * slices + (j % slices);
  const south = 2 + (stacks - 1) * slices;
  for (let j = 0; j < slices; j++) {
    lines.push(`f 1 ${ring(1, j)} ${ring(1, j + 1)}`);
    for (let i = 1; i < stacks - 1; i++) {
      lines.push(`f ${ring(i, j)} ${ring(i + 1, j)} ${ring(i + 1, j + 1)} ${ring(i, j + 1)}`);
    }
    lines.push(`f ${ring(stacks - 1, j + 1)} ${ring(stacks - 1, j)} ${south}`);
  }
  return lines.join('\n');
};

/** Each contact's sphere actor by its position and radius, built once. */
const sphereActors = new Map();

/**
 * The actor drawing *contact*'s sphere in a 3D viewport. The bundle publishes no vtk.js constructors, and
 * Cornerstone's in-memory mesh geometry is cached before it is built, so the sphere is loaded through the `mesh:`
 * geometry loader from a blob address of its OBJ text, which is why the page's `connect-src` takes `blob:`.
 */
const sphereActor = (core, contact) => {
  const radius = contact.radius ?? CONTACT_RADIUS_MM;
  const key = JSON.stringify([contact.position, radius]);
  if (!sphereActors.has(key)) {
    const url = URL.createObjectURL(new Blob([sphereObj(contact.position, radius)], { type: 'text/plain' }));
    const id = `mesh:${url}`;
    const actor = core.geometryLoader
      .loadAndCacheGeometry(id, { geometryData: { id, format: 'OBJ', color: CONTACT_RGB } })
      .then(geometry => {
        const created = geometry.data.defaultActor;
        created.getProperty().setAmbient(0.6);
        created.getProperty().setDiffuse(0.6);
        return created;
      })
      .finally(() => URL.revokeObjectURL(url));
    actor.catch(() => sphereActors.delete(key));
    sphereActors.set(key, actor);
  }
  return sphereActors.get(key);
};

const add = (a, b) => a.map((value, i) => value + b[i]);
const scaled = (a, factor) => a.map(value => value * factor);
const dot = (a, b) => a.reduce((sum, value, i) => sum + value * b[i], 0);

/** A circle element of the marker overlay. */
const circle = (centre, radius, { fill = 'none', stroke, width = 1.5 }) => {
  const element = document.createElementNS(SVG_NS, 'circle');
  element.setAttribute('cx', String(centre[0]));
  element.setAttribute('cy', String(centre[1]));
  element.setAttribute('r', String(Math.max(radius, 0)));
  element.setAttribute('fill', fill);
  element.setAttribute('stroke', stroke);
  element.setAttribute('stroke-width', String(width));
  return element;
};

/**
 * The overlay shapes of *contact* in *viewport* as its camera stands. A 2D viewport draws the disc its plane cuts from
 * the contact's sphere and nothing when the plane misses it; a 3D viewport draws a ring around the sphere's outline,
 * which stays visible where the volume rendering hides the sphere. A marked contact is filled, one shown only as one
 * of all the contacts is outlined.
 */
const markerShapes = (viewport, contact, marked) => {
  const camera = viewport.getCamera();
  const radius = contact.radius ?? CONTACT_RADIUS_MM;
  const colour = `rgb(${CONTACT_RGB.join(', ')})`;
  if (viewport.type === 'volume3d') {
    const centre = viewport.worldToCanvas(contact.position);
    const edge = viewport.worldToCanvas(add(contact.position, scaled(camera.viewUp, radius)));
    const pixels = Math.max(Math.hypot(edge[0] - centre[0], edge[1] - centre[1]) + 2, CONTACT_RING_MIN_PX);
    return [circle(centre, pixels, { stroke: colour, width: marked ? 2 : 1 })];
  }
  const distance = dot(add(contact.position, scaled(camera.focalPoint, -1)), camera.viewPlaneNormal);
  if (Math.abs(distance) >= radius) {
    return [];
  }
  const inPlane = add(contact.position, scaled(camera.viewPlaneNormal, -distance));
  const cut = Math.sqrt(radius * radius - distance * distance);
  const centre = viewport.worldToCanvas(inPlane);
  const edge = viewport.worldToCanvas(add(inPlane, scaled(camera.viewUp, cut)));
  const pixels = Math.max(Math.hypot(edge[0] - centre[0], edge[1] - centre[1]), CONTACT_DISC_MIN_PX);
  return [
    circle(centre, pixels, {
      fill: marked ? `rgba(${CONTACT_RGB.join(', ')}, 0.45)` : 'none',
      stroke: colour,
      width: marked ? 2 : 1,
    }),
  ];
};

/** Draw *contacts* over *viewport* in an overlay of its own, redrawn on every render until the markers are removed. */
const drawOverlay = (core, viewport, contacts) => {
  const element = viewport.element;
  if (!element) {
    return;
  }
  const overlay = document.createElementNS(SVG_NS, 'svg');
  overlay.setAttribute('class', 'epicurrents-contact-markers');
  overlay.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;pointer-events:none;z-index:5';
  element.appendChild(overlay);
  const draw = () => {
    try {
      overlay.replaceChildren(...contacts.flatMap(({ contact, marked }) => markerShapes(viewport, contact, marked)));
    } catch (error) {
      overlay.replaceChildren();
    }
  };
  const rendered = core.Enums?.Events?.IMAGE_RENDERED ?? 'CORNERSTONE_IMAGE_RENDERED';
  element.addEventListener(rendered, draw);
  draw();
  markerUndo.push(() => {
    element.removeEventListener(rendered, draw);
    overlay.remove();
  });
};

/** Add the spheres of *contacts* to the 3D *viewport*, unless a newer drawing has started meanwhile. */
const addSpheres = async (core, viewport, contacts, round) => {
  const actors = await Promise.all(contacts.map(({ contact }) => sphereActor(core, contact).catch(() => null)));
  if (round !== markerRound) {
    return;
  }
  const uids = [];
  contacts.forEach(({ contact, marked }, i) => {
    if (!actors[i]) {
      return;
    }
    const uid = `epicurrents-contact:${comparable(contact.name)}`;
    actors[i].getProperty().setOpacity(marked ? CONTACT_SPHERE_OPACITY : CONTACT_SPHERE_OPACITY_QUIET);
    viewport.addActor({ uid, actor: actors[i] });
    uids.push(uid);
  });
  if (!uids.length) {
    return;
  }
  viewport.render();
  markerUndo.push(() => {
    viewport.removeActors(uids);
    viewport.render();
  });
};

/**
 * Remove the markers drawn and draw what the marker state asks for: the hovered contacts, or every contact with the
 * hovered ones filled. A drawing waits for the positions, and gives way to one started after it.
 */
const drawMarkers = async () => {
  markerRound++;
  const round = markerRound;
  for (const undo of markerUndo.splice(0).reverse()) {
    try {
      undo();
    } catch (error) {
      console.warn('Epicurrents could not remove a contact marker', error);
    }
  }
  const core = window.cornerstone;
  if (!core || (!markerState.all && !markerState.hovered.size)) {
    return;
  }
  const positions = await loadContacts();
  if (round !== markerRound) {
    return;
  }
  const contacts = [...positions.entries()]
    .filter(([name]) => markerState.all || markerState.hovered.has(name))
    .map(([name, contact]) => ({ contact, marked: markerState.hovered.has(name) }));
  if (!contacts.length) {
    return;
  }
  const viewports = core.getRenderingEngines?.()?.flatMap(engine => engine.getViewports()) ?? [];
  for (const viewport of viewports) {
    drawOverlay(core, viewport, contacts);
    if (viewport.type === 'volume3d') {
      addSpheres(core, viewport, contacts, round).catch(error =>
        console.warn('Epicurrents could not draw the contact spheres', error)
      );
    }
  }
};

/** Mark the contacts named *names*, compared, in place of those marked before. */
const setHoveredContacts = names => {
  markerState.hovered = new Set(names.map(comparable).filter(Boolean));
  drawMarkers();
};

/** Show every contact the study places, or only the hovered ones again. */
const showAllContacts = shown => {
  markerState.all = shown;
  drawMarkers();
};

/** The contacts the parent window last asked to highlight, applied again when OHIF builds its viewports anew. */
let highlightedContacts = [];
/** How long viewport changes are let settle before the highlight is applied again, in milliseconds. */
const REAPPLY_DELAY_MS = 300;
let reapplyTimer = null;
/** The viewport elements already watched for a volume or image set loaded into them. */
const watchedElements = new WeakSet();

/**
 * Apply the last highlight again once viewport changes settle, or the markers of every contact where only those are
 * shown. A layout or protocol change replaces OHIF's viewports, and with them the segment styles, the overlays and the
 * spheres a highlight made, and loading a segmentation adds representations no highlight has marked yet.
 */
const scheduleReapply = () => {
  if (!highlightedContacts.length && !markerState.all) {
    return;
  }
  clearTimeout(reapplyTimer);
  reapplyTimer = setTimeout(() => {
    reapplyTimer = null;
    try {
      if (highlightedContacts.length) {
        highlightContacts(highlightedContacts);
      } else {
        drawMarkers();
      }
    } catch (error) {
      console.warn('Epicurrents could not mark the contacts again', error);
    }
  }, REAPPLY_DELAY_MS);
};

/**
 * Apply the highlight again whenever Cornerstone enables a viewport element, loads a volume or an image set into one,
 * or a segmentation representation is added. An element announces its own loads, which do not bubble, so each enabled
 * element is watched once; the enabling and the representations are announced on Cornerstone's event target.
 */
const watchViewportChanges = core => {
  const target = core?.eventTarget;
  if (!framed || typeof target?.addEventListener !== 'function' || watchViewportChanges.watching) {
    return;
  }
  watchViewportChanges.watching = true;
  const events = core.Enums?.Events ?? {};
  const loads = [
    events.VOLUME_VIEWPORT_NEW_VOLUME ?? 'CORNERSTONE_VOLUME_VIEWPORT_NEW_VOLUME',
    events.VIEWPORT_NEW_IMAGE_SET ?? 'CORNERSTONE_VIEWPORT_NEW_IMAGE_SET',
  ];
  target.addEventListener(events.ELEMENT_ENABLED ?? 'CORNERSTONE_ELEMENT_ENABLED', event => {
    const element = event?.detail?.element;
    if (element && !watchedElements.has(element)) {
      watchedElements.add(element);
      for (const name of loads) {
        element.addEventListener(name, scheduleReapply);
      }
    }
    scheduleReapply();
  });
  target.addEventListener('CORNERSTONE_TOOLS_SEGMENTATION_REPRESENTATION_ADDED', scheduleReapply);
};

/**
 * Mark the segments whose label names one of `contacts`, or its shaft where a segmentation has no segment for it,
 * after taking back the marks in place, and the positions of the contacts the study places. A surface already hidden
 * is left hidden and not restored to visible, and a segmentation with no matching segment is not touched.
 */
const highlightContacts = contacts => {
  clearContacts();
  setHoveredContacts(contacts);
  const service = window.services?.segmentationService;
  if (!service) {
    return;
  }
  const wanted = new Set(contacts.map(comparable).filter(Boolean));
  for (const segmentation of service.getSegmentations() ?? []) {
    const segments = Object.values(segmentation?.segments ?? {}).filter(Boolean);
    const matched = markedSegments(segments, wanted);
    if (!matched.size) {
      continue;
    }
    const { segmentationId } = segmentation;
    for (const viewportId of service.getViewportIdsWithSegmentation(segmentationId)) {
      const representations = service.getSegmentationRepresentations(viewportId, { segmentationId });
      for (const representation of representations) {
        if (representation.viewportId && representation.viewportId !== viewportId) {
          continue;
        }
        const { type } = representation;
        for (const { segmentIndex } of segments) {
          const marked = matched.has(segmentIndex);
          if (type === 'Surface') {
            if (marked || representation.segments?.[segmentIndex]?.visible === false) {
              continue;
            }
            service.setSegmentVisibility(viewportId, segmentationId, segmentIndex, false, type);
            highlightUndo.push(() =>
              service.setSegmentVisibility(viewportId, segmentationId, segmentIndex, true, type)
            );
            continue;
          }
          const specifier = { type, viewportId, segmentationId, segmentIndex };
          const before = { ...service.getStyle(specifier) };
          service.setStyle(specifier, marked ? HIGHLIGHTED_STYLE : DIMMED_STYLE);
          highlightUndo.push(() => service.setStyle(specifier, before, false));
        }
      }
    }
  }
};

/** Whether the parent window shows the toggle for every contact, so the frame does not show its own. */
let toggleHosted = false;

/**
 * Answer the parent window's highlight, clear and show-contacts messages; any other message or origin is ignored.
 * The sender is not compared with `window.parent`: a frame moved into a Picture-in-Picture window has that window as
 * its parent while the application posting to it is the page that opened it, and a window of this origin could
 * script the frame directly anyway.
 */
const handleParentMessage = event => {
  if (!event.source || event.origin !== window.location.origin) {
    return;
  }
  const { type, contacts, shown } = event.data ?? {};
  try {
    if (type === HIGHLIGHT_MESSAGE && Array.isArray(contacts)) {
      highlightedContacts = contacts.filter(name => typeof name === 'string');
      highlightContacts(highlightedContacts);
    } else if (type === CLEAR_MESSAGE) {
      highlightedContacts = [];
      clearContacts();
    } else if (type === SHOW_CONTACTS_MESSAGE && typeof shown === 'boolean') {
      toggleHosted = true;
      document.querySelector('.epicurrents-contacts-toggle')?.remove();
      showAllContacts(shown);
    }
  } catch (error) {
    console.warn('Epicurrents could not mark the contacts', error);
  }
};

if (framed) {
  window.addEventListener('message', handleParentMessage);
}

/** How long the frame waits for the parent window to offer the contacts toggle before showing its own, in ms. */
const TOGGLE_GRACE_MS = 500;

/**
 * A button at the frame's lower left showing every contact the study places, so that whoever placed them can check
 * them against the images. It floats rather than sitting in the header, where OHIF centres its toolbar over whatever a
 * narrow frame puts beside the Back button, and it is shown only where the parent window does not offer the toggle
 * itself, which it does by answering the contact count with a show-contacts message.
 */
const addContactsToggle = contacts => {
  if (toggleHosted || document.querySelector('.epicurrents-contacts-toggle')) {
    return;
  }
  const button = document.createElement('button');
  button.type = 'button';
  button.className =
    'epicurrents-contacts-toggle text-primary border-primary fixed bottom-2 left-2 z-50 rounded border bg-black ' +
    'px-2 py-1 text-base hover:opacity-80';
  const label = () => {
    button.textContent = markerState.all ? 'Hide contacts' : 'Show contacts';
    button.title = markerState.all
      ? 'Show only the contacts of the hovered event'
      : `Show all ${contacts.size} placed contacts`;
    button.setAttribute('aria-pressed', String(markerState.all));
  };
  button.addEventListener('click', event => {
    event.stopPropagation();
    showAllContacts(!markerState.all);
    label();
  });
  label();
  document.body.appendChild(button);
};

/**
 * Tell the parent window how many contacts the study places, once the page has loaded, so it can offer the toggle and
 * post its highlight again into a page framed anew; then show the frame's own toggle unless the parent answers. The
 * count waits for the page's load event because the parent's frame hears of a load only then, and a frame moved
 * between windows starts listening to its new window at that point.
 */
const announceContacts = () =>
  loadContacts().then(contacts => {
    if (!contacts.size) {
      return;
    }
    window.parent.postMessage({ type: CONTACTS_MESSAGE, count: contacts.size }, window.location.origin);
    setTimeout(() => addContactsToggle(contacts), TOGGLE_GRACE_MS);
  });

if (framed) {
  if (document.readyState === 'complete') {
    announceContacts();
  } else {
    window.addEventListener('load', announceContacts, { once: true });
  }
}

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
        qidoRoot: `/plugin/dicom/api/v1/dicomweb${copyPath}`,
        wadoRoot: `/plugin/dicom/api/v1/dicomweb${copyPath}`,
        wadoUriRoot: `/plugin/dicom/api/v1/dicom${copyPath}/wado/`,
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

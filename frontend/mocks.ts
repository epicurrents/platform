/**
 * In-memory mock API server for Vite dev mode.
 *
 * Active when VITE_BACKEND_URL=mock. See vite.config.ts.
 * State resets to seed data on every full browser navigation so each
 * page reload starts from a known baseline.
 *
 * Covered endpoints:
 *   POST   /api/v1/user/login
 *   GET    /api/v1/user/me/2fa
 *   POST   /api/v1/user/logout
 *   GET    /api/v1/user/me
 *   PATCH  /api/v1/user/me
 *   POST   /api/v1/user/me/change-password
 *
 *   GET    /api/v1/user/admin/roles
 *   GET    /api/v1/user/admin/accounts
 *   POST   /api/v1/user/admin/accounts
 *   GET    /api/v1/user/admin/accounts/{id}
 *   PATCH  /api/v1/user/admin/accounts/{id}
 *   POST   /api/v1/user/admin/accounts/{id}/password
 *   POST   /api/v1/user/admin/accounts/{id}/invite
 *   DELETE /api/v1/user/admin/accounts/{id}/2fa
 *   PUT    /api/v1/user/admin/accounts/{id}/groups
 *   GET    /api/v1/user/admin/groups
 *   POST   /api/v1/user/admin/groups
 *   PATCH  /api/v1/user/admin/groups/{id}
 *   DELETE /api/v1/user/admin/groups/{id}
 *   PUT    /api/v1/user/admin/groups/{id}/members
 *   GET    /api/v1/maintenance/lock
 *   GET    /api/v1/maintenance/status
 *   GET    /api/v1/maintenance/changes
 *   GET    /api/v1/maintenance/operations
 *   GET    /api/v1/maintenance/jobs
 *   POST   /api/v1/maintenance/jobs
 *   GET    /api/v1/maintenance/jobs/{id}
 *   GET    /api/v1/maintenance/jobs/{id}/log
 *   POST   /api/v1/maintenance/jobs/{id}/cancel
 *   POST   /api/v1/maintenance/jobs/{id}/verify
 *   POST   /api/v1/maintenance/jobs/{id}/rollback
 *   POST   /api/v1/maintenance/jobs/{id}/abandon
 *   GET    /api/v1/maintenance/packages
 *   POST   /api/v1/maintenance/packages
 *   DELETE /api/v1/maintenance/packages/{sha256}
 *   GET    /api/v1/maintenance/configuration
 *   POST   /api/v1/maintenance/configuration
 *
 *   GET    /annotations/api/v1/content-types
 *   GET    /annotations/api/v1/vocabularies
 *   GET    /annotations/api/v1/recordings/{hash}/codes/
 *   GET    /annotations/api/v1/recordings/{hash}/annotation-sets/
 *   GET    /plugin/hedscore/api/v1/policy
 *
 *   GET    /recordings/api/v1/
 *   POST   /recordings/api/v1/upload
 *   POST   /recordings/api/v1/channel-check
 *   GET    /recordings/api/v1/channel-maps
 *   GET    /recordings/api/v1/upload-extensions
 *   GET    /recordings/api/v1/status/{hash}
 *   GET    /recordings/api/v1/{hash}
 *   PATCH  /recordings/api/v1/{hash}
 *   DELETE /recordings/api/v1/{hash}
 *
 *   GET    /api/v1/library/collections/
 *   POST   /api/v1/library/collections/
 *   GET    /api/v1/library/collections/{id}/
 *   PATCH  /api/v1/library/collections/{id}/
 *   DELETE /api/v1/library/collections/{id}/
 *   GET    /api/v1/library/collections/{id}/items/
 *   POST   /api/v1/library/collections/{id}/items/
 *   DELETE /api/v1/library/collections/{id}/items/{itemId}/
 *   POST   /api/v1/library/collections/{id}/export/  (flat copy; no folders)
 *
 *   GET    /api/v1/library/datasets/          (same shape as collections)
 *   POST   /api/v1/library/datasets/
 *   GET    /api/v1/library/datasets/{id}/
 *   PATCH  /api/v1/library/datasets/{id}/
 *   DELETE /api/v1/library/datasets/{id}/
 *   GET    /api/v1/library/datasets/{id}/items/
 *   POST   /api/v1/library/datasets/{id}/items/
 *   POST   /api/v1/library/datasets/{id}/items/{itemId}/order  (the manual order; nothing is arranged at the start)
 *   GET    /api/v1/library/datasets/{id}/folders/     (no dataset has folders)
 *   GET    /api/v1/library/datasets/{id}/browse/      (every dataset declares the same three subject fields, one a
 *                                                       number; a gated one answers as to a reader: displayed fields)
 *   GET    /api/v1/library/catalogue/                 (every gated dataset with members, as released)
 *   GET    /api/v1/library/public-datasets/           (always served; the rules of library/public_listing.py)
 *   GET    /api/v1/library/datasets/{id}/public-listing/
 *   PUT    /api/v1/library/datasets/{id}/public-listing/
 *   DELETE /api/v1/library/datasets/{id}/public-listing/
 *   PATCH  /api/v1/library/datasets/{id}/recordings/{hash}/subject/
 *   GET    /api/v1/library/recording-tags/
 *   GET    /api/v1/library/tags/                      (a flat set: no tag has a parent)
 *   POST   /api/v1/library/tags/
 *   POST   /api/v1/library/tags/{id}/items/           (recordings only, by hash)
 *   DELETE /api/v1/library/tags/{id}/items/
 *   POST   /api/v1/library/datasets/{id}/tags/{tagId}/
 *   DELETE /api/v1/library/datasets/{id}/tags/{tagId}/
 *   DELETE /api/v1/library/datasets/{id}/items/{itemId}/
 *   GET    /api/v1/library/datasets/{id}/pool/        (never a pool: no ingest profiles)
 *   GET    /api/v1/library/datasets/{id}/access/
 *   POST   /api/v1/library/datasets/{id}/access/
 *   DELETE /api/v1/library/datasets/{id}/access/{rightId}/
 */

import { randomBytes, randomUUID } from 'node:crypto'
import { existsSync, readFileSync } from 'node:fs'
import type { IncomingMessage, ServerResponse } from 'node:http'

// ─── Internal types ───────────────────────────────────────────────────────────

interface MockUser {
    id: number
    username: string
    email: string
    first_name: string
    last_name: string
    is_staff: boolean
    is_superuser: boolean
    is_2fa_enabled: boolean
    /** Identity provider this account signs in through, or null for a local account. */
    external_provider?: string | null
    /** Names of the affiliations the account belongs to. */
    affiliations?: string[]
}

interface MockRecording {
    _pk: number          // internal auto-increment PK — never sent to client
    hash: string         // 32-char lowercase hex
    original_name: string
    file_extension: string
    file_size: number
    stored_hash: string
    content_hash: string
    status: 'pending' | 'processing' | 'available' | 'ready' | 'failed'
    modality: string
    created_at: string
    deleted_at: string | null
    /** Author-set grantee-visible label; empty means the hash-prefix fallback is used. */
    custom_name?: string
    /** DOI or URL of the published dataset the data was taken from. */
    public_source?: string
    /** Author-only failure detail, set when status is 'failed'. */
    processing_error?: string
    meta: {
        format: string
        duration: number
        data_record_count: number
        data_record_duration: number
        signal_count: number
        discontinuous: boolean
    } | null
}

interface MockItem {
    id: number
    _parent_id: number      // which collection or dataset owns this item
    content_type_id: number
    object_id: string       // recording hash; the mock's own lookup key, never sent to the client
    added_at: string
    object_name: string | null
    object_hash: string | null
    deleted_at?: string | null   // soft-deleted with its collection (recursive trash)
    position?: number | null     // dataset items: the place in the manual order; null or absent means unsorted
}

interface MockAccess {
    id: number
    _parent_id: number      // which collection or dataset owns this right
    access_target_id: number | null
    access_target_group_id: number | null
    public_share_token: string | null
    can_read: boolean
    can_write: boolean
    can_share: boolean
    can_annotate: boolean
    expires_at: string | null
}

interface MockGroup {
    id: number
    name: string
    description: string
    parent_id: number | null
    author_id: number
    created_at: string
    modified_at: string
    deleted_at: string | null
    /** Datasets only. */
    release_gated?: boolean
    /** Datasets only. */
    preload_members?: boolean
    /** Datasets only: the share-token access right the dataset is listed publicly through. */
    public_listing_id?: number | null
}

/**
 * The stored form of a published-source locator, or an error sentence, mirroring recordings/public_source.py: a DOI
 * (bare or under a doi: / doi.org prefix) is stored bare and lower-cased, anything else must be an http(s) URL with a
 * host and no userinfo, query or fragment.
 */
function normalisePublicSource (text: string): { value: string } | { error: string } {
    const value = text.trim()
    if (!value) {
        return { value: '' }
    }
    const doi = /^10\.\d{4,9}\/\S+$/i
    const prefixes = ['doi:', 'https://doi.org/', 'http://doi.org/', 'https://dx.doi.org/', 'http://dx.doi.org/']
    const refusal = { error: 'public_source must be a DOI (10.xxxx/...) or an http(s) URL of the published dataset, or empty to clear.' }
    for (const prefix of prefixes) {
        if (value.toLowerCase().startsWith(prefix)) {
            const candidate = value.slice(prefix.length)
            return doi.test(candidate) ? { value: candidate.toLowerCase() } : refusal
        }
    }
    if (doi.test(value)) {
        return { value: value.toLowerCase() }
    }
    let url: URL
    try {
        url = new URL(value)
    } catch {
        return refusal
    }
    if (!['http:', 'https:'].includes(url.protocol) || !url.host) {
        return refusal
    }
    if (url.username || url.password || url.search || url.hash || value.includes('?') || value.includes('#')) {
        return { error: 'public_source must not carry login details, a query or a fragment.' }
    }
    return { value }
}

/** One row of the administration account roster. */
interface MockAccount extends MockUser {
    is_active: boolean
    date_joined: string
    last_login: string | null
    /** Password is never read back; held only so a set-password call has somewhere to land. Empty for an account created by invitation, which has not chosen one yet. */
    password: string
}

/** An auth group, with the roles it carries and the accounts in it. */
interface MockAuthGroup {
    id: number
    name: string
    roles: Record<string, string | null>
    memberIds: number[]
    /** Access grants targeting this group. Non-zero makes a delete return 409. */
    grantCount: number
    /** An affiliation: grants nothing, carries only the roles scoped to affiliations. */
    affiliation?: boolean
}

interface MockJob {
    job_id: string
    operation: string
    executor: 'celery' | 'host'
    state: string
    reason: string
    step: string
    requested_by: string | null
    approved_by?: string | null
    approved_at?: string | null
    package_sha256: string | null
    args: Record<string, unknown>
    created_at: string
    started_at: string | null
    finished_at: string | null
    verify_deadline: string | null
    verify_requested_at: string | null
    rollback_requested_at: string | null
    installed_version_before: string
    target_version: string
    running_version: string
    snapshot: string
    post_snapshot: string
    migrations_applied?: boolean | null
    output: string
}

/** A snapshot the mock host holds, as the agent's heartbeat would list it. */
interface MockSnapshot {
    name: string
    taken_at: string | null
    version: string | null
    code: boolean
    migrations: 'none' | 'applied' | null
}

interface MockPackage {
    sha256: string
    version: string
    project: string
    plugins: string[]
    platform_compatible: string
    built_at: string | null
    size: number
    key_id: string
    agent_version: number
    uploaded_by: string | null
    uploaded_at: string
    state: 'available' | 'unverified' | 'invalid' | 'applied' | 'pruned'
}

interface MockState {
    /** What the mock host's `.env` holds for the configurable settings, and what the services were started with. */
    envFile: Record<string, string>
    envRunning: Record<string, string>
    jobs: MockJob[]
    packages: MockPackage[]
    snapshots: MockSnapshot[]
    user: MockUser
    accounts: MockAccount[]
    authGroups: MockAuthGroup[]
    recordings: MockRecording[]
    collections: MockGroup[]
    collectionItems: MockItem[]
    datasets: MockGroup[]
    datasetItems: MockItem[]
    datasetAccess: MockAccess[]
    /** Subject values per dataset member, keyed `<dataset id>:<recording hash>`. */
    datasetSubjects: Record<string, Record<string, string | number>>
    /** The tags a caller has created, after the seeded ones. */
    tags: MockTag[]
    /** The tag ids on a recording once a write has changed them, by hash; the rest keep their seeded set. */
    recordingTagIds: Record<string, number[]>
    seq: {
        rec: number
        coll: number
        ds: number
        item: number
        access: number
        account: number
        group: number
    }
}

// ─── Constants ────────────────────────────────────────────────────────────────

const RECORDING_CT_ID = 42

/** The subject schema every mock dataset declares, so the browser's subject columns and the drawer's form show. */
const MOCK_SUBJECT_FIELDS: {
    key: string
    label: string
    type: 'choice' | 'number'
    choices: string[]
    displayed: boolean
}[] = [
    { key: 'age_band', label: 'Age band', type: 'choice', choices: ['0-17', '18-39', '40-64', '65+'], displayed: true },
    {
        key: 'indication',
        label: 'Indication',
        type: 'choice',
        choices: ['Epilepsy', 'Sleep', 'Other'],
        displayed: false,
    },
    { key: 'age_years', label: 'Age (years)', type: 'number', choices: [], displayed: false },
]

/** Tags the mock hands out, a recording carrying a deterministic subset of them. */
interface MockTag {
    id: number
    name: string
    curated: boolean
}

const MOCK_TAGS: MockTag[] = [
    { id: 1, name: 'Teaching', curated: true },
    { id: 2, name: 'Artefacts', curated: true },
    { id: 3, name: 'Interesting', curated: false },
    { id: 4, name: 'Review later', curated: false },
    { id: 5, name: 'Photic', curated: false },
]
const MOCK_USER_ID = 1

/**
 * Role providers this mock deployment pretends its active project registers.
 *
 * The keys, values and labels are deliberately fictional: the platform never
 * knows a real role's meaning, and a real key sitting in a fixture is how one
 * quietly becomes load-bearing. Set this to `[]` to exercise the other
 * deployment shape — the roleless one, where no role UI may render at all,
 * which is the case a dev stack with a project active never shows by eye.
 */
const MOCK_ROLE_PROVIDERS = [
    {
        key: 'demo_widget_tier',
        label: 'Widget tier',
        choices: [['tier_alpha', 'Tier alpha'], ['tier_beta', 'Tier beta']],
    },
    {
        key: 'demo_colour',
        label: 'Demo colour',
        choices: [['puce', 'Puce'], ['chartreuse', 'Chartreuse']],
    },
    {
        key: 'demo_flag',
        label: 'Demo flag',
        choices: [['flagged', 'Flagged']],
        group_kind: 'affiliation',
    },
] as { key: string, label: string, choices: string[][], group_kind?: string }[]

/** Tracks which pending recordings have been polled once (to simulate processing). */
const _pendingFlipped = new Set<string>()

/** Timers driving mock jobs through their states; cleared with the state. */
const _jobTimers = new Set<ReturnType<typeof setTimeout>>()

const IN_FLIGHT_STATES = new Set(['requested', 'accepted', 'running', 'awaiting_verification', 'rolling_back'])

/** The other superuser the mock pretends exists: a restore of the database takes two. */
const MOCK_SECOND_SUPERUSER = 'second.admin'

/** What the mock deployment runs; a package must be newer to be applicable. */
const MOCK_INSTALLED_VERSION = '0.1.1'

/**
 * Accounts the mock pretends were erased after every snapshot, so a database restore asks for them to be
 * acknowledged (409 `erasures_since_snapshot`). Set to 0 to exercise the plain path.
 */
const MOCK_ERASURES_SINCE_SNAPSHOT = 2

/** The code the mock accepts as a second factor, for an account that has one. */
const MOCK_TOTP_CODE = '123456'

/** The package the seed holds; more are uploaded through the API, which accepts any three files. */
const MOCK_PACKAGE_SHA256 = 'f'.repeat(64)

/** The operation registry as the server publishes it, argument schemas included. */
const MOCK_OPERATIONS = [
    {
        key: 'activity.verify_audit_integrity',
        executor: 'celery',
        label: 'Verify audit-trail integrity',
        description: 'Walk every audit chain and recompute derived-state digests; reports any break, gap or mismatch.',
        requires_step_up: false,
        available: true,
        args_schema: {
            properties: {
                derived_window_days: {
                    anyOf: [{ type: 'integer', minimum: 0, maximum: 3650 }, { type: 'null' }],
                    default: null,
                    description: 'Days of derived-state rows to recompute; 0 skips that phase.',
                    title: 'Derived Window Days',
                },
            },
        },
    },
    {
        key: 'recordings.refresh_signal_metadata',
        executor: 'celery',
        label: 'Refresh signal metadata',
        description: 'Re-derive recording and channel metadata from the files on disk for every recording that has drifted.',
        requires_step_up: true,
        available: true,
        args_schema: {
            properties: {
                dry_run: { type: 'boolean', default: false, description: 'Report drifted recordings without writing anything.', title: 'Dry Run' },
            },
        },
    },
    {
        key: 'platform.update',
        executor: 'host',
        label: 'Update the platform',
        description: 'Apply an uploaded, signed package with a verification window and automatic rollback. Needs the host agent.',
        requires_step_up: true,
        available: true,
        args_schema: {
            properties: {
                package_sha256: { type: 'string', pattern: '^[0-9a-f]{64}$', description: 'sha256 of an uploaded package.', title: 'Package' },
                verify_window_minutes: {
                    anyOf: [{ type: 'integer', minimum: 5, maximum: 1440 }, { type: 'null' }],
                    default: null,
                    description: 'Minutes to wait for a confirmation before rolling back.',
                    title: 'Verification window (in minutes)',
                },
            },
            required: ['package_sha256'],
        },
    },
    {
        key: 'platform.backup',
        executor: 'host',
        label: 'Take a snapshot',
        description: 'Snapshot the code, the database and the configuration on the host, without interrupting the platform. The newest three are kept. Needs the host agent.',
        requires_step_up: true,
        available: true,
        args_schema: { properties: {} },
    },
    {
        key: 'platform.rollback',
        executor: 'host',
        label: 'Roll back to a snapshot',
        description: 'Restore a snapshot the host holds: the code, and the database unless it is kept. The platform is suspended while it runs. Needs the host agent.',
        requires_step_up: true,
        available: true,
        args_schema: {
            properties: {
                snapshot: {
                    type: 'string',
                    pattern: '^[A-Za-z0-9][A-Za-z0-9_-]*-[0-9]{8}-[0-9]{6}$',
                    description: 'A snapshot on the host, by the name the agent reports.',
                    title: 'Snapshot',
                },
                restore_database: {
                    type: 'boolean',
                    default: true,
                    description: 'Restore the database from the snapshot as well; everything written since it is lost. Off, the database is kept, which the agent allows only when no migration was applied since the snapshot.',
                    title: 'Restore the database',
                },
            },
            required: ['snapshot'],
        },
    },
    {
        key: 'platform.configure',
        executor: 'host',
        label: 'Change settings',
        description: 'Change settings in the configuration file and restart the services, with a verification window and automatic rollback. Needs the host agent.',
        requires_step_up: true,
        available: true,
        args_schema: {
            properties: {
                keys: { type: 'array', description: 'The settings the change sets or clears.', title: 'Settings' },
                delta_sha256: { type: 'string', description: 'sha256 of the file that carries the values.', title: 'Values digest' },
                verify_window_minutes: {
                    anyOf: [{ type: 'integer', minimum: 5, maximum: 1440 }, { type: 'null' }],
                    default: null,
                    description: 'Minutes to wait for a confirmation before rolling back.',
                    title: 'Verification window (in minutes)',
                },
            },
            required: ['keys', 'delta_sha256'],
        },
    },
    {
        key: 'mail.send_test',
        executor: 'celery',
        label: 'Send a test email',
        description: 'Send a test message to every active superuser, to check that the configured relay accepts and delivers mail.',
        requires_step_up: false,
        available: true,
        args_schema: { properties: {} },
    },
]

/**
 * The configurable settings the mock serves: one of each input the Configuration section renders, one whose running
 * value lags the file, and one the mock agent's list does not carry.
 */
const MOCK_SETTINGS: {
    key: string
    group: string
    label: string
    description: string
    kind: string
    secret?: boolean
    minimum?: number
    maximum?: number
    choices?: string[]
    require?: string[]
    on_agent?: boolean
}[] = [
    {
        key: 'ALLOWED_HOSTS',
        group: 'Access',
        label: 'Allowed host names',
        description: 'Every host name the platform is reached by, comma-separated. A request for any other name is refused. Add a name to the list and keep localhost and 127.0.0.1 in it, since the health checks arrive over loopback.',
        kind: 'hostname_list',
        require: ['localhost', '127.0.0.1'],
    },
    {
        key: 'SESSION_COOKIE_AGE',
        group: 'Access',
        label: 'Session lifetime',
        description: 'Seconds a signed-in session lasts before the user has to sign in again. Production defaults to 43200, twelve hours.',
        kind: 'integer',
        minimum: 300,
        maximum: 2592000,
    },
    {
        key: 'TWO_FACTOR_REQUIRED_FOR_STAFF',
        group: 'Sign-in',
        label: 'Require a second factor of staff',
        description: 'Require a second factor of every staff and superuser account that signs in with a password. An account that has not enrolled is taken through enrolment at its next sign-in, and is not locked out.',
        kind: 'boolean',
    },
    {
        key: 'CELERY_CONCURRENCY',
        group: 'Capacity',
        label: 'Background jobs at once',
        description: 'Background jobs that run at once, 2 by default. Each can hold a whole recording in memory, so raising it raises peak memory as well as throughput.',
        kind: 'integer',
        minimum: 1,
        maximum: 32,
        on_agent: false,
    },
]

/** A setting as `GET /configuration` serves it; no value of a secret is included. */
function settingOut(setting: typeof MOCK_SETTINGS[number]) {
    const secret = setting.secret === true
    const file = _state.envFile[setting.key]
    const running = _state.envRunning[setting.key]
    return {
        key: setting.key,
        group: setting.group,
        label: setting.label,
        description: setting.description,
        kind: setting.kind,
        secret,
        minimum: setting.minimum ?? null,
        maximum: setting.maximum ?? null,
        choices: setting.choices ?? [],
        require: setting.require ?? [],
        on_agent: setting.on_agent ?? true,
        file_set: file !== undefined,
        file_value: secret ? null : file ?? null,
        duplicated: false,
        running_set: running !== undefined,
        running_value: secret ? null : running ?? null,
        differs: secret ? (file !== undefined) !== (running !== undefined) : file !== running,
    }
}

/** The snapshot names the mock agent reports, newest first. */
function snapshotsOut(): MockSnapshot[] {
    return [..._state.snapshots].sort((a, b) => (b.taken_at ?? '').localeCompare(a.taken_at ?? ''))
}

// ─── Session cookie ───────────────────────────────────────────────────────────

const SESSION_COOKIE = 'mock_session'
/**
 * Set-Cookie value that clears the mock session cookie.
 * Exported so vite.config.ts can set it on full-page navigations (which reset state).
 */
export const SESSION_COOKIE_CLEAR = `${SESSION_COOKIE}=; Path=/; Max-Age=0; SameSite=Strict`

function isLoggedIn(req: IncomingMessage): boolean {
    const cookies = req.headers.cookie ?? ''
    return cookies.split(';').some(c => c.trim().startsWith(`${SESSION_COOKIE}=1`))
}

// ─── Seed data ────────────────────────────────────────────────────────────────

function ago(seconds: number): string {
    return new Date(Date.now() - seconds * 1000).toISOString()
}

function buildSeed(): MockState {
    const user: MockUser = {
        id: MOCK_USER_ID,
        username: 'mockuser',
        email: 'mock@epicurrents.dev',
        first_name: 'Mock',
        last_name: 'User',
        // Superuser so the staff- and superuser-gated surfaces (administration,
        // viewer settings, annotation export) are reachable in mock mode at all.
        is_staff: true,
        is_superuser: true,
        is_2fa_enabled: false,
        affiliations: ['Example Clinic'],
    }

    const recordings: MockRecording[] = [
        {
            _pk: 1,
            hash: 'a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6',
            original_name: 'sub-001_ses-baseline_task-rest_eeg.edf',
            custom_name: 'Baseline rest — P001',
            file_extension: '.edf',
            file_size: 12_345_678,
            stored_hash: 'sha256:aabbccddeeff0011',
            content_hash: 'sha256:001122334455aabb',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 7),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 1800, data_record_count: 1800, data_record_duration: 1, signal_count: 64, discontinuous: false },
        },
        {
            _pk: 2,
            hash: 'b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7',
            original_name: 'sub-002_ses-followup_task-rest_eeg.edf',
            file_extension: '.edf',
            file_size: 9_876_543,
            stored_hash: 'sha256:112233445566aabb',
            content_hash: 'sha256:ccddee001122ff33',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 5),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 900, data_record_count: 900, data_record_duration: 1, signal_count: 32, discontinuous: false },
        },
        {
            _pk: 3,
            hash: 'c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8',
            original_name: 'sub-003_emg_forearm_right.edf',
            file_extension: '.edf',
            file_size: 4_200_000,
            stored_hash: 'sha256:556677889900aabb',
            content_hash: 'sha256:aabbcc001122dd33',
            status: 'ready',
            modality: 'emg',
            created_at: ago(3600 * 24 * 3),
            deleted_at: null,
            meta: { format: 'EDF', duration: 300, data_record_count: 300, data_record_duration: 1, signal_count: 8, discontinuous: false },
        },
        {
            _pk: 4,
            hash: 'd4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9',
            original_name: 'sub-004_ictal_ecog.edf',
            file_extension: '.edf',
            file_size: 33_000_000,
            stored_hash: 'sha256:9900aabbccddeeff',
            content_hash: 'sha256:ffee001122334455',
            status: 'ready',
            modality: 'ecog',
            created_at: ago(3600 * 24 * 2),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 7200, data_record_count: 7200, data_record_duration: 1, signal_count: 128, discontinuous: false },
        },
        {
            _pk: 5,
            hash: 'e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0',
            original_name: 'sub-005_sleep_psg.edf',
            file_extension: '.edf',
            file_size: 8_000_000,
            stored_hash: 'sha256:ddee001122ff3344',
            content_hash: 'sha256:cc8899aabbdd1122',
            status: 'pending',
            modality: 'eeg',
            created_at: ago(90),
            deleted_at: null,
            meta: null,
        },
        {
            _pk: 6,
            hash: 'f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1',
            original_name: 'sub-006_ses-baseline_task-p300_eeg.edf',
            file_extension: '.edf',
            file_size: 7_654_321,
            stored_hash: 'sha256:aabb0011ccdd2233',
            content_hash: 'sha256:eeff4455aabb6677',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 14),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 2400, data_record_count: 2400, data_record_duration: 1, signal_count: 64, discontinuous: false },
        },
        {
            _pk: 7,
            hash: 'a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2',
            original_name: 'sub-007_ses-baseline_task-erp_eeg.edf',
            file_extension: '.edf',
            file_size: 5_432_100,
            stored_hash: 'sha256:8899aabbcc001122',
            content_hash: 'sha256:3344eeff00112233',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 12),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 1200, data_record_count: 1200, data_record_duration: 1, signal_count: 32, discontinuous: false },
        },
        {
            _pk: 8,
            hash: 'b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3',
            original_name: 'sub-008_ses-followup_task-erp_eeg.edf',
            file_extension: '.edf',
            file_size: 6_100_000,
            stored_hash: 'sha256:ccddeeff00112233',
            content_hash: 'sha256:44556677aabbccdd',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 11),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 1200, data_record_count: 1200, data_record_duration: 1, signal_count: 32, discontinuous: false },
        },
        {
            _pk: 9,
            hash: 'c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4',
            original_name: 'sub-009_ses-baseline_task-rest_eeg.edf',
            file_extension: '.edf',
            file_size: 11_200_000,
            stored_hash: 'sha256:eeff001122334455',
            content_hash: 'sha256:6677889900aabbcc',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 10),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 1800, data_record_count: 1800, data_record_duration: 1, signal_count: 64, discontinuous: false },
        },
        {
            _pk: 10,
            hash: 'd0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5',
            original_name: 'sub-010_ses-baseline_task-rest_eeg.edf',
            file_extension: '.edf',
            file_size: 10_900_000,
            stored_hash: 'sha256:1122334455667788',
            content_hash: 'sha256:99aabbccddeeff00',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 9),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 1800, data_record_count: 1800, data_record_duration: 1, signal_count: 64, discontinuous: false },
        },
        {
            _pk: 11,
            hash: 'e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6',
            original_name: 'sub-011_ses-followup_task-rest_eeg.edf',
            file_extension: '.edf',
            file_size: 9_300_000,
            stored_hash: 'sha256:aabbccdd00112233',
            content_hash: 'sha256:4455667788990011',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 8),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 900, data_record_count: 900, data_record_duration: 1, signal_count: 32, discontinuous: false },
        },
        {
            _pk: 12,
            hash: 'f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7',
            original_name: 'sub-012_ses-followup_task-rest_eeg.edf',
            file_extension: '.edf',
            file_size: 8_750_000,
            stored_hash: 'sha256:22334455aabbccdd',
            content_hash: 'sha256:eeff0011aabb2233',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 6),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 900, data_record_count: 900, data_record_duration: 1, signal_count: 32, discontinuous: false },
        },
        {
            _pk: 13,
            hash: 'a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8',
            original_name: 'sub-013_ses-baseline_task-n-back_eeg.edf',
            file_extension: '.edf',
            file_size: 14_500_000,
            stored_hash: 'sha256:6677889900aabbcc',
            content_hash: 'sha256:ddeeff0011223344',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 4),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 3600, data_record_count: 3600, data_record_duration: 1, signal_count: 64, discontinuous: false },
        },
        {
            _pk: 14,
            hash: 'b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9',
            original_name: 'sub-014_ses-followup_task-n-back_eeg.edf',
            file_extension: '.edf',
            file_size: 13_800_000,
            stored_hash: 'sha256:aabbccddeeff0011',
            content_hash: 'sha256:22334455667788aa',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 4),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 3600, data_record_count: 3600, data_record_duration: 1, signal_count: 64, discontinuous: false },
        },
        {
            _pk: 15,
            hash: 'c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0',
            original_name: 'sub-015_ses-baseline_task-ssvep_eeg.edf',
            file_extension: '.edf',
            file_size: 4_800_000,
            stored_hash: 'sha256:bbc0d1e2f3a4b5c6',
            content_hash: 'sha256:d7e8f9a0b1c2d3e4',
            status: 'ready',
            modality: 'eeg',
            created_at: ago(3600 * 24 * 3),
            deleted_at: null,
            meta: { format: 'EDF+', duration: 600, data_record_count: 600, data_record_duration: 1, signal_count: 32, discontinuous: false },
        },
        {
            _pk: 16,
            hash: 'd6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1',
            original_name: 'sub-016_corrupt_headers_eeg.edf',
            file_extension: '.edf',
            file_size: 2_100_000,
            stored_hash: 'sha256:ccd1e2f3a4b5c6d7',
            content_hash: 'sha256:e8f9a0b1c2d3e4f5',
            status: 'failed',
            modality: '',
            created_at: ago(3600 * 6),
            deleted_at: null,
            processing_error: 'Unsupported EDF header: data-record count field is not a valid integer.',
            meta: null,
        },
    ]

    const collections: MockGroup[] = [
        {
            id: 1,
            name: 'Sleep Studies',
            description: 'Overnight PSG and sleep-staged recordings',
            parent_id: null,
            author_id: MOCK_USER_ID,
            created_at: ago(3600 * 24 * 10),
            modified_at: ago(3600 * 24 * 5),
            deleted_at: null,
        },
        {
            id: 2,
            name: 'Epilepsy Cases',
            description: 'Ictal and inter-ictal recordings from epilepsy monitoring unit',
            parent_id: null,
            author_id: MOCK_USER_ID,
            created_at: ago(3600 * 24 * 8),
            modified_at: ago(3600 * 24 * 2),
            deleted_at: null,
        },
    ]

    const collectionItems: MockItem[] = [
        { id: 1, _parent_id: 1, content_type_id: RECORDING_CT_ID, object_id: recordings[0].hash, added_at: ago(3600 * 24 * 5), object_name: recordings[0].original_name, object_hash: recordings[0].hash },
        { id: 2, _parent_id: 1, content_type_id: RECORDING_CT_ID, object_id: recordings[1].hash, added_at: ago(3600 * 24 * 4), object_name: recordings[1].original_name, object_hash: recordings[1].hash },
        { id: 3, _parent_id: 2, content_type_id: RECORDING_CT_ID, object_id: recordings[3].hash, added_at: ago(3600 * 24 * 2), object_name: recordings[3].original_name, object_hash: recordings[3].hash },
    ]

    const datasets: MockGroup[] = [
        {
            id: 1,
            name: 'Public EEG Dataset',
            description: 'Openly shareable resting-state EEG recordings for the consortium',
            parent_id: null,
            author_id: MOCK_USER_ID,
            created_at: ago(3600 * 24 * 6),
            modified_at: ago(3600 * 24 * 6),
            deleted_at: null,
        },
        {
            id: 2,
            name: 'Research Cohort A',
            description: 'Longitudinal motor cortex recordings — internal use only',
            parent_id: null,
            author_id: MOCK_USER_ID,
            created_at: ago(3600 * 24 * 4),
            modified_at: ago(3600 * 24 * 4),
            deleted_at: null,
        },
    ]

    const datasetItems: MockItem[] = [
        { id: 1, _parent_id: 1, content_type_id: RECORDING_CT_ID, object_id: recordings[0].hash, added_at: ago(3600 * 24 * 6), object_name: recordings[0].original_name, object_hash: recordings[0].hash },
        { id: 2, _parent_id: 1, content_type_id: RECORDING_CT_ID, object_id: recordings[1].hash, added_at: ago(3600 * 24 * 6), object_name: recordings[1].original_name, object_hash: recordings[1].hash },
        { id: 3, _parent_id: 2, content_type_id: RECORDING_CT_ID, object_id: recordings[2].hash, added_at: ago(3600 * 24 * 4), object_name: recordings[2].original_name, object_hash: recordings[2].hash },
    ]

    const datasetAccess: MockAccess[] = [
        { id: 1, _parent_id: 1, access_target_id: null, access_target_group_id: null, public_share_token: 'xyz-public-eeg-dataset', can_read: true, can_write: false, can_share: false, can_annotate: false, expires_at: null },
    ]

    const accounts: MockAccount[] = [
        {
            ...user,
            is_active: true,
            date_joined: ago(3600 * 24 * 400),
            last_login: ago(3600),
            password: 'mock',
        },
        {
            id: 2,
            username: 'rkeller',
            email: 'r.keller@epicurrents.dev',
            first_name: 'Robin',
            last_name: 'Keller',
            is_staff: true,
            is_superuser: false,
            is_2fa_enabled: true,
            is_active: true,
            date_joined: ago(3600 * 24 * 200),
            last_login: ago(3600 * 24 * 2),
            password: 'mock',
        },
        {
            id: 3,
            username: 'jmoreau',
            email: 'j.moreau@epicurrents.dev',
            first_name: 'Jules',
            last_name: 'Moreau',
            is_staff: false,
            is_superuser: false,
            is_2fa_enabled: false,
            is_active: true,
            date_joined: ago(3600 * 24 * 30),
            last_login: null,
            password: 'mock',
        },
        {
            // Invited and has not chosen a password yet, so the account page
            // shows the pending state and the resend control.
            id: 4,
            username: 'a.okonkwo',
            email: 'a.okonkwo@epicurrents.dev',
            first_name: 'Ada',
            last_name: 'Okonkwo',
            is_staff: false,
            is_superuser: false,
            is_2fa_enabled: false,
            is_active: true,
            date_joined: ago(3600 * 6),
            last_login: null,
            password: '',
        },
        {
            // Signs in through the identity provider, so every password control
            // is hidden rather than left to be refused.
            id: 5,
            username: 'l.bergstrom',
            email: 'l.bergstrom@epicurrents.dev',
            first_name: 'Liv',
            last_name: 'Bergström',
            is_staff: false,
            is_superuser: false,
            is_2fa_enabled: false,
            is_active: true,
            date_joined: ago(3600 * 24 * 60),
            last_login: ago(3600 * 5),
            password: '',
            external_provider: 'Microsoft',
        },
        {
            // Deactivated and unnamed, so the roster shows both the inactive
            // marker and the username fallback for a row with no display name.
            id: 6,
            username: 'former.account',
            email: 'former@epicurrents.dev',
            first_name: '',
            last_name: '',
            is_staff: false,
            is_superuser: false,
            is_2fa_enabled: false,
            is_active: false,
            date_joined: ago(3600 * 24 * 900),
            last_login: ago(3600 * 24 * 500),
            password: 'mock',
        },
    ]

    const authGroups: MockAuthGroup[] = [
        {
            id: 1,
            name: 'Reviewers',
            roles: { demo_widget_tier: 'tier_alpha', demo_colour: null, demo_flag: null },
            memberIds: [1, 2],
            // Non-zero, so deleting this group is refused the way the real API refuses it.
            grantCount: 2,
        },
        {
            id: 2,
            name: 'Trainees',
            roles: { demo_widget_tier: null, demo_colour: 'chartreuse', demo_flag: null },
            memberIds: [3],
            grantCount: 0,
        },
        {
            id: 3,
            name: 'Example Clinic',
            roles: { demo_widget_tier: null, demo_colour: null, demo_flag: 'flagged' },
            memberIds: [1],
            grantCount: 0,
            affiliation: true,
        },
    ]

    return {
        user,
        accounts,
        authGroups,
        recordings,
        collections,
        collectionItems,
        datasets,
        datasetItems,
        datasetAccess,
        // A deterministic age per seeded member, so the number field's column, sort and range filter have values.
        datasetSubjects: Object.fromEntries(datasetItems.map(item => [
            `${item._parent_id}:${item.object_id}`,
            { age_years: Number(((parseInt(item.object_id.slice(0, 4), 16) % 1600) / 100).toFixed(2)) },
        ])),
        tags: MOCK_TAGS.map(tag => ({ ...tag })),
        recordingTagIds: {},
        seq: { rec: 17, coll: 3, ds: 3, item: 4, access: 2, account: 7, group: 3 },
        // The session lifetime in the file was edited from a shell and no restart followed, so the two sides differ.
        // The relay is a shell-only setting; the test mail names the running one.
        envFile: {
            ALLOWED_HOSTS: 'demo.example.org,localhost,127.0.0.1',
            SESSION_COOKIE_AGE: '28800',
        },
        envRunning: {
            ALLOWED_HOSTS: 'demo.example.org,localhost,127.0.0.1',
            SESSION_COOKIE_AGE: '43200',
            EMAIL_HOST: 'relay.example.org',
        },
        snapshots: [
            {
                name: 'pre-update-20260917-101500',
                taken_at: '2026-09-17T10:15:00Z',
                version: '0.1.0',
                code: true,
                migrations: 'applied',
            },
            {
                name: 'backup-20260910-080000',
                taken_at: '2026-09-10T08:00:00Z',
                version: '0.1.0',
                code: true,
                migrations: null,
            },
        ],
        packages: [
            {
                sha256: MOCK_PACKAGE_SHA256,
                version: '0.1.2',
                project: '',
                plugins: [],
                platform_compatible: '>=0.1,<0.2',
                built_at: ago(3600 * 24 * 4),
                size: 48_300_000,
                key_id: '0123456789abcdef',
                agent_version: 1,
                uploaded_by: user.username,
                uploaded_at: ago(3600 * 24 * 3 + 600),
                state: 'available',
            },
            {
                sha256: 'e'.repeat(64),
                version: '0.1.4',
                project: '',
                plugins: [],
                platform_compatible: '>=0.1,<0.2',
                built_at: ago(3600 * 24 * 2),
                size: 48_100_000,
                key_id: '0123456789abcdef',
                agent_version: 1,
                uploaded_by: user.username,
                uploaded_at: ago(3600 * 24 * 2 + 600),
                // The archive did not hash to what its manifest says: listed, never applicable.
                state: 'invalid',
            },
        ],
        jobs: [
            {
                job_id: '3f2c1a2e-9d4b-4c6e-8a1f-0b7d5e6c9a10',
                operation: 'activity.verify_audit_integrity',
                executor: 'celery',
                state: 'succeeded',
                reason: '',
                step: '',
                requested_by: user.username,
                package_sha256: null,
                args: {},
                created_at: ago(3600 * 26),
                started_at: ago(3600 * 26 - 2),
                finished_at: ago(3600 * 26 - 9),
                verify_deadline: null,
                verify_requested_at: null,
                rollback_requested_at: null,
                installed_version_before: '',
                target_version: '',
                running_version: '',
                snapshot: '',
                post_snapshot: '',
                output: '{\n  "chain_breaks": 0,\n  "chain_gaps": [],\n  "chains_checked": 12\n}\nAudit trail verified: no anomalies.\n',
            },
            {
                job_id: '8b6d2c4a-1e3f-4a5b-9c7d-2e1f0a9b8c7d',
                operation: 'platform.update',
                executor: 'host',
                state: 'rolled_back',
                reason: 'deadline',
                step: 'health',
                requested_by: user.username,
                package_sha256: MOCK_PACKAGE_SHA256,
                args: { package_sha256: MOCK_PACKAGE_SHA256 },
                created_at: ago(3600 * 24 * 3),
                started_at: ago(3600 * 24 * 3 - 30),
                finished_at: ago(3600 * 24 * 3 - 2400),
                verify_deadline: ago(3600 * 24 * 3 - 2100),
                verify_requested_at: null,
                rollback_requested_at: null,
                installed_version_before: '0.1.1',
                target_version: '0.1.2',
                running_version: '0.1.1',
                snapshot: 'pre-update-20260917-101500',
                post_snapshot: 'post-update-20260917-104500',
                output: '',
            },
            {
                // Another superuser's request, for the signed-in one to approve or cancel.
                job_id: 'c4e7a1b2-5d6f-4e8a-9b0c-1d2e3f4a5b6c',
                operation: 'platform.rollback',
                executor: 'host',
                state: 'awaiting_approval',
                reason: '',
                step: '',
                requested_by: MOCK_SECOND_SUPERUSER,
                package_sha256: null,
                args: { snapshot: 'pre-update-20260917-101500', restore_database: true },
                created_at: ago(3600),
                started_at: null,
                finished_at: null,
                verify_deadline: null,
                verify_requested_at: null,
                rollback_requested_at: null,
                installed_version_before: '',
                target_version: MOCK_INSTALLED_VERSION,
                running_version: '',
                snapshot: '',
                post_snapshot: '',
                output: '',
            },
        ],
    }
}

let _state: MockState

export function resetState(): void {
    _state = buildSeed()
    _pendingFlipped.clear()
    for (const timer of _jobTimers) clearTimeout(timer)
    _jobTimers.clear()
}

// Initialize on module load so the first request is always ready.
resetState()

/** How long after a host job ends a page load still keeps the state; the store reloads as the lock lifts. */
const RELOAD_GRACE_MS = 60_000

/**
 * Whether a page load keeps the state instead of resetting it: while a host job is in flight, and briefly after one
 * ends. The maintenance store reloads the page when an update or rollback moves past its code change, and against a
 * real deployment the session and the job survive that reload; a reset here would sign the reader out mid-update.
 */
export function keepsStateOnReload(): boolean {
    const now = Date.now()
    return _state.jobs.some(job => job.executor === 'host' && (
        IN_FLIGHT_STATES.has(job.state) ||
        (job.finished_at !== null && now - Date.parse(job.finished_at) < RELOAD_GRACE_MS)
    ))
}

// ─── HTTP helpers ─────────────────────────────────────────────────────────────

function readBody(req: IncomingMessage): Promise<Record<string, unknown>> {
    return new Promise((resolve, reject) => {
        const chunks: Buffer[] = []
        req.on('data', (chunk: Buffer) => chunks.push(chunk))
        req.on('end', () => {
            const raw = Buffer.concat(chunks).toString('utf-8')
            try { resolve(raw ? (JSON.parse(raw) as Record<string, unknown>) : {}) }
            catch { resolve({}) }
        })
        req.on('error', reject)
    })
}

function readRaw(req: IncomingMessage): Promise<Buffer> {
    return new Promise((resolve, reject) => {
        const chunks: Buffer[] = []
        req.on('data', (chunk: Buffer) => chunks.push(chunk))
        req.on('end', () => resolve(Buffer.concat(chunks)))
        req.on('error', reject)
    })
}

/**
 * The `manifest` part of a multipart package upload, parsed, or `null`. Enough
 * of a parser for the mock: the part's headers end at the first blank line and
 * its body at the next boundary. Nothing else in the body is read.
 */
function manifestFromUpload(raw: Buffer, contentType: string): Record<string, unknown> | null {
    const boundary = /boundary=("?)([^";]+)\1/.exec(contentType)?.[2]
    if (!boundary) return null
    const text = raw.toString('latin1')
    for (const part of text.split(`--${boundary}`)) {
        if (!/name="manifest"/.test(part)) continue
        const start = part.indexOf('\r\n\r\n')
        if (start < 0) continue
        const body = part.slice(start + 4).replace(/\r\n$/, '')
        try { return JSON.parse(Buffer.from(body, 'latin1').toString('utf-8')) as Record<string, unknown> }
        catch { return null }
    }
    return null
}

/** Compare dotted versions numerically, so 0.1.10 is newer than 0.1.9. */
function compareVersions(a: string, b: string): number {
    const left = a.split('.').map(Number)
    const right = b.split('.').map(Number)
    for (let i = 0; i < Math.max(left.length, right.length); i += 1) {
        const diff = (left[i] ?? 0) - (right[i] ?? 0)
        if (diff !== 0) return diff
    }
    return 0
}

/** A package as the API returns it; `applicable` is derived, as on the server. */
function packageOut(pkg: MockPackage) {
    return { ...pkg, applicable: pkg.state === 'available' && compareVersions(pkg.version, MOCK_INSTALLED_VERSION) > 0 }
}

/**
 * The mock user's step-up method, as `user/stepup.py` derives it: the password for an account with one of its own,
 * the code as well when a factor is enrolled, and the code alone for an externally authenticated account.
 */
function stepUpMethod(): 'password' | 'password+totp' | 'totp' | null {
    const hasPassword = !_state.user.external_provider
    const hasFactor = _state.user.is_2fa_enabled
    if (hasPassword && hasFactor) return 'password+totp'
    if (hasPassword) return 'password'
    if (hasFactor) return 'totp'
    return null
}

/**
 * Check step-up credentials the way `confirm_step_up` does: the password is `password`, the code `123456`.
 * Answers the refusal and returns true when the credentials do not hold.
 */
function refuseStepUp(res: ServerResponse, body: Record<string, unknown>): boolean {
    const method = stepUpMethod()
    if (method === null) {
        send(res, 409, {
            detail: 'This account signs in through an external provider and has no second factor; it cannot confirm.',
        })
        return true
    }
    const passwordOk = !method.includes('password') || body.password === 'password'
    const codeNeeded = method.includes('totp')
    const codeOk = !codeNeeded || String(body.totp_code ?? '').trim() === MOCK_TOTP_CODE
    if (passwordOk && codeOk) return false
    send(res, 400, { detail: 'Confirmation failed.' })
    return true
}

interface MockLock {
    phase: 'updating' | 'verifying' | 'rolling_back'
    since: string | null
    expected_until: string | null
    message: string
    job_id: string
}

/** The maintenance flag the mock host would have raised, derived from the job in flight. */
function currentLock(): MockLock | null {
    // A configuration change never touches the database, so the host raises no flag for it.
    const job = _state.jobs.find(j => IN_FLIGHT_STATES.has(j.state) && j.operation !== 'platform.configure')
    if (!job) return null
    if (job.state === 'awaiting_verification') {
        return {
            phase: 'verifying',
            since: job.started_at,
            expected_until: job.verify_deadline,
            message: 'The platform was updated and waits for confirmation.',
            job_id: job.job_id,
        }
    }
    if (job.state === 'rolling_back' || (job.operation === 'platform.rollback' && job.state === 'running')) {
        return {
            phase: 'rolling_back',
            since: job.started_at,
            expected_until: null,
            message: 'The platform is being rolled back.',
            job_id: job.job_id,
        }
    }
    if (job.operation === 'platform.update' && job.state === 'running' && job.step !== 'snapshot') {
        return {
            phase: 'updating',
            since: job.started_at,
            expected_until: new Date(Date.now() + 5 * 60_000).toISOString(),
            message: 'The platform is being updated.',
            job_id: job.job_id,
        }
    }
    return null
}

/** Paths the lock never refuses, as `_LOCK_EXEMPT_PATHS` on the server. */
const LOCK_EXEMPT_PATHS = new Set(['/api/v1/maintenance/lock', '/api/v1/health', '/api/v1/health/'])

/**
 * The lock's policy, as `maintenance_verdict`: while `verifying` a superuser is exempt and everyone else
 * can only sign in and out; otherwise only a superuser's safe requests pass.
 */
function lockRefuses(lock: MockLock, method: string, path: string, loggedIn: boolean): boolean {
    if (LOCK_EXEMPT_PATHS.has(path)) return false
    const safe = method === 'GET' || method === 'HEAD' || method === 'OPTIONS'
    const superuser = loggedIn && _state.user.is_superuser
    if (lock.phase === 'verifying') {
        if (superuser || path.startsWith('/api/v1/user/login') || path.startsWith('/api/v1/user/logout')) return false
        const read = path.startsWith('/api/v1/maintenance/')
            || ['/api/v1/user/me', '/api/v1/user/auth-config'].includes(path)
        return !(safe && read)
    }
    return !(superuser && safe)
}

/** The 503 the lock middleware answers with, `Retry-After` included. */
function maintenanceRefusal(res: ServerResponse, lock: MockLock): true {
    const body = JSON.stringify({
        detail: 'maintenance',
        phase: lock.phase,
        since: lock.since,
        expected_until: lock.expected_until,
        message: lock.message,
    })
    res.writeHead(503, {
        'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(body),
        'Retry-After': '30',
        'Cache-Control': 'no-store',
    })
    res.end(body)
    return true
}

/** The recordings among a dataset's members. */
function mockDatasetRecordings(dsId: number): MockRecording[] {
    return _state.datasetItems
        .filter(i => i._parent_id === dsId && i.content_type_id === RECORDING_CT_ID)
        .map(i => findRecording(i.object_id))
        .filter((r): r is MockRecording => !!r)
}

/** Why a dataset cannot be listed through an access right, mirroring library/public_listing.py. */
function mockListingProblems(ds: MockGroup, rightId: number | null) {
    const problems: { code: string, detail: string, count: number | null }[] = []
    if (ds.release_gated) {
        problems.push({ code: 'release_gated', detail: 'A release-gated dataset cannot be shared by link.', count: null })
    }
    const right = _state.datasetAccess.find(a => a.id === rightId && a._parent_id === ds.id)
    if (rightId !== null && !right?.public_share_token) {
        problems.push({ code: 'not_share_token', detail: 'Only a share token of this dataset can be listed.', count: null })
    }
    const others = _state.datasetItems.filter(i => i._parent_id === ds.id && i.content_type_id !== RECORDING_CT_ID)
    if (others.length) {
        problems.push({
            code: 'other_members',
            detail: 'Only recordings can be listed; the dataset holds other members.',
            count: others.length,
        })
    }
    const recordings = mockDatasetRecordings(ds.id)
    if (!recordings.length) {
        problems.push({ code: 'no_recordings', detail: 'The dataset holds no recordings.', count: null })
    }
    const unsourced = recordings.filter(r => !r.public_source).length
    if (unsourced) {
        problems.push({
            code: 'unsourced_recordings',
            detail: 'Every recording must name the published dataset it was taken from.',
            count: unsourced,
        })
    }
    return problems
}

/** A dataset's public listing as its author sees it. */
function mockListingOut(ds: MockGroup) {
    const rightId = ds.public_listing_id ?? null
    const problems = mockListingProblems(ds, rightId)
    return { enabled: true, access_right_id: rightId, listed: rightId !== null && !problems.length, problems }
}

function send(res: ServerResponse, status: number, data: unknown): true {
    const body = JSON.stringify(data)
    res.writeHead(status, {
        'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(body),
    })
    res.end(body)
    return true
}

function noContent(res: ServerResponse): true {
    res.writeHead(204)
    res.end()
    return true
}

function notFound(res: ServerResponse): true {
    return send(res, 404, { detail: 'Not found.' })
}

function conflict(res: ServerResponse, detail: string): true {
    return send(res, 409, { detail })
}

// ─── Serialisation helpers ────────────────────────────────────────────────────

/** Groups an account belongs to, as the reference shape the account payload carries. */
function groupsOf(accountId: number) {
    return _state.authGroups
        .filter(group => group.memberIds.includes(accountId))
        .map(group => ({ id: group.id, name: group.name }))
}

/**
 * One account as `AccountOut`, with roles gathered across every group it is in.
 *
 * The value is a list per key because a user inherits a role from each group
 * carrying it, and several groups may carry the same one — the group form is
 * single-select, the account display is not.
 */
function accountOut(account: MockAccount) {
    const roles: Record<string, string[]> = {}
    for (const group of _state.authGroups) {
        if (!group.memberIds.includes(account.id)) continue
        for (const [key, value] of Object.entries(group.roles)) {
            if (value === null) continue
            roles[key] = [...new Set([...(roles[key] ?? []), value])]
        }
    }
    return {
        id: account.id,
        username: account.username,
        email: account.email,
        first_name: account.first_name,
        last_name: account.last_name,
        is_active: account.is_active,
        is_staff: account.is_staff,
        is_superuser: account.is_superuser,
        is_2fa_enabled: account.is_2fa_enabled,
        date_joined: account.date_joined,
        last_login: account.last_login,
        groups: groupsOf(account.id),
        roles,
        external_provider: account.external_provider ?? null,
        is_invite_pending: !account.external_provider && !account.password,
    }
}

/** One group as `GroupDetailOut`, with the two counts that decide deletability. */
function groupOut(group: MockAuthGroup) {
    return {
        id: group.id,
        name: group.name,
        member_count: group.memberIds.length,
        grant_count: group.grantCount,
        roles: { ...group.roles },
        dedicated_to: group.affiliation ? { kind: 'affiliation', object_hash: '', name: group.name } : null,
    }
}

/** The API's refusal of a request that manages a superuser account (manage.py superuser does that). */
const SUPERUSER_SHELL_ONLY =
    'Superuser accounts are managed from a shell on the host: manage.sh superuser --help. '
    + 'No request makes or unmakes a superuser, or changes another superuser\'s account.'

/**
 * The refusal message when a change would leave no active superuser, or `null`
 * when it would not. Mirrors the server guard, which is the only thing standing
 * between an operator and locking everyone out of account administration.
 */
function lastSuperuserRefusal(account: MockAccount, nextActive: boolean, nextSuperuser: boolean): string | null {
    if (!account.is_superuser || !account.is_active) return null
    if (nextActive && nextSuperuser) return null
    const remaining = _state.accounts.filter(a => a.is_superuser && a.is_active && a.id !== account.id).length
    if (remaining > 0) return null
    return 'This is the last active superuser. Promote another account first, or the deployment loses '
        + 'access to account administration entirely.'
}

/**
 * The mock tags on a recording, curated first, then by name: the ones written for it, or until a write a subset of
 * the seeded tags picked by the hash's digits.
 * @param hash - The recording's hash.
 */
function mockTagsOf(hash: string) {
    const written = _state.recordingTagIds[hash]
    const tags = written
        ? _state.tags.filter(tag => written.includes(tag.id))
        : MOCK_TAGS.filter((_, index) => parseInt(hash[index] ?? '0', 16) % 2 === 1)
    return [...tags].sort((a, b) => Number(b.curated) - Number(a.curated) || a.name.localeCompare(b.name))
}

/**
 * Set whether a recording carries a tag, and say whether that changed anything.
 * @param hash - The recording's hash.
 * @param tagId - The tag.
 * @param present - Whether the recording should carry it.
 */
function setMockTag(hash: string, tagId: number, present: boolean): boolean {
    const ids = mockTagsOf(hash).map(tag => tag.id)
    if (ids.includes(tagId) === present) {
        return false
    }
    _state.recordingTagIds[hash] = present ? [...ids, tagId] : ids.filter(id => id !== tagId)
    return true
}

/** A mock tag as `TagOut`; the mock caller authored every tag. */
function tagOut(tag: MockTag) {
    return {
        ...tag,
        description: '',
        parent_id: null,
        author_id: MOCK_USER_ID,
        created_at: '2026-01-01T00:00:00Z',
        modified_at: '2026-01-01T00:00:00Z',
    }
}

/**
 * A browser query over a mock dataset: the fields shown, the members, and whether a member passes the query's
 * filters, leaving out the dimension named by `skip` as a facet count does. The browse and batch-tag routes share it,
 * so a batch writes the members the page lists.
 * @param dsId - The dataset.
 * @param query - The request's query parameters.
 */
function mockBrowseQuery(dsId: number, query: URLSearchParams) {
    const gated = !!_state.datasets.find(ds => ds.id === dsId)?.release_gated
    const fields = gated ? MOCK_SUBJECT_FIELDS.filter(f => f.displayed) : MOCK_SUBJECT_FIELDS
    const subjectOf = (r: MockRecording) => _state.datasetSubjects[`${dsId}:${r.hash}`] ?? {}
    const modalityFilter = query.getAll('modality')
    const subjectFilter = fields
        .filter(f => f.type !== 'number')
        .map(f => [f.key, query.getAll(`subject.${f.key}`)] as const)
        .filter(([, values]) => values.length)
    const bound = (name: string) => {
        const raw = query.get(name)
        return raw === null || raw === '' ? null : Number(raw)
    }
    const rangeFilter = fields
        .filter(f => f.type === 'number')
        .map(f => [f.key, bound(`subject.${f.key}.min`), bound(`subject.${f.key}.max`)] as const)
        .filter(([, low, high]) => low !== null || high !== null)
    const tagFilter = query.getAll('tag').map(Number)
    const passes = (r: MockRecording, skip?: string) => {
        if (skip !== 'modality' && modalityFilter.length && !modalityFilter.includes(r.modality)) {
            return false
        }
        for (const [key, values] of subjectFilter) {
            if (skip !== `subject.${key}` && !values.includes(String(subjectOf(r)[key] ?? ''))) {
                return false
            }
        }
        for (const [key, low, high] of rangeFilter) {
            const value = subjectOf(r)[key]
            if (skip === `subject.${key}`) {
                continue
            }
            if (typeof value !== 'number' || (low !== null && value < low) || (high !== null && value > high)) {
                return false
            }
        }
        const tagIds = new Set(mockTagsOf(r.hash).map(tag => tag.id))
        return skip === 'tag' || tagFilter.every(id => tagIds.has(id))
    }
    const all = _state.datasetItems
        .filter(i => i._parent_id === dsId && i.content_type_id === RECORDING_CT_ID)
        .map(i => findRecording(i.object_id))
        .filter((r): r is MockRecording => !!r)
    return { fields, subjectOf, tagFilter, passes, all }
}

/**
 * One page of a listing, by the request's `limit` and `offset` with the server's default of 50, so a client
 * reading pages until a short one stops here as it does against the server.
 * @param rows - Every row of the listing, in its order.
 * @param query - The request's query parameters.
 */
function mockPage<T>(rows: T[], query: URLSearchParams): T[] {
    const limit = Number(query.get('limit') ?? 50)
    const offset = Number(query.get('offset') ?? 0)
    return rows.slice(offset, offset + limit)
}

/** Strip the internal _parent_id and object_id before sending an item to the client: no row serves a member's key. */
function itemOut(item: MockItem) {
    const { _parent_id: _, object_id: _objectId, ...rest } = item
    return rest
}

/** A dataset item as the server sends it to a manager, which the mock caller always is: with its position. */
function datasetItemOut(item: MockItem) {
    return { ...itemOut(item), folder_id: null, position: item.position ?? null }
}

/** Item rows in the server's listing order: by the name each shows, ties by the member's hash, never by addition. */
function byMemberName(a: MockItem, b: MockItem): number {
    const name = (item: MockItem) => (item.object_name ?? '').toLowerCase()
    return name(a).localeCompare(name(b)) || (a.object_hash ?? '').localeCompare(b.object_hash ?? '')
}

/**
 * A dataset's item rows in the server's listing order: the members a manager arranged first, in their positions,
 * then the unsorted ones by name. The mock keeps no folders, so the dataset root is the one order there is.
 */
function byManualOrder(a: MockItem, b: MockItem): number {
    const left = a.position ?? null
    const right = b.position ?? null
    if (left !== null && right !== null && left !== right) {
        return left - right
    }
    return (left === null ? 1 : 0) - (right === null ? 1 : 0) || byMemberName(a, b)
}

/**
 * The arranged sequence of item ids after an order action, as library/item_order.py works it out: `up` and `down`
 * swap neighbours and change nothing at an edge, `top` and `bottom` place the item first or last, an unsorted item
 * joins last on `up` and stays out on `down`, and `clear` takes it out.
 */
function arrangeMockItems(sequence: number[], itemId: number, action: string): number[] {
    const rest = sequence.filter(id => id !== itemId)
    if (action === 'clear') {
        return rest
    }
    if (action === 'top') {
        return [itemId, ...rest]
    }
    if (action === 'bottom') {
        return [...rest, itemId]
    }
    const index = sequence.indexOf(itemId)
    if (index === -1) {
        return action === 'up' ? [...rest, itemId] : sequence
    }
    const target = action === 'up' ? index - 1 : index + 1
    if (target < 0 || target >= sequence.length) {
        return sequence
    }
    rest.splice(target, 0, itemId)
    return rest
}

/** Strip internal _parent_id before sending an access right to the client. The mock caller is the author,
 *  who may assess every grant. */
function accessOut(access: MockAccess) {
    const { _parent_id: _, ...rest } = access
    const kind = access.access_target_id != null
        ? 'user'
        : access.access_target_group_id != null
            ? 'group'
            : 'token'
    return { ...rest, kind, can_assess: true }
}

/** A share token as the server makes one: 32 random bytes, URL-safe base64 without padding. */
function newShareToken(): string {
    return randomBytes(32).toString('base64url')
}

/** The grantee-visible label: the custom name if set, else the hash-prefix fallback. */
function resolvedDisplayName(r: MockRecording): string {
    const custom = (r.custom_name ?? '').trim()
    return custom || r.hash.slice(0, 8).toUpperCase()
}

/** Build the public Recording response shape (no integer PK). The mock caller is
 *  always the author, so author-only fields (original_name, processing_error) are
 *  returned unconditionally. */
function recordingOut(r: MockRecording) {
    return {
        hash: r.hash,
        original_name: r.original_name,
        display_name: resolvedDisplayName(r),
        has_custom_name: !!(r.custom_name ?? '').trim(),
        is_author: true,
        processing_error: r.processing_error || null,
        file_extension: r.file_extension,
        file_size: r.file_size,
        stored_hash: r.stored_hash,
        content_hash: r.content_hash,
        status: r.status,
        modality: r.modality,
        public_source: r.public_source ?? '',
        created_at: r.created_at,
        deleted_at: r.deleted_at,
        meta: r.meta,
        events: [],
        interruptions: [],
        labels: [],
        trashed_collection: trashedCollectionCue(r.hash),
    }
}

/** Cue for a root-surfaced recording: the trashed collection it will return to,
 *  or null when it has a live membership or is genuinely uncollected. */
function trashedCollectionCue(hash: string): { id: number; name: string } | null {
    const hasLive = _state.collectionItems.some(
        i => i.content_type_id === RECORDING_CT_ID && i.object_hash === hash && !i.deleted_at,
    )
    if (hasLive) {
        return null
    }
    const trashedMembership = _state.collectionItems.find(
        i => i.content_type_id === RECORDING_CT_ID && i.object_hash === hash && i.deleted_at,
    )
    if (!trashedMembership) {
        return null
    }
    const parent = _state.collections.find(c => c.id === trashedMembership._parent_id && c.deleted_at)
    return parent ? { id: parent.id, name: parent.name } : null
}

/** Ids of a collection and every collection beneath it in the tree. */
function subtreeCollectionIds(rootId: number): Set<number> {
    const ids = new Set([rootId])
    let frontier = [rootId]
    while (frontier.length) {
        const children = _state.collections
            .filter(c => c.parent_id !== null && frontier.includes(c.parent_id))
            .map(c => c.id)
        frontier = children.filter(id => !ids.has(id))
        frontier.forEach(id => ids.add(id))
    }
    return ids
}

// ─── Domain helpers ───────────────────────────────────────────────────────────

function findRecording(hashOrPk: string): MockRecording | undefined {
    const pk = Number(hashOrPk)
    return _state.recordings.find(r =>
        !r.deleted_at && (r.hash === hashOrPk || (!isNaN(pk) && r._pk === pk)),
    )
}

/**
 * Resolve display metadata for a collection / dataset item.
 * For recordings the object_id is stored as the hash itself (no integer PK exposure).
 */
function enrichItem(contentTypeId: number, objectId: string): { object_name: string | null; object_hash: string | null } {
    if (contentTypeId === RECORDING_CT_ID) {
        const rec = findRecording(objectId)
        if (rec) return { object_name: resolvedDisplayName(rec), object_hash: rec.hash }
    }
    return { object_name: null, object_hash: null }
}

// ─── Maintenance helpers ──────────────────────────────────────────────────────

function jobOut(job: MockJob) {
    const operation = MOCK_OPERATIONS.find(op => op.key === job.operation)
    const properties: Record<string, { title?: string } | undefined> = operation?.args_schema.properties ?? {}
    const argLabels: Record<string, string> = {}
    for (const [name, spec] of Object.entries(properties)) {
        if (spec?.title) {
            argLabels[name] = spec.title
        }
    }
    return {
        ...job,
        operation_label: operation?.label ?? job.operation,
        arg_labels: argLabels,
        migrations_applied: job.migrations_applied ?? null,
        approved_by: job.approved_by ?? null,
        approved_at: job.approved_at ?? null,
        approval_deadline: job.state === 'awaiting_approval'
            ? new Date(Date.parse(job.created_at) + 24 * 3600_000).toISOString()
            : null,
        in_flight: IN_FLIGHT_STATES.has(job.state),
        // Staff see no output; the mock user is a superuser, so it is included.
        output: _state.user.is_superuser ? job.output : null,
    }
}

/** Run `fn` later unless the state has been reset in between. */
/**
 * The agent log of a host job, as update.sh writes it into the spool: its coloured progress lines and the `::`
 * markers the agent reads, growing with the steps the job has reached and, through the build, with the time spent
 * in it, so the job page can be seen following a log that outgrows its box.
 */
function mockAgentLog(job: MockJob): string {
    const head = '\u001b[1;34m==> '
    const tick = '    \u001b[32m✓\u001b[0m  '
    const end = '\u001b[0m'
    if (job.operation === 'platform.configure') {
        const keys = Array.isArray(job.args.keys) ? job.args.keys.join(', ') : ''
        const written = [
            `[updater] checking the request (${keys})`,
            '::step=snapshot',
            `${head}Taking a snapshot of the configuration${end}`,
        ]
        if (job.snapshot) {
            written.push(`${tick}Snapshot ${job.snapshot}`, '::step=recreate', `${head}Restarting the services${end}`)
        }
        if (job.step === 'health') {
            written.push(`${tick}Services recreated`, '::step=health', `${tick}Ready`)
        }
        if (job.state === 'rolled_back') {
            written.push(`${head}Restoring the previous configuration${end}`, `${tick}Restored`)
        }
        return written.join('\n') + '\n'
    }
    const lines = [
        `[updater] checking the package (${job.package_sha256 ?? ''})`,
        `${head}Checking archive: package.tar.gz${end}`,
        `${tick}Signature verified against /etc/epicurrents-updater/release.pub`,
        `${tick}Package version ${job.target_version || '?'} is newer than the installed ${job.installed_version_before || '?'}`,
        '::step=snapshot',
        `${head}Taking a pre-update snapshot${end}`,
        `${tick}Snapshot ${job.snapshot}`,
        `::snapshot=${job.snapshot}`,
    ]
    if (job.step === 'snapshot') {
        return lines.join('\n') + '\n'
    }
    lines.push('::step=build', `${head}Building images${end}`)
    const elapsed = job.started_at ? (Date.now() - Date.parse(job.started_at)) / 1000 : 0
    const built = job.step === 'build' ? Math.min(80, Math.floor(elapsed * 12)) : 80
    for (let n = 1; n <= built; n++) {
        lines.push(`#${n} [web ${Math.min(n, 18)}/18] RUN pip install --no-cache-dir -r requirements.lock  ${(n * 0.7).toFixed(1)}s`)
    }
    if (job.step === 'build') {
        return lines.join('\n') + '\n'
    }
    lines.push(`${tick}Images built`, '::step=health', `${head}Waiting for the platform${end}`, `${tick}Ready`)
    if (job.state === 'failed' || job.state === 'rolled_back') {
        lines.push(`\u001b[1;31mERROR:${end} The platform did not confirm in time.`)
    }
    return lines.join('\n') + '\n'
}

function later(ms: number, fn: () => void): void {
    const timer = setTimeout(() => {
        _jobTimers.delete(timer)
        fn()
    }, ms)
    _jobTimers.add(timer)
}

/**
 * Walk a fresh job through the states its tier goes through, on a timer, so
 * the job page has something to poll. A celery job finishes by itself; a host
 * update stops at the confirmation window and waits for verify or rollback.
 */
function driveJob(job: MockJob): void {
    if (job.executor === 'host') {
        // The agent claims the request file before it starts: from here on it cannot be cancelled.
        later(700, () => {
            if (job.state === 'requested') job.step = 'check'
        })
    }
    later(1500, () => {
        if (job.state !== 'requested') return
        job.state = 'running'
        job.started_at = ago(0)
        job.step = job.executor === 'host' ? 'snapshot' : ''
        if (job.executor === 'celery') {
            later(3000, () => {
                if (job.state !== 'running') return
                job.state = 'succeeded'
                job.finished_at = ago(0)
                job.output = job.operation === 'activity.verify_audit_integrity'
                    ? '{\n  "chain_breaks": 0,\n  "chain_gaps": [],\n  "chains_checked": 12\n}\nAudit trail verified: no anomalies.\n'
                    : job.operation === 'mail.send_test'
                        ? `Relay: ${_state.envRunning.EMAIL_HOST ?? 'console'}\nSent a test message to 1 superuser.\n`
                        : `Checked 17 recordings, 0 drifted${job.args.dry_run ? ' (dry run)' : ''}.\n`
            })
            return
        }
        job.installed_version_before = MOCK_INSTALLED_VERSION
        if (job.operation === 'platform.backup') {
            later(2500, () => {
                if (job.state !== 'running') return
                const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 15).replace(/^(\d{8})(\d{6}).*$/, '$1-$2')
                job.snapshot = `backup-${stamp}`
                job.state = 'succeeded'
                job.finished_at = ago(0)
                _state.snapshots.push({
                    name: job.snapshot,
                    taken_at: new Date().toISOString().replace(/\.\d+Z$/, 'Z'),
                    version: MOCK_INSTALLED_VERSION,
                    code: true,
                    migrations: null,
                })
            })
            return
        }
        if (job.operation === 'platform.rollback') {
            job.snapshot = String(job.args.snapshot ?? '')
            job.step = 'snapshot'
            later(2000, () => {
                if (job.state !== 'running') return
                job.post_snapshot = 'pre-rollback-20260920-130000'
                job.step = job.args.restore_database === false ? 'restore-code' : 'restore-db'
                later(2500, () => {
                    if (job.state !== 'running') return
                    job.state = 'succeeded'
                    job.step = 'health'
                    job.running_version = job.target_version || MOCK_INSTALLED_VERSION
                    job.finished_at = ago(0)
                })
            })
            return
        }
        job.snapshot = 'pre-update-20260920-120000'
        later(2000, () => {
            if (job.state !== 'running') return
            job.step = 'build'
            // Long enough to watch the log outgrow its box and the view follow it.
            later(6000, () => {
                if (job.state !== 'running') return
                job.state = 'awaiting_verification'
                job.step = 'health'
                job.running_version = job.target_version
                // An odd patch version migrates, an even one does not: both rollback shapes can be seen.
                job.migrations_applied = Number(job.target_version.split('.')[2] ?? 1) % 2 === 1
                const minutes = typeof job.args.verify_window_minutes === 'number' ? job.args.verify_window_minutes : 30
                job.verify_deadline = new Date(Date.now() + minutes * 60_000).toISOString()
            })
        })
    })
}

/** The file as it stood before each configuration change, for the rollback to restore. */
const _configureBefore = new Map<string, Record<string, string>>()

/**
 * Walk a configuration change through what the agent does: claim, snapshot, write the file, recreate the services,
 * then wait in the confirmation window with no lock raised.
 */
function driveConfigureJob(
    job: MockJob,
    before: Record<string, string>,
    toSet: Record<string, string>,
    toClear: string[],
): void {
    _configureBefore.set(job.job_id, before)
    later(700, () => {
        if (job.state === 'requested') job.step = 'check'
    })
    later(1500, () => {
        if (job.state !== 'requested') return
        job.state = 'running'
        job.started_at = ago(0)
        job.step = 'snapshot'
        job.installed_version_before = MOCK_INSTALLED_VERSION
        later(1500, () => {
            if (job.state !== 'running') return
            job.snapshot = 'pre-configure-20260920-140000'
            job.step = 'recreate'
            const next = { ..._state.envFile, ...toSet }
            for (const name of toClear) delete next[name]
            _state.envFile = next
            later(2500, () => {
                if (job.state !== 'running') return
                _state.envRunning = { ..._state.envFile }
                job.state = 'awaiting_verification'
                job.step = 'health'
                job.running_version = MOCK_INSTALLED_VERSION
                const minutes = typeof job.args.verify_window_minutes === 'number' ? job.args.verify_window_minutes : 30
                job.verify_deadline = new Date(Date.now() + minutes * 60_000).toISOString()
            })
        })
    })
}

// ─── Route handler ────────────────────────────────────────────────────────────

export async function handleMock(
    method: string,
    path: string,
    req: IncomingMessage,
    res: ServerResponse,
): Promise<boolean> {

    // ── Maintenance lock ──────────────────────────────────────────────────────
    // The public probe answers whatever the lock is; everything else passes the
    // lock middleware's policy first, as it does on the server.

    const lock = currentLock()
    if (path === '/api/v1/maintenance/lock' && method === 'GET') {
        if (lock === null) {
            return send(res, 200, { locked: false, phase: null, since: null, expected_until: null, message: null })
        }
        const { phase, since, expected_until, message } = lock
        return send(res, 200, { locked: true, phase, since, expected_until, message })
    }
    if (lock !== null && lockRefuses(lock, method, path, isLoggedIn(req))) {
        return maintenanceRefusal(res, lock)
    }

    // ── User API ──────────────────────────────────────────────────────────────

    if (path === '/api/v1/plugins' && method === 'GET') {
        // None by default, since the mock serves no plugin's endpoints. MOCK_PLUGINS in the environment the dev
        // server starts in names some, e.g. hedscore, whose vocabulary the mock does serve.
        const plugins = (process.env.MOCK_PLUGINS ?? '').split(',').map(name => name.trim()).filter(Boolean)
        return send(res, 200, { plugins })
    }

    if (path === '/api/v1/user/auth-config' && method === 'GET') {
        return send(res, 200, { oidc_providers: [] })
    }

    if (path === '/api/v1/user/login' && method === 'POST') {
        res.setHeader('Set-Cookie', `${SESSION_COOKIE}=1; Path=/; HttpOnly; SameSite=Strict`)
        // The mock account has no second factor, so login is always one step.
        // The envelope is still the real shape — a client that reads the user
        // off the top level would work here and break against the backend.
        return send(res, 200, { authenticated: true, two_factor_required: false, user: _state.user })
    }

    if (path === '/api/v1/user/logout' && method === 'POST') {
        res.setHeader('Set-Cookie', SESSION_COOKIE_CLEAR)
        return noContent(res)
    }

    if (path === '/api/v1/user/me/2fa' && method === 'GET') {
        if (!isLoggedIn(req)) return send(res, 401, { detail: 'Authentication credentials were not provided.' })
        return send(res, 200, { enabled: false, confirmed_at: null, backup_codes_remaining: 0 })
    }

    // No agreement is published in the mock deployment, so nothing gates the mock user.
    if (path === '/api/v1/user/agreement' && method === 'GET') {
        return send(res, 200, {
            published: false,
            version: null,
            text: null,
            published_at: null,
            accepted: true,
            accepted_version: null,
            accepted_at: null,
        })
    }

    if (path === '/api/v1/user/me') {
        if (!isLoggedIn(req)) return send(res, 401, { detail: 'Authentication credentials were not provided.' })
        // GET answers with the auth-state envelope, matching the backend: the
        // SPA reads `data.user`, so returning the bare user here would leave the
        // store holding undefined and only show up as odd behaviour downstream.
        if (method === 'GET') return send(res, 200, { authenticated: true, user: _state.user })
        if (method === 'PATCH') {
            const body = await readBody(req)
            if (typeof body.email === 'string' && body.email.trim() !== _state.user.email) {
                if (refuseStepUp(res, body)) return true
            }
            if (typeof body.email === 'string') _state.user.email = body.email.trim()
            if (typeof body.first_name === 'string') _state.user.first_name = body.first_name
            if (typeof body.last_name === 'string') _state.user.last_name = body.last_name
            return send(res, 200, _state.user)
        }
    }

    if (path === '/api/v1/user/me/change-password' && method === 'POST') {
        if (!isLoggedIn(req)) return send(res, 401, { detail: 'Authentication credentials were not provided.' })
        return noContent(res)
    }

    // ── Account administration ────────────────────────────────────────────────

    if (path.startsWith('/api/v1/user/admin/')) {
        if (!isLoggedIn(req)) return send(res, 401, { detail: 'Authentication credentials were not provided.' })
        if (!_state.user.is_staff && !_state.user.is_superuser) {
            return send(res, 403, { detail: 'This requires staff access.' })
        }
        // Every write below is superuser-only, matching the real tier split.
        const isWrite = method !== 'GET'
        if (isWrite && !_state.user.is_superuser) {
            return send(res, 403, { detail: 'This requires superuser access.' })
        }
        const tail = path.slice('/api/v1/user/admin/'.length)

        if (tail === 'roles' && method === 'GET') {
            return send(res, 200, MOCK_ROLE_PROVIDERS)
        }

        if (tail === 'accounts' && method === 'GET') {
            const url = new URL(path + (req.url?.includes('?') ? req.url.slice(req.url.indexOf('?')) : ''), 'http://mock')
            const q = (url.searchParams.get('q') ?? '').toLowerCase()
            const limit = Number(url.searchParams.get('limit') ?? 100)
            const offset = Number(url.searchParams.get('offset') ?? 0)
            const matched = _state.accounts.filter(account => {
                if (!q) return true
                return [account.username, account.first_name, account.last_name, account.email]
                    .some(field => field.toLowerCase().includes(q))
            })
            return send(res, 200, matched.slice(offset, offset + limit).map(accountOut))
        }

        if (tail === 'accounts' && method === 'POST') {
            const body = await readBody(req)
            const username = String(body.username ?? '').trim()
            if (!username) return send(res, 400, { detail: 'Username is required.' })
            if (_state.accounts.some(a => a.username.toLowerCase() === username.toLowerCase())) {
                return conflict(res, 'An account with that username already exists.')
            }
            const password = String(body.password ?? '')
            const email = String(body.email ?? '')
            if (password && password.length < 8) {
                return send(res, 400, { detail: 'This password is too short. It must contain at least 8 characters.' })
            }
            if (!password && !email) {
                return send(res, 400, {
                    detail: 'An account created without a password needs an email address to send the invitation to.',
                })
            }
            if (body.is_superuser === true) {
                return send(res, 403, { detail: SUPERUSER_SHELL_ONLY })
            }
            // The caller's own password arrives as `current_password`; `password` is the new account's.
            if (refuseStepUp(res, { password: body.current_password, totp_code: body.totp_code })) return true
            const account: MockAccount = {
                id: _state.seq.account++,
                username,
                email,
                first_name: String(body.first_name ?? ''),
                last_name: String(body.last_name ?? ''),
                is_active: body.is_active !== false,
                is_staff: body.is_staff === true,
                is_superuser: false,
                is_2fa_enabled: false,
                date_joined: new Date().toISOString(),
                last_login: null,
                password,
            }
            _state.accounts.push(account)
            // The mock has no mail backend, so an invitation is never actually sent.
            return send(res, 201, { ...accountOut(account), invitation_sent: false })
        }

        const accountMatch = /^accounts\/(\d+)(\/groups|\/password|\/2fa|\/invite)?$/.exec(tail)
        if (accountMatch) {
            const account = _state.accounts.find(a => a.id === Number(accountMatch[1]))
            if (!account) return send(res, 404, { detail: 'Account not found.' })
            const suffix = accountMatch[2] ?? ''
            // Another superuser's account is managed from a shell (manage.py superuser), as in the API.
            const otherSuperuser = account.is_superuser && account.id !== MOCK_USER_ID
            if (otherSuperuser && method === 'POST' && (suffix === '/password' || suffix === '/invite')) {
                return send(res, 403, { detail: SUPERUSER_SHELL_ONLY })
            }
            if (otherSuperuser && method === 'DELETE' && suffix === '/2fa') {
                return send(res, 403, { detail: SUPERUSER_SHELL_ONLY })
            }

            if (suffix === '' && method === 'GET') {
                return send(res, 200, accountOut(account))
            }

            if (suffix === '' && method === 'PATCH') {
                const body = await readBody(req)
                const nextActive = body.is_active === undefined ? account.is_active : body.is_active === true
                const emailChanged = body.email !== undefined && String(body.email).trim() !== account.email
                if (body.is_superuser !== undefined && (body.is_superuser === true) !== account.is_superuser) {
                    return send(res, 403, { detail: SUPERUSER_SHELL_ONLY })
                }
                if (otherSuperuser && (nextActive !== account.is_active || emailChanged)) {
                    return send(res, 403, { detail: SUPERUSER_SHELL_ONLY })
                }
                const guard = lastSuperuserRefusal(account, nextActive, account.is_superuser)
                if (guard) return conflict(res, guard)
                const staffChanged = body.is_staff !== undefined && (body.is_staff === true) !== account.is_staff
                const granted = emailChanged || staffChanged || (nextActive && !account.is_active)
                if (granted && refuseStepUp(res, body)) return true
                if (body.email !== undefined) account.email = String(body.email)
                if (body.first_name !== undefined) account.first_name = String(body.first_name)
                if (body.last_name !== undefined) account.last_name = String(body.last_name)
                if (body.is_staff !== undefined) account.is_staff = body.is_staff === true
                account.is_active = nextActive
                if (account.id === MOCK_USER_ID) {
                    _state.user.is_staff = account.is_staff
                }
                return send(res, 200, accountOut(account))
            }

            if (suffix === '/password' && method === 'POST') {
                if (account.id === MOCK_USER_ID) {
                    return conflict(res, 'You cannot change the password on your own account here; use your profile.')
                }
                const body = await readBody(req)
                const password = String(body.new_password ?? '')
                if (password.length < 8) {
                    return send(res, 400, {
                        detail: 'This password is too short. It must contain at least 8 characters.',
                    })
                }
                if (refuseStepUp(res, body)) return true
                account.password = password
                return send(res, 200, { status: 'ok' })
            }

            if (suffix === '/invite' && method === 'POST') {
                if (account.external_provider) {
                    return conflict(res, `This account signs in through ${account.external_provider} `
                        + 'and does not use a password on this platform.')
                }
                if (account.password) {
                    return conflict(res, 'This account already has a password. '
                        + 'The account holder can request a reset themselves.')
                }
                if (!account.is_active) {
                    return conflict(res, 'This account is deactivated. '
                        + 'Reactivate it before inviting the account holder in.')
                }
                if (!account.email) {
                    return conflict(res, 'This account has no email address to send the invitation to.')
                }
                // No mail backend in the mock: the link would only reach a log.
                return send(res, 200, { status: 'not_sent', invitation_sent: false })
            }

            if (suffix === '/2fa' && method === 'DELETE') {
                if (account.id === MOCK_USER_ID) {
                    return conflict(res, 'You cannot remove the second factor on your own account here; use your profile.')
                }
                if (!account.is_2fa_enabled) {
                    return conflict(res, 'This account does not have two-factor authentication set up.')
                }
                if (refuseStepUp(res, await readBody(req))) return true
                account.is_2fa_enabled = false
                if (account.id === MOCK_USER_ID) _state.user.is_2fa_enabled = false
                return send(res, 200, { status: 'reset' })
            }

            if (suffix === '/groups' && method === 'PUT') {
                const body = await readBody(req)
                const groupIds = Array.isArray(body.group_ids) ? (body.group_ids as number[]).map(Number) : null
                if (groupIds === null) return send(res, 400, { detail: 'group_ids is required.' })
                const missing = groupIds.filter(id => !_state.authGroups.some(g => g.id === id))
                if (missing.length) return send(res, 404, { detail: `No such group: ${missing.join(', ')}.` })
                const held = new Set(groupsOf(account.id).map(group => group.id))
                const adds = groupIds.some(id => !held.has(id))
                if (adds && refuseStepUp(res, body)) return true
                for (const group of _state.authGroups) {
                    const shouldHold = groupIds.includes(group.id)
                    group.memberIds = group.memberIds.filter(id => id !== account.id)
                    if (shouldHold) group.memberIds.push(account.id)
                }
                return send(res, 200, accountOut(account))
            }
        }

        if (tail === 'groups' && method === 'GET') {
            return send(res, 200, _state.authGroups.map(groupOut))
        }

        if (tail === 'groups' && method === 'POST') {
            const body = await readBody(req)
            const name = String(body.name ?? '').trim()
            if (!name) return send(res, 400, { detail: 'Group name is required.' })
            if (_state.authGroups.some(g => g.name.toLowerCase() === name.toLowerCase())) {
                return conflict(res, 'A group with that name already exists.')
            }
            const group: MockAuthGroup = {
                id: _state.seq.group++,
                name,
                // Every registered key present with a null, mirroring the real payload —
                // which is exactly the shape a client must not send straight back.
                roles: Object.fromEntries(MOCK_ROLE_PROVIDERS.map(p => [p.key, null])),
                memberIds: [],
                grantCount: 0,
                affiliation: body.affiliation === true,
            }
            _state.authGroups.push(group)
            return send(res, 201, groupOut(group))
        }

        const groupMatch = /^groups\/(\d+)(\/members)?$/.exec(tail)
        if (groupMatch) {
            const group = _state.authGroups.find(g => g.id === Number(groupMatch[1]))
            if (!group) return send(res, 404, { detail: 'Group not found.' })
            const suffix = groupMatch[2] ?? ''

            if (suffix === '' && method === 'PATCH') {
                const body = await readBody(req)
                const roles = body.roles as Record<string, string | null> | undefined
                // Validated before anything is written: the real endpoint writes
                // name and roles in one transaction, so a bad role value must
                // abort the rename with it rather than half-succeed.
                if (roles) {
                    for (const [key, value] of Object.entries(roles)) {
                        const provider = MOCK_ROLE_PROVIDERS.find(p => p.key === key)
                        if (!provider) return send(res, 400, { detail: `Unknown role: ${key}.` })
                        if (value !== null && !provider.choices.some(choice => choice[0] === value)) {
                            return send(res, 400, { detail: `"${value}" is not a valid value for ${key}.` })
                        }
                        if (value !== null && (provider.group_kind ?? null) !== (group.affiliation ? 'affiliation' : null)) {
                            return conflict(res, `The role '${key}' does not apply to this group.`)
                        }
                    }
                }
                if (roles && Object.values(roles).some(value => value !== null) && refuseStepUp(res, body)) return true
                if (body.name !== undefined) {
                    const name = String(body.name).trim()
                    if (!name) return send(res, 400, { detail: 'Group name is required.' })
                    group.name = name
                }
                // Absent keys are left alone; an explicit null clears that role.
                if (roles) Object.assign(group.roles, roles)
                return send(res, 200, groupOut(group))
            }

            if (suffix === '' && method === 'DELETE') {
                if (group.grantCount) {
                    return conflict(
                        res,
                        `${group.grantCount} access grant(s) still target this group. Revoke them first — deleting `
                        + 'the group would remove them silently, leaving no record of what access was withdrawn.',
                    )
                }
                _state.authGroups = _state.authGroups.filter(g => g.id !== group.id)
                return send(res, 200, { status: 'deleted' })
            }

            if (suffix === '/members' && method === 'PUT') {
                const body = await readBody(req)
                const userIds = Array.isArray(body.user_ids) ? (body.user_ids as number[]).map(Number) : null
                if (userIds === null) return send(res, 400, { detail: 'user_ids is required.' })
                const missing = userIds.filter(id => !_state.accounts.some(a => a.id === id))
                if (missing.length) return send(res, 404, { detail: `No such account: ${missing.join(', ')}.` })
                if (userIds.some(id => !group.memberIds.includes(id)) && refuseStepUp(res, body)) return true
                group.memberIds = [...userIds]
                return send(res, 200, groupOut(group))
            }
        }

        return notFound(res)
    }

    // ── Maintenance ───────────────────────────────────────────────────────────

    if (path.startsWith('/api/v1/maintenance/')) {
        if (!isLoggedIn(req)) return send(res, 401, { detail: 'Not authenticated' })
        if (!_state.user.is_staff && !_state.user.is_superuser) {
            return send(res, 403, { detail: 'Staff access required.' })
        }
        const tail = path.slice('/api/v1/maintenance/'.length)
        // The host job when there is one, as the status prefers it.
        const active = _state.jobs.filter(j => IN_FLIGHT_STATES.has(j.state))
        const inFlight = active.find(j => j.executor === 'host') ?? active[0] ?? null
        // A worker job is admitted beside a configuration change that awaits confirmation, and beside nothing else.
        const blocks = (executor: string) => executor === 'host'
            ? active.length > 0
            : active.some(j => !(j.operation === 'platform.configure' && j.state === 'awaiting_verification'))

        if (tail === 'status' && method === 'GET') {
            return send(res, 200, {
                remote_maintenance_enabled: true,
                remote_update_enabled: true,
                installed_version: MOCK_INSTALLED_VERSION,
                server_now: new Date().toISOString(),
                spool_writable: true,
                release_key_present: true,
                release_key_ids: ['0123456789abcdef'],
                agent: {
                    installed: true,
                    enabled: true,
                    version: '2',
                    runtime: 'docker',
                    last_run: ago(20),
                    stale: false,
                    capabilities: ['platform.update', 'platform.backup', 'platform.rollback', 'platform.configure'],
                    configurable_keys: MOCK_INSTALLED_VERSION,
                    updater_script: 3,
                    self_update: false,
                    key_id: '0123456789abcdef',
                    next_key_id: null,
                    secrets_key: `-----BEGIN PUBLIC KEY-----\n${'A'.repeat(64)}\n-----END PUBLIC KEY-----\n`,
                    snapshots: snapshotsOut(),
                },
                lock,
                in_flight_job: inFlight?.job_id ?? null,
                step_up: stepUpMethod() === null
                    ? {
                        method: null,
                        available: false,
                        reason: 'This account signs in through an external provider and has no second factor enrolled.',
                    }
                    : { method: stepUpMethod(), available: true, reason: null },
            })
        }

        if (tail === 'changes' && method === 'GET') {
            // Not a hash, as the real token is, but it moves on the same things: the jobs, the packages, the flag
            // and, for a superuser following one host job, its log.
            const followed = new URL(req.url ?? path, 'http://mock').searchParams.get('job')
            const job = followed ? _state.jobs.find(j => j.job_id === followed) : undefined
            if (followed && !job) return send(res, 404, { detail: 'No such job' })
            const log = job && _state.user.is_superuser && job.executor === 'host' && job.started_at
                ? mockAgentLog(job).length
                : null
            const state = JSON.stringify([_state.jobs.map(jobOut), _state.packages.map(packageOut), lock, log])
            let token = 0
            for (let i = 0; i < state.length; i++) {
                token = (Math.imul(token, 31) + state.charCodeAt(i)) | 0
            }
            return send(res, 200, { token: (token >>> 0).toString(16) })
        }

        if (tail === 'operations' && method === 'GET') {
            return send(res, 200, MOCK_OPERATIONS)
        }

        if (tail === 'jobs' && method === 'GET') {
            const rows = [..._state.jobs].sort((a, b) => b.created_at.localeCompare(a.created_at))
            return send(res, 200, rows.map(jobOut))
        }

        if (tail === 'configuration' && method === 'GET') {
            return send(res, 200, {
                available: true,
                unavailable_reason: null,
                list_version: MOCK_INSTALLED_VERSION,
                file_readable: true,
                reported_at: ago(20),
                settings: MOCK_SETTINGS.map(settingOut),
            })
        }

        if (tail === 'packages' && method === 'GET') {
            const rows = [..._state.packages].sort((a, b) => b.uploaded_at.localeCompare(a.uploaded_at))
            return send(res, 200, rows.map(packageOut))
        }

        if (method !== 'GET' && !_state.user.is_superuser) {
            return send(res, 403, { detail: 'Superuser access required.' })
        }

        if (tail === 'packages' && method === 'POST') {
            if (lock !== null) return conflict(res, 'The platform is locked for maintenance; upload the package afterwards.')
            // The real endpoint verifies a signature; the mock accepts any three
            // parts and reads what it can from the manifest so the list looks right.
            const raw = await readRaw(req)
            const contentType = String(req.headers['content-type'] ?? '')
            const partNames = ['package', 'manifest', 'signature']
            const text = raw.toString('latin1')
            const absent = partNames.filter(name => !text.includes(`name="${name}"`))
            if (absent.length) return send(res, 422, { detail: `Missing multipart part(s): ${absent.join(', ')}.` })
            const manifest = manifestFromUpload(raw, contentType) ?? {}
            const version = typeof manifest.version === 'string' ? manifest.version : '0.1.3'
            if (compareVersions(version, MOCK_INSTALLED_VERSION) <= 0) {
                return send(res, 400, {
                    detail: `The package is version ${version} and the installed platform is ${MOCK_INSTALLED_VERSION}; a remote update applies only a newer release.`,
                    reason: 'version_not_newer',
                })
            }
            const sha256 = typeof manifest.sha256 === 'string' && manifest.sha256.length === 64
                ? manifest.sha256
                : randomUUID().replace(/-/g, '').repeat(2)
            if (_state.packages.some(p => p.sha256 === sha256 && p.state !== 'pruned')) {
                return send(res, 409, { detail: 'This package has already been uploaded.', reason: 'duplicate' })
            }
            const pkg: MockPackage = {
                sha256,
                version,
                project: typeof manifest.project === 'string' ? manifest.project : '',
                plugins: Array.isArray(manifest.plugins) ? manifest.plugins.map(String) : [],
                platform_compatible: typeof manifest.platform_compatible === 'string' ? manifest.platform_compatible : '',
                built_at: typeof manifest.built_at === 'string' ? manifest.built_at : null,
                size: typeof manifest.size === 'number' ? manifest.size : raw.length,
                key_id: typeof manifest.key_id === 'string' ? manifest.key_id : '',
                agent_version: typeof manifest.agent_version === 'number' ? manifest.agent_version : 0,
                uploaded_by: _state.user.username,
                uploaded_at: ago(0),
                // The archive is hashed in the worker after the upload answers.
                state: 'unverified',
            }
            _state.packages = _state.packages.filter(p => p.sha256 !== sha256)
            _state.packages.push(pkg)
            later(4000, () => {
                if (pkg.state === 'unverified') pkg.state = 'available'
            })
            return send(res, 201, packageOut(pkg))
        }

        const packageMatch = /^packages\/([0-9a-f]{64})$/.exec(tail)
        if (packageMatch && method === 'DELETE') {
            const pkg = _state.packages.find(p => p.sha256 === packageMatch[1])
            if (!pkg) return send(res, 404, { detail: 'No such package' })
            if (lock !== null) return conflict(res, 'The platform is locked for maintenance; remove the package afterwards.')
            if (pkg.state === 'pruned') return conflict(res, 'This package has already been removed.')
            if (inFlight?.package_sha256 === pkg.sha256) return conflict(res, 'A job in flight refers to this package.')
            pkg.state = 'pruned'
            return send(res, 200, packageOut(pkg))
        }

        if (tail === 'configuration' && method === 'POST') {
            const body = await readBody(req)
            const toSet = (typeof body.set === 'object' && body.set !== null ? body.set : {}) as Record<string, unknown>
            const toClear = Array.isArray(body.clear) ? body.clear.map(String) : []
            const names = [...Object.keys(toSet), ...toClear].sort()
            if (lock !== null) return conflict(res, 'The platform is locked for maintenance; request the operation afterwards.')
            if (!names.length) return send(res, 400, { detail: 'The change names no setting.' })
            for (const name of names) {
                const setting = MOCK_SETTINGS.find(candidate => candidate.key === name)
                if (!setting) return send(res, 400, { detail: `${name} is not a setting that can be changed here.` })
                if (setting.on_agent === false) {
                    return send(res, 400, {
                        detail: `The host agent's list does not carry ${name} yet; it arrives with the next update of the agent.`,
                    })
                }
            }
            // The real endpoint checks every value against its kind; the mock checks what is common to all.
            for (const [name, value] of Object.entries(toSet)) {
                if (typeof value !== 'string' || value === '' || /[$#\\'"`]/.test(value) || value !== value.trim()) {
                    return send(res, 400, { detail: `${name}: the value holds a character that cannot be written.` })
                }
            }
            if (blocks('host')) return conflict(res, 'Another maintenance job is in flight.')
            if (refuseStepUp(res, body)) return true
            const before = { ..._state.envFile }
            const job: MockJob = {
                job_id: randomUUID(),
                operation: 'platform.configure',
                executor: 'host',
                state: 'requested',
                reason: '',
                step: '',
                requested_by: _state.user.username,
                package_sha256: null,
                args: {
                    keys: names,
                    delta_sha256: randomUUID().replace(/-/g, '').repeat(2),
                    verify_window_minutes: typeof body.verify_window_minutes === 'number' ? body.verify_window_minutes : 30,
                },
                created_at: ago(0),
                started_at: null,
                finished_at: null,
                verify_deadline: null,
                verify_requested_at: null,
                rollback_requested_at: null,
                installed_version_before: '',
                target_version: '',
                running_version: '',
                snapshot: '',
                post_snapshot: '',
                migrations_applied: null,
                output: '',
            }
            _state.jobs.push(job)
            driveConfigureJob(job, before, toSet as Record<string, string>, toClear)
            return send(res, 202, jobOut(job))
        }

        if (tail === 'jobs' && method === 'POST') {
            const body = await readBody(req)
            const operation = MOCK_OPERATIONS.find(op => op.key === body.operation)
            if (!operation) return send(res, 400, { detail: 'Unknown operation.' })
            if (operation.key === 'platform.configure') {
                return send(res, 400, { detail: 'A change of settings is requested through the configuration endpoint.' })
            }
            const args = (typeof body.args === 'object' && body.args !== null ? body.args : {}) as Record<string, unknown>
            if (lock !== null) return conflict(res, 'The platform is locked for maintenance; request the operation afterwards.')
            const chosen = operation.key === 'platform.update'
                ? _state.packages.find(p => p.sha256 === args.package_sha256 && p.state === 'available')
                : undefined
            if (operation.key === 'platform.update' && !chosen) {
                return send(res, 400, { detail: 'No uploaded package has that hash.' })
            }
            if (chosen && !packageOut(chosen).applicable) {
                return send(res, 400, { detail: `Package ${chosen.version} is not newer than the installed ${MOCK_INSTALLED_VERSION}.` })
            }
            const snapshot = operation.key === 'platform.rollback'
                ? _state.snapshots.find(s => s.name === args.snapshot)
                : undefined
            if (operation.key === 'platform.rollback' && !snapshot) {
                return send(res, 400, { detail: 'The host agent reports no snapshot by that name.' })
            }
            if (blocks(operation.executor)) return conflict(res, 'Another maintenance job is in flight.')
            // A restore of the database answers 409 while accounts were erased since, until acknowledged.
            const restoresDatabase = operation.key === 'platform.rollback' && args.restore_database !== false
            if (restoresDatabase && MOCK_ERASURES_SINCE_SNAPSHOT > 0 && body.acknowledge_erasures !== true) {
                return send(res, 409, {
                    detail: `${MOCK_ERASURES_SINCE_SNAPSHOT} account(s) were erased after the snapshot; restoring the `
                        + 'database brings their data back until they are erased again. Resend with '
                        + 'acknowledge_erasures to go ahead.',
                    reason: 'erasures_since_snapshot',
                    erasures: MOCK_ERASURES_SINCE_SNAPSHOT,
                })
            }
            const waiting = _state.jobs.find(other => other.state === 'awaiting_approval')
            // The seeded request gives way, so that a restore can be requested without settling it first.
            if (restoresDatabase && waiting?.requested_by === MOCK_SECOND_SUPERUSER) {
                waiting.state = 'cancelled'
                waiting.finished_at = ago(0)
            } else if (restoresDatabase && waiting) {
                return conflict(res, 'A rollback already waits for a second superuser; it has to be approved or cancelled first.')
            }
            if (operation.requires_step_up && refuseStepUp(res, body)) return true
            const job: MockJob = {
                job_id: randomUUID(),
                operation: operation.key,
                executor: operation.executor as 'celery' | 'host',
                state: restoresDatabase ? 'awaiting_approval' : 'requested',
                reason: '',
                step: '',
                requested_by: _state.user.username,
                package_sha256: chosen?.sha256 ?? null,
                args,
                created_at: ago(0),
                started_at: null,
                finished_at: null,
                verify_deadline: null,
                verify_requested_at: null,
                rollback_requested_at: null,
                installed_version_before: '',
                target_version: chosen?.version ?? snapshot?.version ?? '',
                running_version: '',
                snapshot: '',
                post_snapshot: '',
                migrations_applied: null,
                output: '',
            }
            _state.jobs.push(job)
            if (!restoresDatabase) {
                driveJob(job)
                return send(res, 202, jobOut(job))
            }
            // The other superuser is quick to approve.
            later(8000, () => {
                if (job.state !== 'awaiting_approval') return
                job.state = 'requested'
                job.approved_by = MOCK_SECOND_SUPERUSER
                job.approved_at = ago(0)
                driveJob(job)
            })
            return send(res, 202, jobOut(job))
        }

        const jobMatch = /^jobs\/([0-9a-f-]{36})(\/log|\/approve|\/cancel|\/verify|\/rollback|\/abandon)?$/.exec(tail)
        if (jobMatch) {
            const job = _state.jobs.find(j => j.job_id === jobMatch[1])
            if (!job) return send(res, 404, { detail: 'No such job' })
            const suffix = jobMatch[2] ?? ''

            if (suffix === '' && method === 'GET') return send(res, 200, jobOut(job))

            if (suffix === '/log' && method === 'GET') {
                if (!_state.user.is_superuser) return send(res, 403, { detail: 'Superuser access required.' })
                const text = job.executor === 'host' && job.started_at ? mockAgentLog(job) : job.output
                const failure = job.executor === 'host' && job.reason === 'update_failed'
                    ? 'update.sh failed at step migrate\n\n==> Applying database migrations\n'
                        + 'CommandError: Conflicting migrations detected; multiple leaf nodes in the migration graph'
                    : null
                return send(res, 200, { job_id: job.job_id, log: text, truncated: false, bytes: text.length, failure })
            }

            if (suffix === '/cancel' && method === 'POST') {
                if (!['requested', 'awaiting_approval'].includes(job.state)) {
                    return conflict(res, `A job in state '${job.state}' cannot be cancelled.`)
                }
                if (job.executor === 'host' && job.step) {
                    return conflict(res, 'The host agent has already picked this request up.')
                }
                job.state = 'cancelled'
                job.finished_at = ago(0)
                return send(res, 200, jobOut(job))
            }

            const body = await readBody(req)

            if (suffix === '/approve' && method === 'POST') {
                if (lock !== null) return conflict(res, 'The platform is under maintenance; try again once it is over.')
                if (job.state !== 'awaiting_approval') return conflict(res, `A job in state '${job.state}' is not awaiting approval.`)
                if (job.requested_by === _state.user.username) {
                    return send(res, 403, { detail: 'You requested this rollback. Ask another superuser to approve it.' })
                }
                if (inFlight) return conflict(res, 'Another maintenance job is in flight.')
                if (MOCK_ERASURES_SINCE_SNAPSHOT > 0 && body.acknowledge_erasures !== true) {
                    return send(res, 409, {
                        detail: `${MOCK_ERASURES_SINCE_SNAPSHOT} account(s) were erased after the snapshot. Resend with `
                            + 'acknowledge_erasures to go ahead.',
                        reason: 'erasures_since_snapshot',
                        erasures: MOCK_ERASURES_SINCE_SNAPSHOT,
                    })
                }
                if (refuseStepUp(res, body)) return true
                job.state = 'requested'
                job.approved_by = _state.user.username
                job.approved_at = ago(0)
                driveJob(job)
                return send(res, 200, jobOut(job))
            }

            if (suffix === '/abandon' && method === 'POST') {
                if (!IN_FLIGHT_STATES.has(job.state)) return conflict(res, `A job in state '${job.state}' is not in flight.`)
                // The mock agent always reports, so a host job cannot be abandoned under it.
                if (job.executor === 'host') {
                    return conflict(res, "The host agent is running and will report this job's outcome itself.")
                }
                if (refuseStepUp(res, body)) return true
                job.state = 'failed'
                job.reason = 'abandoned'
                job.finished_at = ago(0)
                return send(res, 200, jobOut(job))
            }

            if (suffix === '/verify' && method === 'POST') {
                if (!['platform.update', 'platform.configure'].includes(job.operation)) {
                    return conflict(res, 'Only an update or a change of settings has a verification window.')
                }
                if (job.state !== 'awaiting_verification') return conflict(res, `A job in state '${job.state}' is not awaiting verification.`)
                if (job.verify_deadline && Date.parse(job.verify_deadline) <= Date.now()) {
                    return conflict(res, 'The verification window has closed; the update is being rolled back.')
                }
                if (job.verify_requested_at) return conflict(res, 'This update has already been confirmed.')
                if (job.rollback_requested_at) return conflict(res, 'A rollback of this update has already been asked for.')
                if (refuseStepUp(res, body)) return true
                job.verify_requested_at = ago(0)
                later(2000, () => {
                    if (job.state !== 'awaiting_verification') return
                    job.state = 'succeeded'
                    job.finished_at = ago(0)
                    const applied = _state.packages.find(p => p.sha256 === job.package_sha256)
                    if (applied) applied.state = 'applied'
                })
                return send(res, 200, jobOut(job))
            }

            if (suffix === '/rollback' && method === 'POST') {
                const configure = job.operation === 'platform.configure'
                if (job.operation !== 'platform.update' && !configure) {
                    return conflict(res, 'Only an update can be rolled back here; a snapshot is restored with the roll-back operation.')
                }
                const late = !configure && job.state === 'succeeded' && job.snapshot
                if (job.state !== 'awaiting_verification' && !late) {
                    return conflict(res, `A job in state '${job.state}' cannot be rolled back.`)
                }
                if (job.rollback_requested_at) return conflict(res, 'A rollback of this update has already been asked for.')
                if (job.state === 'awaiting_verification' && job.verify_requested_at) {
                    return conflict(res, 'This update has already been confirmed.')
                }
                if (job.state === 'succeeded') {
                    if (inFlight) return conflict(res, 'Another maintenance job is in flight.')
                    const later_ = _state.jobs.some(other => other !== job
                        && ['platform.update', 'platform.rollback'].includes(other.operation)
                        && other.state === 'succeeded'
                        && other.created_at > job.created_at)
                    if (later_) {
                        return conflict(res, 'A later update or restore has succeeded; only the newest update can be rolled back.')
                    }
                }
                if (late && job.migrations_applied !== false) {
                    return conflict(res, 'The update was confirmed, so restoring the database from before it takes a second '
                        + `superuser. Request the roll-back to snapshot ${job.snapshot} on the Maintenance page, for `
                        + 'another superuser to approve.')
                }
                const restores = !configure && job.migrations_applied !== false && MOCK_ERASURES_SINCE_SNAPSHOT > 0
                if (restores && body.acknowledge_erasures !== true) {
                    return send(res, 409, {
                        detail: `${MOCK_ERASURES_SINCE_SNAPSHOT} account(s) were erased after the snapshot; restoring the `
                            + 'database brings their data back until they are erased again. Resend with '
                            + 'acknowledge_erasures to go ahead.',
                        reason: 'erasures_since_snapshot',
                        erasures: MOCK_ERASURES_SINCE_SNAPSHOT,
                    })
                }
                if (refuseStepUp(res, body)) return true
                job.rollback_requested_at = ago(0)
                later(2000, () => {
                    if (!['awaiting_verification', 'succeeded'].includes(job.state)) return
                    job.state = 'rolling_back'
                    job.reason = 'requested'
                    if (configure) {
                        later(2500, () => {
                            if (job.state !== 'rolling_back') return
                            const before = _configureBefore.get(job.job_id)
                            if (before) {
                                _state.envFile = { ...before }
                                _state.envRunning = { ...before }
                            }
                            job.state = 'rolled_back'
                            job.finished_at = ago(0)
                        })
                        return
                    }
                    job.post_snapshot = 'post-update-20260920-123000'
                    later(4000, () => {
                        if (job.state !== 'rolling_back') return
                        job.state = 'rolled_back'
                        job.running_version = job.installed_version_before
                        job.finished_at = ago(0)
                    })
                })
                return send(res, 200, jobOut(job))
            }
        }

        return notFound(res)
    }

    // ── Annotation export ─────────────────────────────────────────────────────

    if (path === '/annotations/api/v1/export/types' && method === 'GET') {
        if (!isLoggedIn(req)) return send(res, 401, { detail: 'Authentication credentials were not provided.' })
        return send(res, 200, {
            types: [
                { name: 'events', label: 'Events' },
                { name: 'labels', label: 'Labels' },
            ],
        })
    }

    if (path === '/annotations/api/v1/export/annotators' && method === 'GET') {
        if (!isLoggedIn(req)) return send(res, 401, { detail: 'Authentication credentials were not provided.' })
        if (!_state.user.is_superuser) return send(res, 403, { detail: 'Listing annotators requires staff access.' })
        return send(res, 200, {
            annotators: [
                {
                    id: _state.user.id,
                    username: _state.user.username,
                    name: `${_state.user.first_name} ${_state.user.last_name}`.trim() || _state.user.username,
                    events: 3,
                    labels: 1,
                },
            ],
        })
    }

    // ── Content types ─────────────────────────────────────────────────────────

    if (path === '/annotations/api/v1/content-types' && method === 'GET') {
        return send(res, 200, [
            { id: RECORDING_CT_ID, app_label: 'recordings', model: 'recording', natural_key: 'recordings.recording' },
        ])
    }

    // ── Vocabularies and the hedscore policy ─────────────────────────────────

    if (path === '/annotations/api/v1/vocabularies' && method === 'GET') {
        return send(res, 200, [
            { standard: 'epicurrents.biosignal', label: 'Epicurrents biosignal events', version: '2.0', closed: true },
            { standard: 'epicurrents.eeg', label: 'Epicurrents EEG events', version: '2.0', closed: true },
            { standard: 'hed', label: 'HED-SCORE', version: '2.1.0', closed: false },
        ])
    }

    // GET /annotations/api/v1/recordings/{hash}/annotation-sets/ — the same sets for every recording: two raters who
    // agree on one seizure to the second, and one who marked nothing.
    {
        const m = path.match(/^\/annotations\/api\/v1\/recordings\/([0-9a-z]+)\/annotation-sets\/$/)
        if (m && method === 'GET') {
            if (!findRecording(m[1])) {
                return notFound(res)
            }
            const codes = { hed: 'Electroencephalographic-seizure' }
            return send(res, 200, [
                {
                    set: 'rater-a',
                    name: 'Rater A',
                    events: [
                        { timestamp: 2, duration: 4, codes },
                        { timestamp: 7, duration: 2, codes },
                    ],
                },
                { set: 'rater-b', name: 'Rater B', events: [{ timestamp: 2, duration: 4, codes }] },
                { set: 'rater-c', name: 'Rater C', events: [] },
            ])
        }
    }

    // GET /annotations/api/v1/recordings/{hash}/codes/ — the same summary for every recording
    {
        const m = path.match(/^\/annotations\/api\/v1\/recordings\/([0-9a-z]+)\/codes\/$/)
        if (m && method === 'GET') {
            if (!findRecording(m[1])) {
                return notFound(res)
            }
            return send(res, 200, [
                {
                    standard: 'epicurrents.eeg',
                    label: 'Epicurrents EEG events',
                    count: 5,
                    codes: [
                        { value: 'EEG_ACT_HV', name: 'Hyperventilation', count: 3 },
                        { value: 'EEG_ACT_PHOTIC', name: 'Photic stimulation', count: 2 },
                    ],
                },
                {
                    standard: 'local.unregistered',
                    label: null,
                    count: 1,
                    codes: [{ value: 'x', name: null, count: 1 }],
                },
            ])
        }
    }

    if (path === '/plugin/hedscore/api/v1/policy' && method === 'GET') {
        // The release the viewer's index names, so the picker never reads the mock as a mismatch. Without the
        // viewer checkout the plugin answers as if it were not installed.
        const indexPath = new URL(
            './viewer/epicurrents/eeg-module/src/components/vocabulary/hed-score.json',
            import.meta.url,
        )
        if (!existsSync(indexPath)) {
            return send(res, 404, { detail: 'Not Found' })
        }
        const index = JSON.parse(readFileSync(indexPath, 'utf-8'))
        const scoreBranches = index.branches.filter((name: string) => !(name in index.standardSubtrees))
        return send(res, 200, {
            library: index.schema.library,
            version: index.schema.version,
            with_standard: index.schema.withStandard,
            sha256: index.schema.sha256,
            allowed_branches: [...scoreBranches, 'Property'],
        })
    }

    // ── Recordings API ────────────────────────────────────────────────────────

    if (path === '/recordings/api/v1/' && method === 'GET') {
        const params = new URLSearchParams((req.url ?? '').split('?')[1] ?? '')
        const statusFilter = params.get('status')
        const uncollected = params.get('uncollected') === 'true'
        const limit = Number(params.get('limit') ?? '50')
        const offset = Number(params.get('offset') ?? '0')
        let recs = _state.recordings.filter(r => !r.deleted_at)
        if (statusFilter) {
            recs = recs.filter(r => r.status === statusFilter)
        }
        if (uncollected) {
            // Root surfacing excludes only recordings with a *live* membership;
            // a trashed-collection membership no longer files it anywhere.
            const liveCollected = new Set(
                _state.collectionItems
                    .filter(i => i.content_type_id === RECORDING_CT_ID && !i.deleted_at)
                    .map(i => i.object_hash),
            )
            recs = recs.filter(r => !liveCollected.has(r.hash))
        }
        recs.sort((a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime())
        return send(res, 200, recs.slice(offset, offset + limit).map(recordingOut))
    }

    if (path === '/recordings/api/v1/channel-check' && method === 'POST') {
        // Stands in for the pass: a label of letters and digits alone is one it would name.
        const labels = ((await readBody(req)).labels ?? []) as string[]
        const signals = labels.filter(label => !/annotations$/i.test(label.trim()))
        const unnamed = signals.filter(label => !/^[A-Za-z]{1,3}\d{0,2}$/.test(label.trim())).length
        return send(res, 200, {
            channels: signals.length,
            suggested_modality: null,
            unnamed,
            warn: signals.length > 0 && unnamed > 0.8*signals.length,
        })
    }

    if (path === '/recordings/api/v1/channel-maps' && method === 'GET') {
        return send(res, 200, ['example-source'])
    }

    if (path === '/recordings/api/v1/upload-extensions' && method === 'GET') {
        return send(res, 200, [
            { extension: '.bdf', modality: null },
            { extension: '.csv', modality: null },
            { extension: '.edf', modality: null },
            { extension: '.txt', modality: 'emg' },
            { extension: '.wav', modality: 'emg' },
        ])
    }

    if (path === '/recordings/api/v1/upload' && method === 'POST') {
        const hash = randomUUID().replace(/-/g, '')
        const pk = _state.seq.rec++
        const rec: MockRecording = {
            _pk: pk,
            hash,
            original_name: 'uploaded_recording.edf',
            file_extension: '.edf',
            file_size: 1_000_000,
            stored_hash: `sha256:mock${pk}`,
            content_hash: `sha256:cnt${pk}`,
            status: 'pending',
            modality: '',
            created_at: new Date().toISOString(),
            deleted_at: null,
            meta: null,
        }
        _state.recordings.push(rec)
        // Return RecordingUpload shape (id is the internal pk — only used transiently)
        return send(res, 201, {
            id: pk,
            original_name: rec.original_name,
            stored_name: `${hash.toUpperCase()}.edf`,
            file_extension: rec.file_extension,
            file_size: rec.file_size,
            status: rec.status,
        })
    }

    // GET /recordings/api/v1/status/{hash}
    {
        const m = path.match(/^\/recordings\/api\/v1\/status\/([a-fA-F0-9]{32})$/)
        if (m && method === 'GET') {
            const hash = m[1].toLowerCase()
            const rec = findRecording(hash)
            if (!rec) return notFound(res)
            // Simulate async processing: first poll → still pending; second poll → ready.
            if (rec.status === 'pending') {
                if (!_pendingFlipped.has(hash)) {
                    _pendingFlipped.add(hash)
                } else {
                    rec.status = 'ready'
                    rec.meta = { format: 'EDF+', duration: 600, data_record_count: 600, data_record_duration: 1, signal_count: 16, discontinuous: false }
                }
            }
            return send(res, 200, { id: rec._pk, status: rec.status })
        }
    }

    // GET|PATCH|DELETE /recordings/api/v1/{hash} — metadata; bytes live at /{hash}/file,
    // which the mock does not serve.
    {
        const m = path.match(/^\/recordings\/api\/v1\/([a-fA-F0-9]{32})$/)
        if (m) {
            const hash = m[1].toLowerCase()
            const rec = findRecording(hash)
            if (!rec) return notFound(res)
            if (method === 'GET') return send(res, 200, recordingOut(rec))
            if (method === 'PATCH') {
                const body = await readBody(req)
                if (typeof body.display_name === 'string') {
                    // Empty string clears the custom label and reverts to the hash prefix.
                    rec.custom_name = body.display_name.trim()
                    // Keep enriched names in collection/dataset items in sync.
                    const resolved = resolvedDisplayName(rec)
                    for (const item of [..._state.collectionItems, ..._state.datasetItems]) {
                        if (item.object_hash === hash) item.object_name = resolved
                    }
                }
                if (typeof body.public_source === 'string') {
                    const source = normalisePublicSource(body.public_source)
                    if ('error' in source) {
                        return send(res, 400, { detail: source.error })
                    }
                    rec.public_source = source.value
                }
                if (typeof body.modality === 'string') rec.modality = body.modality.trim().toLowerCase()
                return send(res, 200, { ...recordingOut(rec), warnings: [] })
            }
            if (method === 'DELETE') {
                rec.deleted_at = new Date().toISOString()
                return noContent(res)
            }
        }
    }

    // ── Collections ───────────────────────────────────────────────────────────

    if (path === '/api/v1/library/collections/') {
        if (method === 'GET') {
            // The roots, or a parent's children, a page at a time as the server pages them.
            const query = new URL(req.url ?? path, 'http://mock').searchParams
            const parentId = query.get('parent_id') === null ? null : Number(query.get('parent_id'))
            const rows = _state.collections
                .filter(c => !c.deleted_at && (c.parent_id ?? null) === parentId)
                .sort((a, b) => a.name.localeCompare(b.name) || a.id - b.id)
            return send(res, 200, mockPage(rows, query))
        }
        if (method === 'POST') {
            const body = await readBody(req)
            const coll: MockGroup = {
                id: _state.seq.coll++,
                name: String(body.name ?? 'Untitled'),
                description: String(body.description ?? ''),
                parent_id: (body.parent_id as number | null) ?? null,
                author_id: MOCK_USER_ID,
                created_at: new Date().toISOString(),
                modified_at: new Date().toISOString(),
                deleted_at: null,
            }
            _state.collections.push(coll)
            return send(res, 201, coll)
        }
    }

    // GET|PATCH|DELETE /api/v1/library/collections/{id}/
    {
        const m = path.match(/^\/api\/v1\/library\/collections\/(\d+)\/$/)
        if (m) {
            const id = Number(m[1])
            const coll = _state.collections.find(c => c.id === id && !c.deleted_at)
            if (!coll) return notFound(res)
            if (method === 'GET') return send(res, 200, coll)
            if (method === 'PATCH') {
                const body = await readBody(req)
                if (typeof body.name === 'string') coll.name = body.name
                if (typeof body.description === 'string') coll.description = body.description
                if ('parent_id' in body) coll.parent_id = (body.parent_id as number | null) ?? null
                coll.modified_at = new Date().toISOString()
                return send(res, 200, coll)
            }
            if (method === 'DELETE') {
                // Recursive trash: the whole subtree (sub-collections + memberships)
                // shares one timestamp so restore can lift exactly these rows.
                const now = new Date().toISOString()
                const subtree = subtreeCollectionIds(coll.id)
                for (const c of _state.collections) {
                    if (subtree.has(c.id) && !c.deleted_at) {
                        c.deleted_at = now
                    }
                }
                for (const it of _state.collectionItems) {
                    if (subtree.has(it._parent_id) && !it.deleted_at) {
                        it.deleted_at = now
                    }
                }
                return noContent(res)
            }
        }
    }

    // POST /api/v1/library/collections/{id}/restore
    {
        const m = path.match(/^\/api\/v1\/library\/collections\/(\d+)\/restore$/)
        if (m && method === 'POST') {
            const coll = _state.collections.find(c => c.id === Number(m[1]) && c.deleted_at)
            if (!coll) return notFound(res)
            const trashedAt = coll.deleted_at
            const subtree = subtreeCollectionIds(coll.id)
            for (const c of _state.collections) {
                if (subtree.has(c.id) && c.deleted_at === trashedAt) {
                    c.deleted_at = null
                }
            }
            let itemsRestored = 0
            let itemsSkipped = 0
            for (const it of _state.collectionItems) {
                if (!(subtree.has(it._parent_id) && it.deleted_at === trashedAt)) {
                    continue
                }
                // Re-filing wins: leave trashed if the object is now filed live.
                const conflict = _state.collectionItems.some(
                    o => o.content_type_id === it.content_type_id
                        && o.object_id === it.object_id
                        && !o.deleted_at,
                )
                if (conflict) {
                    itemsSkipped++
                    continue
                }
                it.deleted_at = null
                itemsRestored++
            }
            return send(res, 200, {
                status: 'ok',
                items_restored: itemsRestored,
                items_skipped: itemsSkipped,
            })
        }
    }

    // GET|POST /api/v1/library/collections/{id}/items/
    {
        const m = path.match(/^\/api\/v1\/library\/collections\/(\d+)\/items\/$/)
        if (m) {
            const collId = Number(m[1])
            if (method === 'GET') {
                const query = new URL(req.url ?? path, 'http://mock').searchParams
                const rows = _state.collectionItems.filter(i => i._parent_id === collId && !i.deleted_at)
                return send(res, 200, mockPage(rows, query).map(itemOut))
            }
            if (method === 'POST') {
                const body = await readBody(req)
                const ctId = Number(body.content_type_id)
                const objectId = String(body.object_id ?? '').trim()
                if (_state.collectionItems.some(i => i._parent_id === collId && i.object_id === objectId && i.content_type_id === ctId && !i.deleted_at)) {
                    return conflict(res, 'Item already in collection.')
                }
                const item: MockItem = {
                    id: _state.seq.item++,
                    _parent_id: collId,
                    content_type_id: ctId,
                    object_id: objectId,
                    added_at: new Date().toISOString(),
                    ...enrichItem(ctId, objectId),
                }
                _state.collectionItems.push(item)
                return send(res, 201, itemOut(item))
            }
        }
    }

    // POST /api/v1/library/collections/{id}/recordings/bulk-rename
    {
        const m = path.match(/^\/api\/v1\/library\/collections\/(\d+)\/recordings\/bulk-rename$/)
        if (m && method === 'POST') {
            const collId = Number(m[1])
            const body = await readBody(req)
            const prefix = (typeof body.prefix === 'string' && body.prefix.trim()) || 'Recording'
            const items = _state.collectionItems
                .filter(i => i._parent_id === collId && i.content_type_id === RECORDING_CT_ID)
                .sort((a, b) => new Date(a.added_at).getTime() - new Date(b.added_at).getTime())
            // The mock caller is always author/superuser, so every recording is writable.
            let renamed = 0
            for (const item of items) {
                const rec = item.object_hash ? findRecording(item.object_hash) : undefined
                if (!rec) {
                    continue
                }
                renamed++
                rec.custom_name = `${prefix} ${renamed}`
                item.object_name = resolvedDisplayName(rec)
            }
            return send(res, 200, { renamed, skipped: 0 })
        }
    }

    // DELETE /api/v1/library/collections/{id}/items/{itemId}/
    {
        const m = path.match(/^\/api\/v1\/library\/collections\/(\d+)\/items\/(\d+)\/$/)
        if (m && method === 'DELETE') {
            const collId = Number(m[1])
            const itemId = Number(m[2])
            const idx = _state.collectionItems.findIndex(i => i.id === itemId && i._parent_id === collId)
            if (idx === -1) return notFound(res)
            _state.collectionItems.splice(idx, 1)
            return noContent(res)
        }
    }

    // POST /api/v1/library/collections/{id}/export/ — copies the collection's own items into a new dataset, without
    // descending into sub-collections or materialising folders.
    {
        const m = path.match(/^\/api\/v1\/library\/collections\/(\d+)\/export\/$/)
        if (m && method === 'POST') {
            const collId = Number(m[1])
            const coll = _state.collections.find(c => c.id === collId && !c.deleted_at)
            if (!coll) return notFound(res)
            const body = await readBody(req)
            const now = new Date().toISOString()
            const ds: MockGroup = {
                id: _state.seq.ds++,
                name: String(body.name || coll.name),
                description: String(body.description ?? coll.description),
                parent_id: null,
                author_id: MOCK_USER_ID,
                created_at: now,
                modified_at: now,
                deleted_at: null,
            }
            _state.datasets.push(ds)
            const sources = _state.collectionItems.filter(i => i._parent_id === collId && !i.deleted_at)
            for (const source of sources) {
                _state.datasetItems.push({ ...source, id: _state.seq.item++, _parent_id: ds.id, added_at: now })
            }
            return send(res, 201, {
                dataset: { ...ds, release_gated: false },
                exported_count: sources.length,
                skipped_count: 0,
                folder_count: 0,
                warnings: [],
            })
        }
    }

    // ── Datasets (mirror of collections) ──────────────────────────────────────

    if (path === '/api/v1/library/datasets/') {
        if (method === 'GET') {
            const query = new URL(req.url ?? path, 'http://mock').searchParams
            return send(res, 200, mockPage(_state.datasets.filter(d => !d.deleted_at), query))
        }
        if (method === 'POST') {
            const body = await readBody(req)
            const ds: MockGroup = {
                id: _state.seq.ds++,
                name: String(body.name ?? 'Untitled Dataset'),
                description: String(body.description ?? ''),
                parent_id: null,
                author_id: MOCK_USER_ID,
                created_at: new Date().toISOString(),
                modified_at: new Date().toISOString(),
                deleted_at: null,
            }
            _state.datasets.push(ds)
            return send(res, 201, ds)
        }
    }

    // GET|PATCH|DELETE /api/v1/library/datasets/{id}/
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/$/)
        if (m) {
            const id = Number(m[1])
            const ds = _state.datasets.find(d => d.id === id && !d.deleted_at)
            if (!ds) return notFound(res)
            if (method === 'GET') return send(res, 200, ds)
            if (method === 'PATCH') {
                const body = await readBody(req)
                if (typeof body.name === 'string') ds.name = body.name
                if (typeof body.description === 'string') ds.description = body.description
                // Every mock recording is the mock user's own, so the server's 409 for members authored by someone
                // other than the dataset's author never arises here.
                if (typeof body.release_gated === 'boolean') ds.release_gated = body.release_gated
                if (typeof body.preload_members === 'boolean') {
                    const members = _state.datasetItems.filter(i => i._parent_id === id).length
                    if (body.preload_members && members > 50) {
                        return send(res, 409, { detail: 'A dataset of more than 50 members cannot preload them.' })
                    }
                    ds.preload_members = body.preload_members
                }
                ds.modified_at = new Date().toISOString()
                return send(res, 200, {
                    ...ds,
                    preload_members: ds.preload_members ?? false,
                    release_gated: ds.release_gated ?? false,
                    warnings: [],
                })
            }
            if (method === 'DELETE') {
                ds.deleted_at = new Date().toISOString()
                return noContent(res)
            }
        }
    }

    // GET|POST /api/v1/library/datasets/{id}/items/
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/items\/$/)
        if (m) {
            const dsId = Number(m[1])
            if (method === 'GET') {
                // The mock caller wrote every dataset and so manages it, which is who the server serves `id` to;
                // every other reader of a dataset, gated or not, receives it as null. The mock holds recordings
                // only, so no row names a `platform_pass`.
                const query = new URL(req.url ?? path, 'http://mock').searchParams
                const limit = Number(query.get('limit') ?? 50)
                const offset = Number(query.get('offset') ?? 0)
                const rows = _state.datasetItems.filter(i => i._parent_id === dsId).sort(byManualOrder)
                return send(res, 200, rows.slice(offset, offset + limit).map(datasetItemOut))
            }
            if (method === 'POST') {
                const body = await readBody(req)
                const ctId = Number(body.content_type_id)
                const objectId = String(body.object_id ?? '').trim()
                if (_state.datasetItems.some(i => i._parent_id === dsId && i.object_id === objectId && i.content_type_id === ctId)) {
                    return conflict(res, 'Item already in dataset.')
                }
                const item: MockItem = {
                    id: _state.seq.item++,
                    _parent_id: dsId,
                    content_type_id: ctId,
                    object_id: objectId,
                    added_at: new Date().toISOString(),
                    ...enrichItem(ctId, objectId),
                }
                // Unsorted, as the server adds every member: only an order action gives one a position.
                _state.datasetItems.push(item)
                return send(res, 201, datasetItemOut(item))
            }
        }
    }

    // POST /api/v1/library/datasets/{id}/items/{itemId}/order — the mock caller manages every dataset
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/items\/(\d+)\/order$/)
        if (m && method === 'POST') {
            const dsId = Number(m[1])
            const itemId = Number(m[2])
            const members = _state.datasetItems.filter(i => i._parent_id === dsId)
            if (!members.some(i => i.id === itemId)) {
                return notFound(res)
            }
            const action = String((await readBody(req)).action ?? '')
            if (!['up', 'down', 'top', 'bottom', 'clear'].includes(action)) {
                return send(res, 422, { detail: 'Unknown order action.' })
            }
            const sequence = members.filter(i => (i.position ?? null) !== null).sort(byManualOrder).map(i => i.id)
            const placed = arrangeMockItems(sequence, itemId, action)
            let changed = 0
            for (const member of members) {
                const index = placed.indexOf(member.id)
                const position = index === -1 ? null : index + 1
                if ((member.position ?? null) !== position) {
                    member.position = position
                    changed++
                }
            }
            return send(res, 200, {
                changed,
                folder_id: null,
                items: members.sort(byManualOrder).map(i => ({ id: i.id, position: i.position ?? null })),
            })
        }
    }

    // GET /api/v1/library/datasets/{id}/folders/ — the mock keeps no folders, so every item sits at the root
    if (/^\/api\/v1\/library\/datasets\/\d+\/folders\/$/.test(path) && method === 'GET') {
        return send(res, 200, [])
    }

    // GET /api/v1/library/catalogue/ — every gated dataset with recording members, dated as released last month
    if (path === '/api/v1/library/catalogue/' && method === 'GET') {
        const entries = _state.datasets
            .filter(ds => ds.release_gated)
            .map(ds => {
                const members = _state.datasetItems
                    .filter(i => i._parent_id === ds.id && i.content_type_id === RECORDING_CT_ID)
                    .map(i => findRecording(i.object_id))
                    .filter((r): r is MockRecording => !!r)
                return {
                    // The mock addresses datasets by id, so the id stands in for the hash.
                    object_hash: String(ds.id),
                    name: ds.name,
                    description: ds.description,
                    license_spdx: null,
                    license_url: null,
                    recording_count: members.length,
                    modalities: [...new Set(members.map(r => r.modality).filter(Boolean))].sort(),
                    latest_release: '2026-10-01T00:00:00Z',
                    subject_fields: MOCK_SUBJECT_FIELDS.filter(f => f.displayed).map(f => f.label),
                }
            })
            .filter(entry => entry.recording_count > 0)
            .sort((a, b) => a.name.localeCompare(b.name))
        return send(res, 200, entries)
    }

    // GET /api/v1/library/public-datasets/ — every dataset listed through a token that still qualifies
    if (path === '/api/v1/library/public-datasets/' && method === 'GET') {
        const entries = _state.datasets
            .filter(ds => ds.public_listing_id != null && !mockListingProblems(ds, ds.public_listing_id).length)
            .map(ds => {
                const members = mockDatasetRecordings(ds.id)
                const token = _state.datasetAccess.find(a => a.id === ds.public_listing_id)?.public_share_token ?? ''
                return {
                    object_hash: String(ds.id),
                    name: ds.name,
                    description: ds.description,
                    license_spdx: null,
                    license_url: null,
                    recording_count: members.length,
                    modalities: [...new Set(members.map(r => r.modality).filter(Boolean))].sort(),
                    public_sources: [...new Set(members.map(r => r.public_source ?? ''))].sort(),
                    subject_fields: MOCK_SUBJECT_FIELDS.map(f => f.label),
                    share_token: token,
                }
            })
            .sort((a, b) => a.name.localeCompare(b.name))
        return send(res, 200, entries)
    }

    // GET|PUT|DELETE /api/v1/library/datasets/{id}/public-listing/
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/public-listing\/$/)
        if (m) {
            const ds = _state.datasets.find(d => d.id === Number(m[1]))
            if (!ds) return notFound(res)
            if (method === 'PUT') {
                const body = await readBody(req)
                const rightId = Number(body.access_right_id)
                if (!_state.datasetAccess.some(a => a.id === rightId && a._parent_id === ds.id)) return notFound(res)
                const problems = mockListingProblems(ds, rightId)
                if (problems.length) {
                    return conflict(res, problems.map(p => p.detail).join(' '))
                }
                ds.public_listing_id = rightId
            } else if (method === 'DELETE') {
                ds.public_listing_id = null
            } else if (method !== 'GET') {
                return false
            }
            return send(res, 200, mockListingOut(ds))
        }
    }

    // GET /api/v1/library/datasets/{id}/browse/ — the mock caller manages every ungated dataset, so every field is
    // shown there; a gated one is answered as to a reader, with its displayed fields only
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/browse\/$/)
        if (m && method === 'GET') {
            const dsId = Number(m[1])
            const query = new URL(req.url ?? path, 'http://mock').searchParams
            const limit = Number(query.get('limit') ?? 50)
            const offset = Number(query.get('offset') ?? 0)
            const sortParam = query.get('sort') ?? 'order'
            const descending = sortParam.startsWith('-')
            const sortKey = sortParam.replace(/^-/, '')
            const { fields, subjectOf, tagFilter, passes, all } = mockBrowseQuery(dsId, query)
            type ValueOf = (r: MockRecording) => string | number | undefined
            const tally = (values: string[], skip: string, valueOf: ValueOf) =>
                values.map(value => ({
                    value,
                    count: all.filter(r => valueOf(r) === value && passes(r, skip)).length,
                }))
            const facets = {
                modality: tally([...new Set(all.map(r => r.modality))].sort(), 'modality', r => r.modality),
                subject: Object.fromEntries(fields.filter(f => f.type !== 'number').map(f => [
                    f.key,
                    tally(f.choices, `subject.${f.key}`, r => subjectOf(r)[f.key]),
                ])),
                ranges: Object.fromEntries(fields.filter(f => f.type === 'number').map(f => {
                    const found = all
                        .filter(r => passes(r, `subject.${f.key}`))
                        .map(r => subjectOf(r)[f.key])
                        .filter((value): value is number => typeof value === 'number')
                    return [f.key, {
                        min: found.length ? Math.min(...found) : null,
                        max: found.length ? Math.max(...found) : null,
                        count: found.length,
                    }]
                })),
                tags: _state.tags.map(tag => ({
                    ...tag,
                    count: all.filter(r => passes(r) && mockTagsOf(r.hash).some(t => t.id === tag.id)).length,
                })).filter(tag => tag.count !== 0 || tagFilter.includes(tag.id)),
            }
            const members = all.filter(r => passes(r))
            const count = members.length
            const sortValue = (r: MockRecording): string | number | null => {
                if (sortKey.startsWith('subject.')) {
                    const field = fields.find(f => f.key === sortKey.slice('subject.'.length))
                    const value = subjectOf(r)[field?.key ?? '']
                    if (field?.type === 'number') {
                        return typeof value === 'number' ? value : null
                    }
                    return field && typeof value === 'string' ? field.choices.indexOf(value) : null
                }
                switch (sortKey) {
                    case 'modality': return r.modality
                    case 'duration': return r.meta?.duration ?? -1
                    case 'channels': return r.meta?.signal_count ?? -1
                    case 'sampling_rate': return 256
                    case 'date': return r.created_at
                    default: return resolvedDisplayName(r).toLowerCase()
                }
            }
            if (sortKey === 'order') {
                // The dataset's own order, the item listing's: the arranged members first, the rest by name.
                const placeOf = new Map(
                    _state.datasetItems
                        .filter(i => i._parent_id === dsId)
                        .sort(byManualOrder)
                        .map((i, index) => [i.object_id, index]),
                )
                members.sort((a, b) => (placeOf.get(a.hash) ?? 0) - (placeOf.get(b.hash) ?? 0))
                if (descending) {
                    members.reverse()
                }
            } else {
                members.sort((a, b) => {
                    const left = sortValue(a)
                    const right = sortValue(b)
                    // A member without a value sorts last in either direction, as the server orders it.
                    if (left === null || right === null) {
                        return (left === null ? 1 : 0) - (right === null ? 1 : 0) || a.hash.localeCompare(b.hash)
                    }
                    const order = left < right ? -1 : left > right ? 1 : 0
                    return (descending ? -order : order) || a.hash.localeCompare(b.hash)
                })
            }
            const items = members.slice(offset, offset + limit).map(r => {
                const tags = mockTagsOf(r.hash)
                return {
                    hash: r.hash,
                    display_name: resolvedDisplayName(r),
                    modality: r.modality,
                    file_extension: r.file_extension,
                    public_source: r.public_source ?? '',
                    created_at: r.created_at,
                    duration: r.meta?.duration ?? null,
                    channel_count: r.meta?.signal_count ?? null,
                    sampling_rate_max: r.meta ? 256 : null,
                    sampling_rate_min: r.meta ? 256 : null,
                    channel_layout: null,
                    deidentification_version: r.meta ? 6 : null,
                    subject: Object.fromEntries(
                        Object.entries(subjectOf(r)).filter(([key]) => fields.some(f => f.key === key)),
                    ),
                    tags: tags.slice(0, 3),
                    tag_count: tags.length,
                }
            })
            return send(res, 200, { count, subject_fields: fields, facets, items })
        }
    }

    // PATCH /api/v1/library/datasets/{id}/recordings/{hash}/subject/
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/recordings\/([0-9a-z]+)\/subject\/$/)
        if (m && method === 'PATCH') {
            const key = `${m[1]}:${m[2]}`
            const body = await readBody(req)
            const values = { ...(_state.datasetSubjects[key] ?? {}) }
            const changes = (body.values ?? {}) as Record<string, string | number | null>
            for (const [field, value] of Object.entries(changes)) {
                const declared = MOCK_SUBJECT_FIELDS.find(f => f.key === field)
                if (!declared) {
                    return send(res, 400, { detail: `The dataset declares no subject field ${field}.` })
                }
                if (value === null) {
                    delete values[field]
                } else if (declared.type === 'number' && (typeof value !== 'number' || !Number.isFinite(value))) {
                    return send(res, 400, { detail: `The value for ${field} must be a finite number.` })
                } else if (
                    declared.type !== 'number' && (typeof value !== 'string' || !declared.choices.includes(value))
                ) {
                    return send(res, 400, { detail: `The value for ${field} is not one of its choices.` })
                } else {
                    values[field] = value
                }
            }
            _state.datasetSubjects[key] = values
            return send(res, 200, { values })
        }
    }

    // GET /api/v1/library/recording-tags/
    if (path === '/api/v1/library/recording-tags/' && method === 'GET') {
        const hashes = new URL(req.url ?? path, 'http://mock').searchParams.getAll('hash')
        const answer = hashes
            .filter(hash => findRecording(hash))
            .map(hash => ({ hash, tags: mockTagsOf(hash) }))
            .filter(row => row.tags.length)
            .sort((a, b) => a.hash.localeCompare(b.hash))
        return send(res, 200, answer)
    }

    // GET /api/v1/library/tags/ — no mock tag has a parent, so every tag is a root and a parent has no children
    if (path === '/api/v1/library/tags/' && method === 'GET') {
        const query = new URL(req.url ?? path, 'http://mock').searchParams
        const search = (query.get('q') ?? '').trim().toLowerCase()
        const limit = Number(query.get('limit') ?? 50)
        const tags = query.get('parent_id')
            ? []
            : _state.tags
                .filter(tag => !search || tag.name.toLowerCase().includes(search))
                .sort((a, b) => a.name.localeCompare(b.name))
        return send(res, 200, tags.slice(0, limit).map(tagOut))
    }

    // POST /api/v1/library/tags/ — the mock caller is staff, so every tag it creates is curated
    if (path === '/api/v1/library/tags/' && method === 'POST') {
        const body = await readBody(req)
        const name = String(body.name ?? '').trim()
        if (!name) {
            return send(res, 422, { detail: 'A tag needs a name.' })
        }
        const tag = { id: Math.max(0, ..._state.tags.map(other => other.id)) + 1, name, curated: true }
        _state.tags.push(tag)
        return send(res, 201, { ...tagOut(tag), warnings: [] })
    }

    // POST and DELETE /api/v1/library/tags/{id}/items/ — a recording named by its hash
    {
        const m = path.match(/^\/api\/v1\/library\/tags\/(\d+)\/items\/$/)
        if (m && (method === 'POST' || method === 'DELETE')) {
            const tag = _state.tags.find(other => other.id === Number(m[1]))
            if (!tag) {
                return send(res, 404, { detail: 'Tag not found' })
            }
            const query = new URL(req.url ?? path, 'http://mock').searchParams
            const objectId = method === 'POST'
                ? String((await readBody(req)).object_id ?? '')
                : query.get('object_id') ?? ''
            const recording = findRecording(objectId)
            if (!recording) {
                return send(res, 404, { detail: 'Object not found' })
            }
            if (method === 'DELETE') {
                return setMockTag(recording.hash, tag.id, false)
                    ? send(res, 200, { status: 'ok' })
                    : send(res, 404, { detail: 'Tagged item not found' })
            }
            if (!setMockTag(recording.hash, tag.id, true)) {
                return send(res, 409, { detail: 'This object already has this tag' })
            }
            return send(res, 201, {
                id: null,
                tag_id: tag.id,
                content_type_id: RECORDING_CT_ID,
                object_hash: recording.hash,
                tagged_at: new Date().toISOString(),
            })
        }
    }

    // POST and DELETE /api/v1/library/datasets/{id}/tags/{tagId}/ — the mock caller may change every member
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/tags\/(\d+)\/$/)
        if (m && (method === 'POST' || method === 'DELETE')) {
            const tag = _state.tags.find(other => other.id === Number(m[2]))
            if (!tag) {
                return send(res, 404, { detail: 'Tag not found' })
            }
            const query = new URL(req.url ?? path, 'http://mock').searchParams
            const { passes, all } = mockBrowseQuery(Number(m[1]), query)
            const members = all.filter(r => passes(r))
            const changed = members.filter(r => setMockTag(r.hash, tag.id, method === 'POST')).length
            return send(res, 200, {
                matched: members.length,
                changed,
                unchanged: members.length - changed,
                skipped: 0,
            })
        }
    }

    // GET /api/v1/library/datasets/{id}/pool/ — the mock has no ingest profiles, so no dataset is a pool
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/pool\/$/)
        if (m && method === 'GET') {
            const dsId = Number(m[1])
            return send(res, 200, {
                configurable: !_state.datasetItems.some(i => i._parent_id === dsId),
                failed_count: 0,
                contributor_count: 0,
                contributors_required: null,
                filling: false,
                group_id: null,
                group_name: null,
                ingested_count: 0,
                open: false,
                pending_count: 0,
                profile: null,
            })
        }
    }

    // DELETE /api/v1/library/datasets/{id}/items/{itemId}/
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/items\/(\d+)\/$/)
        if (m && method === 'DELETE') {
            const dsId = Number(m[1])
            const itemId = Number(m[2])
            const idx = _state.datasetItems.findIndex(i => i.id === itemId && i._parent_id === dsId)
            if (idx === -1) return notFound(res)
            _state.datasetItems.splice(idx, 1)
            return noContent(res)
        }
    }

    // GET|POST /api/v1/library/datasets/{id}/access/
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/access\/$/)
        if (m) {
            const dsId = Number(m[1])
            if (method === 'GET') {
                return send(res, 200, _state.datasetAccess.filter(a => a._parent_id === dsId).map(accessOut))
            }
            if (method === 'POST') {
                const body = await readBody(req)
                const access: MockAccess = {
                    id: _state.seq.access++,
                    _parent_id: dsId,
                    access_target_id: (body.access_target_id as number | null) ?? null,
                    access_target_group_id: (body.access_target_group_id as number | null) ?? null,
                    // Generated, as on the server, which refuses a client-chosen token.
                    public_share_token: body.share_link ? newShareToken() : null,
                    // Write and annotate imply read, as on the server.
                    can_read: body.can_read !== false || Boolean(body.can_write) || Boolean(body.can_annotate),
                    can_write: Boolean(body.can_write),
                    can_share: Boolean(body.can_share),
                    can_annotate: Boolean(body.can_annotate),
                    expires_at: (body.expires_at as string | null) ?? null,
                }
                _state.datasetAccess.push(access)
                return send(res, 201, accessOut(access))
            }
        }
    }

    // DELETE /api/v1/library/datasets/{id}/access/{rightId}/
    {
        const m = path.match(/^\/api\/v1\/library\/datasets\/(\d+)\/access\/(\d+)\/$/)
        if (m && method === 'DELETE') {
            const dsId = Number(m[1])
            const rightId = Number(m[2])
            const idx = _state.datasetAccess.findIndex(a => a.id === rightId && a._parent_id === dsId)
            if (idx === -1) return notFound(res)
            _state.datasetAccess.splice(idx, 1)
            // Revoking the listed token unlists the dataset, as the server's SET_NULL does.
            const ds = _state.datasets.find(d => d.id === dsId)
            if (ds?.public_listing_id === rightId) {
                ds.public_listing_id = null
            }
            return noContent(res)
        }
    }

    return false
}

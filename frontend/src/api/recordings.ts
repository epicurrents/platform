import { http } from '#lib/http'
import type { NameWarning } from '#lib/nameWarnings'

export interface RecordingMeta {
    format: string
    duration: number
    data_record_count: number
    data_record_duration: number
    signal_count: number
    discontinuous: boolean
    /** Per-channel descriptors, in stored order; the annotation channel of an EDF+ file is among them. */
    signals?: SignalInfo[]
}

/** The parts of a channel descriptor the frontend reads. */
export interface SignalInfo {
    label: string
    is_annotation_channel: boolean
}

export interface AnnotationRef {
    object_hash: string
}

export interface InterruptionRef extends AnnotationRef {
    /** Gap onset in seconds on the data-position timeline (gap-exclusive). */
    start: number
    /** Gap length in seconds. */
    duration: number
}

export interface Recording {
    hash: string
    /** Author-private uploaded filename; null for grantees, share-token holders, and federated peers. */
    original_name: string | null
    /** Grantee-visible label; always populated (falls back to a stored_name hash prefix). */
    display_name: string
    /** True when the author set an explicit display_name (vs the hash-prefix fallback). */
    has_custom_name: boolean
    /** Whether the signed-in account uploaded the recording. False for a superuser who did not. */
    is_author: boolean
    /** Author-only failure detail when status is 'failed'; null for grantees and successful recordings. */
    processing_error: string | null
    file_extension: string
    file_size: number
    /**
     * SHA-256 of the file as stored, after de-identification. Empty until processing completes, and null or empty
     * for a reader it is withheld from, such as a reader of a release-gated member they do not manage.
     */
    stored_hash: string | null
    content_hash: string
    /** `available`: openable while background jobs still run; `ready`: everything has settled. */
    status: 'pending' | 'processing' | 'available' | 'ready' | 'failed'
    modality: string
    /** DOI or URL of the published dataset the data was taken from; empty for data acquired here. */
    public_source: string
    /** Exact for the author and superusers; truncated to the first of its month for every other reader. */
    created_at: string
    deleted_at: string | null
    meta: RecordingMeta | null
    events: AnnotationRef[]
    interruptions: InterruptionRef[]
    labels: AnnotationRef[]
    /**
     * Set when this recording appears at the library root only because its sole
     * collection is in the trash — the collection it will drop back into if that
     * collection is restored. Null for genuinely uncollected recordings.
     */
    trashed_collection: { id: number; name: string } | null
    /** PATCH responses only: free-text warnings for `display_name` and `public_source`. */
    warnings?: NameWarning[]
}

export interface RecordingUpload {
    id: number
    original_name: string
    stored_name: string
    file_extension: string
    file_size: number
    status: string
    /** Free-text warnings for the `display_name` sent with the upload. */
    warnings?: NameWarning[]
}

export interface RecordingStatus {
    id: number
    status: string
}

export async function listRecordings(
    limit = 50,
    offset = 0,
    opts: { uncollected?: boolean; status?: Recording['status'] } = {},
): Promise<Recording[]> {
    const response = await http.get<Recording[]>('/recordings/api/v1/', {
        params: {
            limit,
            offset,
            ...(opts.uncollected ? { uncollected: true } : {}),
            ...(opts.status ? { status: opts.status } : {}),
        },
    })
    return response.data
}

export async function getRecordingDetail(hash: string, shareToken?: string): Promise<Recording> {
    const response = await http.get<Recording>(`/recordings/api/v1/${hash}`, {
        params: shareToken ? { share_token: shareToken } : undefined,
    })
    return response.data
}

/**
 * The kept variants of the version a recording opens in: each kept channel's name, and the name of the channel it is
 * a variant of, both as the caller's file carries them. Empty for a recording that keeps none.
 * @param hash - The recording's hash.
 * @param shareToken - Share token the recording is read with, if any.
 */
export async function getRecordingVariants(hash: string, shareToken?: string): Promise<Record<string, string>> {
    const response = await http.get<{ variants: Record<string, string> }>(`/recordings/api/v1/${hash}/variants`, {
        params: shareToken ? { share_token: shareToken } : undefined,
    })
    return response.data.variants
}

/**
 * One object attached to a recording: a media file, or a type a plugin registers such as a DICOM study.
 * @remarks
 * An attachment's content is its submitter's to answer for. `platform_pass` records the pass the platform applied to
 * the stored content (`none`, or `dicom-header`), never an assurance a reader can rely on, so no surface may present
 * an attachment as de-identified by the platform.
 */
export interface RecordingAttachment {
    /** Hash of the recording it is attached to. */
    parent: string
    /** Registered attachment type: `mediafile`, or a plugin's. */
    type: string
    /** The attachment's own public hash. */
    hash: string
    /** Grantee-visible name. */
    name: string
    platform_pass: string
    /** What a client needs to open it, per type. */
    details: Record<string, string | number | boolean | null>
}

/**
 * Most recordings one attachments request may name. The hashes travel in the query, and a hundred of them keep the
 * request line under the 4094 bytes a production gunicorn accepts by default; the endpoint refuses more.
 */
export const ATTACHMENT_LISTING_LIMIT = 100

/** What `listRecordingAttachments` answers. */
export interface RecordingAttachmentListing {
    /** The attachments of the recordings whose page was read, in the order the recordings were named. */
    attachments: RecordingAttachment[]
    /** The named recordings whose page could not be read, so nothing is known of what is attached to them. */
    failedHashes: string[]
}

/**
 * The attachments the caller may read on the named recordings, one request per `ATTACHMENT_LISTING_LIMIT` hashes.
 * The pages settle individually and the call never rejects: a page that fails leaves its recordings in
 * `failedHashes` and the other pages' attachments are still answered.
 * @param hashes - Recording hashes, in the order items should come back.
 * @param shareToken - Share token the recordings are read with, if any.
 */
export async function listRecordingAttachments(
    hashes: string[],
    shareToken?: string,
): Promise<RecordingAttachmentListing> {
    const pages: string[][] = []
    for (let i = 0; i < hashes.length; i += ATTACHMENT_LISTING_LIMIT) {
        pages.push(hashes.slice(i, i + ATTACHMENT_LISTING_LIMIT))
    }
    const settled = await Promise.allSettled(pages.map(page => http.get<RecordingAttachment[]>(
        '/recordings/api/v1/attachments/',
        { params: { recordings: page.join(','), ...(shareToken ? { share_token: shareToken } : {}) } },
    )))
    const listing: RecordingAttachmentListing = { attachments: [], failedHashes: [] }
    for (const [index, result] of settled.entries()) {
        if (result.status === 'fulfilled') {
            listing.attachments.push(...result.value.data)
        } else {
            console.warn('[Epicurrents] Could not list a page of recording attachments.', result.reason)
            listing.failedHashes.push(...pages[index])
        }
    }
    return listing
}

export async function getRecordingStatus(hash: string): Promise<RecordingStatus> {
    const response = await http.get<RecordingStatus>(`/recordings/api/v1/status/${hash}`)
    return response.data
}

/** One reconstruction stage or derive job a recording runs after ingest. */
export interface RecordingJob {
    name: string
    phase: 'reconstruct' | 'derive'
    /** Run position among the reconstruction stages; `null` for derive jobs, which run in parallel. */
    order: number | null
    enabled: boolean
    /** Stages that must run before this one. */
    requires: string[]
    state: 'queued' | 'running' | 'done' | 'failed' | 'skipped'
    /** The version a stage produced, or the version a derive job reads. */
    version_id: string
    started_at: string | null
    finished_at: string | null
    /** Shown to the author and superusers only; `null` for everyone else. */
    error: string | null
}

/** A recording's post-ingest jobs with the counts its progress badge shows; see `getRecordingJobs`. */
export interface RecordingJobs {
    status: Recording['status']
    done: number
    failed: number
    skipped: number
    total: number
    jobs: RecordingJob[]
}

/**
 * A recording's post-ingest stages and jobs. Readers other than the author and superusers get states and counts only.
 * @param hash - The recording's 32-character hash.
 */
export async function getRecordingJobs(hash: string): Promise<RecordingJobs> {
    const response = await http.get<RecordingJobs>(`/recordings/api/v1/${hash}/jobs`)
    return response.data
}

/**
 * Enable, disable or reorder a recording's reconstruction stages. A change reruns them.
 * @param hash - The recording's 32-character hash.
 * @param stages - Per-stage enable overrides.
 * @param order - Every reconstruction stage once, in run order; omit to keep the current order.
 */
export async function updateRecordingJobs(
    hash: string,
    stages: { name: string, enabled: boolean }[],
    order?: string[],
): Promise<RecordingJobs> {
    const response = await http.patch<RecordingJobs>(`/recordings/api/v1/${hash}/jobs`, {
        stages,
        ...(order ? { order } : {}),
    })
    return response.data
}

export async function uploadRecording(
    file: File,
    onProgress?: (percent: number) => void,
    options?: {
        preserveAnnotations?: boolean
        displayName?: string
        modality?: string
        hypnogram?: File
        channelMap?: string
    },
): Promise<RecordingUpload> {
    const formData = new FormData()
    formData.append('file', file)
    if (options?.hypnogram) {
        formData.append('hypnogram', options.hypnogram)
    }
    // In the body and not the query, where a free-text label would reach every access log on the way.
    if (options?.displayName) {
        formData.append('display_name', options.displayName)
    }
    const response = await http.post<RecordingUpload>('/recordings/api/v1/upload', formData, {
        headers: { 'Content-Type': 'multipart/form-data' },
        // Besides the files, only `display_name` binds from the body; the rest of the endpoint's parameters are query
        // parameters, and one put in the form instead is ignored without an error.
        params: {
            ...(options?.modality ? { modality: options.modality } : {}),
            ...(options?.preserveAnnotations ? { preserve_annotations: true } : {}),
            ...(options?.channelMap ? { channel_map: options.channelMap } : {}),
        },
        onUploadProgress(event) {
            if (onProgress && event.total) {
                onProgress(Math.round((event.loaded / event.total) * 100))
            }
        },
    })
    return response.data
}

export async function deleteRecording(hash: string): Promise<void> {
    await http.delete(`/recordings/api/v1/${hash}`)
}

export interface RecordingPatch {
    /** Grantee-visible label. Send an empty string to clear it and fall back to the hash prefix. */
    display_name?: string
    modality?: string
    /** DOI or http(s) URL of the published dataset the data was taken from; empty string clears it. */
    public_source?: string
}

/**
 * Effective recording name for display.
 *
 * Authors keep seeing their private `original_name` until they set an explicit
 * label; once a label is set — or for grantees, who never receive
 * `original_name` — the grantee-safe `display_name` is used.
 */
export function recordingName(
    rec: Pick<Recording, 'has_custom_name' | 'display_name' | 'original_name'>,
): string {
    if (rec.has_custom_name) {
        return rec.display_name
    }
    return rec.original_name ?? rec.display_name
}

export async function updateRecording(hash: string, payload: RecordingPatch): Promise<Recording> {
    const response = await http.patch<Recording>(`/recordings/api/v1/${hash}`, payload)
    return response.data
}

// ── Validating submissions to a submission pool ──────────────────────────────

/**
 * The public shape of an ingest profile: every value the gate checks a submission against. Null where the
 * profile leaves a value unchecked.
 */
export interface SubmissionProfile {
    key: string
    /** Channel labels, in the order the file must carry them. */
    channels: string[]
    sampling_rate: number | null
    physical_unit: string | null
    physical_min: number | null
    physical_max: number | null
    digital_min: number | null
    digital_max: number | null
    /** The lengths a file may have, in seconds. Empty when any length passes. */
    durations_seconds: number[]
    /** Keys the sidecar must carry, `recording_sha256` first. */
    required_sidecar_keys: string[]
    /** Keys refused anywhere in the sidecar, at any depth. */
    forbidden_sidecar_keys: string[]
    /** The embargo: the least age of a recording at export, in months, which the contributor attests. */
    min_recording_age_months: number | null
    /**
     * The exact value the sidecar carries under `attestation`, added once the person has confirmed it; null where the
     * profile sets no embargo.
     */
    attestation: Record<string, unknown> | null
}

/** An open pool the caller may submit to, with the profile a file is prepared against. */
export interface SubmissionPool {
    dataset_hash: string
    name: string
    profile: SubmissionProfile
}

/** One reason the gate refused a submitted file. */
export interface SubmissionViolation {
    code: string
    message: string
}

export type SubmissionResult =
    | { accepted: true }
    | { accepted: false; violations: SubmissionViolation[] }

/** The open pools the signed-in person may submit to, each with its published profile. */
export async function listSubmissionPools(): Promise<SubmissionPool[]> {
    const response = await http.get<SubmissionPool[]>('/recordings/api/v1/submissions/pools')
    return response.data
}

/** What the upload endpoint takes on this deployment. */
export type UploadPolicy = {
    /** False where the deployment accepts only files prepared in the viewer. */
    direct_upload: boolean
    /** The extensions an uploaded file may have. */
    extensions: string[]
}

/** Whether the direct upload route is open, and the extensions an upload may have. */
export async function getUploadPolicy(): Promise<UploadPolicy> {
    const response = await http.get<UploadPolicy>('/recordings/api/v1/upload-policy')
    return response.data
}

/** The channel maps an upload may name, for a source whose labels the platform does not read by itself. */
export async function listChannelMaps(): Promise<string[]> {
    const response = await http.get<string[]>('/recordings/api/v1/channel-maps')
    return response.data
}

/** One file extension an upload is accepted with. */
export interface UploadExtension {
    /** Lower-case with a leading dot. */
    extension: string
    /** The modality the extension's converter writes, or null for EDF, BDF and a converter that states none. */
    modality: string | null
}

/** The file extensions an upload is accepted with: EDF, BDF and each installed converter. */
export async function listUploadExtensions(): Promise<UploadExtension[]> {
    const response = await http.get<UploadExtension[]>('/recordings/api/v1/upload-extensions')
    return response.data
}

/** How many of a file's channels the server would store unnamed under a declared modality. */
export interface ChannelCheck {
    /** The file's signal channels, annotation channels left out. */
    channels: number
    /** A modality under which most of the channels would keep their names, when one exists. */
    suggested_modality: string | null
    /** The channels that would be stored as `MISC_<n>`. */
    unnamed: number
    /** Whether the unnamed share is large enough to warn about. */
    warn: boolean
}

/**
 * Ask what the de-identification pass would make of a file's channel labels, before uploading it.
 * @param labels - The labels as the file's header states them.
 * @param modality - The modality the upload would declare.
 * @param channelMap - The channel map the upload would name, or an empty string for none.
 */
export async function checkChannels(labels: string[], modality: string, channelMap = ''): Promise<ChannelCheck> {
    const response = await http.post<ChannelCheck>('/recordings/api/v1/channel-check', {
        channel_map: channelMap || null,
        labels,
        modality,
    })
    return response.data
}

/** Every ingest profile the deployment registers, for choosing one when configuring a pool. */
export async function listSubmissionProfiles(): Promise<SubmissionProfile[]> {
    const response = await http.get<SubmissionProfile[]>('/recordings/api/v1/submissions/profiles')
    return response.data
}

/**
 * Submit one prepared recording with its sidecar to a pool. A refused file resolves (not rejects) with
 * `accepted: false` and the violations, since a 422 is the gate's ordinary answer; nothing was written. A pool the
 * caller may no longer submit to answers 404.
 * @param datasetHash - The pool's dataset hash.
 * @param file - The prepared EDF or BDF excerpt.
 * @param sidecar - The JSON sidecar as a Blob or File.
 * @param onProgress - Upload progress callback in whole percent.
 */
export async function submitFile(
    datasetHash: string,
    file: File,
    sidecar: Blob,
    onProgress?: (percent: number) => void,
): Promise<SubmissionResult> {
    const formData = new FormData()
    formData.append('file', file)
    formData.append('sidecar', sidecar, 'sidecar.json')
    const response = await http.post<SubmissionResult>(
        `/recordings/api/v1/submissions/pools/${datasetHash}/files`,
        formData,
        {
            headers: { 'Content-Type': 'multipart/form-data' },
            validateStatus: (status) => status === 202 || status === 422,
            onUploadProgress(event) {
                if (onProgress && event.total) {
                    onProgress(Math.round((event.loaded / event.total) * 100))
                }
            },
        },
    )
    return response.data
}

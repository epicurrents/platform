/**
 * Client for the annotation API: the code summary of a recording and the registered vocabularies.
 *
 * @package    epicurrents-platform
 */
import { http } from '#lib/http'

/** One code value on a recording, with its vocabulary's name for it when the vocabulary has one. */
export interface CodeCount {
    value: string
    name: string | null
    count: number
}

/**
 * The codes of one standard on a recording. `label` is the registered vocabulary's label, or null for a standard
 * the deployment has not registered. `codes` are ordered by count, then by value.
 */
export interface CodeSummary {
    standard: string
    label: string | null
    count: number
    codes: CodeCount[]
}

/**
 * The distinct codes on a recording's events, interruptions and labels, grouped by standard.
 * @param hash - The recording's hash.
 */
export async function getRecordingCodes(hash: string): Promise<CodeSummary[]> {
    const response = await http.get<CodeSummary[]>(`/annotations/api/v1/recordings/${hash}/codes/`)
    return response.data
}

/** A coding standard the deployment registers. */
export interface Vocabulary {
    standard: string
    label: string
    version: string
    closed: boolean
    confined: boolean
}

/** The coding standards the deployment validates. */
export async function listVocabularies(): Promise<Vocabulary[]> {
    const response = await http.get<Vocabulary[]>('/annotations/api/v1/vocabularies')
    return response.data
}

/** One event of an annotation set: its time in seconds from the start of the recording, and its codes by standard. */
export interface AnnotationSetEvent {
    timestamp: number
    /** Null for an instant. */
    duration: number | null
    codes: Record<string, string>
}

/** One rater's reading of a recording. `events` is empty for a rater who marked nothing. */
export interface RecordingAnnotationSet {
    /** The set's code, such as `rater-a`. */
    set: string
    name: string
    events: AnnotationSetEvent[]
}

/**
 * The annotation sets on a recording, in the order of their codes; empty for a recording without any.
 * @param hash - The recording's hash.
 * @param shareToken - Share token the recording is read with, if any.
 */
export async function getRecordingAnnotationSets(
    hash: string,
    shareToken?: string,
): Promise<RecordingAnnotationSet[]> {
    const response = await http.get<RecordingAnnotationSet[]>(
        `/annotations/api/v1/recordings/${hash}/annotation-sets/`,
        { params: shareToken ? { share_token: shareToken } : undefined },
    )
    return response.data
}

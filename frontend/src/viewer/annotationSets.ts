/**
 * The annotation sets the platform stores on a recording, put on the viewer's resource as sets of its own. The viewer
 * draws their events and offers a menu that shows and hides each set.
 *
 * @package epicurrents-frontend
 */

import type { DataResource } from '@epicurrents/core/dist/types'
import { getRecordingAnnotationSets, type RecordingAnnotationSet } from '#api/annotations'

/** Priority of an event of the viewer's general `event` class. */
const EVENT_PRIORITY = 400

/** An annotation set as the viewer takes it. */
type SetTemplate = {
    events: {
        class: 'event'
        codes: Record<string, string>
        duration: number
        label: string
        priority: number
        start: number
        value: null
    }[]
    id: string
    label: string
}

/**
 * What a resource answers to when it takes annotation sets. The method is optional, and declared here rather than taken
 * from the viewer's types, because neither the pinned `@epicurrents/core` nor every viewer edition has it.
 */
type AnnotationSetResource = DataResource & {
    addAnnotationSets?: (...sets: SetTemplate[]) => boolean
}

/**
 * A stored set as the viewer takes it. An event has no label, so the viewer names it by its code.
 * @param set - The set as the annotations API serves it.
 */
export function annotationSetTemplate(set: RecordingAnnotationSet): SetTemplate {
    return {
        events: set.events.map(event => ({
            class: 'event',
            codes: event.codes,
            duration: event.duration ?? 0,
            label: '',
            priority: EVENT_PRIORITY,
            start: event.timestamp,
            value: null,
        })),
        id: set.set,
        label: set.name,
    }
}

/**
 * Read a recording's annotation sets and add them to its resource. A set already there is replaced and keeps its
 * visibility. Rejects when the sets cannot be read.
 * @param resource - The recording's resource, which may be closed for good while the sets are read.
 * @param hash - The recording's hash.
 * @param shareToken - Share token the recording is read with, if any.
 */
export async function loadAnnotationSets(
    resource: DataResource,
    hash: string,
    shareToken?: string,
): Promise<void> {
    const target = resource as AnnotationSetResource
    if (typeof target.addAnnotationSets !== 'function') {
        return
    }
    const sets = await getRecordingAnnotationSets(hash, shareToken)
    if (!sets.length || (target.state as string) === 'destroyed') {
        return
    }
    target.addAnnotationSets(...sets.map(annotationSetTemplate))
}

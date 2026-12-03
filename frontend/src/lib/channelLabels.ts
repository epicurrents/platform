/**
 * Reading a file's channel labels in the browser, before it is uploaded.
 *
 * The upload page asks the server what the de-identification pass would make of these labels under the declared
 * modality (`checkChannels`), so a recording declared as something it is not is warned about while the declaration can
 * still be changed. Only the labels leave the browser for that question. An EDF or BDF header states them exactly; a
 * CSV is read as its header row, which is how the built-in converter names its channels, so a CSV in another layout
 * yields labels the server may count differently from what its converter writes.
 */

import type { FolderNode, UploadTree } from '#composables/useFileTree'

const FIXED_HEADER_BYTES = 256
const SIGNAL_LABEL_BYTES = 16
/** The server reads no more labels than this in one check. */
const MAX_LABELS = 4096
/** Enough of a CSV to hold its comment block and header row. */
const CSV_HEAD_BYTES = 65536
const EDF_EXTENSIONS = /\.(bdf|edf)$/i
const CSV_EXTENSION = /\.csv$/i
const LABEL_WITH_UNIT = /^\s*([^[]+?)\s*\[[^\]]*\]\s*$/

const text = (bytes: Uint8Array, start: number, length: number) => {
    return String.fromCharCode(...bytes.subarray(start, start + length)).trim()
}

async function readEdfLabels (file: File) {
    const head = new Uint8Array(await file.slice(0, FIXED_HEADER_BYTES).arrayBuffer())
    if (head.length < FIXED_HEADER_BYTES) {
        return null
    }
    const isBdf = head[0] === 0xff && text(head, 1, 7) === 'BIOSEMI'
    if (!isBdf && text(head, 0, 8) !== '0') {
        return null
    }
    const signalCount = Number.parseInt(text(head, 252, 4), 10)
    if (!(signalCount > 0) || signalCount > MAX_LABELS) {
        return null
    }
    const block = new Uint8Array(await file.slice(
        FIXED_HEADER_BYTES, FIXED_HEADER_BYTES + signalCount*SIGNAL_LABEL_BYTES
    ).arrayBuffer())
    if (block.length < signalCount*SIGNAL_LABEL_BYTES) {
        return null
    }
    const labels: string[] = []
    for (let signal = 0; signal < signalCount; signal++) {
        labels.push(text(block, signal*SIGNAL_LABEL_BYTES, SIGNAL_LABEL_BYTES))
    }
    return labels
}

async function readCsvLabels (file: File) {
    const head = await file.slice(0, CSV_HEAD_BYTES).text()
    const row = head.split(/\r?\n/).find(line => line.trim() && !line.startsWith('#'))
    if (!row) {
        return null
    }
    const labels = row.split(',')
        .map(cell => cell.trim().replace(/^"(.*)"$/, '$1'))
        .map(cell => LABEL_WITH_UNIT.exec(cell)?.[1] ?? cell)
        .filter((cell, column) => cell && !(column === 0 && cell.toLowerCase() === 'time'))
    return labels.length > 0 && labels.length <= MAX_LABELS ? labels : null
}

/**
 * The channel labels of an EDF, BDF or CSV file, or null when they cannot be read from it.
 * @param file - The file as selected, of which only the header is read.
 */
export async function readChannelLabels (file: File): Promise<string[] | null> {
    try {
        if (EDF_EXTENSIONS.test(file.name)) {
            return await readEdfLabels(file)
        }
        if (CSV_EXTENSION.test(file.name)) {
            return await readCsvLabels(file)
        }
    } catch {
        // An unreadable file is the upload's to report.
    }
    return null
}

/**
 * The first files of a selection, in tree order.
 * @param tree - The selection to walk.
 * @param limit - The most files to return.
 */
export function firstFiles (tree: UploadTree, limit: number): File[] {
    const out: File[] = tree.rootFiles.map(leaf => leaf.file)
    const walk = (node: FolderNode) => {
        if (out.length >= limit) {
            return
        }
        out.push(...node.files.map(leaf => leaf.file))
        node.subfolders.forEach(walk)
    }
    tree.rootFolders.forEach(walk)
    return out.slice(0, limit)
}

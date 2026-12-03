// @vitest-environment node
import { describe, expect, it } from 'vitest'
import type { UploadTree } from '#composables/useFileTree'
import { firstFiles, readChannelLabels } from './channelLabels'

function edf (labels: string[], { count = labels.length, version = '0' } = {}) {
    const fixed = version.padEnd(8) + ''.padEnd(244) + String(count).padEnd(4)
    return fixed + labels.map(label => label.padEnd(16)).join('').padEnd(labels.length*256)
}

describe('readChannelLabels', () => {
    it('reads the labels of an EDF header', async () => {
        const file = new File([edf(['EEG Fp1-Ref', 'LA1', 'EDF Annotations'])], 'a.edf')
        expect(await readChannelLabels(file)).toEqual(['EEG Fp1-Ref', 'LA1', 'EDF Annotations'])
    })

    it('reads the labels of a BDF header', async () => {
        const body = edf(['A1', 'A2'], { version: 'xBIOSEMI' })
        const bytes = Uint8Array.from(body, char => char.charCodeAt(0))
        bytes[0] = 0xff
        expect(await readChannelLabels(new File([bytes], 'a.BDF'))).toEqual(['A1', 'A2'])
    })

    it('answers null for a file that is not what its name says', async () => {
        expect(await readChannelLabels(new File(['not a header'], 'a.edf'))).toBeNull()
        expect(await readChannelLabels(new File([edf(['Fp1'], { version: '1' })], 'a.edf'))).toBeNull()
    })

    it('answers null for a header naming more signals than it holds', async () => {
        const file = new File([edf(['Fp1'], { count: 40 }).slice(0, 300)], 'a.edf')
        expect(await readChannelLabels(file)).toBeNull()
    })

    it('answers null for a signal count that is no count', async () => {
        expect(await readChannelLabels(new File([edf([], { count: 0 })], 'a.edf'))).toBeNull()
        expect(await readChannelLabels(new File([edf(['Fp1'], { count: 99999 })], 'a.edf'))).toBeNull()
    })

    it('reads a CSV header row past its comments, without the time column and the units', async () => {
        const csv = '# resampled_fs: 100\n\ntime,leftwrist_x[m/s2], "leftwrist_y[m/s2]" ,plain\n0,1,2,3\n'
        expect(await readChannelLabels(new File([csv], 'a.csv'))).toEqual(['leftwrist_x', 'leftwrist_y', 'plain'])
    })

    it('answers null for a CSV with no header row and for another kind of file', async () => {
        expect(await readChannelLabels(new File(['# only: comments\n'], 'a.csv'))).toBeNull()
        expect(await readChannelLabels(new File(['x'], 'a.txt'))).toBeNull()
    })
})

describe('firstFiles', () => {
    const leaf = (name: string) => ({ file: new File([''], name), relativePath: name })
    const tree: UploadTree = {
        rootFiles: [leaf('a'), leaf('b')],
        rootFolders: [{ name: 'f', files: [leaf('c')], subfolders: [{ name: 'g', files: [leaf('d')], subfolders: [] }] }],
    }

    it('walks root files and then folders, up to the limit', () => {
        expect(firstFiles(tree, 10).map(file => file.name)).toEqual(['a', 'b', 'c', 'd'])
        expect(firstFiles(tree, 3).map(file => file.name)).toEqual(['a', 'b', 'c'])
        expect(firstFiles(tree, 1).map(file => file.name)).toEqual(['a'])
    })
})

/**
 * The dicom plugin's API client: the study link it hands the viewer, which names the study by hash at the endpoint
 * that redirects into OHIF, the upload's burned-in confirmation flag, and the contact file it places on a study.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('#lib/http', () => ({
    http: {
        delete: vi.fn(),
        get: vi.fn(),
        post: vi.fn(),
        put: vi.fn(),
    },
}))

import type { GrantAccessPayload } from '#api/library'
import { dicomApi } from './api'
import { http } from '#lib/http'

const mockDelete = vi.mocked(http.delete)
const mockGet = vi.mocked(http.get)
const mockPost = vi.mocked(http.post)
const mockPut = vi.mocked(http.put)

beforeEach(() => {
    mockDelete.mockReset()
    mockGet.mockReset()
    mockPost.mockReset()
    mockPut.mockReset()
    mockPost.mockResolvedValue({ data: { studies: [], files: [], accepted: 0, rejected: 0 } })
})

describe('ohifViewerUrl', () => {
    it('names the study by hash at the endpoint that redirects into the viewer', () => {
        const url = new URL(dicomApi.ohifViewerUrl('abc123'), window.location.origin)
        expect(url.pathname).toBe('/plugin/dicom/api/v1/dicom/studies/abc123/viewer/')
        expect(url.search).toBe('')
    })
})

describe('study paths', () => {
    const hostile = '../../../../api/v1/user/me'

    it('keep a hash that is not one inside its path segment', async () => {
        mockGet.mockResolvedValue({ data: {} })
        await dicomApi.getStudy(hostile)
        await dicomApi.listAccess(hostile)
        await dicomApi.deleteStudy(hostile)
        await dicomApi.revokeAccess(hostile, 7)
        await dicomApi.grantAccess(hostile, {} as GrantAccessPayload)
        const escaped = encodeURIComponent(hostile)
        expect(mockGet.mock.calls.map(call => call[0])).toEqual([
            `/plugin/dicom/api/v1/dicom/studies/${escaped}/`,
            `/plugin/dicom/api/v1/dicom/studies/${escaped}/access/`,
        ])
        expect(mockDelete.mock.calls.map(call => call[0])).toEqual([
            `/plugin/dicom/api/v1/dicom/studies/${escaped}/`,
            `/plugin/dicom/api/v1/dicom/studies/${escaped}/access/7/`,
        ])
        expect(mockPost.mock.calls[0][0]).toBe(`/plugin/dicom/api/v1/dicom/studies/${escaped}/access/`)
    })

    it('hand the viewer a study address that stays under the studies route', () => {
        const url = new URL(dicomApi.ohifViewerUrl(hostile), window.location.origin)
        expect(url.pathname).toBe(`/plugin/dicom/api/v1/dicom/studies/${encodeURIComponent(hostile)}/viewer/`)
    })
})

describe('uploadFiles', () => {
    const files = [new File(['a'], 'a.dcm'), new File(['b'], 'b.dcm')]

    it('sends no confirmation unless asked to', async () => {
        await dicomApi.uploadFiles(files)
        const [url, form, config] = mockPost.mock.calls[0]
        expect(url).toBe('/plugin/dicom/api/v1/dicom/upload/')
        expect((form as FormData).getAll('files')).toHaveLength(2)
        expect(config?.params).toBeUndefined()
    })

    it('sends the burned-in confirmation as a query parameter', async () => {
        await dicomApi.uploadFiles(files, true)
        expect(mockPost.mock.calls[0][2]?.params).toEqual({ confirm_burned_in: true })
    })
})

describe('contact positions', () => {
    const file = new File(['{"markups": []}'], 'implant.mrk.json', { type: 'application/json' })

    it('sends the markups file as the body, as JSON, to the study\'s contacts', async () => {
        mockPut.mockResolvedValue({ data: { contacts: [{ name: 'LA1' }] } })
        expect(await dicomApi.setContacts('abc', file)).toEqual([{ name: 'LA1' }])
        expect(mockPut).toHaveBeenCalledWith(
            '/plugin/dicom/api/v1/dicom/studies/abc/contacts/',
            '{"markups": []}',
            { headers: { 'Content-Type': 'application/json' }, params: {} },
        )
    })

    it('sends the type and radius given every contact as query parameters', async () => {
        mockPut.mockResolvedValue({ data: { contacts: [] } })
        await dicomApi.setContacts('abc', file, { radius: 5, type: 'eeg' })
        expect(mockPut.mock.calls[0][2]).toMatchObject({ params: { radius: 5, type: 'eeg' } })
    })

    it('removes them at the same address', async () => {
        await dicomApi.clearContacts('abc')
        expect(mockDelete).toHaveBeenCalledWith('/plugin/dicom/api/v1/dicom/studies/abc/contacts/')
    })
})

/**
 * Tests for the Configuration section's form logic: a draft changes only what the reader touched, a secret is
 * never sent or cleared by leaving its input alone, and a setting the agent would refuse is left out.
 */

import { describe, expect, it, vi } from 'vitest'

const translate = vi.hoisted(() => vi.fn((key: string) => key))

vi.mock('#i18n', () => ({ t: translate }))

import type { ConfigurableSetting } from '#api/maintenance'
import {
    BOOLEAN_OFF,
    BOOLEAN_ON,
    baseline,
    changeLines,
    configurationChange,
    draftProblem,
    draftText,
    initialDraft,
    serverText,
    settingGroups,
    unavailableText,
    valueProblem,
} from '#lib/maintenanceConfiguration'

function setting (overrides: Partial<ConfigurableSetting>): ConfigurableSetting {
    return {
        key: 'EXAMPLE_NAME',
        group: 'Examples',
        label: 'Example',
        description: 'An example.',
        kind: 'token',
        secret: false,
        minimum: null,
        maximum: null,
        choices: [],
        require: [],
        on_agent: true,
        file_set: false,
        file_value: null,
        duplicated: false,
        running_set: false,
        running_value: null,
        differs: false,
        ...overrides,
    }
}

const host = setting({ key: 'EXAMPLE_HOST', kind: 'hostname', file_set: true, file_value: 'relay.example.org' })
const port = setting({ key: 'EXAMPLE_PORT', kind: 'integer', minimum: 1, maximum: 65535 })
const flag = setting({ key: 'EXAMPLE_FLAG', kind: 'boolean', file_set: true, file_value: 'true' })
const secret = setting({ key: 'EXAMPLE_SECRET', secret: true, file_set: true })
const all = [host, port, flag, secret]

describe('draftText', () => {
    it('reads a number input, emptied or not', () => {
        expect(draftText(587)).toBe('587')
        expect(draftText(Number.NaN)).toBe('')
        expect(draftText('x')).toBe('x')
        expect(draftText(undefined)).toBe('')
    })
})

describe('baseline', () => {
    it('spells a boolean the way the choice does, whatever the file says', () => {
        expect(baseline(flag)).toBe(BOOLEAN_ON)
        expect(baseline(setting({ kind: 'boolean', file_set: true, file_value: '0' }))).toBe(BOOLEAN_OFF)
        expect(baseline(setting({ kind: 'boolean', file_set: true, file_value: 'maybe' }))).toBe('')
    })

    it('is empty for a secret and for an unset setting', () => {
        expect(baseline(secret)).toBe('')
        expect(baseline(port)).toBe('')
    })
})

describe('configurationChange', () => {
    it('an untouched draft changes nothing', () => {
        expect(configurationChange(all, initialDraft(all))).toEqual({ set: {}, clear: [] })
    })

    it('sets what was typed and clears what was emptied', () => {
        const draft = { ...initialDraft(all), EXAMPLE_HOST: '', EXAMPLE_PORT: 465, EXAMPLE_FLAG: BOOLEAN_OFF }
        expect(configurationChange(all, draft)).toEqual({
            set: { EXAMPLE_PORT: '465', EXAMPLE_FLAG: 'False' },
            clear: ['EXAMPLE_HOST'],
        })
    })

    it('does not clear a setting the file does not hold', () => {
        const draft = { ...initialDraft(all), EXAMPLE_PORT: Number.NaN }
        expect(configurationChange(all, draft)).toEqual({ set: {}, clear: [] })
    })

    it('leaves a secret alone unless a value is typed or its clearing is asked for', () => {
        const draft = initialDraft(all)
        expect(configurationChange(all, draft).clear).toEqual([])
        expect(configurationChange(all, draft, { EXAMPLE_SECRET: true }).clear).toEqual(['EXAMPLE_SECRET'])
        const typed = { ...draft, EXAMPLE_SECRET: 'new-value' }
        expect(configurationChange(all, typed, { EXAMPLE_SECRET: true })).toEqual({
            set: { EXAMPLE_SECRET: 'new-value' },
            clear: [],
        })
    })

    it('never clears a secret the file does not hold', () => {
        const unset = setting({ key: 'EXAMPLE_SECRET', secret: true })
        expect(configurationChange([unset], initialDraft([unset]), { EXAMPLE_SECRET: true }).clear).toEqual([])
    })

    it('carries the confirmation window that was typed, and none when the field is empty', () => {
        const draft = { ...initialDraft(all), EXAMPLE_PORT: 465 }
        expect(configurationChange(all, draft, {}, 45)).toEqual({
            set: { EXAMPLE_PORT: '465' },
            clear: [],
            verify_window_minutes: 45,
        })
        expect(configurationChange(all, draft, {}, Number.NaN)).toEqual({ set: { EXAMPLE_PORT: '465' }, clear: [] })
    })

    it('leaves out a setting the agent would refuse', () => {
        const unknown = setting({ key: 'EXAMPLE_NEW', on_agent: false })
        const twice = setting({ key: 'EXAMPLE_TWICE', duplicated: true, file_set: true, file_value: 'a' })
        const draft = { EXAMPLE_NEW: 'x', EXAMPLE_TWICE: 'b' }
        expect(configurationChange([unknown, twice], draft)).toEqual({ set: {}, clear: [] })
    })
})

describe('changeLines', () => {
    it('never carries a secret value', () => {
        const lines = changeLines(all, { ...initialDraft(all), EXAMPLE_SECRET: 'new-value', EXAMPLE_PORT: 25 })
        expect(lines.map(line => [line.setting.key, line.action, line.value])).toEqual([
            ['EXAMPLE_PORT', 'set', '25'],
            ['EXAMPLE_SECRET', 'set', null],
        ])
    })
})

describe('valueProblem', () => {
    it('accepts an empty value and an ordinary one', () => {
        expect(valueProblem(host, '')).toBe('')
        expect(valueProblem(host, 'smtp.example.org')).toBe('')
    })

    it('names the characters and the edge space the server refuses', () => {
        expect(valueProblem(secret, 'pa$$word')).not.toBe('')
        expect(valueProblem(secret, 'with#hash')).not.toBe('')
        expect(valueProblem(host, ' smtp.example.org')).not.toBe('')
    })

    it('holds an integer to its range', () => {
        expect(valueProblem(port, 587)).toBe('')
        expect(valueProblem(port, 0)).not.toBe('')
        expect(valueProblem(port, 70000)).not.toBe('')
        expect(valueProblem(port, '5.5')).not.toBe('')
    })

    it('keeps the required entries of a host list', () => {
        const hosts = setting({ kind: 'hostname_list', require: ['localhost', '127.0.0.1'] })
        expect(valueProblem(hosts, 'example.org,localhost,127.0.0.1')).toBe('')
        expect(valueProblem(hosts, 'example.org,localhost')).not.toBe('')
    })
})

describe('draftProblem', () => {
    const odd = setting({ key: 'EXAMPLE_ODD', file_set: true, file_value: 'kept#as-is' })

    it('does not fault a value the file already holds', () => {
        expect(draftProblem(odd, initialDraft([odd]))).toBe('')
    })

    it('faults it once the reader changes it to another bad one', () => {
        expect(draftProblem(odd, { EXAMPLE_ODD: 'still#bad' })).not.toBe('')
    })

    it('faults a typed secret and ignores a setting that has no input', () => {
        expect(draftProblem(secret, { EXAMPLE_SECRET: 'pa$$' })).not.toBe('')
        const twice = setting({ key: 'EXAMPLE_TWICE', duplicated: true })
        expect(draftProblem(twice, { EXAMPLE_TWICE: 'pa$$' })).toBe('')
    })
})

describe('settingGroups', () => {
    it('keeps the order the server lists groups and settings in', () => {
        const rows = [
            setting({ key: 'B_ONE', group: 'Second' }),
            setting({ key: 'A_ONE', group: 'First' }),
            setting({ key: 'B_TWO', group: 'Second' }),
        ]
        expect(settingGroups(rows).map(group => [group.name, group.settings.map(row => row.key)])).toEqual([
            ['Second', ['B_ONE', 'B_TWO']],
            ['First', ['A_ONE']],
        ])
    })
})

describe('serverText', () => {
    it('shows a text holding message syntax as it came', () => {
        translate.mockClear()
        expect(serverText('Sent to ops@example.org')).toBe('Sent to ops@example.org')
        expect(serverText('One {or} other | more')).toBe('One {or} other | more')
        expect(translate).not.toHaveBeenCalled()
        expect(serverText('Plain text.')).toBe('Plain text.')
        expect(translate).toHaveBeenCalledTimes(1)
    })
})

describe('unavailableText', () => {
    const base = { list_version: null, reported_at: null, settings: [] }

    it('is empty when a change can be requested', () => {
        expect(unavailableText({ ...base, available: true, unavailable_reason: null, file_readable: true })).toBe('')
    })

    it('says so when the agent could not read the file', () => {
        expect(unavailableText({ ...base, available: true, unavailable_reason: null, file_readable: false })).not.toBe('')
    })

    it('words every reason, known or not', () => {
        for (const reason of ['host_tier_off', 'agent_missing', 'agent_unable', 'something_new']) {
            const text = unavailableText({ ...base, available: false, unavailable_reason: reason, file_readable: null })
            expect(text).not.toBe('')
        }
    })
})

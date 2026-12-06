/**
 * The Configuration section's form logic: what a draft of setting values changes, and what is wrong with one.
 *
 * A draft holds one entry per setting, seeded from what the host agent reports of `.env`. A change is whatever
 * differs from that seed: an emptied entry clears the setting, anything else sets it. A secret's value is never
 * served, so its entry starts empty and an empty entry means "leave it"; clearing one is asked for separately.
 *
 * The checks here are the ones a typist trips over, shown beside the input before anything is sent. The server
 * and the host agent each check every value again against the setting's kind, and theirs is the decision.
 *
 * @package    epicurrents-platform
 */

import type { ConfigurableSetting, MaintenanceConfiguration } from '#api/maintenance'
import { t } from '#i18n'

const SCOPE = 'MaintenanceConfiguration'

/** What a change request carries: values to set, settings whose line is removed, and the window when one was typed. */
export interface ConfigurationChange {
    set: Record<string, string>
    clear: string[]
    verify_window_minutes?: number
}

/** One line of the review: a setting and what happens to it. `value` is null for a secret, which is never shown. */
export interface ChangeLine {
    setting: ConfigurableSetting
    action: 'set' | 'clear'
    value: string | null
}

/** What the form writes for a boolean; the server takes these among other spellings. */
export const BOOLEAN_ON = 'True'
export const BOOLEAN_OFF = 'False'

/** Characters no value may hold, since `.env` is read by a shell, by compose and by the settings alike. */
const FORBIDDEN = /[$#\\'"`]/
/** The longest value the server writes. */
const MAX_LENGTH = 500

const TRUTHY = new Set(['true', 'yes', 'on', '1'])
const FALSY = new Set(['false', 'no', 'off', '0'])

/** Characters the message compiler reads as syntax; a text holding one is shown as it came. */
const MESSAGE_SYNTAX = /[{}@|]/

/**
 * A label, group name or description the server sent, translated where a translation exists. The English text is
 * the key, as everywhere else, so the description a translator sees is the comment in `.env.example`.
 */
export function serverText (text: string): string {
    return MESSAGE_SYNTAX.test(text) ? text : t(text, SCOPE)
}

/** A draft entry as text: a number input binds a number, and NaN once it is emptied. */
export function draftText (raw: unknown): string {
    if (typeof raw === 'number') {
        return Number.isFinite(raw) ? String(raw) : ''
    }
    return typeof raw === 'string' ? raw : ''
}

/**
 * The entry a setting starts with: the file's value, empty for an unset setting and for every secret. A boolean is
 * spelled the way the form's choice spells it, and one the form cannot read starts empty.
 */
export function baseline (setting: ConfigurableSetting): string {
    if (setting.secret || !setting.file_set || setting.file_value === null) {
        return ''
    }
    if (setting.kind === 'boolean') {
        const spelled = setting.file_value.toLowerCase()
        if (TRUTHY.has(spelled)) {
            return BOOLEAN_ON
        }
        return FALSY.has(spelled) ? BOOLEAN_OFF : ''
    }
    return setting.file_value
}

/** Whether the agent would refuse a change of this setting, so the form does not offer one. */
export function isLocked (setting: ConfigurableSetting): boolean {
    return setting.on_agent === false || setting.duplicated
}

/** A fresh draft for every setting. */
export function initialDraft (settings: ConfigurableSetting[]): Record<string, unknown> {
    const draft: Record<string, unknown> = {}
    for (const setting of settings) {
        draft[setting.key] = baseline(setting)
    }
    return draft
}

/**
 * What the draft changes, in the order the settings are listed. `clearing` names the secrets whose line is to be
 * removed; a secret with a new value typed is set whatever `clearing` says.
 */
export function changeLines (
    settings: ConfigurableSetting[],
    draft: Record<string, unknown>,
    clearing: Record<string, boolean> = {},
): ChangeLine[] {
    const lines: ChangeLine[] = []
    for (const setting of settings) {
        if (isLocked(setting)) {
            continue
        }
        const value = draftText(draft[setting.key])
        if (setting.secret) {
            if (value !== '') {
                lines.push({ setting, action: 'set', value: null })
            } else if (clearing[setting.key] && setting.file_set) {
                lines.push({ setting, action: 'clear', value: null })
            }
            continue
        }
        if (value === baseline(setting)) {
            continue
        }
        if (value !== '') {
            lines.push({ setting, action: 'set', value })
        } else if (setting.file_set) {
            lines.push({ setting, action: 'clear', value: null })
        }
    }
    return lines
}

/**
 * The request body's `set` and `clear` for a draft, with the confirmation window when `windowMinutes` holds one.
 * An empty window field reads as NaN, which leaves the window to the deployment's default.
 */
export function configurationChange (
    settings: ConfigurableSetting[],
    draft: Record<string, unknown>,
    clearing: Record<string, boolean> = {},
    windowMinutes: number = Number.NaN,
): ConfigurationChange {
    const change: ConfigurationChange = { set: {}, clear: [] }
    if (!Number.isNaN(windowMinutes)) {
        change.verify_window_minutes = windowMinutes
    }
    for (const line of changeLines(settings, draft, clearing)) {
        if (line.action === 'set') {
            change.set[line.setting.key] = draftText(draft[line.setting.key])
        } else {
            change.clear.push(line.setting.key)
        }
    }
    return change
}

/** What is wrong with a typed value, worded for the reader, or an empty string. An empty value is never wrong here. */
export function valueProblem (setting: ConfigurableSetting, raw: unknown): string {
    const value = draftText(raw)
    if (value === '') {
        return ''
    }
    if (value !== value.trim()) {
        return t('The value cannot start or end with a space.', SCOPE)
    }
    if (FORBIDDEN.test(value)) {
        return t('The value cannot contain any of $ # \\ \' " `.', SCOPE)
    }
    if (value.length > MAX_LENGTH) {
        return t('The value is longer than {max} characters.', SCOPE, { max: MAX_LENGTH })
    }
    if (setting.kind === 'integer') {
        const number = Number(value)
        const minimum = setting.minimum ?? Number.MIN_SAFE_INTEGER
        const maximum = setting.maximum ?? Number.MAX_SAFE_INTEGER
        if (!/^\d+$/.test(value) || number < minimum || number > maximum) {
            return t('The value is a whole number from {min} to {max}.', SCOPE, {
                min: setting.minimum ?? 0,
                max: setting.maximum ?? '',
            })
        }
    }
    if (setting.kind === 'hostname_list') {
        const entries = value.split(',')
        const missing = setting.require.filter(name => !entries.includes(name))
        if (missing.length) {
            return t('The list has to keep {names}, comma-separated and without spaces.', SCOPE, {
                names: missing.join(', '),
            })
        }
    }
    return ''
}

/**
 * What is wrong with a setting's draft entry, or an empty string. An entry the reader has not changed is never
 * wrong: a value already in the file that the form would not accept must not hold every other change back.
 */
export function draftProblem (setting: ConfigurableSetting, draft: Record<string, unknown>): string {
    const raw = draft[setting.key]
    if (isLocked(setting) || (!setting.secret && draftText(raw) === baseline(setting))) {
        return ''
    }
    return valueProblem(setting, raw)
}

/** The settings by group, groups and settings both in the order the server lists them. */
export function settingGroups (settings: ConfigurableSetting[]): { name: string, settings: ConfigurableSetting[] }[] {
    const groups: { name: string, settings: ConfigurableSetting[] }[] = []
    for (const setting of settings) {
        let group = groups.find(candidate => candidate.name === setting.group)
        if (!group) {
            group = { name: setting.group, settings: [] }
            groups.push(group)
        }
        group.settings.push(setting)
    }
    return groups
}

/** Why no change can be requested, from the token the server reports; an empty string when one can. */
export function unavailableText (configuration: MaintenanceConfiguration): string {
    if (configuration.available) {
        return configuration.file_readable === false
            ? t('The host agent could not read the configuration file, so its values are not shown and no change can be requested. An operator needs to check the file on the host.', SCOPE)
            : ''
    }
    switch (configuration.unavailable_reason) {
        case 'host_tier_off':
            return t('Settings are changed by the host agent, and remote updates are disabled on this deployment.', SCOPE)
        case 'agent_missing':
            return t('Settings are changed by the host agent, which is not installed.', SCOPE)
        case 'agent_unable':
            return t('The installed host agent cannot change settings yet. It can once an update brings a newer agent.', SCOPE)
        default:
            return t('Settings cannot be changed from here at the moment.', SCOPE)
    }
}

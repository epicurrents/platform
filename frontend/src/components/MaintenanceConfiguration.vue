<script setup lang="ts">
/**
 * The Configuration section of the Maintenance tab: the settings a superuser may change, and the form that
 * requests a change.
 *
 * Staff read every setting with what the configuration file holds for it; a secret is shown as set or not set and
 * never as a value. Each setting's description is the comment above its key in `.env.example`, shown when its
 * info button is pressed. A superuser switches the section into a form, edits any number of settings, and reviews
 * the change before confirming it with a step-up: the request names what is set and what is cleared, the host
 * agent restarts the services with the new values, and the job then waits for a confirmation like an update.
 *
 * The form sends only what differs from what the file holds. A secret's input starts empty and an empty input
 * leaves the secret alone; removing one is a tick of its own. A setting the host agent would refuse, because its
 * list does not carry it yet or the file holds the key twice, is shown without an input.
 *
 * @package    epicurrents-platform
 */
import { computed, onMounted, reactive, ref, watch } from 'vue'
import StepUpFields from '#components/StepUpFields.vue'
import {
    fetchConfiguration,
    requestConfiguration,
    type ConfigurableSetting,
    type MaintenanceConfiguration,
    type MaintenanceJob,
    type StepUpInfo,
} from '#api/maintenance'
import { useDialog } from '#composables/useDialog'
import { t } from '#i18n'
import {
    BOOLEAN_OFF,
    BOOLEAN_ON,
    baseline,
    changeLines,
    configurationChange,
    draftProblem,
    initialDraft,
    isLocked,
    serverText,
    settingGroups,
    unavailableText,
    type ChangeLine,
} from '#lib/maintenanceConfiguration'
import { stepUpBody } from '#lib/stepUp'

const SCOPE = 'MaintenanceConfiguration'

/** The settings the test mail checks; their group offers the test beside its heading. */
const MAIL_PREFIX = 'EMAIL_'

const props = defineProps<{
    /** Whether the caller may request a change: a superuser. */
    canWrite: boolean
    /** How the caller confirms, from the maintenance status. */
    stepUp: StepUpInfo
    /** A job is in flight, so a host-tier request would be refused. */
    busy: boolean
    /** Changes whenever the job list does; the section reads the configuration again then. */
    refreshKey: string
    /** Whether the test mail can be requested now. */
    canTestMail: boolean
}>()

const emit = defineEmits<{
    /** A change was accepted; carries the job that applies it. */
    requested: [job: MaintenanceJob]
    /** The reader asked for the test mail. */
    testMail: []
}>()

const configuration = ref<MaintenanceConfiguration | null>(null)
const editing = ref(false)
/** One entry per setting, keyed by its name; see `initialDraft`. */
const draft = reactive<Record<string, unknown>>({})
/** The secrets whose stored value is to be removed. */
const clearing = reactive<Record<string, boolean>>({})
/** The settings whose description is open. */
const expanded = reactive<Record<string, boolean>>({})
const credentials = reactive({ password: '', totp_code: '' })
/** The confirmation window in minutes; NaN leaves the deployment's default standing. */
const windowForm = reactive<{ minutes: number }>({ minutes: Number.NaN })
const reviewDialog = useDialog()

const settings = computed(() => configuration.value?.settings ?? [])
const groups = computed(() => settingGroups(settings.value))
const unavailable = computed(() => (configuration.value ? unavailableText(configuration.value) : ''))
const lines = computed(() => changeLines(settings.value, draft, clearing))
const hasProblem = computed(() => settings.value.some(setting => draftProblem(setting, draft) !== ''))
const canEdit = computed(() => props.canWrite && unavailable.value === '' && !props.busy && props.stepUp.available)
const canReview = computed(() => lines.value.length > 0 && !hasProblem.value)
const windowValid = computed(() => {
    const minutes = windowForm.minutes
    return Number.isNaN(minutes) || (Number.isInteger(minutes) && minutes >= 5 && minutes <= 1440)
})

/** Read the settings. A failure hides the section: a release rolled back under this page may not serve them. */
async function load () {
    try {
        configuration.value = await fetchConfiguration()
    } catch {
        configuration.value = null
    }
}

function resetForm () {
    for (const key of Object.keys(draft)) {
        delete draft[key]
    }
    for (const key of Object.keys(clearing)) {
        delete clearing[key]
    }
    Object.assign(draft, initialDraft(settings.value))
    credentials.password = ''
    credentials.totp_code = ''
    windowForm.minutes = Number.NaN
}

function startEditing () {
    resetForm()
    editing.value = true
}

function stopEditing () {
    editing.value = false
    resetForm()
    // The reads skipped while the form was open.
    load()
}

function toggleDescription (setting: ConfigurableSetting) {
    expanded[setting.key] = !expanded[setting.key]
}

function isMailGroup (group: { settings: ConfigurableSetting[] }) {
    return group.settings.some(setting => setting.key.startsWith(MAIL_PREFIX))
}

function requestTestMail () {
    emit('testMail')
}

/** What the file holds for a setting, as the list shows it. Without a report the running value stands in. */
function shownValue (setting: ConfigurableSetting) {
    const isSet = setting.file_set ?? setting.running_set
    if (!isSet) {
        return t('Not set', SCOPE)
    }
    if (setting.secret) {
        return t('Set', SCOPE)
    }
    return (setting.file_set === null ? setting.running_value : setting.file_value) ?? t('Set', SCOPE)
}

/** What the running services hold, said only where it differs from the file. */
function runningNote (setting: ConfigurableSetting) {
    if (!setting.differs) {
        return ''
    }
    if (setting.secret || setting.running_value === null) {
        return setting.running_set
            ? t('The running services hold a value the file does not; a restart is pending.', SCOPE)
            : t('The running services do not hold this yet; a restart is pending.', SCOPE)
    }
    return t('The running services still use {value}; a restart is pending.', SCOPE, { value: setting.running_value })
}

function lockedNote (setting: ConfigurableSetting) {
    if (setting.duplicated) {
        return t('The configuration file holds this setting more than once. The extra lines have to be removed on the host before it can be changed here.', SCOPE)
    }
    if (setting.on_agent === false) {
        return t('The host agent does not know this setting yet. It can be changed here once an update brings a newer agent.', SCOPE)
    }
    return ''
}

function problem (setting: ConfigurableSetting) {
    return draftProblem(setting, draft)
}

function inputKind (setting: ConfigurableSetting) {
    if (setting.kind === 'boolean' || setting.kind === 'choice') {
        return setting.kind
    }
    if (setting.secret) {
        return 'secret'
    }
    return setting.kind === 'integer' ? 'integer' : 'text'
}

/** What a review line says the setting becomes. */
function lineText (line: ChangeLine) {
    const label = serverText(line.setting.label)
    if (line.action === 'clear') {
        return t('{label}: removed, so the default applies', SCOPE, { label })
    }
    if (line.value === null) {
        return t('{label}: a new value', SCOPE, { label })
    }
    const before = baseline(line.setting)
    if (before === '') {
        return t('{label}: {value}', SCOPE, { label, value: line.value })
    }
    return t('{label}: {before} becomes {value}', SCOPE, { label, before, value: line.value })
}

function openReview () {
    if (!canReview.value) {
        return
    }
    credentials.password = ''
    credentials.totp_code = ''
    reviewDialog.show()
}

async function confirmChange () {
    if (!canReview.value || !windowValid.value) {
        return
    }
    const change = configurationChange(settings.value, draft, clearing)
    const job = await reviewDialog.run(
        () => requestConfiguration({
            ...change,
            ...(Number.isNaN(windowForm.minutes) ? {} : { verify_windowFormminutes: windowForm.minutes }),
            ...stepUpBody(credentials),
        }),
        // The server words every refusal, naming the setting and never the value.
        { fallback: t('The change could not be requested.', SCOPE) },
    )
    if (!job) {
        return
    }
    editing.value = false
    resetForm()
    emit('requested', job)
}

// A settled job may have rewritten the file. An open form keeps the values it was seeded from.
watch(() => props.refreshKey, () => {
    if (!editing.value) {
        load()
    }
})

onMounted(load)
</script>

<template>
    <section v-if="configuration && settings.length" class="configuration-section">
        <div class="section-header">
            <h2>{{ t('Configuration', SCOPE) }}</h2>
            <wa-button v-if="canWrite && !editing"
                appearance="plain"
                :disabled="!canEdit"
                size="s"
                variant="brand"
                @click="startEditing"
            >
                <wa-icon name="pencil" slot="start"></wa-icon>
                {{ t('Change settings', SCOPE) }}
            </wa-button>
        </div>
        <p class="configuration-hint">
            {{ t('The settings of this deployment that can be changed without a shell. A change restarts the services with the new values and then waits for a confirmation; without one it is taken back.', SCOPE) }}
        </p>
        <wa-callout v-if="unavailable" variant="neutral">
            {{ unavailable }}
        </wa-callout>
        <p v-else-if="canWrite && busy && !editing" class="configuration-hint">
            {{ t('A change can be requested once the current job finishes.', SCOPE) }}
        </p>

        <div v-for="group in groups" :key="group.name" class="configuration-group">
            <div class="configuration-group-header">
                <h3>{{ serverText(group.name) }}</h3>
                <wa-button v-if="canWrite && !editing && isMailGroup(group)"
                    appearance="plain"
                    :disabled="!canTestMail"
                    size="s"
                    @click="requestTestMail"
                >
                    <wa-icon name="envelope" slot="start"></wa-icon>
                    {{ t('Send a test mail', SCOPE) }}
                </wa-button>
            </div>
            <div class="list-rows">
                <div v-for="setting in group.settings" :key="setting.key" class="list-row">
                    <div class="setting-row">
                        <div class="setting-head">
                            <div class="setting-text">
                                <span class="list-row-name">{{ serverText(setting.label) }}</span>
                                <code class="setting-key">{{ setting.key }}</code>
                            </div>
                            <span v-if="!editing || isLocked(setting)" class="setting-value">
                                {{ shownValue(setting) }}
                            </span>
                            <wa-button
                                appearance="plain"
                                :aria-expanded="expanded[setting.key] ? 'true' : 'false'"
                                size="s"
                                :title="t('What this setting does', SCOPE)"
                                @click="toggleDescription(setting)"
                            >
                                <wa-icon :label="t('What this setting does', SCOPE)" name="circle-info"></wa-icon>
                            </wa-button>
                        </div>
                        <p v-if="expanded[setting.key]" class="setting-description">
                            {{ serverText(setting.description) }}
                        </p>
                        <p v-if="runningNote(setting)" class="setting-note">
                            {{ runningNote(setting) }}
                        </p>
                        <p v-if="lockedNote(setting)" class="setting-note">
                            {{ lockedNote(setting) }}
                        </p>
                        <template v-if="editing && !isLocked(setting)">
                            <wa-select v-if="inputKind(setting) === 'boolean'"
                                :label="serverText(setting.label)"
                                :placeholder="t('Not set, so the default applies', SCOPE)"
                                size="s"
                                with-clear
                                v-wa="[draft, setting.key]"
                            >
                                <wa-option :value="BOOLEAN_ON">{{ t('On', SCOPE) }}</wa-option>
                                <wa-option :value="BOOLEAN_OFF">{{ t('Off', SCOPE) }}</wa-option>
                            </wa-select>
                            <wa-select v-else-if="inputKind(setting) === 'choice'"
                                :label="serverText(setting.label)"
                                :placeholder="t('Not set, so the default applies', SCOPE)"
                                size="s"
                                with-clear
                                v-wa="[draft, setting.key]"
                            >
                                <wa-option v-for="choice in setting.choices" :key="choice" :value="choice">
                                    {{ choice }}
                                </wa-option>
                            </wa-select>
                            <template v-else-if="inputKind(setting) === 'secret'">
                                <wa-input
                                    autocomplete="new-password"
                                    :label="serverText(setting.label)"
                                    password-toggle
                                    :placeholder="setting.file_set ? t('Unchanged', SCOPE) : t('Not set', SCOPE)"
                                    size="s"
                                    type="password"
                                    v-wa="[draft, setting.key]"
                                ></wa-input>
                                <wa-checkbox v-if="setting.file_set" size="s" v-wa="[clearing, setting.key]">
                                    {{ t('Remove the stored value', SCOPE) }}
                                </wa-checkbox>
                            </template>
                            <wa-input v-else-if="inputKind(setting) === 'integer'"
                                :label="serverText(setting.label)"
                                :max="setting.maximum ?? undefined"
                                :min="setting.minimum ?? undefined"
                                :placeholder="t('Not set, so the default applies', SCOPE)"
                                size="s"
                                type="number"
                                v-wa="[draft, setting.key]"
                            ></wa-input>
                            <wa-input v-else
                                autocapitalize="off"
                                autocomplete="off"
                                :label="serverText(setting.label)"
                                :placeholder="t('Not set, so the default applies', SCOPE)"
                                size="s"
                                spellcheck="false"
                                v-wa="[draft, setting.key]"
                            ></wa-input>
                            <p v-if="problem(setting)" class="setting-problem">
                                {{ problem(setting) }}
                            </p>
                        </template>
                    </div>
                </div>
            </div>
        </div>

        <div v-if="editing" class="configuration-actions">
            <span class="configuration-count">
                {{ t('{count} setting(s) changed', SCOPE, { count: lines.length }) }}
            </span>
            <wa-button appearance="plain" size="s" @click="stopEditing">
                {{ t('Discard', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="plain"
                :disabled="!canReview"
                size="s"
                variant="brand"
                @click="openReview"
            >
                <wa-icon name="check" slot="start"></wa-icon>
                {{ t('Review the change', SCOPE) }}
            </wa-button>
        </div>
    </section>

    <wa-dialog
        :label="t('Change settings', SCOPE)"
        :open="reviewDialog.open.value"
        @wa-hide.self="reviewDialog.onHide"
    >
        <div class="configuration-form">
            <wa-callout v-if="reviewDialog.error.value" variant="danger">
                {{ reviewDialog.error.value }}
            </wa-callout>
            <ul class="configuration-lines">
                <li v-for="line in lines" :key="line.setting.key">
                    {{ lineText(line) }}
                </li>
            </ul>
            <wa-callout variant="warning">
                {{ t('The services are restarted with these values, which interrupts the platform for a moment. The change then waits for your confirmation: check that the platform still works, and that you can still sign in, before you confirm. Without a confirmation the previous values are restored when the window closes.', SCOPE) }}
            </wa-callout>
            <wa-input
                :hint="t('Minutes to wait for the confirmation, from 5 to 1440. Empty, the deployment default applies.', SCOPE)"
                :label="t('Confirmation window (in minutes)', SCOPE)"
                max="1440"
                min="5"
                type="number"
                v-wa="[windowForm, 'minutes']"
            ></wa-input>
            <StepUpFields :credentials="credentials" :step-up="stepUp" />
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="reviewDialog.busy.value"
                variant="neutral"
                @click="reviewDialog.close"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :disabled="!canReview || !windowValid || !stepUp.available"
                :loading="reviewDialog.busy.value"
                variant="brand"
                @click="confirmChange"
            >
                {{ t('Apply the change', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>
</template>

<style scoped>
.configuration-section {
    margin-bottom: var(--wa-space-xl);
}

.configuration-hint {
    color: var(--wa-color-text-quiet);
    font-size: var(--wa-font-size-s);
    margin: 0 0 var(--wa-space-s);
}

.configuration-group {
    margin-top: var(--wa-space-m);
}

.configuration-group-header {
    align-items: center;
    display: flex;
    justify-content: space-between;
    min-height: var(--wa-space-2xl);
}

.configuration-group-header h3 {
    font-size: var(--wa-font-size-m);
    margin: 0;
}

.setting-row {
    display: flex;
    flex: 1;
    flex-direction: column;
    gap: var(--wa-space-2xs);
    min-width: 0;
    padding: var(--wa-space-2xs) 0;
}

.setting-head {
    align-items: center;
    display: flex;
    gap: var(--wa-space-s);
}

.setting-text {
    display: flex;
    flex: 1;
    flex-direction: column;
    min-width: 0;
}

.setting-key {
    color: var(--wa-color-text-quiet);
    font-size: var(--wa-font-size-xs);
}

.setting-value {
    font-size: var(--wa-font-size-s);
    max-width: 50%;
    overflow-wrap: anywhere;
    text-align: right;
}

.setting-description,
.setting-note {
    color: var(--wa-color-text-quiet);
    font-size: var(--wa-font-size-s);
    margin: 0;
}

.setting-problem {
    color: var(--wa-color-danger-on-quiet);
    font-size: var(--wa-font-size-s);
    margin: 0;
}

.configuration-actions {
    align-items: center;
    display: flex;
    gap: var(--wa-space-xs);
    justify-content: flex-end;
    margin-top: var(--wa-space-m);
}

.configuration-count {
    color: var(--wa-color-text-quiet);
    font-size: var(--wa-font-size-s);
    margin-right: auto;
}

.configuration-form {
    display: flex;
    flex-direction: column;
    gap: var(--wa-space-s);
}

.configuration-lines {
    margin: 0;
    overflow-wrap: anywhere;
    padding-left: var(--wa-space-l);
}
</style>

<script setup lang="ts">
/**
 * One maintenance job: its timeline, its output or log, and the actions its state allows.
 *
 * Polls while the job is in flight, and while a confirmation or rollback it
 * asked for waits for the agent to act on it, backing off as nothing
 * changes. The confirmation window counts down from the server's deadline
 * against the server's clock, so a browser whose clock is off still shows the
 * right remaining time. Confirm is the page's primary action; Roll back is a
 * danger action behind a dialog that says what is lost, and asks for an
 * explicit acknowledgement when the restore brings back erased accounts.
 * "Mark as failed" frees the one-job slot from a job whose executor is gone.
 *
 * Two operations have a confirmation window, an update and a change of
 * settings, and the page words each as what it is. A change of settings never
 * touches the database, so its rollback loses nothing and asks for no
 * acknowledgement, and it can be taken back only until it is confirmed.
 *
 * @package    epicurrents-platform
 */
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import ErasureAcknowledgement from '#components/ErasureAcknowledgement.vue'
import JobStateBadge from '#components/JobStateBadge.vue'
import StepUpFields from '#components/StepUpFields.vue'
import {
    abandonJob,
    approveJob,
    cancelJob,
    erasureConflict,
    fetchChangeToken,
    fetchJob,
    fetchJobLog,
    rollbackJob,
    verifyJob,
    type JobLog,
    type MaintenanceJob,
} from '#api/maintenance'
import { useDialog } from '#composables/useDialog'
import { usePolling } from '#composables/usePolling'
import { t } from '#i18n'
import { type AnsiSegment, ansiSegments } from '#lib/ansi'
import { formatDateTime } from '#lib/datetime'
import { errorDetail } from '#lib/http'
import { needsAgentStatus } from '#lib/maintenanceJobs'
import { jobReasonLabel } from '#lib/maintenanceLabels'
import { stepUpBody } from '#lib/stepUp'
import { showToast } from '#lib/toast'
import { setPageTitle } from '#router'
import { useAuthStore } from '#stores/auth'
import { useMaintenanceStore } from '#stores/maintenance'

const SCOPE = 'AdminMaintenanceJobView'

const authStore = useAuthStore()
const maintenanceStore = useMaintenanceStore()
const route = useRoute()
const router = useRouter()

/** Follows the route, so moving from one job to another reuses the page with the right id. */
const jobId = computed(() => String(route.params.id))

const job = ref<MaintenanceJob | null>(null)
const log = ref<JobLog | null>(null)
const outputRef = ref<HTMLElement | null>(null)
const loading = ref(true)
const loadError = ref('')

const canWrite = computed(() => authStore.isSuperuser)
/** The status says how this account confirms; before it has loaded, the account itself says the same. */
const stepUp = computed(() => maintenanceStore.status?.step_up ?? authStore.stepUp)

const approveDialog = useDialog()
const verifyDialog = useDialog()
const rollbackDialog = useDialog()
const cancelDialog = useDialog()
const abandonDialog = useDialog()
const credentials = reactive({ password: '', totp_code: '' })
/** Set once a rollback came back asking for erasures to be acknowledged: how many accounts it brings back. */
const erasures = ref<number | null>(null)
const erasureAck = reactive({ acknowledged: false })

/** Server clock minus browser clock, in milliseconds, from the last status read. */
const clockOffset = ref(0)
const now = ref(Date.now())
let clockTimer: ReturnType<typeof setInterval> | undefined
/** Sequence of the newest job read; an older answer landing later is dropped. */
let loadSeq = 0

/** The operations with a verification window; the confirm and roll-back actions belong to them alone. */
const UPDATE_OPERATION = 'platform.update'
const CONFIGURE_OPERATION = 'platform.configure'

/** A host request the agent has claimed publishes its first step; from then on it cannot be withdrawn. */
const canCancel = computed(() => {
    return awaitingApproval.value || (job.value?.state === 'requested' && !job.value.step)
})
/** A restore of the database waits for a superuser other than the one who requested it. */
const awaitingApproval = computed(() => job.value?.state === 'awaiting_approval')
const canApprove = computed(() => {
    return awaitingApproval.value && job.value?.requested_by !== authStore.user?.username
})
const isUpdate = computed(() => job.value?.operation === UPDATE_OPERATION)
const isConfigure = computed(() => job.value?.operation === CONFIGURE_OPERATION)
const hasWindow = computed(() => isUpdate.value || isConfigure.value)
const verifyPending = computed(() => {
    return job.value?.state === 'awaiting_verification' && job.value.verify_requested_at !== null
})
const rollbackPending = computed(() => {
    const current = job.value
    if (!current || current.rollback_requested_at === null || rollbackRefused(current)) {
        return false
    }
    return current.state === 'awaiting_verification' || current.state === 'succeeded'
})
/** Whether the agent refused a rollback of this confirmed update, because it could not keep the database. */
function rollbackRefused (current: MaintenanceJob) {
    return current.state === 'succeeded' && current.reason === 'refused_code_only'
}

const canVerify = computed(() => {
    const current = job.value
    if (!hasWindow.value || !current || current.state !== 'awaiting_verification') {
        return false
    }
    if (current.verify_requested_at !== null || current.rollback_requested_at !== null) {
        return false
    }
    return secondsLeft.value === null || secondsLeft.value > 0
})
const canRollback = computed(() => {
    const current = job.value
    if (!hasWindow.value || !current || current.rollback_requested_at !== null) {
        return false
    }
    if (current.state === 'awaiting_verification') {
        return current.verify_requested_at === null
    }
    // A confirmed change of settings is taken back by requesting another change.
    return isUpdate.value && current.state === 'succeeded' && current.snapshot !== ''
})
/**
 * Whether the executor of an in-flight job is gone, which is when the server lets it be abandoned: a worker job at
 * any time, a host job only while the agent is absent or has stopped reporting.
 */
const canAbandon = computed(() => {
    const current = job.value
    if (!current?.in_flight) {
        return false
    }
    if (current.executor !== 'host') {
        return true
    }
    const agent = maintenanceStore.status?.agent
    return agent !== undefined && (!agent.installed || agent.stale === true)
})
/** An update that applied no migration is rolled back with the database kept; the dialog says which it is. */
const keepsDatabase = computed(() => job.value?.migrations_applied === false)

const confirmLabel = computed(() => (isConfigure.value ? t('Confirm change', SCOPE) : t('Confirm update', SCOPE)))

/** Seconds left in the confirmation window, or null when there is none. */
const secondsLeft = computed(() => {
    if (!job.value?.verify_deadline || job.value.state !== 'awaiting_verification') {
        return null
    }
    const deadline = Date.parse(job.value.verify_deadline)
    return Math.max(0, Math.round((deadline - (now.value + clockOffset.value)) / 1000))
})

const countdown = computed(() => {
    const seconds = secondsLeft.value
    if (seconds === null) {
        return ''
    }
    const minutes = Math.floor(seconds / 60)
    const rest = seconds % 60
    return `${minutes}:${String(rest).padStart(2, '0')}`
})

/** What an update did to the database, once the agent has reported it. */
function databaseEffect (migrationsApplied: boolean | null) {
    if (migrationsApplied === null) {
        return null
    }
    return migrationsApplied
        ? t('Migrated by this update; a rollback restores it', SCOPE)
        : t('Unchanged by this update; a rollback keeps it', SCOPE)
}

/**
 * The operation's label. A rollback of the release that added the labels restores an API without them while this
 * page stays open on the newer bundle, so the key stands in, as do bare argument names.
 */
function operationName (current: MaintenanceJob) {
    return current.operation_label || current.operation
}

/** An argument as the reader would have entered it. */
function argValue (value: unknown) {
    if (value === null || value === undefined || value === '') {
        return t('Default', SCOPE)
    }
    if (typeof value === 'boolean') {
        return value ? t('Yes', SCOPE) : t('No', SCOPE)
    }
    if (Array.isArray(value)) {
        return value.map(String).join(', ')
    }
    if (typeof value === 'object') {
        return JSON.stringify(value)
    }
    return String(value)
}

/** Shown for a detail a running host job has not reported yet. */
const NOT_YET = '—'

const facts = computed(() => {
    const current = job.value
    if (!current) {
        return []
    }
    const isUpdate = current.operation === UPDATE_OPERATION
    // A running host job reports its details one by one. Listing them all from the start keeps the log below them
    // from moving down the page while the reader watches it.
    const reserve = current.in_flight && current.executor === 'host'
    const rows: { key: string, label: string, value: string }[] = [
        {
            key: 'executor',
            label: t('Executor', SCOPE),
            value: current.executor === 'host' ? t('Host agent', SCOPE) : t('Worker', SCOPE),
        },
        { key: 'requested_by', label: t('Requested by', SCOPE), value: current.requested_by ?? t('Unknown', SCOPE) },
        { key: 'requested', label: t('Requested', SCOPE), value: formatDateTime(current.created_at) },
    ]
    if (current.approved_by) {
        rows.push({ key: 'approved_by', label: t('Approved by', SCOPE), value: current.approved_by })
    }
    const add = (label: string, value: string | null | undefined, reserved = reserve) => {
        if (value) {
            rows.push({ key: label, label, value })
        } else if (reserved) {
            rows.push({ key: label, label, value: NOT_YET })
        }
    }
    add(t('Started', SCOPE), current.started_at ? formatDateTime(current.started_at) : null)
    add(t('Finished', SCOPE), current.finished_at ? formatDateTime(current.finished_at) : null, false)
    add(t('Step', SCOPE), current.step)
    add(t('Reason', SCOPE), current.reason ? jobReasonLabel(current.reason) : null, false)
    add(t('Target version', SCOPE), current.target_version)
    add(t('Version before', SCOPE), current.installed_version_before)
    add(t('Running version', SCOPE), current.running_version, reserve && isUpdate)
    add(t('Snapshot', SCOPE), current.snapshot)
    add(
        isUpdate ? t('Post-update snapshot', SCOPE) : t('Safety snapshot', SCOPE),
        current.post_snapshot,
        false,
    )
    if (isUpdate) {
        add(t('Database', SCOPE), databaseEffect(current.migrations_applied))
    }
    // An argument may share its title with a detail above, a rollback's snapshot for one, so its key is its own.
    for (const [name, value] of Object.entries(current.args)) {
        rows.push({
            key: `arg:${name}`,
            label: current.arg_labels?.[name] ?? name.replace(/_/g, ' '),
            value: argValue(value),
        })
    }
    return rows
})

const outputText = computed(() => {
    if (log.value) {
        return log.value.log
    }
    return job.value?.output ?? ''
})

/** The output as styled runs: update.sh and the agent colour their lines for a terminal. */
const outputSegments = computed(() => ansiSegments(outputText.value))

/** Within this many pixels of the end, the reader is following the output rather than reading back through it. */
const FOLLOW_SLACK = 24

/**
 * Whether the reader is following the end of the output, as a terminal does, rather than reading back through it.
 * Kept as a flag set by the reader's own scrolling, not measured when text arrives: after a reload the text can arrive
 * before its box is drawn, and the box then first appears scrolled to the top.
 */
const followingOutput = ref(true)

function onOutputScroll () {
    const box = outputRef.value
    if (box) {
        followingOutput.value = box.scrollHeight - box.scrollTop - box.clientHeight <= FOLLOW_SLACK
    }
}

/** Keep the end of the output in view as it grows, and when its box first appears, while the reader follows it. */
watch([outputText, outputRef], () => {
    if (!followingOutput.value) {
        return
    }
    nextTick(() => {
        if (outputRef.value) {
            outputRef.value.scrollTop = outputRef.value.scrollHeight
        }
    })
})

function segmentClass (segment: AnsiSegment) {
    return {
        'job-output-bold': segment.bold,
        [`job-output-${segment.tone}`]: segment.tone !== null,
    }
}

function fingerprint (current: MaintenanceJob | null) {
    if (!current) {
        return ''
    }
    const marks = `${current.verify_requested_at ?? ''}:${current.rollback_requested_at ?? ''}`
    return `${current.state}:${current.step}:${current.finished_at ?? ''}:${current.verify_deadline ?? ''}:${marks}`
}

/** Whether the job may still change: in flight, waiting for approval, or holding a request the agent has yet to act on. */
function stillMoving (current: MaintenanceJob) {
    if (current.in_flight || current.state === 'awaiting_approval') {
        return true
    }
    return current.rollback_requested_at !== null && current.state === 'succeeded' && !rollbackRefused(current)
}

/** The change token as of the last full read of this job; the poll reads the job again only once it has moved. */
let seenToken: string | null = null

/**
 * Read the job, its log and when needed the status.
 *
 * @param token - the change token already asked for; taken here otherwise, before the reads, so a change that lands
 *     while they are out moves the token past what they saw.
 */
async function loadJob (token?: string): Promise<boolean> {
    const seq = ++loadSeq
    const id = jobId.value
    const current = token ?? await fetchChangeToken(id)
    const fresh = await fetchJob(id)
    let freshLog: JobLog | null = null
    if (canWrite.value) {
        // The log grows while the job runs, and the change token moves with it for a superuser.
        try {
            freshLog = await fetchJobLog(id)
        } catch {
            freshLog = null
        }
    }
    if (seq !== loadSeq) {
        return false
    }
    seenToken = current
    const changed = fingerprint(fresh) !== fingerprint(job.value)
    job.value = fresh
    log.value = freshLog
    loadError.value = ''
    setPageTitle(operationName(fresh))
    if (needsAgentStatus(fresh, changed)) {
        const status = await maintenanceStore.refreshStatus()
        if (status) {
            clockOffset.value = Date.parse(status.server_now) - Date.now()
        }
    }
    if (stillMoving(fresh)) {
        poll.start()
    } else {
        poll.stop()
    }
    return changed
}

/**
 * The poll's read: the change token, and the job once it has moved. Asking for the token is not audited and the reads
 * are, so a job left open that has stopped moving adds nothing to the trail. Reports a change of the job itself, not of
 * its log, so a running step's output does not hold the interval at its shortest.
 */
async function pollRead (): Promise<boolean> {
    if (job.value === null || loadError.value) {
        return loadJob()
    }
    const token = await fetchChangeToken(jobId.value)
    if (token === seenToken) {
        return false
    }
    return loadJob(token)
}

const poll = usePolling(pollRead, { immediate: false })

async function load () {
    poll.stop()
    seenToken = null
    job.value = null
    log.value = null
    loading.value = true
    loadError.value = ''
    try {
        await loadJob()
    } catch (err) {
        loadError.value = errorDetail(err, t('The job could not be loaded.', SCOPE))
        // A maintenance window or a restart answers with errors for a while; keep asking.
        poll.start()
    } finally {
        loading.value = false
    }
}

function goBack () {
    router.push({ name: 'admin-maintenance' })
}

function resetForm () {
    credentials.password = ''
    credentials.totp_code = ''
    erasures.value = null
    erasureAck.acknowledged = false
}

function openApprove () {
    resetForm()
    approveDialog.show()
}

function openVerify () {
    resetForm()
    verifyDialog.show()
}

function openRollback () {
    resetForm()
    rollbackDialog.show()
}

function openCancel () {
    cancelDialog.show()
}

function openAbandon () {
    resetForm()
    abandonDialog.show()
}

/** Adopt what the server answered, keep polling while it has more to report, and say so. */
async function acted (fresh: MaintenanceJob | undefined, done: string) {
    if (!fresh) {
        return
    }
    job.value = fresh
    showToast(done, 'neutral')
    if (stillMoving(fresh)) {
        poll.start()
    }
    await poll.refresh()
}

async function confirmVerify () {
    const fresh = await verifyDialog.run(
        () => verifyJob(jobId.value, stepUpBody(credentials)),
        { fallback: t('The request was refused.', SCOPE) },
    )
    await acted(fresh, isConfigure.value
        ? t('Confirmation sent. The agent keeps the new settings on its next tick.', SCOPE)
        : t('Confirmation sent. The agent completes the update on its next tick.', SCOPE))
}

/** What a request that restores the database sends: the credentials, and the acknowledgement once it was asked for. */
function restoreBody () {
    const acknowledge = erasures.value !== null && erasureAck.acknowledged
    return { ...stepUpBody(credentials), ...(acknowledge ? { acknowledge_erasures: true } : {}) }
}

/** Turn a refusal over erased accounts into the acknowledgement the dialog shows. */
function askAboutErasures (err: unknown) {
    const count = erasureConflict(err)
    if (count === null) {
        return false
    }
    erasures.value = count
    erasureAck.acknowledged = false
    return true
}

async function confirmApprove () {
    const fresh = await approveDialog.run(
        () => approveJob(jobId.value, restoreBody()),
        { fallback: t('The request was refused.', SCOPE), onError: askAboutErasures },
    )
    await acted(fresh, t('Approved. The agent starts the rollback on its next tick.', SCOPE))
}

async function confirmRollback () {
    const fresh = await rollbackDialog.run(
        () => rollbackJob(jobId.value, restoreBody()),
        { fallback: t('The request was refused.', SCOPE), onError: askAboutErasures },
    )
    await acted(fresh, isConfigure.value
        ? t('Rollback requested. The agent restores the previous settings on its next tick.', SCOPE)
        : t('Rollback requested. The agent restores the previous release on its next tick.', SCOPE))
}

async function confirmCancel () {
    const fresh = await cancelDialog.run(
        () => cancelJob(jobId.value),
        { fallback: t('The request was refused.', SCOPE) },
    )
    await acted(fresh, t('Job cancelled.', SCOPE))
}

async function confirmAbandon () {
    const fresh = await abandonDialog.run(
        () => abandonJob(jobId.value, stepUpBody(credentials)),
        { fallback: t('The request was refused.', SCOPE) },
    )
    await acted(fresh, t('Job marked as failed.', SCOPE))
}

// Another job's id while this page stays mounted. Leaving for another route
// clears the param too, and must not fetch a job called "undefined".
watch(() => route.params.id, (id, previous) => {
    if (typeof id === 'string' && id !== previous) {
        load()
    }
})

onMounted(() => {
    load()
    clockTimer = setInterval(() => {
        now.value = Date.now()
    }, 1000)
})

onBeforeUnmount(() => {
    clearInterval(clockTimer)
    // A read still out when the page is left must not set another page's title.
    loadSeq += 1
})
</script>

<template>
    <main class="page-view">
        <header class="page-header">
            <div class="page-header-start">
                <wa-button appearance="plain" size="s" @click="goBack">
                    <wa-icon name="arrow-left" slot="start"></wa-icon>
                    {{ t('Maintenance', SCOPE) }}
                </wa-button>
            </div>
        </header>

        <wa-spinner v-if="loading" class="loading-center"></wa-spinner>

        <wa-callout v-else-if="loadError && !job" variant="danger">
            {{ loadError }}
            <span class="callout-aside">{{ t('Trying again.', SCOPE) }}</span>
        </wa-callout>

        <template v-else-if="job">
            <header class="page-header">
                <h1>{{ operationName(job) }}</h1>
                <div class="job-actions">
                    <wa-button v-if="canWrite && canCancel"
                        appearance="plain"
                        size="s"
                        @click="openCancel"
                    >
                        <wa-icon name="ban" slot="start"></wa-icon>
                        {{ t('Cancel request', SCOPE) }}
                    </wa-button>
                    <wa-button v-if="canWrite && job.in_flight"
                        appearance="plain"
                        size="s"
                        @click="openAbandon"
                    >
                        <wa-icon name="circle-exclamation" slot="start"></wa-icon>
                        {{ t('Mark as failed', SCOPE) }}
                    </wa-button>
                    <wa-button v-if="canWrite && canRollback"
                        appearance="plain"
                        size="s"
                        variant="danger"
                        @click="openRollback"
                    >
                        <wa-icon name="rotate-left" slot="start"></wa-icon>
                        {{ t('Roll back', SCOPE) }}
                    </wa-button>
                    <wa-button v-if="canWrite && canApprove"
                        appearance="filled-outlined"
                        size="s"
                        variant="danger"
                        @click="openApprove"
                    >
                        <wa-icon name="check" slot="start"></wa-icon>
                        {{ t('Approve rollback', SCOPE) }}
                    </wa-button>
                    <wa-button v-if="canWrite && canVerify"
                        appearance="filled-outlined"
                        size="s"
                        variant="brand"
                        @click="openVerify"
                    >
                        <wa-icon name="check" slot="start"></wa-icon>
                        {{ confirmLabel }}
                    </wa-button>
                </div>
            </header>

            <div class="row-badges job-state">
                <JobStateBadge :state="job.state" />
                <wa-badge v-if="job.in_flight" appearance="outlined" variant="neutral">
                    {{ t('Live', SCOPE) }}
                </wa-badge>
            </div>

            <wa-callout v-if="awaitingApproval" variant="warning">
                <strong>{{ t('This rollback restores the database and waits for a second superuser.', SCOPE) }}</strong>
                {{ t('Everything written since the snapshot is lost, the audit trail included. A superuser other than the one who requested it approves or cancels it. Nothing happens until then, and the request lapses at {deadline}.', SCOPE, { deadline: job.approval_deadline ? formatDateTime(job.approval_deadline) : '' }) }}
            </wa-callout>

            <wa-callout v-else-if="rollbackPending && isConfigure" variant="warning">
                {{ t('A rollback was requested. The agent restores the previous settings on its next tick.', SCOPE) }}
            </wa-callout>

            <wa-callout v-else-if="rollbackPending" variant="warning">
                {{ t('A rollback was requested. The agent restores the previous release on its next tick.', SCOPE) }}
            </wa-callout>

            <wa-callout v-else-if="verifyPending && isConfigure" variant="neutral">
                {{ t('The change was confirmed. The agent keeps the new settings on its next tick.', SCOPE) }}
            </wa-callout>

            <wa-callout v-else-if="verifyPending" variant="neutral">
                {{ t('The update was confirmed. The agent completes it on its next tick.', SCOPE) }}
            </wa-callout>

            <wa-callout v-else-if="job.state === 'awaiting_verification' && isConfigure" variant="warning">
                <strong>{{ t('The new settings are in effect and wait for your confirmation.', SCOPE) }}</strong>
                {{ t('Check that the platform works with them, then confirm. Without a confirmation the previous settings are restored when the window closes.', SCOPE) }}
                <span v-if="countdown"> {{ t('Time left: {countdown}', SCOPE, { countdown }) }}</span>
            </wa-callout>

            <wa-callout v-else-if="job.state === 'awaiting_verification'" variant="warning">
                <strong>{{ t('The update is running and waits for your confirmation.', SCOPE) }}</strong>
                {{ t('Check that the platform works, then confirm. Without a confirmation it is rolled back when the window closes.', SCOPE) }}
                <span v-if="countdown"> {{ t('Time left: {countdown}', SCOPE, { countdown }) }}</span>
            </wa-callout>

            <wa-callout v-else-if="job.state === 'rollback_failed'" variant="danger">
                {{ t('The rollback failed. The deployment needs an operator with shell access.', SCOPE) }}
            </wa-callout>

            <wa-callout v-else-if="job.state === 'failed' && job.reason === 'orphaned'" variant="warning">
                {{ t('The agent left no record of this job. It was marked failed; nothing was changed.', SCOPE) }}
            </wa-callout>

            <wa-callout v-else-if="job.state === 'failed' && job.reason === 'handover'" variant="warning">
                {{ t('The host agent that ran this job replaced itself with a newer one before the job finished, and the newer agent does not run it again. The update may have been applied: check the version the platform reports, and roll back to the snapshot it took if it is not serving what it should.', SCOPE) }}
            </wa-callout>

            <dl class="job-facts">
                <template v-for="fact in facts" :key="fact.key">
                    <dt>{{ fact.label }}</dt>
                    <dd>{{ fact.value }}</dd>
                </template>
            </dl>

            <section v-if="canWrite && log?.failure" class="job-section">
                <div class="section-header">
                    <h2>{{ t('Why it failed', SCOPE) }}</h2>
                </div>
                <p class="job-hint">
                    {{ t('Each failed step with the last lines it printed. The full log is below.', SCOPE) }}
                </p>
                <pre class="job-output job-failure">{{ log.failure }}</pre>
            </section>

            <section v-if="canWrite" class="job-section">
                <div class="section-header">
                    <h2>{{ job.executor === 'host' ? t('Agent log', SCOPE) : t('Output', SCOPE) }}</h2>
                </div>
                <p v-if="!outputText" class="job-hint">
                    {{ job.in_flight ? t('Nothing yet.', SCOPE) : t('The job produced no output.', SCOPE) }}
                </p>
                <template v-else>
                    <p v-if="log?.truncated" class="job-hint">
                        {{ t('Showing the end of the log.', SCOPE) }}
                    </p>
                    <!-- One line: whitespace between the spans would print inside the pre. -->
                    <pre ref="outputRef" class="job-output" @scroll="onOutputScroll"><span v-for="(segment, index) in outputSegments" :key="index" :class="segmentClass(segment)">{{ segment.text }}</span></pre>
                </template>
            </section>
        </template>
    </main>

    <wa-dialog
        :label="t('Approve rollback', SCOPE)"
        :open="approveDialog.open.value"
        @wa-hide.self="approveDialog.onHide"
    >
        <div class="job-form">
            <wa-callout v-if="approveDialog.error.value" variant="danger">
                {{ approveDialog.error.value }}
            </wa-callout>
            <wa-callout variant="danger">
                {{ t('Approving restores the database from the snapshot. Everything written since then is lost, the audit trail included. The platform is unavailable while the release is rebuilt.', SCOPE) }}
            </wa-callout>
            <ErasureAcknowledgement v-if="erasures !== null" :count="erasures" :state="erasureAck" />
            <StepUpFields :credentials="credentials" :step-up="stepUp" />
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="approveDialog.busy.value"
                variant="neutral"
                @click="approveDialog.close"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :disabled="!stepUp.available || (erasures !== null && !erasureAck.acknowledged)"
                :loading="approveDialog.busy.value"
                variant="danger"
                @click="confirmApprove"
            >
                {{ t('Approve rollback', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

    <wa-dialog :label="confirmLabel" :open="verifyDialog.open.value" @wa-hide.self="verifyDialog.onHide">
        <div class="job-form">
            <wa-callout v-if="verifyDialog.error.value" variant="danger">
                {{ verifyDialog.error.value }}
            </wa-callout>
            <p v-if="isConfigure" class="dialog-text">
                {{ t('Confirming keeps the new settings. They can be changed again from the Maintenance page at any time.', SCOPE) }}
            </p>
            <p v-else class="dialog-text">
                {{ t('Confirming keeps the new release. The pre-update snapshot stays available for a later rollback for as long as snapshots are kept.', SCOPE) }}
            </p>
            <StepUpFields :credentials="credentials" password-only :step-up="stepUp" />
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="verifyDialog.busy.value"
                variant="neutral"
                @click="verifyDialog.close"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :disabled="!stepUp.available"
                :loading="verifyDialog.busy.value"
                variant="brand"
                @click="confirmVerify"
            >
                {{ confirmLabel }}
            </wa-button>
        </div>
    </wa-dialog>

    <wa-dialog :label="t('Roll back', SCOPE)" :open="rollbackDialog.open.value" @wa-hide.self="rollbackDialog.onHide">
        <div class="job-form">
            <wa-callout v-if="rollbackDialog.error.value" variant="danger">
                {{ rollbackDialog.error.value }}
            </wa-callout>
            <wa-callout v-if="isConfigure" variant="warning">
                {{ t('Rolling back restores the settings as they were before the change and restarts the services with them. The database is not touched, so nothing written since is lost.', SCOPE) }}
            </wa-callout>
            <wa-callout v-else-if="keepsDatabase" variant="warning">
                {{ t('This update applied no migration, so rolling back restores the previous code and keeps the database; nothing written since the update is lost. The platform is unavailable while the previous release is rebuilt.', SCOPE) }}
            </wa-callout>
            <wa-callout v-else variant="danger">
                {{ t('Rolling back restores the database as it was before the update. Everything written since then is lost, including your own changes. The platform is unavailable while the previous release is rebuilt.', SCOPE) }}
            </wa-callout>
            <ErasureAcknowledgement v-if="erasures !== null" :count="erasures" :state="erasureAck" />
            <StepUpFields :credentials="credentials" :step-up="stepUp" />
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="rollbackDialog.busy.value"
                variant="neutral"
                @click="rollbackDialog.close"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :disabled="!stepUp.available || (erasures !== null && !erasureAck.acknowledged)"
                :loading="rollbackDialog.busy.value"
                variant="danger"
                @click="confirmRollback"
            >
                {{ t('Roll back', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

    <wa-dialog :label="t('Cancel request', SCOPE)" :open="cancelDialog.open.value" @wa-hide.self="cancelDialog.onHide">
        <div class="job-form">
            <wa-callout v-if="cancelDialog.error.value" variant="danger">
                {{ cancelDialog.error.value }}
            </wa-callout>
            <p class="dialog-text">
                {{ t('Withdraw this request? It has not been picked up yet, so nothing has run.', SCOPE) }}
            </p>
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="cancelDialog.busy.value"
                variant="neutral"
                @click="cancelDialog.close"
            >
                {{ t('Keep it', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :loading="cancelDialog.busy.value"
                variant="danger"
                @click="confirmCancel"
            >
                {{ t('Cancel request', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

    <wa-dialog
        :label="t('Mark as failed', SCOPE)"
        :open="abandonDialog.open.value"
        @wa-hide.self="abandonDialog.onHide"
    >
        <div class="job-form">
            <wa-callout v-if="abandonDialog.error.value" variant="danger">
                {{ abandonDialog.error.value }}
            </wa-callout>
            <p class="dialog-text">
                {{ t('Marking the job as failed frees the slot so another job can be requested. Use it for a job whose executor is gone: a worker job at any time, a host job only while the agent is not reporting. A running agent reports the outcome itself.', SCOPE) }}
            </p>
            <template v-if="canAbandon">
                <wa-callout variant="warning">
                    {{ t('Nothing is stopped or undone on the host. Check what the job left behind before starting another.', SCOPE) }}
                </wa-callout>
                <StepUpFields :credentials="credentials" :step-up="stepUp" />
            </template>
            <wa-callout v-else variant="neutral">
                {{ t('The host agent is running and reports the outcome of this job itself.', SCOPE) }}
            </wa-callout>
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="abandonDialog.busy.value"
                variant="neutral"
                @click="abandonDialog.close"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :disabled="!canAbandon || !stepUp.available"
                :loading="abandonDialog.busy.value"
                variant="danger"
                @click="confirmAbandon"
            >
                {{ t('Mark as failed', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>
</template>

<style scoped>
.job-actions {
    display: flex;
    flex-wrap: wrap;
    gap: var(--wa-space-xs);
}

.job-state {
    margin-bottom: var(--wa-space-m);
}

.job-section {
    margin-bottom: var(--wa-space-xl);
}

.job-section:last-child {
    margin-bottom: 0;
}

.job-form {
    display: flex;
    flex-direction: column;
    gap: var(--wa-space-s);
}

.job-hint {
    color: var(--wa-color-text-quiet);
    font-size: var(--wa-font-size-s);
    margin: 0 0 var(--wa-space-s);
}

.job-facts {
    display: grid;
    grid-template-columns: max-content 1fr;
    align-items: center;
    gap: var(--wa-space-2xs) var(--wa-space-m);
    margin: 0 0 var(--wa-space-l);
}

.job-facts dt {
    color: var(--wa-color-text-quiet);
    font-size: var(--wa-font-size-s);
}

.job-facts dd {
    margin: 0;
    overflow-wrap: anywhere;
}

/* A log is read top to bottom and may be wide; it scrolls inside its box rather than the page. The box takes its
   full height from the start, so the page below it does not move as the log fills. */
.job-output {
    background: var(--wa-color-surface-lowered);
    border: 1px solid var(--wa-color-surface-border);
    border-radius: var(--wa-border-radius-m);
    font-size: var(--wa-font-size-xs);
    margin: 0;
    height: 60vh;
    overflow: auto;
    padding: var(--wa-space-s);
    white-space: pre-wrap;
}

.job-failure {
    height: auto;
    max-height: 40vh;
}

.job-output-bold {
    font-weight: var(--wa-font-weight-bold);
}

.job-output-brand {
    color: var(--wa-color-brand-on-quiet);
}

.job-output-danger {
    color: var(--wa-color-danger-on-quiet);
}

.job-output-success {
    color: var(--wa-color-success-on-quiet);
}

.job-output-warning {
    color: var(--wa-color-warning-on-quiet);
}

.dialog-text {
    margin: 0;
}

.callout-aside {
    color: var(--wa-color-text-quiet);
    margin-left: var(--wa-space-2xs);
}
</style>

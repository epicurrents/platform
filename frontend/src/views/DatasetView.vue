<script setup lang="ts">
import { reactive, ref, computed, onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useRecordingSelection } from '#composables/useRecordingSelection'
import { t } from '#i18n'
import { setPageTitle } from '#router'
import AccessRightsPanel from '#components/AccessRightsPanel.vue'
import DatasetBrowser from '#components/DatasetBrowser.vue'
import DatasetPublicListingSection from '#components/DatasetPublicListingSection.vue'
import DatasetPoolSection from '#components/DatasetPoolSection.vue'
import MediaListRow from '#components/MediaListRow.vue'
import EditRecordingDialog from '#components/EditRecordingDialog.vue'
import RecordingListRow from '#components/RecordingListRow.vue'
import RecordingMediaDialog from '#components/RecordingMediaDialog.vue'
import StoredAsUploadedTag from '#components/StoredAsUploadedTag.vue'
import {
    getDataset,
    updateDataset,
    deleteDataset,
    listAllDatasetItems,
    addDatasetItem,
    removeDatasetItem,
    listDatasetFolders,
    createDatasetFolder,
    updateDatasetFolder,
    deleteDatasetFolder,
    moveDatasetItem,
    orderDatasetItem,
    listDatasetAccessIfManager,
    grantDatasetAccess,
    revokeDatasetAccess,
    assessDatasetAccess,
    getRecordingContentTypeId,
    type Collection,
    type DatasetItem,
    type DatasetItemOrderAction,
    type AccessRight,
    type AssessmentPayload,
    type DatasetFolder,
    type DatasetPool,
    approveDatasetMember,
    getDatasetReview,
    vetoDatasetMember,
    withdrawDatasetMemberApproval,
    VETO_REASONS,
    type DatasetMemberReview,
    type DatasetReview,
    type VetoReason,
} from '#api/library'
import { getMediaContentTypeId } from '#api/media'
import { getRecordingDetail, recordingName, type Recording } from '#api/recordings'
import MediaPickerDialog from '#components/MediaPickerDialog.vue'
import { useRecordingsStore } from '#stores/recordings'
import { useLibraryStore } from '#stores/library'
import { useAuthStore } from '#stores/auth'
import { applyFolderOrder, isArranged, itemOrderStates, UNSORTED } from '#lib/datasetItemOrder'
import { toastNameWarnings } from '#lib/nameWarnings'
import { errorDetail, settledFailure } from '#lib/http'
import { storedAsUploaded } from '#lib/platformPass'
import { showToast } from '#lib/toast'
import ViewerConfigEditor from '#components/ViewerConfigEditor.vue'
import type { ViewerSettingsOverrides } from '#lib/viewerConfig'

const SCOPE = 'DatasetView'
const route = useRoute()
const router = useRouter()
const recordingsStore = useRecordingsStore()
const libraryStore = useLibraryStore()

// The route param is the dataset's opaque object_hash; the backend also
// resolves the integer PK form, so either value addresses the same routes.
const datasetId = computed(() => String(route.params.id))

// ── Data ─────────────────────────────────────────────────────────────────

const dataset = ref<Collection | null>(null)
const items = ref<DatasetItem[]>([])
const folders = ref<DatasetFolder[]>([])
const accessRights = ref<AccessRight[]>([])
// Whether the caller may write to or share the dataset, which is who the server answers the access listing to. A
// plain reader sees the items without the controls that change them; the server decides on every write regardless.
const isManager = ref(false)
const loading = ref(true)
const error = ref<string | null>(null)

onMounted(async () => {
    try {
        const [ds, its, tree, rights] = await Promise.all([
            getDataset(datasetId.value),
            listAllDatasetItems(datasetId.value),
            listDatasetFolders(datasetId.value),
            listDatasetAccessIfManager(datasetId.value),
        ])
        dataset.value = ds
        items.value = its
        folders.value = tree
        accessRights.value = rights ?? []
        isManager.value = rights !== null
        loadReview()

        if (!recordingsStore.recordings.length) {
            recordingsStore.load()
        }
    } catch {
        error.value = t('Failed to load dataset.', SCOPE)
    } finally {
        loading.value = false
    }
})

// Swap the static "Dataset - Epicurrents" tab title for the actual dataset
// name once it's known. Vue auto-stops the watcher on unmount, so a late-
// arriving fetch on an already-navigated-away view can't write over the
// next route's title.
watch(
    () => dataset.value?.name,
    (name) => {
        if (name) {
            setPageTitle(name)
        }
    },
)

// ── Viewer settings (dataset-level overrides) ─────────────────────────────

const authStore = useAuthStore()
const savingConfig = ref(false)

// Only the dataset owner (or a superuser) edits its viewer overrides; the
// backend enforces the same via can_write_object on the PATCH.
const canEditConfig = computed(() =>
    !!dataset.value
    && (dataset.value.author_id === authStore.user?.id || authStore.isSuperuser),
)

// Folder management shares the same gate: the owner gets the CRUD UI while
// grantees see the tree read-only. The backend enforces write access on every
// mutation regardless.
const canManageFolders = canEditConfig

// ── Submission pool ───────────────────────────────────────────────────────

// A pool owns its gate and its membership: members arrive through the submission gate and are withdrawn through
// purge, so the page offers neither the gate switch nor adding, removing or editing items by hand. The pool section
// reports the state to the owner; every other manager learns it from the review, whose `approvals_required` is set
// exactly when the dataset is a pool.
const pool = ref<DatasetPool | null>(null)
const isPool = computed(() => !!pool.value?.profile || (review.value?.approvals_required ?? null) !== null)

async function onPoolChange (next: DatasetPool, changed: boolean) {
    pool.value = next
    if (changed) {
        try {
            dataset.value = await getDataset(datasetId.value)
        } catch {
            // The pool section already reported the write; a stale gate flag here is cosmetic.
        }
        loadReview()
    }
}

// ── Curator review ────────────────────────────────────────────────────────

// Answered to the dataset's managers only, which is the server's rule and wider than the owner check above: a holder
// of a write grant curates too. A refusal leaves the page without review controls rather than reporting an error.
const review = ref<DatasetReview | null>(null)
const reviewByHash = computed(() => new Map((review.value?.members ?? []).map(member => [member.hash, member])))

async function loadReview () {
    if (!dataset.value?.release_gated) {
        review.value = null
        return
    }
    try {
        review.value = await getDatasetReview(datasetId.value)
    } catch {
        review.value = null
    }
}

/**
 * The review state of an item's recording, or null when the caller does not review this dataset.
 * @param item - A row of the items section.
 */
function reviewOf (item: DatasetItem): DatasetMemberReview | null {
    return item.object_hash ? reviewByHash.value.get(item.object_hash) ?? null : null
}

// Hashes with an approval write in flight. A second action on the same member waits for the first to answer, so
// two writes cannot land out of order and leave the row showing the state the server did not end on.
const pendingApprovals = reactive(new Set<string>())

/**
 * Whether an approval write for the item's recording is still waiting for its answer.
 * @param item - A row of the items section.
 */
function approvalPending (item: DatasetItem) {
    return !!item.object_hash && pendingApprovals.has(item.object_hash)
}

/**
 * The approval tag of an unreleased member: approvals so far against those the profile asks for.
 * @param member - The member's review state.
 */
function approvalLabel (member: DatasetMemberReview) {
    const required = review.value?.approvals_required
    if (required === null || required === undefined) {
        return t('{count} approved', SCOPE, { count: member.approvals })
    }
    return t('{count} of {required} approvals', SCOPE, { count: member.approvals, required })
}

/**
 * Replace one member's review state after a write.
 * @param next - The state the server answered with.
 */
function setMemberReview (next: DatasetMemberReview) {
    if (!review.value) {
        return
    }
    review.value.members = review.value.members.map(member => member.hash === next.hash ? next : member)
}

async function setApproval (item: DatasetItem, approve: boolean) {
    const hash = item.object_hash
    if (!hash || pendingApprovals.has(hash)) {
        return
    }
    pendingApprovals.add(hash)
    try {
        const next = approve
            ? await approveDatasetMember(datasetId.value, hash)
            : await withdrawDatasetMemberApproval(datasetId.value, hash)
        setMemberReview(next)
        showToast(approve ? t('Approved for release.', SCOPE) : t('Approval withdrawn.', SCOPE), 'neutral')
    } catch (err) {
        showToast(errorDetail(err, t('The approval could not be changed.', SCOPE)), 'danger')
    } finally {
        pendingApprovals.delete(hash)
    }
}

const vetoReasonLabels: Record<VetoReason, string> = {
    device: t('Implanted or external device', SCOPE),
    other: t('Other identifying content', SCOPE),
    rare_condition: t('Rare condition or syndrome', SCOPE),
    skull_defect: t('Skull defect or breach rhythm', SCOPE),
    unusual_protocol: t('Unusual protocol', SCOPE),
}
const vetoItem = ref<DatasetItem | null>(null)
const vetoInput = reactive({ reason: '' })
const vetoing = ref(false)

function openVeto (item: DatasetItem) {
    vetoInput.reason = ''
    vetoItem.value = item
}

function closeVeto () {
    if (vetoing.value) {
        return
    }
    vetoItem.value = null
}

async function confirmVeto () {
    const item = vetoItem.value
    if (!item?.object_hash || !vetoInput.reason) {
        return
    }
    vetoing.value = true
    try {
        await vetoDatasetMember(datasetId.value, item.object_hash, vetoInput.reason as VetoReason)
        items.value = items.value.filter(row => row.object_hash !== item.object_hash)
        if (review.value) {
            review.value.members = review.value.members.filter(member => member.hash !== item.object_hash)
        }
        vetoItem.value = null
        showToast(t('The member was vetoed and removed.', SCOPE), 'neutral')
    } catch (err) {
        showToast(errorDetail(err, t('The veto failed. Nothing was removed.', SCOPE)), 'danger')
    } finally {
        vetoing.value = false
    }
}

async function onSaveViewerConfig (overrides: ViewerSettingsOverrides) {
    if (!dataset.value) {
        return
    }
    savingConfig.value = true
    try {
        dataset.value = await updateDataset(datasetId.value, { viewer_config: overrides })
        showToast(t('Viewer settings saved.', SCOPE), 'neutral')
    } catch (err) {
        showToast(errorDetail(err, t('Failed to save viewer settings.', SCOPE)), 'danger')
    } finally {
        savingConfig.value = false
    }
}

// ── Header actions ────────────────────────────────────────────────────────

const accessPanel = ref<InstanceType<typeof AccessRightsPanel> | null>(null)

function handleHeaderAction(event: Event) {
    const value = (event as CustomEvent<{ item: { value: string } }>).detail.item.value
    if (value === 'edit') {
        openEdit()
    } else if (value === 'open') {
        openDatasetInViewer()
    } else if (value === 'share') {
        accessPanel.value?.openGrantAccess()
    } else if (value === 'delete') {
        showDelete.value = true
    }
}

// ── Navigation ────────────────────────────────────────────────────────────

function goBack() {
    router.push({ name: 'datasets' })
}

function openDatasetInViewer() {
    const { href } = router.resolve({ name: 'viewer', query: { dataset: dataset.value?.object_hash ?? datasetId.value } })
    window.open(href, '_blank')
}

function openRecordings(hashes: string[]) {
    const { href } = router.resolve({ name: 'viewer', query: { files: hashes.join(',') } })
    window.open(href, '_blank')
}

/**
 * The links a share token of this dataset opens, for the access panel's copy buttons: the read-only browser and the
 * viewer, each absolute so it works pasted anywhere.
 * @param right - A share-token access right.
 */
function tokenLinks(right: AccessRight) {
    const token = right.public_share_token ?? ''
    const id = dataset.value?.object_hash ?? datasetId.value
    const absolute = (href: string) => new URL(href, window.location.origin).toString()
    return [
        {
            label: t('Copy browse link', SCOPE),
            url: absolute(router.resolve({ name: 'dataset-browse', params: { id }, query: { token } }).href),
        },
        {
            label: t('Copy viewer link', SCOPE),
            url: absolute(router.resolve({ name: 'viewer', query: { dataset: id, token } }).href),
        },
    ]
}

/** The access right the dataset is listed publicly through, as the listing section last read it. */
const listedRightId = ref<number | null>(null)

/**
 * Keep the listed token marked in the access panel.
 * @param rightId - The token the dataset is listed through, or null.
 */
function onListingChange(rightId: number | null) {
    listedRightId.value = rightId
}

function openMedia(hash: string) {
    const { href } = router.resolve({ name: 'viewer', query: { media: hash } })
    window.open(href, '_blank')
}

// ── Selection ─────────────────────────────────────────────────────────────

// Derive from the rendered rows so shift-click ranges follow visual order
// once folders regroup the list.
const selectableHashes = computed(() =>
    displayRows.value
        .map(row => row.item?.object_hash)
        .filter((h): h is string => !!h),
)
const listRef = ref<HTMLElement | null>(null)
const { selected, focusedHash, onRowClick, onCheckboxClick, clearSelection } = useRecordingSelection(
    () => selectableHashes.value,
    listRef,
)

function openSelectionInViewer() {
    openRecordings([...selected.value])
    clearSelection()
}

// ── Browse tab ────────────────────────────────────────────────────────────

const browser = ref<InstanceType<typeof DatasetBrowser> | null>(null)
// The browser mounts the first time its tab is shown and stays mounted, so its page and sort survive a tab switch.
const browseOpened = ref(false)

// The dataset's managers set subject values in the browser. The owner check covers ungated datasets; the review,
// answered to managers only, covers a write-grant holder of a gated one. The server decides either way.
const canManageMembers = computed(() => canEditConfig.value || review.value !== null)

/**
 * Mount the browser on its first showing and refresh it on every later one, since the items tab may have changed
 * the membership in between.
 * @param event - The tab group's show event.
 */
function onTabShow (event: Event) {
    if ((event as CustomEvent<{ name: string }>).detail.name !== 'browse') {
        return
    }
    if (browseOpened.value) {
        browser.value?.reload()
    } else {
        browseOpened.value = true
    }
}

// ── Folder tree ───────────────────────────────────────────────────────────

/** One rendered line of the items section: a folder header or an item, with its tree depth. */
interface DisplayRow {
    kind: 'folder' | 'item'
    folder?: DatasetFolder
    item?: DatasetItem
    depth: number
}

/**
 * Flatten the folder tree and the items into display order: root items first,
 * then each folder (depth-first, in the backend's sibling order) followed by
 * its items. Items pointing at a folder that no longer exists fall back to
 * the root group.
 */
const displayRows = computed<DisplayRow[]>(() => {
    const byParent = new Map<number | null, DatasetFolder[]>()
    for (const folder of folders.value) {
        const list = byParent.get(folder.parent_id) ?? []
        list.push(folder)
        byParent.set(folder.parent_id, list)
    }
    const folderIds = new Set(folders.value.map(f => f.id))
    const itemsByFolder = new Map<number | null, DatasetItem[]>()
    for (const item of items.value) {
        const key = item.folder_id !== null && folderIds.has(item.folder_id) ? item.folder_id : null
        const list = itemsByFolder.get(key) ?? []
        list.push(item)
        itemsByFolder.set(key, list)
    }
    const rows: DisplayRow[] = []
    for (const item of itemsByFolder.get(null) ?? []) {
        rows.push({ kind: 'item', item, depth: 0 })
    }
    const walk = (parentId: number | null, depth: number) => {
        for (const folder of byParent.get(parentId) ?? []) {
            rows.push({ kind: 'folder', folder, depth })
            for (const item of itemsByFolder.get(folder.id) ?? []) {
                rows.push({ kind: 'item', item, depth: depth + 1 })
            }
            walk(folder.id, depth + 1)
        }
    }
    walk(null, 0)
    return rows
})

/** Ids of *folderId* and every folder beneath it — used to exclude a folder's own subtree from its parent options. */
function folderSubtreeIds(folderId: number): Set<number> {
    const ids = new Set([folderId])
    let grew = true
    while (grew) {
        grew = false
        for (const folder of folders.value) {
            if (folder.parent_id !== null && ids.has(folder.parent_id) && !ids.has(folder.id)) {
                ids.add(folder.id)
                grew = true
            }
        }
    }
    return ids
}

/** Indent a folder select option to its tree depth with em-spaces. */
function folderOptionLabel(option: { folder: DatasetFolder; depth: number }) {
    return `${'\u2003'.repeat(option.depth)}${option.folder.name}`
}

/**
 * The key of an item row. A reader who does not manage a release-gated dataset receives no item id, so the
 * recording or media hash stands in.
 * @param item - A row of the items section.
 */
function itemKey (item: DatasetItem) {
    return item.id !== null ? `i${item.id}` : `h${item.object_hash ?? ''}`
}

/**
 * The key of a line of the items section.
 * @param row - A folder header or an item.
 */
function rowKey (row: DisplayRow) {
    return row.kind === 'folder' ? `f${row.folder!.id}` : itemKey(row.item!)
}

/**
 * Whether an item is a member of a release-gated dataset that no release has published yet.
 * @param item - A row of the items section.
 */
function isUnreleased (item: DatasetItem) {
    return !!dataset.value?.release_gated && !item.release_month
}

/**
 * Whether the caller reviews this item and it is still waiting for release.
 * @param item - A row of the items section.
 */
function awaitsApproval (item: DatasetItem) {
    const member = reviewOf(item)
    return !!member && !member.released
}

/**
 * Whether the caller can move an item between folders: a folder manager, an addressable item, a folder to go to.
 * @param item - A row of the items section.
 */
function canMoveItem (item: DatasetItem) {
    return canManageFolders.value && folders.value.length > 0 && item.id !== null
}

/**
 * Whether the caller can remove an item by hand, which a pool never offers and a plain reader may not.
 * @param item - A row of the items section.
 */
function canRemoveItem (item: DatasetItem) {
    return isManager.value && !isPool.value && item.id !== null
}

/**
 * Whether the caller can arrange an item in the manual order: a manager of the tree, and a row the server named.
 * @param item - A row of the items section.
 */
function canOrderItem (item: DatasetItem) {
    return canManageFolders.value && item.id !== null
}

/** The order actions by the value their menu entry carries. */
const ORDER_ACTIONS: Record<string, DatasetItemOrderAction> = {
    'order-bottom': 'bottom',
    'order-clear': 'clear',
    'order-down': 'down',
    'order-top': 'top',
    'order-up': 'up',
}

/** Where each arranged item stands in its folder's order, worked out once for the whole list. */
const orderStates = computed(() => itemOrderStates(items.value))

/** One entry of a row's order menu. */
interface OrderMenuEntry {
    disabled: boolean
    icon: string
    label: string
    value: string
}

/**
 * The order entries of an item's menu. An arranged item moves among the arranged ones, with the moves that would
 * change nothing at an edge disabled, or leaves the order; an unsorted one joins it, at the end or at the top.
 * @param item - A row of the items section.
 */
function orderMenu (item: DatasetItem): OrderMenuEntry[] {
    if (!canOrderItem(item)) {
        return []
    }
    if (!isArranged(item)) {
        return [
            { disabled: false, icon: 'list-ol', label: t('Add to order', SCOPE), value: 'order-bottom' },
            { disabled: false, icon: 'arrow-up-to-line', label: t('Move to top', SCOPE), value: 'order-top' },
        ]
    }
    const { canMoveDown, canMoveUp } = orderStates.value.get(item) ?? UNSORTED
    return [
        { disabled: !canMoveUp, icon: 'arrow-up', label: t('Move up', SCOPE), value: 'order-up' },
        { disabled: !canMoveDown, icon: 'arrow-down', label: t('Move down', SCOPE), value: 'order-down' },
        { disabled: !canMoveUp, icon: 'arrow-up-to-line', label: t('Move to top', SCOPE), value: 'order-top' },
        {
            disabled: !canMoveDown,
            icon: 'arrow-down-to-line',
            label: t('Move to bottom', SCOPE),
            value: 'order-bottom',
        },
        { disabled: false, icon: 'rotate-left', label: t('Remove from order', SCOPE), value: 'order-clear' },
    ]
}

/**
 * An arranged item's place in its folder's order, or null for an unsorted one. Only a manager is served positions,
 * so only a manager is shown the number.
 * @param item - A row of the items section.
 */
function orderOrdinal (item: DatasetItem) {
    return orderStates.value.get(item)?.ordinal ?? null
}

/**
 * The hover text of an arranged item's number.
 * @param item - A row of the items section.
 */
function orderOrdinalTitle (item: DatasetItem) {
    return t('Arranged: number {n} in the manual order', SCOPE, { n: orderOrdinal(item) ?? '' })
}

// One order action at a time: the next one is worked out from the list the last one left.
const orderPending = ref(false)

/**
 * Carry out an order action and show the folder as the server ordered it. The answer names the folder's members
 * in their new order; where it and the page disagree about who they are, the listing is read again.
 * @param item - The row to move.
 * @param action - The order action.
 */
async function orderItem (item: DatasetItem, action: DatasetItemOrderAction) {
    const itemId = item.id
    if (itemId === null || orderPending.value) {
        return
    }
    orderPending.value = true
    try {
        const result = await orderDatasetItem(datasetId.value, itemId, action)
        items.value = applyFolderOrder(items.value, result.folder_id, result.items)
            ?? await listAllDatasetItems(datasetId.value)
    } catch (err) {
        showToast(errorDetail(err, t('Failed to change the order.', SCOPE)), 'danger')
    } finally {
        orderPending.value = false
    }
}

/**
 * Carry out the order action a menu value names. Answers whether the value was one.
 * @param value - The selected menu entry's value.
 * @param item - The row the menu belongs to.
 */
function onOrderAction (value: string, item: DatasetItem) {
    const action = ORDER_ACTIONS[value]
    if (!action) {
        return false
    }
    orderItem(item, action)
    return true
}

/**
 * Route the menu of a row that is neither a recording nor a media file, such as a member type a plugin registers:
 * an order entry moves the row, move to folder opens the dialog, anything else removes.
 * @param event - The dropdown's `wa-select`.
 * @param item - The row the menu belongs to.
 */
function onOtherItemSelect (event: Event, item: DatasetItem) {
    const value = (event as CustomEvent<{ item: { value: string } }>).detail.item.value
    if (onOrderAction(value, item)) {
        return
    }
    if (value === 'move-folder') {
        openMoveItem(item)
    } else {
        removeItem(item)
    }
}

/**
 * The label of an item row: its resolved name, or a placeholder naming whatever identifies it.
 * @param item - A row of the items section.
 */
function itemName (item: DatasetItem) {
    return item.object_name ?? t('Item #{id}', SCOPE, { id: item.id ?? item.object_hash ?? '' })
}

/** Folders in display order with their depth, for indented select options. */
const folderOptions = computed(() => {
    return displayRows.value
        .filter(row => row.kind === 'folder' && row.folder)
        .map(row => ({ folder: row.folder as DatasetFolder, depth: row.depth }))
})

// ── Create / edit folder ─────────────────────────────────────────────────

const showFolderDialog = ref(false)
const folderDialogLoading = ref(false)
const folderDialogError = ref<string | null>(null)
const editingFolder = ref<DatasetFolder | null>(null)
const folderInput = reactive({ name: '', parentId: '' })

/** Parent options for the dialog: everything except the edited folder's own subtree. */
const folderParentOptions = computed(() => {
    if (!editingFolder.value) {
        return folderOptions.value
    }
    const excluded = folderSubtreeIds(editingFolder.value.id)
    return folderOptions.value.filter(option => !excluded.has(option.folder.id))
})

function openCreateFolder() {
    editingFolder.value = null
    folderInput.name = ''
    folderInput.parentId = ''
    folderDialogError.value = null
    showFolderDialog.value = true
}

function openEditFolder(folder: DatasetFolder) {
    editingFolder.value = folder
    folderInput.name = folder.name
    folderInput.parentId = folder.parent_id === null ? '' : String(folder.parent_id)
    folderDialogError.value = null
    showFolderDialog.value = true
}

function closeFolderDialog() {
    showFolderDialog.value = false
}

async function submitFolder() {
    const name = folderInput.name.trim()
    if (!name) {
        folderDialogError.value = t('Name is required.', SCOPE)
        return
    }
    const parentId = folderInput.parentId ? Number(folderInput.parentId) : null
    folderDialogLoading.value = true
    folderDialogError.value = null
    try {
        if (editingFolder.value) {
            const updated = await updateDatasetFolder(datasetId.value, editingFolder.value.id, {
                name,
                parent_id: parentId,
            })
            folders.value = folders.value.map(f => (f.id === updated.id ? updated : f))
            toastNameWarnings(updated.warnings)
        } else {
            const created = await createDatasetFolder(datasetId.value, { name, parent_id: parentId })
            folders.value.push(created)
            toastNameWarnings(created.warnings)
        }
        showFolderDialog.value = false
    } catch {
        folderDialogError.value = t('Failed to save folder.', SCOPE)
    } finally {
        folderDialogLoading.value = false
    }
}

// ── Delete folder ────────────────────────────────────────────────────────

const deletingFolder = ref<DatasetFolder | null>(null)
const deleteFolderLoading = ref(false)

function closeDeleteFolder() {
    deletingFolder.value = null
}

async function confirmDeleteFolder() {
    if (!deletingFolder.value) {
        return
    }
    deleteFolderLoading.value = true
    try {
        const removed = folderSubtreeIds(deletingFolder.value.id)
        await deleteDatasetFolder(datasetId.value, deletingFolder.value.id)
        folders.value = folders.value.filter(f => !removed.has(f.id))
        for (const item of items.value) {
            if (item.folder_id !== null && removed.has(item.folder_id)) {
                item.folder_id = null
            }
        }
        deletingFolder.value = null
    } catch {
        showToast(t('Failed to delete folder.', SCOPE), 'danger')
    } finally {
        deleteFolderLoading.value = false
    }
}

function onFolderAction(event: Event, folder: DatasetFolder) {
    const value = (event as CustomEvent<{ item: { value: string } }>).detail.item.value
    if (value === 'edit') {
        openEditFolder(folder)
    } else if (value === 'delete') {
        deletingFolder.value = folder
    }
}

// ── Move item to folder ──────────────────────────────────────────────────

const movingItem = ref<DatasetItem | null>(null)
const moveItemLoading = ref(false)
const moveInput = reactive({ folderId: '' })

function openMoveItem(item: DatasetItem) {
    movingItem.value = item
    moveInput.folderId = item.folder_id === null ? '' : String(item.folder_id)
}

function closeMoveItem() {
    movingItem.value = null
}

async function submitMoveItem() {
    const itemId = movingItem.value?.id
    if (itemId === null || itemId === undefined) {
        return
    }
    moveItemLoading.value = true
    try {
        const folderId = moveInput.folderId ? Number(moveInput.folderId) : null
        const updated = await moveDatasetItem(datasetId.value, itemId, folderId)
        // By the id the request named: the response's own id is null for a pooled recording of another pool.
        const row = items.value.find(i => i.id === itemId)
        if (row) {
            row.folder_id = updated.folder_id
            // A move to another folder leaves the order of the one it was in; the server cleared the position.
            row.position = updated.position ?? null
        }
        movingItem.value = null
    } catch (err) {
        showToast(errorDetail(err, t('Failed to move item.', SCOPE)), 'danger')
    } finally {
        moveItemLoading.value = false
    }
}

// ── Edit dataset ──────────────────────────────────────────────────────────

const showEdit = ref(false)
const editLoading = ref(false)
const editError = ref<string | null>(null)
const input = reactive({ editName: '', editDescription: '', editPreloadMembers: false, editReleaseGated: false })

function openEdit() {
    if (!dataset.value) {
        return
    }
    input.editName = dataset.value.name
    input.editDescription = dataset.value.description
    input.editPreloadMembers = dataset.value.preload_members ?? false
    input.editReleaseGated = dataset.value.release_gated ?? false
    editError.value = null
    showEdit.value = true
}

function closeEdit() {
    showEdit.value = false
}

async function submitEdit() {
    if (!input.editName.trim()) {
        editError.value = t('Name is required.', SCOPE)
        return
    }
    editLoading.value = true
    editError.value = null
    try {
        const payload: Parameters<typeof updateDataset>[1] = {
            name: input.editName.trim(),
            description: input.editDescription.trim(),
        }
        // Sent only when changed: a dataset that grew past the limit after preloading was turned on must still save
        // its name.
        if (input.editPreloadMembers !== (dataset.value?.preload_members ?? false)) {
            payload.preload_members = input.editPreloadMembers
        }
        const wasGated = dataset.value?.release_gated ?? false
        if (canEditConfig.value && !isPool.value) {
            payload.release_gated = input.editReleaseGated
        }
        dataset.value = await updateDataset(datasetId.value, payload)
        showEdit.value = false
        showToast(t('Dataset updated.', SCOPE), 'success')
        toastNameWarnings(dataset.value.warnings)
        if ((dataset.value.release_gated ?? false) !== wasGated) {
            await reloadAfterGateChange()
        }
    } catch (err) {
        // A 409 names why the change is refused: members not authored by the dataset's author for the gate, or too
        // many members to preload.
        editError.value = errorDetail(err, t('Failed to update dataset.', SCOPE))
    } finally {
        editLoading.value = false
    }
}

/**
 * Refresh what the release gate decides after it was switched: the review controls, and the item list, whose
 * order and release months follow the gate.
 */
async function reloadAfterGateChange () {
    try {
        items.value = await listAllDatasetItems(datasetId.value)
    } catch {
        // The update itself succeeded; a stale list corrects itself on the next load.
    }
    await loadReview()
    browser.value?.reload()
}

// ── Delete dataset ────────────────────────────────────────────────────────

const showDelete = ref(false)
const deleteLoading = ref(false)

function closeDelete() {
    showDelete.value = false
}

async function confirmDelete() {
    deleteLoading.value = true
    try {
        await deleteDataset(datasetId.value)
        if (dataset.value) {
            libraryStore.removeDataset(dataset.value.id)
        }
        showToast(t('"{name}" moved to trash.', SCOPE, { name: dataset.value?.name ?? '' }), 'neutral')
        router.push({ name: 'datasets' })
    } catch (err) {
        // A pool refuses deletion with a 409 naming what has to happen first.
        showToast(errorDetail(err, t('Failed to delete dataset.', SCOPE)), 'danger')
        deleteLoading.value = false
    }
}

// ── Add recording ─────────────────────────────────────────────────────────

const showAddItem = ref(false)
const addItemSelectedHashes = ref<string[]>([])
const addItemLoading = ref(false)
const addItemError = ref<string | null>(null)

const addableRecordings = computed(() => {
    const existingHashes = new Set(items.value.map(i => i.object_hash).filter(Boolean))
    return recordingsStore.recordings.filter(r => !existingHashes.has(r.hash))
})

function openAddItem() {
    showAddItem.value = true
}

function closeAddItem() {
    showAddItem.value = false
    addItemSelectedHashes.value = []
    addItemError.value = null
}

async function submitAddItem() {
    if (!addItemSelectedHashes.value.length) {
        addItemError.value = t('Select at least one recording.', SCOPE)
        return
    }
    addItemLoading.value = true
    addItemError.value = null
    try {
        const ctId = await getRecordingContentTypeId()
        const results = await Promise.allSettled(
            addItemSelectedHashes.value.map(hash =>
                addDatasetItem(datasetId.value, { content_type_id: ctId, object_id: hash })
            )
        )
        results.forEach(r => {
            if (r.status === 'fulfilled') {
                items.value.push(r.value)
            }
        })
        const failure = settledFailure(results)
        if (failure) {
            addItemError.value = failure.reason
                ? t('{count} recording(s) could not be added: {reason}', SCOPE, failure)
                : t('{count} recording(s) could not be added.', SCOPE, failure)
            return
        }
        showAddItem.value = false
        addItemSelectedHashes.value = []
    } catch (err) {
        addItemError.value = errorDetail(err, t('Failed to add recordings.', SCOPE))
    } finally {
        addItemLoading.value = false
    }
}

// ── Add-new menu dispatcher ──────────────────────────────────────────────

function handleAddNew (event: Event) {
    const value = (event as CustomEvent<{ item: { value: string } }>).detail.item.value
    if (value === 'recording') {
        openAddItem()
    } else if (value === 'media') {
        openAddMedia()
    } else if (value === 'folder') {
        openCreateFolder()
    }
}

// ── Add media file ─────────────────────────────────────────────────────────

const showAddMedia = ref(false)

/** Hashes already on this dataset; the picker excludes them from its list. */
const datasetMediaHashes = computed(
    () => items.value.map(i => i.object_hash).filter((h): h is string => !!h),
)

function openAddMedia () {
    showAddMedia.value = true
}

function closeAddMedia () {
    showAddMedia.value = false
}

async function onAddMediaSubmit (hashes: string[]) {
    try {
        const ctId = await getMediaContentTypeId()
        const results = await Promise.allSettled(
            hashes.map(hash =>
                addDatasetItem(datasetId.value, { content_type_id: ctId, object_id: hash })
            )
        )
        results.forEach(r => {
            if (r.status === 'fulfilled') {
                items.value.push(r.value)
            }
        })
        const failure = settledFailure(results)
        if (failure) {
            showToast(
                failure.reason
                    ? t('{count} media file(s) could not be added: {reason}', SCOPE, failure)
                    : t('{count} media file(s) could not be added.', SCOPE, failure),
                'warning',
            )
        }
        showAddMedia.value = false
    } catch (err) {
        showToast(errorDetail(err, t('Failed to add media files.', SCOPE)), 'danger')
    }
}

async function removeItem(item: DatasetItem) {
    const itemId = item.id
    if (itemId === null) {
        return
    }
    try {
        await removeDatasetItem(datasetId.value, itemId)
        items.value = items.value.filter(i => i.id !== itemId)
    } catch (err) {
        showToast(errorDetail(err, t('Failed to remove item.', SCOPE)), 'danger')
    }
}

const attachMediaItem = ref<DatasetItem | null>(null)

/** Route the recording row menu: attach media opens the dialog, anything else removes. */
function onRecordingAction(value: string, item: DatasetItem) {
    if (onOrderAction(value, item)) {
        return
    }
    if (value === 'attach-media') {
        attachMediaItem.value = item
    } else if (value === 'edit') {
        openEditRecording(item)
    } else if (value === 'move-folder') {
        openMoveItem(item)
    } else if (value === 'approve' || value === 'withdraw-approval') {
        setApproval(item, value === 'approve')
    } else if (value === 'veto') {
        openVeto(item)
    } else {
        removeItem(item)
    }
}

/** Route the media row menu: move to folder opens the dialog, anything else removes. */
function onMediaAction(value: string, item: DatasetItem) {
    if (onOrderAction(value, item)) {
        return
    }
    if (value === 'move-folder') {
        openMoveItem(item)
    } else {
        removeItem(item)
    }
}

// ── Edit recording ─────────────────────────────────────────────────────────

const editingRec = ref<Recording | null>(null)

// The dataset list only carries the item's hash and name, so fetch the full
// recording before opening the shared edit dialog.
async function openEditRecording(item: DatasetItem) {
    if (!item.object_hash) {
        return
    }
    try {
        editingRec.value = await getRecordingDetail(item.object_hash)
    } catch {
        showToast(t('Failed to load recording.', SCOPE), 'danger')
    }
}

function onRecordingEdited(updated: Recording) {
    const item = items.value.find(i => i.object_hash === updated.hash)
    if (item) {
        item.object_name = recordingName(updated)
    }
}

// ── Access rights ─────────────────────────────────────────────────────────

const grantFn = (payload: Parameters<typeof grantDatasetAccess>[1]) =>
    grantDatasetAccess(datasetId.value, payload)

const revokeFn = (right: AccessRight) =>
    revokeDatasetAccess(datasetId.value, right.id)

const assessFn = (right: AccessRight, payload: AssessmentPayload) =>
    assessDatasetAccess(datasetId.value, right.id, payload)

</script>

<template>
    <main class="dataset-view">
        <wa-spinner v-if="loading" class="loading-center"></wa-spinner>
        <wa-callout v-else-if="error" class="dataset-view__error" variant="danger">{{ error }}</wa-callout>

        <wa-scroller v-else-if="dataset" orientation="vertical">
            <div class="dataset-view__scroll-wrap">
                <header class="page-header">
                <div class="page-header-start">
                    <h1>{{ dataset.name }}</h1>
                </div>
                <wa-button
                    appearance="plain"
                    class="go-back-button"
                    size="s"
                    variant="text"
                    @click="goBack"
                >
                    <wa-icon name="arrow-left" slot="start"></wa-icon>
                    {{ t('Back', SCOPE) }}
                </wa-button>
                <wa-dropdown
                    placement="bottom-end"
                    @click.stop
                    @wa-select="handleHeaderAction"
                >
                    <wa-button appearance="plain" slot="trigger" variant="neutral">
                        <wa-icon name="ellipsis"></wa-icon>
                    </wa-button>
                    <wa-dropdown-item :disabled="!items.length" value="open">
                        <wa-icon name="arrow-up-right-from-square" slot="icon" variant="brand"></wa-icon>
                        {{ t('Open in viewer', SCOPE) }}
                    </wa-dropdown-item>
                    <wa-dropdown-item v-if="isManager" value="edit">
                        <wa-icon name="pencil" slot="icon"></wa-icon>
                        {{ t('Edit', SCOPE) }}
                    </wa-dropdown-item>
                    <wa-dropdown-item v-if="isManager" value="share">
                        <wa-icon name="share" slot="icon"></wa-icon>
                        {{ t('Grant access', SCOPE) }}
                    </wa-dropdown-item>
                    <wa-dropdown-item v-if="isManager" value="delete" variant="danger">
                        <wa-icon name="trash" slot="icon"></wa-icon>
                        {{ t('Move to trash', SCOPE) }}
                    </wa-dropdown-item>
                </wa-dropdown>
            </header>

            <p v-if="dataset.description" class="dataset-description">{{ dataset.description }}</p>

            <!-- ── Items section ──────────────────────────────────────── -->
            <div class="section-header">
                <h2>{{ t('Items', SCOPE) }}</h2>
                <wa-dropdown v-if="canManageFolders || (isManager && !isPool)"
                    placement="bottom-end"
                    @wa-select="handleAddNew"
                >
                    <wa-button
                        appearance="plain"
                        size="s"
                        slot="trigger"
                        variant="brand"
                    >
                        <wa-icon name="plus" slot="start"></wa-icon>
                        {{ t('Add new', SCOPE) }}
                    </wa-button>
                    <wa-dropdown-item v-if="!isPool" value="recording">
                        <wa-icon name="file-music" slot="icon"></wa-icon>
                        {{ t('Recording', SCOPE) }}
                    </wa-dropdown-item>
                    <wa-dropdown-item v-if="!isPool" value="media">
                        <wa-icon name="file" slot="icon"></wa-icon>
                        {{ t('Media file', SCOPE) }}
                    </wa-dropdown-item>
                    <wa-dropdown-item v-if="canManageFolders" value="folder">
                        <wa-icon name="folder-plus" slot="icon"></wa-icon>
                        {{ t('Folder', SCOPE) }}
                    </wa-dropdown-item>
                </wa-dropdown>
            </div>

            <wa-tab-group @wa-tab-show="onTabShow">
                <wa-tab panel="items" slot="nav">{{ t('All items', SCOPE) }}</wa-tab>
                <wa-tab panel="browse" slot="nav">{{ t('Browse recordings', SCOPE) }}</wa-tab>
                <wa-tab-panel name="items">
                    <p v-if="!items.length" class="empty-state recordings-empty">
                        {{ t('No items in this dataset yet.', SCOPE) }}
                    </p>

                    <div v-else class="list-rows" ref="listRef">
                        <template v-for="row in displayRows" :key="rowKey(row)">
                            <div v-if="row.kind === 'folder' && row.folder"
                                class="folder-row"
                                :style="{ paddingLeft: `${row.depth * 1.5}rem` }"
                            >
                                <div class="folder-row__main">
                                    <wa-icon class="folder-row__icon" name="folder"></wa-icon>
                                    <span class="folder-row__name">{{ row.folder.name }}</span>
                                </div>
                                <wa-dropdown v-if="canManageFolders"
                                    placement="bottom-end"
                                    @click.stop
                                    @wa-select="onFolderAction($event, row.folder)"
                                >
                                    <wa-button appearance="plain" size="s" slot="trigger" variant="neutral">
                                        <wa-icon name="ellipsis"></wa-icon>
                                    </wa-button>
                                    <wa-dropdown-item value="edit">
                                        <wa-icon name="pencil" slot="icon"></wa-icon>
                                        {{ t('Rename or move', SCOPE) }}
                                    </wa-dropdown-item>
                                    <wa-dropdown-item value="delete" variant="danger">
                                        <wa-icon name="trash" slot="icon"></wa-icon>
                                        {{ t('Delete folder', SCOPE) }}
                                    </wa-dropdown-item>
                                </wa-dropdown>
                            </div>
                            <template v-else-if="row.item">
                                <div v-for="item in [row.item]"
                                    class="tree-row"
                                    :key="itemKey(item)"
                                    :style="{ paddingLeft: `${row.depth * 1.5}rem` }"
                                >
                                    <RecordingListRow v-if="item.object_type === 'recording' && item.object_hash"
                                        :hash="item.object_hash"
                                        :is-focused="focusedHash === item.object_hash"
                                        :is-selected="selected.has(item.object_hash)"
                                        :name="itemName(item)"
                                        :selection-active="selected.size > 0"
                                        @checkbox-click="onCheckboxClick(item.object_hash)"
                                        @dropdown-action="onRecordingAction($event, item)"
                                        @open="openRecordings([item.object_hash])"
                                        @row-click="onRowClick(item.object_hash, $event)"
                                        @row-dblclick="openRecordings([item.object_hash])"
                                    >
                                        <template #meta>
                                            <span v-if="orderOrdinal(item) !== null"
                                                class="item-ordinal"
                                                :title="orderOrdinalTitle(item)"
                                            >
                                                {{ orderOrdinal(item) }}
                                            </span>
                                            <wa-tag v-if="isUnreleased(item)" size="s" variant="warning">
                                                {{ t('Unreleased', SCOPE) }}
                                            </wa-tag>
                                            <wa-tag v-if="awaitsApproval(item)" size="s" variant="neutral">
                                                {{ approvalLabel(reviewOf(item)!) }}
                                            </wa-tag>
                                        </template>
                                        <template #actions>
                                            <template v-if="isManager && !isPool">
                                                <wa-dropdown-item value="edit">
                                                    <wa-icon name="pencil" slot="icon"></wa-icon>
                                                    {{ t('Edit', SCOPE) }}
                                                </wa-dropdown-item>
                                                <wa-dropdown-item value="attach-media">
                                                    <wa-icon name="paperclip" slot="icon"></wa-icon>
                                                    {{ t('Attach media', SCOPE) }}
                                                </wa-dropdown-item>
                                            </template>
                                            <wa-dropdown-item v-for="entry in orderMenu(item)" :key="entry.value"
                                                :disabled="entry.disabled"
                                                :value="entry.value"
                                            >
                                                <wa-icon :name="entry.icon" slot="icon"></wa-icon>
                                                {{ entry.label }}
                                            </wa-dropdown-item>
                                            <wa-dropdown-item v-if="canMoveItem(item)" value="move-folder">
                                                <wa-icon name="folder-open" slot="icon"></wa-icon>
                                                {{ t('Move to folder', SCOPE) }}
                                            </wa-dropdown-item>
                                            <template v-if="awaitsApproval(item)">
                                                <wa-dropdown-item v-if="!reviewOf(item)?.approved_by_me"
                                                    :disabled="approvalPending(item)"
                                                    value="approve"
                                                >
                                                    <wa-icon name="check" slot="icon"></wa-icon>
                                                    {{ t('Approve for release', SCOPE) }}
                                                </wa-dropdown-item>
                                                <wa-dropdown-item v-else
                                                    :disabled="approvalPending(item)"
                                                    value="withdraw-approval"
                                                >
                                                    <wa-icon name="rotate-left" slot="icon"></wa-icon>
                                                    {{ t('Withdraw approval', SCOPE) }}
                                                </wa-dropdown-item>
                                            </template>
                                            <wa-dropdown-item v-if="reviewOf(item)" value="veto" variant="danger">
                                                <wa-icon name="ban" slot="icon"></wa-icon>
                                                {{ t('Veto…', SCOPE) }}
                                            </wa-dropdown-item>
                                            <wa-dropdown-item v-if="canRemoveItem(item)"
                                                value="remove"
                                                variant="danger"
                                            >
                                                <wa-icon name="xmark" slot="icon"></wa-icon>
                                                {{ t('Remove from dataset', SCOPE) }}
                                            </wa-dropdown-item>
                                        </template>
                                    </RecordingListRow>
                                    <MediaListRow v-else-if="item.object_type === 'mediafile' && item.object_hash"
                                        :file-extension="item.file_extension"
                                        :hash="item.object_hash"
                                        :is-focused="false"
                                        :is-selected="false"
                                        :is-supported="item.is_supported ?? false"
                                        :media-type="item.media_type"
                                        :name="itemName(item)"
                                        @dropdown-action="onMediaAction($event, item)"
                                        @open="openMedia(item.object_hash)"
                                        @row-dblclick="openMedia(item.object_hash)"
                                    >
                                        <template #meta>
                                            <span v-if="orderOrdinal(item) !== null"
                                                class="item-ordinal"
                                                :title="orderOrdinalTitle(item)"
                                            >
                                                {{ orderOrdinal(item) }}
                                            </span>
                                        </template>
                                        <template #actions>
                                            <wa-dropdown-item v-for="entry in orderMenu(item)" :key="entry.value"
                                                :disabled="entry.disabled"
                                                :value="entry.value"
                                            >
                                                <wa-icon :name="entry.icon" slot="icon"></wa-icon>
                                                {{ entry.label }}
                                            </wa-dropdown-item>
                                            <wa-dropdown-item v-if="canMoveItem(item)" value="move-folder">
                                                <wa-icon name="folder-open" slot="icon"></wa-icon>
                                                {{ t('Move to folder', SCOPE) }}
                                            </wa-dropdown-item>
                                            <wa-dropdown-item v-if="canRemoveItem(item)"
                                                value="remove"
                                                variant="danger"
                                            >
                                                <wa-icon name="xmark" slot="icon"></wa-icon>
                                                {{ t('Remove from dataset', SCOPE) }}
                                            </wa-dropdown-item>
                                        </template>
                                    </MediaListRow>
                                    <div v-else class="list-row">
                                        <div class="list-row-main">
                                            <wa-icon class="icon-muted" name="file"></wa-icon>
                                            <span class="list-row-name">
                                                {{ itemName(item) }}
                                            </span>
                                            <span v-if="orderOrdinal(item) !== null"
                                                class="item-ordinal"
                                                :title="orderOrdinalTitle(item)"
                                            >
                                                {{ orderOrdinal(item) }}
                                            </span>
                                            <StoredAsUploadedTag v-if="storedAsUploaded(item)"
                                                :anchor="`dataset-item-as-uploaded-${itemKey(item)}`"
                                            ></StoredAsUploadedTag>
                                            <div v-if="canOrderItem(item) || canMoveItem(item) || canRemoveItem(item)"
                                                class="list-row-actions"
                                            >
                                                <wa-dropdown
                                                    placement="bottom-end"
                                                    @wa-select.stop="onOtherItemSelect($event, item)"
                                                >
                                                    <wa-button
                                                        appearance="plain"
                                                        size="s"
                                                        slot="trigger"
                                                    >
                                                        <wa-icon name="ellipsis"></wa-icon>
                                                    </wa-button>
                                                    <wa-dropdown-item v-for="move in orderMenu(item)" :key="move.value"
                                                        :disabled="move.disabled"
                                                        :value="move.value"
                                                    >
                                                        <wa-icon :name="move.icon" slot="icon"></wa-icon>
                                                        {{ move.label }}
                                                    </wa-dropdown-item>
                                                    <wa-dropdown-item v-if="canMoveItem(item)" value="move-folder">
                                                        <wa-icon name="folder-open" slot="icon"></wa-icon>
                                                        {{ t('Move to folder', SCOPE) }}
                                                    </wa-dropdown-item>
                                                    <wa-dropdown-item v-if="canRemoveItem(item)"
                                                        value="remove"
                                                        variant="danger"
                                                    >
                                                        <wa-icon name="xmark" slot="icon"></wa-icon>
                                                        {{ t('Remove from dataset', SCOPE) }}
                                                    </wa-dropdown-item>
                                                </wa-dropdown>
                                            </div>
                                        </div>
                                    </div>
                                </div>
                            </template>
                        </template>
                        <!-- Selection action bar -->
                        <div v-if="selected.size > 0" class="selection-bar">
                            <span class="selection-bar__count">
                                {{ t('{count} selected', SCOPE, { count: selected.size }) }}
                            </span>
                            <wa-button
                                appearance="plain"
                                size="s"
                                variant="neutral"
                                @click="clearSelection"
                            >
                                {{ t('Clear selection', SCOPE) }}
                            </wa-button>
                            <wa-button
                                appearance="filled-outlined"
                                size="s"
                                variant="brand"
                                @click="openSelectionInViewer"
                            >
                                <wa-icon name="arrow-up-right-from-square" slot="start"></wa-icon>
                                {{
                                    selected.size === 1
                                    ? t('Open recording', SCOPE)
                                    : t('Open {count} recordings', SCOPE, { count: selected.size })
                                }}
                            </wa-button>
                        </div>
                    </div>
                </wa-tab-panel>
                <wa-tab-panel name="browse">
                    <DatasetBrowser v-if="browseOpened"
                        :can-manage="canManageMembers"
                        :dataset-id="datasetId"
                        ref="browser"
                    ></DatasetBrowser>
                </wa-tab-panel>
            </wa-tab-group>

            <!-- ── Access rights section ──────────────────────────────── -->
            <template v-if="isManager">
                <wa-divider class="section-divider"></wa-divider>
                <AccessRightsPanel
                    ref="accessPanel"
                    v-model:accessRights="accessRights"
                    :assessFn="assessFn"
                    :grantFn="grantFn"
                    :infoMessage="t('Anyone with read access to this dataset can read all recordings in it, including recordings added in the future.', SCOPE)"
                    :listedRightId="listedRightId"
                    :readPermLabel="t('Read (grants access to all recordings)', SCOPE)"
                    :revokeFn="revokeFn"
                    :tokenHint="t('Provide this token to users so they can access the dataset.', SCOPE)"
                    :tokenLinks="tokenLinks"
                    :tokenPlaceholder="t('e.g. team-neuro-2025', SCOPE)"
                ></AccessRightsPanel>
            </template>

            <template v-if="canEditConfig">
                <wa-divider class="section-divider"></wa-divider>
                <DatasetPublicListingSection
                    :accessRights="accessRights"
                    :datasetId="datasetId"
                    @change="onListingChange"
                ></DatasetPublicListingSection>
                <wa-divider class="section-divider"></wa-divider>
                <DatasetPoolSection :datasetId="datasetId" @change="onPoolChange"></DatasetPoolSection>
                <wa-divider class="section-divider"></wa-divider>
                <wa-details :summary="t('Viewer settings', SCOPE)">
                    <p class="dataset-viewer-config__hint">
                        {{ t('Override viewer defaults for this dataset. These apply on top of the deployment defaults whenever the dataset is opened in the viewer. Leave empty to use the deployment defaults.', SCOPE) }}
                    </p>
                    <ViewerConfigEditor
                        :overrides="dataset.viewer_config"
                        :saving="savingConfig"
                        @save="onSaveViewerConfig"
                    ></ViewerConfigEditor>
                </wa-details>
            </template>
            </div>
        </wa-scroller>
    </main>

    <!-- Edit dialog -->
    <wa-dialog
        :label="t('Edit dataset', SCOPE)"
        :open="showEdit"
        @wa-hide.self="closeEdit"
    >
        <div class="dialog-form">
            <wa-callout v-if="editError" variant="danger">{{ editError }}</wa-callout>
            <wa-input
                :disabled="editLoading"
                :label="t('Name', SCOPE)"
                size="s"
                type="text"
                v-wa="[input, 'editName']"
            ></wa-input>
            <wa-textarea
                :disabled="editLoading"
                :label="t('Description', SCOPE)"
                rows="3"
                size="s"
                v-wa="[input, 'editDescription']"
            ></wa-textarea>
            <wa-switch
                :disabled="editLoading"
                size="s"
                v-wa="[input, 'editPreloadMembers']"
            >
                {{ t('Load all members when opened', SCOPE) }}
            </wa-switch>
            <p class="dataset-view__hint">
                {{ t('The viewer loads every member as the dataset opens, for a dataset whose work spans its members, such as a teaching session. Otherwise it lists them and loads each when it is opened. Refused for a dataset larger than the deployment allows.', SCOPE) }}
            </p>
            <template v-if="canEditConfig && !isPool">
                <wa-switch
                    :disabled="editLoading"
                    size="s"
                    v-wa="[input, 'editReleaseGated']"
                >
                    {{ t('Release-gated', SCOPE) }}
                </wa-switch>
                <p class="dataset-view__hint">
                    {{ t('Members of a release-gated dataset stay hidden from readers until a release run publishes them, never resolve through a share link, and are dated by their release month rather than their upload time. Turning the gate off publishes every unreleased member.', SCOPE) }}
                </p>
            </template>
            <p v-else-if="canEditConfig" class="dataset-view__hint">
                {{ t('The release gate belongs to the submission pool and stays on while the pool exists.', SCOPE) }}
            </p>
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="editLoading"
                variant="neutral"
                @click="closeEdit"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :loading="editLoading"
                variant="brand"
                @click="submitEdit"
            >
                {{ t('Save', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

    <!-- Delete dialog -->
    <wa-dialog
        :label="t('Move to trash', SCOPE)"
        :open="showDelete"
        @wa-hide.self="closeDelete"
    >
        <i18n-t class="dialog-text" keypath="DatasetView.move_to_trash_confirm" tag="p">
            <template #name>
                <strong>{{ dataset?.name }}</strong>
            </template>
        </i18n-t>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="deleteLoading"
                variant="neutral"
                @click="closeDelete"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :loading="deleteLoading"
                variant="danger"
                @click="confirmDelete"
            >
                {{ t('Move to trash', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

    <!-- Add recording dialog -->
    <wa-dialog
        :label="t('Add recording', SCOPE)"
        :open="showAddItem"
        @wa-hide.self="closeAddItem"
    >
        <div class="dialog-form">
            <wa-callout v-if="addItemError" variant="danger">{{ addItemError }}</wa-callout>
            <p v-if="!addableRecordings.length" class="empty-note">
                {{ t('All available recordings are already in this dataset.', SCOPE) }}
            </p>
            <template v-else>
                <label class="select-label">{{ t('Recordings', SCOPE) }}</label>
                <select
                    class="recording-select"
                    :disabled="addItemLoading"
                    multiple
                    v-model="addItemSelectedHashes"
                >
                    <option v-for="rec in addableRecordings" :key="rec.hash" :value="rec.hash">
                        {{ recordingName(rec) }}
                    </option>
                </select>
            </template>
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="addItemLoading"
                variant="neutral"
                @click="closeAddItem"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :disabled="!addItemSelectedHashes.length || !addableRecordings.length"
                :loading="addItemLoading"
                variant="brand"
                @click="submitAddItem"
            >
                {{ t('Add', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

    <!-- Add media dialog -->
    <MediaPickerDialog
        :exclude-hashes="datasetMediaHashes"
        :open="showAddMedia"
        @add="onAddMediaSubmit"
        @close="closeAddMedia"
    ></MediaPickerDialog>

    <!-- Attach media to recording dialog -->
    <RecordingMediaDialog
        :open="!!attachMediaItem"
        :recording-hash="attachMediaItem?.object_hash ?? ''"
        :recording-name="attachMediaItem?.object_name ?? ''"
        @close="attachMediaItem = null"
    ></RecordingMediaDialog>

    <!-- Edit recording dialog -->
    <EditRecordingDialog
        :recording="editingRec"
        @close="editingRec = null"
        @updated="onRecordingEdited"
    />

    <!-- Create / edit folder dialog -->
    <wa-dialog
        :label="editingFolder ? t('Edit folder', SCOPE) : t('New folder', SCOPE)"
        :open="showFolderDialog"
        @wa-hide.self="closeFolderDialog"
    >
        <div class="dialog-form">
            <wa-callout v-if="folderDialogError" variant="danger">{{ folderDialogError }}</wa-callout>
            <wa-input
                :disabled="folderDialogLoading"
                :label="t('Name', SCOPE)"
                size="s"
                type="text"
                v-wa="[folderInput, 'name']"
            ></wa-input>
            <wa-select
                :disabled="folderDialogLoading"
                :label="t('Parent folder', SCOPE)"
                size="s"
                v-wa="[folderInput, 'parentId']"
            >
                <wa-option value="">{{ t('Dataset root', SCOPE) }}</wa-option>
                <wa-option v-for="option in folderParentOptions" :key="option.folder.id" :value="String(option.folder.id)">
                    {{ folderOptionLabel(option) }}
                </wa-option>
            </wa-select>
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="folderDialogLoading"
                variant="neutral"
                @click="closeFolderDialog"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :loading="folderDialogLoading"
                variant="brand"
                @click="submitFolder"
            >
                {{ editingFolder ? t('Save', SCOPE) : t('Create', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

    <!-- Veto dialog -->
    <wa-dialog
        :label="t('Veto recording', SCOPE)"
        :open="!!vetoItem"
        @wa-hide.self="closeVeto"
    >
        <div class="dialog-form">
            <p>
                {{ t('A veto removes the member at once, released or not, and cannot be undone: a pooled recording is deleted from the platform, and any other recording leaves this dataset. Use it for content that identifies the patient whatever the class size.', SCOPE) }}
            </p>
            <wa-select
                :disabled="vetoing"
                :label="t('Reason', SCOPE)"
                :placeholder="t('Choose a reason', SCOPE)"
                size="s"
                v-wa="[vetoInput, 'reason']"
            >
                <wa-option v-for="reason in VETO_REASONS" :key="reason" :value="reason">
                    {{ vetoReasonLabels[reason] }}
                </wa-option>
            </wa-select>
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="vetoing"
                variant="neutral"
                @click="closeVeto"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :disabled="!vetoInput.reason"
                :loading="vetoing"
                variant="danger"
                @click="confirmVeto"
            >
                {{ t('Veto and remove', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

    <!-- Delete folder dialog -->
    <wa-dialog
        :label="t('Delete folder', SCOPE)"
        :open="!!deletingFolder"
        @wa-hide.self="closeDeleteFolder"
    >
        <p>
            {{ t('The folder and its sub-folders are deleted. The items inside are not removed from the dataset — they move back to the dataset root.', SCOPE) }}
        </p>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="deleteFolderLoading"
                variant="neutral"
                @click="closeDeleteFolder"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :loading="deleteFolderLoading"
                variant="danger"
                @click="confirmDeleteFolder"
            >
                {{ t('Delete folder', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

    <!-- Move item to folder dialog -->
    <wa-dialog
        :label="t('Move to folder', SCOPE)"
        :open="!!movingItem"
        @wa-hide.self="closeMoveItem"
    >
        <div class="dialog-form">
            <wa-select
                :disabled="moveItemLoading"
                :label="t('Folder', SCOPE)"
                size="s"
                v-wa="[moveInput, 'folderId']"
            >
                <wa-option value="">{{ t('Dataset root', SCOPE) }}</wa-option>
                <wa-option v-for="option in folderOptions" :key="option.folder.id" :value="String(option.folder.id)">
                    {{ folderOptionLabel(option) }}
                </wa-option>
            </wa-select>
        </div>
        <div slot="footer" class="form-actions">
            <wa-button
                appearance="filled-outlined"
                :disabled="moveItemLoading"
                variant="neutral"
                @click="closeMoveItem"
            >
                {{ t('Cancel', SCOPE) }}
            </wa-button>
            <wa-button
                appearance="filled-outlined"
                :loading="moveItemLoading"
                variant="brand"
                @click="submitMoveItem"
            >
                {{ t('Move', SCOPE) }}
            </wa-button>
        </div>
    </wa-dialog>

</template>

<style scoped>
.dataset-view__hint {
    color: var(--wa-color-text-quiet);
    font-size: var(--wa-font-size-s);
    margin: 0;
}

.dataset-view {
    /* Width of the centred content column, shared by the scroller's inner wrap and
     * the error callout. */
    --content-width: 960px;
    /* Fill the remaining vertical space within .route-view-wrapper so the
     * internal wa-scroller resolves its height against a bounded box. The
     * padding stays on the host so it shows as a visible inset around the
     * scroller — content scrolls within the inset rather than sliding
     * flush with the viewport edges. */
    flex: 1;
    display: flex;
    flex-direction: column;
    min-height: 0;
    overflow: hidden;
    width: 100%;
    padding: var(--wa-space-xl) var(--wa-space-m);
}

.dataset-view__scroll-wrap {
    /* Centring lives here, inside the scroller, rather than on the host: the
     * scroller has to span the full width so its scrollbar rides the viewport
     * edge instead of the content column. Flex-1 wrap for wa-scroller — see
     * AGENTS.md → WebAwesome shadow-DOM layout gotchas. */
    flex: 1;
    display: flex;
    flex-direction: column;
    gap: var(--wa-space-m);
    margin: 0 auto;
    max-width: var(--content-width);
    min-height: 0;
    overflow: hidden;
    width: 100%;
}
    .dataset-view__scroll-wrap > * {
        /* Clear the margins from the flex children to avoid extra spacing inside the scroll wrap. */
        margin: 0;
    }

.dataset-view__error {
    /* Held to the content column now that the host no longer centres its children. */
    margin: 0 auto;
    max-width: var(--content-width);
    width: 100%;
}

.dataset-description {
    color: var(--wa-color-text-quiet);
    margin-bottom: 1.5rem;
    margin-top: -0.75rem;
}

.recordings-empty {
    padding: 1.5rem 0;
}

.folder-row {
    align-items: center;
    display: flex;
    gap: 0.5rem;
    justify-content: space-between;
    padding-bottom: 0.25rem;
    padding-top: 0.75rem;
}

.folder-row__main {
    align-items: center;
    display: flex;
    gap: 0.5rem;
    min-width: 0;
}

.folder-row__icon {
    color: var(--wa-color-text-quiet);
    flex-shrink: 0;
}

.folder-row__name {
    font-weight: var(--wa-font-weight-semibold);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}

.tree-row > * {
    width: 100%;
}

.icon-muted {
    color: var(--wa-color-text-quiet);
    flex-shrink: 0;
}

/* The place of an arranged item in its folder's manual order, which only a manager is served. */
.item-ordinal {
    border: 1px solid var(--wa-color-surface-border);
    border-radius: var(--wa-border-radius-pill);
    color: var(--wa-color-text-quiet);
    flex-shrink: 0;
    font-size: var(--wa-font-size-xs);
    font-variant-numeric: tabular-nums;
    line-height: 1;
    padding: 0.2rem 0.45rem;
}

.dialog-form {
    display: flex;
    flex-direction: column;
    gap: 1rem;
}

.dialog-text {
    margin: 0;
}

.empty-note {
    color: var(--wa-color-text-quiet);
    margin: 0;
}

.select-label {
    font-size: 0.875rem;
    font-weight: 500;
}

.recording-select {
    border: 1px solid var(--wa-color-neutral-border-normal);
    border-radius: 6px;
    font-size: 0.875rem;
    min-height: 12rem;
    max-height: 24rem;
    overflow-y: auto;
    padding: 0.25rem 0;
    width: 100%;
}

.recording-select option {
    padding: 0.3rem 0.75rem;
}

.dataset-viewer-config__hint {
    color: var(--wa-color-text-quiet);
    font-size: 0.9rem;
    margin: 0 0 0.75rem;
}
</style>

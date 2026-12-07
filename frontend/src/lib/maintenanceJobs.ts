/**
 * What a maintenance job page decides from a job, apart from how it is worded.
 *
 * @package    epicurrents-platform
 */

import type { MaintenanceJob } from '#api/maintenance'

/**
 * Whether a read of `job` should be followed by a read of the maintenance status.
 *
 * A change in the job always is. So is every read of a host job in flight: whether it can be marked as failed
 * depends on the agent having stopped reporting, and an agent that died leaves the job exactly as it was. The page
 * reads the job when the change token moves, which it does as the agent goes stale.
 *
 * @param job - the job as just read.
 * @param changed - whether it differs from the previous read.
 */
export function needsAgentStatus (job: MaintenanceJob, changed: boolean) {
    return changed || (job.in_flight && job.executor === 'host')
}

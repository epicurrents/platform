/**
 * Tests for what a job page reads beside the job itself.
 */

import { describe, it, expect } from 'vitest'
import type { MaintenanceJob } from '#api/maintenance'
import { needsAgentStatus } from '#lib/maintenanceJobs'

function job (overrides: Partial<MaintenanceJob>): MaintenanceJob {
    return { executor: 'host', in_flight: true, ...overrides } as MaintenanceJob
}

describe('needsAgentStatus', () => {
    it('is true whenever the job changed', () => {
        expect(needsAgentStatus(job({ in_flight: false }), true)).toBe(true)
        expect(needsAgentStatus(job({ executor: 'celery' }), true)).toBe(true)
    })

    it('is true on every read of a host job in flight, since an agent that died changes nothing on the job', () => {
        expect(needsAgentStatus(job({}), false)).toBe(true)
    })

    it('is false for an unchanged job that is settled, or that a worker runs', () => {
        expect(needsAgentStatus(job({ in_flight: false }), false)).toBe(false)
        expect(needsAgentStatus(job({ executor: 'celery' }), false)).toBe(false)
    })
})

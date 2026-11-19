import { describe, expect, it } from 'vitest'
import { PUBLIC_PAGE_PATH, PUBLIC_PAGE_ROUTE, publicPageRoutes } from './publicPage'

describe('publicPageRoutes', () => {
    it('registers nothing for a project without a page', () => {
        expect(publicPageRoutes({})).toEqual([])
    })

    it('registers one route at the fixed address, readable without an account', () => {
        const routes = publicPageRoutes({ publicPage: { component: {}, label: 'Privacy' } })
        expect(routes).toHaveLength(1)
        const [route] = routes
        expect(route!.path).toBe(PUBLIC_PAGE_PATH)
        expect(route!.name).toBe(PUBLIC_PAGE_ROUTE)
        expect(route!.meta).toEqual({ title: 'Privacy' })
        // The guard treats a route as public unless its meta asks for a session.
        expect(route!.meta).not.toHaveProperty('requiresAuth')
        expect(route!.meta).not.toHaveProperty('requiresAuthUnlessToken')
    })
})

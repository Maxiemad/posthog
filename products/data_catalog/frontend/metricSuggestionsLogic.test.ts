import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import type { MetricSuggestionListApi, ProposedMetricApi } from './generated/api.schemas'
import { metricSuggestionsLogic } from './metricSuggestionsLogic'

const proposal = (name: string, definition: string): ProposedMetricApi => ({
    name,
    description: '',
    definition,
    measures: 1,
    people: 2,
    views: 2,
    built: 2,
    charts: [],
    other_charts: 0,
    surfaces: [],
    agents: null,
    complexity: 1,
    priority: 1,
})

const SUGGESTIONS: MetricSuggestionListApi = {
    enabled: true,
    results: [
        {
            name: 'purchaseRevenue',
            variants: [
                {
                    id: 'revenue-gross',
                    proposal: proposal('purchaseRevenue', 'SELECT sum(amount) FROM events'),
                    edit_before_save: false,
                },
                {
                    id: 'revenue-net',
                    proposal: proposal('purchaseRevenue', 'SELECT sum(amount) - sum(refund) FROM events'),
                    edit_before_save: false,
                },
            ],
        },
        {
            name: 'trialStarts',
            variants: [{ id: 'trials', proposal: proposal('trialStarts', 'SELECT count()'), edit_before_save: false }],
        },
    ],
}

const LIST_URL = '/api/projects/:team_id/data_catalog/metric_suggestions/'
const REFRESHED_EVENT = 'data catalog suggested metrics refreshed'
const DISMISSED_EVENT = 'data catalog suggested metric dismissed'

describe('metricSuggestionsLogic', () => {
    let capture: jest.SpyInstance

    beforeEach(() => {
        useMocks({ get: { [LIST_URL]: SUGGESTIONS } })
        initKeaTests()
        capture = jest.spyOn(posthog, 'capture').mockImplementation()
    })

    const entryIds = (): [string, string[]][] =>
        metricSuggestionsLogic.values.entries.map((entry) => [entry.name, entry.variants.map((variant) => variant.id)])

    it.each([
        [
            'a run starts',
            [202],
            'success',
            'Suggested metrics are refreshing. Reload the page later to see the new list.',
            'started',
        ],
        [
            'the project is not eligible',
            [403, { detail: 'Suggested metrics need AI data processing approved for your organization.' }],
            'error',
            'Suggested metrics need AI data processing approved for your organization.',
            'not_allowed',
        ],
        [
            'a run is already in flight',
            [409, { detail: 'Suggested metrics are already refreshing for this project.' }],
            'info',
            'Suggested metrics are already refreshing for this project.',
            'already_running',
        ],
        [
            'a run started less than an hour ago',
            [429, {}],
            'error',
            'A refresh of suggested metrics started less than an hour ago for this project. Try again later.',
            'too_soon',
        ],
        [
            'the rollout list is unreadable',
            [503, {}],
            'error',
            "Suggested metrics can't refresh right now. Try again in a few minutes.",
            'unavailable',
        ],
        [
            'the server fails',
            [500],
            'error',
            "Couldn't refresh suggested metrics. Try again in a few minutes.",
            'failed',
        ],
    ] as const)('tells the person when %s', async (_, response, toastKind, message, outcome) => {
        useMocks({ post: { [`${LIST_URL}refresh/`]: [...response] } })
        const toast = jest.spyOn(lemonToast, toastKind).mockImplementation()
        metricSuggestionsLogic.mount()

        metricSuggestionsLogic.actions.refreshSuggestions()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

        expect(toast).toHaveBeenCalledWith(message)
        expect(capture).toHaveBeenCalledWith(REFRESHED_EVENT, { outcome })
    })

    const [revenue, trials] = SUGGESTIONS.results
    const [gross, net] = revenue.variants

    it.each([
        [
            'a variant of an entry with two variants',
            'revenue-net',
            [{ ...revenue, variants: [gross] }, trials],
            [
                ['purchaseRevenue', ['revenue-gross']],
                ['trialStarts', ['trials']],
            ],
            { variants: 2, variant_index: 1 },
        ],
        [
            'the only variant of an entry',
            'trials',
            [revenue],
            [['purchaseRevenue', ['revenue-gross', 'revenue-net']]],
            { variants: 1, variant_index: 0 },
        ],
        [
            // The remaining variant ranks below the other entry, so the server lists that entry first.
            'the leading variant of an entry',
            'revenue-gross',
            [trials, { ...revenue, variants: [net] }],
            [
                ['trialStarts', ['trials']],
                ['purchaseRevenue', ['revenue-net']],
            ],
            { variants: 2, variant_index: 0 },
        ],
    ])(
        'dismisses %s and shows the list in the server order',
        async (_, suggestionId, afterDismiss, expected, properties) => {
            let listed = SUGGESTIONS
            useMocks({
                get: { [LIST_URL]: () => [200, listed] },
                post: {
                    [`${LIST_URL}:id/dismiss/`]: () => {
                        listed = { ...SUGGESTIONS, results: afterDismiss }
                        return [204]
                    },
                },
            })
            metricSuggestionsLogic.mount()
            await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

            metricSuggestionsLogic.actions.dismissSuggestion(suggestionId)
            await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

            expect(entryIds()).toEqual(expected)
            expect(capture).toHaveBeenCalledWith(DISMISSED_EVENT, properties)
            expect(metricSuggestionsLogic.values.dismissingId).toBeNull()
        }
    )

    it('retries a failed first load of the list one time', async () => {
        let calls = 0
        useMocks({ get: { [LIST_URL]: () => (++calls === 1 ? [500, {}] : [200, SUGGESTIONS]) } })
        metricSuggestionsLogic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

        expect(entryIds()).toEqual([
            ['purchaseRevenue', ['revenue-gross', 'revenue-net']],
            ['trialStarts', ['trials']],
        ])
        expect(metricSuggestionsLogic.values.suggestionsLoadFailed).toBe(false)
    })

    it('loads the list again when the suggestion left it before the dismiss', async () => {
        let listed = SUGGESTIONS
        useMocks({
            get: { [LIST_URL]: () => [200, listed] },
            post: { [`${LIST_URL}:id/dismiss/`]: [404, { detail: 'Not found.' }] },
        })
        jest.spyOn(lemonToast, 'error').mockImplementation()
        metricSuggestionsLogic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()
        listed = { ...SUGGESTIONS, results: SUGGESTIONS.results.slice(1) }

        metricSuggestionsLogic.actions.dismissSuggestion('revenue-gross')
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

        expect(entryIds()).toEqual([['trialStarts', ['trials']]])
        expect(capture).not.toHaveBeenCalledWith(DISMISSED_EVENT, expect.anything())
    })
})

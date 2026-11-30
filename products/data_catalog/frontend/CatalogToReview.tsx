import { useValues } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { QuillSuggestionsBanner } from 'products/warehouse_suggestions/frontend/components/QuillSuggestionsBanner'
import { warehouseSuggestionsLogic } from 'products/warehouse_suggestions/frontend/warehouseSuggestionsLogic'

import { CatalogToReviewList } from './CatalogToReviewList'
import { metricSuggestionsLogic } from './metricSuggestionsLogic'

interface SuggestedMetricsProps {
    suggestedMetricCount: number
}

function CatalogToReviewWithSuggestions({ suggestedMetricCount }: SuggestedMetricsProps): JSX.Element | null {
    const { stripState } = useValues(warehouseSuggestionsLogic)

    return (
        <CatalogToReviewList
            suggestedMetricCount={suggestedMetricCount}
            suggestionsBanner={
                stripState === 'active' ? (
                    <QuillSuggestionsBanner reviewTo={urls.dataCatalog('suggestions')} />
                ) : undefined
            }
        />
    )
}

function CatalogToReviewRows({ suggestedMetricCount }: SuggestedMetricsProps): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)

    if (!featureFlags[FEATURE_FLAGS.WAREHOUSE_SUGGESTIONS]) {
        return <CatalogToReviewList suggestedMetricCount={suggestedMetricCount} />
    }

    return <CatalogToReviewWithSuggestions suggestedMetricCount={suggestedMetricCount} />
}

function CatalogToReviewWithSuggestedMetrics(): JSX.Element | null {
    const { entries } = useValues(metricSuggestionsLogic)

    return <CatalogToReviewRows suggestedMetricCount={entries.length} />
}

export function CatalogToReview(): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)

    // The Suggested list shows only in the layered Metrics tab, which the usage flag turns on. The count links to
    // that list, so it waits for the same flag.
    if (!featureFlags[FEATURE_FLAGS.DATA_CATALOG_USAGE]) {
        return <CatalogToReviewRows suggestedMetricCount={0} />
    }

    return <CatalogToReviewWithSuggestedMetrics />
}

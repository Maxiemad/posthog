import { useActions, useValues } from 'kea'
import { useCallback, useMemo, useState } from 'react'

import { IconChevronRight, IconX } from '@posthog/icons'
import {
    Badge,
    Button,
    DataTable,
    type DataTableProps,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
    cn,
} from '@posthog/quill'

import { Language } from 'lib/components/CodeSnippet'
import { QuillTablePagination } from 'lib/components/QuillTablePagination/QuillTablePagination'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { pluralize } from 'lib/utils/strings'

import { newMetricUrl } from '../common'
import { QuillMetricCodeBlock } from '../components/QuillMetricCodeBlock'
import { GovernanceColumnHeader } from '../governance/GovernanceColumnHeader'
import { metricSuggestionsLogic } from '../metricSuggestionsLogic'
import { complexityLabel, proposedRowPrefill } from '../proposedRows'
import { hasSources, proposedUsageSummary, proposedUsageTotals } from '../proposedSources'
import { SuggestedMetricRow, catalogSuggestedMetricsLogic } from './catalogSuggestedMetricsLogic'
import { QuillProposedMetricSources } from './QuillProposedMetricSources'

function VariantsToggle({ row }: { row: SuggestedMetricRow }): JSX.Element {
    const { openEntries } = useValues(catalogSuggestedMetricsLogic)
    const { toggleVariants } = useActions(catalogSuggestedMetricsLogic)
    const open = !!openEntries[row.entryName]
    return (
        <Button
            variant="link-muted"
            size="inline"
            aria-expanded={open}
            onClick={() => toggleVariants(row.entryName)}
            className="shrink-0"
            data-attr="data-catalog-suggested-metric-variants"
        >
            <IconChevronRight className={cn('motion-safe:transition-transform', open && 'rotate-90')} />
            {pluralize(row.variants - 1, 'other definition')}
        </Button>
    )
}

function EditBeforeSaveTag(): JSX.Element {
    return (
        <Tooltip>
            <TooltipTrigger render={<span className="inline-flex shrink-0" />}>
                <Badge variant="warning">Edit before saving</Badge>
            </TooltipTrigger>
            <TooltipContent>
                PostHog hid a secret value in this suggestion. Replace each placeholder, such as __masked_secret_1__,
                with the real value before you save the metric.
            </TooltipContent>
        </Tooltip>
    )
}

function ProposedMetricName({ row, expanded }: { row: SuggestedMetricRow; expanded: boolean }): JSX.Element {
    return (
        // Zero width keeps the name, the description and the SQL out of the column's natural width. The column then
        // takes the space that the other columns leave, and long text wraps or truncates inside it.
        <div className={cn('flex min-w-40 flex-col items-start gap-0.5 py-1', row.variantIndex > 0 && 'pl-5')}>
            <div className="flex w-0 min-w-full flex-wrap items-center gap-x-2">
                <Button
                    variant="link-foreground"
                    size="inline"
                    nativeButton={false}
                    render={<LinkPrimitive to={newMetricUrl(proposedRowPrefill(row))} />}
                    className="min-w-0 font-semibold"
                    data-attr="data-catalog-governance-proposed-metric-link"
                >
                    <span className={expanded ? 'text-start break-words whitespace-normal' : 'truncate'}>
                        {row.name}
                    </span>
                </Button>
                {row.editBeforeSave && <EditBeforeSaveTag />}
                {row.variantIndex === 0 && row.variants > 1 && <VariantsToggle row={row} />}
            </div>
            {expanded ? (
                // The ignore attribute lets a person select text without collapsing the row.
                <div className="flex w-0 min-w-full flex-col gap-2" data-row-click-ignore>
                    {row.description && (
                        <Text size="xs" variant="muted" className="m-0 whitespace-normal" render={<p />}>
                            {row.description}
                        </Text>
                    )}
                    {row.measures > 1 && (
                        <Text size="xs">This suggestion merges {row.measures} recurring measures.</Text>
                    )}
                    <QuillMetricCodeBlock code={row.sql} language={Language.SQL} wrap />
                </div>
            ) : (
                // Every collapsed row renders this line, empty or not, so all collapsed rows have one height.
                <div className="flex min-h-4 w-0 min-w-full items-center gap-1">
                    {row.description && (
                        <Text size="xs" variant="muted" className="truncate" render={<span />}>
                            {row.description}
                        </Text>
                    )}
                </div>
            )}
        </div>
    )
}

function ProposedMetricUsage({ row, expanded }: { row: SuggestedMetricRow; expanded: boolean }): JSX.Element {
    return (
        <div className="flex w-48 flex-col items-start py-1 @3xl:w-80 @5xl:w-md">
            <Text size="sm" className={cn('block max-w-full', !expanded && 'truncate')} render={<span />}>
                {proposedUsageSummary(row)}
            </Text>
            {expanded && (
                <div className="flex flex-col gap-1" data-row-click-ignore>
                    {hasSources(row) && <QuillProposedMetricSources metric={row} />}
                    <Text size="xs" variant="muted" className="m-0" render={<p />}>
                        {proposedUsageTotals(row)}
                    </Text>
                </div>
            )}
        </div>
    )
}

function DismissButton({ row }: { row: SuggestedMetricRow }): JSX.Element {
    const { dismissingId } = useValues(metricSuggestionsLogic)
    const { dismissSuggestion } = useActions(metricSuggestionsLogic)
    return (
        <Button
            size="icon-sm"
            aria-label={`Dismiss ${row.name}`}
            tooltip="Dismiss for everyone in this project"
            loading={dismissingId === row.suggestionId}
            disabledReason={
                dismissingId && dismissingId !== row.suggestionId ? 'Another suggestion is being dismissed' : null
            }
            onClick={() => dismissSuggestion(row.suggestionId)}
            className="text-muted-foreground"
            data-attr="data-catalog-suggested-metric-dismiss"
        >
            <IconX />
        </Button>
    )
}

function proposedColumns(expandedKeys: Set<string>): DataTableProps<SuggestedMetricRow, unknown>['columns'] {
    return [
        {
            id: 'expand',
            header: '',
            enableSorting: false,
            cell: ({ row }) => (
                <IconChevronRight
                    aria-hidden
                    className={cn(
                        'mt-2 size-3 text-muted-foreground motion-safe:transition-transform',
                        expandedKeys.has(row.original.key) && 'rotate-90'
                    )}
                />
            ),
        },
        {
            accessorKey: 'name',
            header: 'Suggested metric',
            meta: { expand: true },
            enableSorting: false,
            cell: ({ row }) => <ProposedMetricName row={row.original} expanded={expandedKeys.has(row.original.key)} />,
        },
        {
            id: 'usage',
            accessorKey: 'people',
            header: () => (
                <GovernanceColumnHeader
                    label="Where it is used"
                    tooltip="How many people wrote or charted the query, and the dashboards, charts, agent sessions and pages where it appears. Open a row to see each one. Sorting orders the rows by the number of people."
                />
            ),
            sortDescFirst: true,
            cell: ({ row }) => <ProposedMetricUsage row={row.original} expanded={expandedKeys.has(row.original.key)} />,
        },
        {
            accessorKey: 'complexity',
            header: () => (
                <GovernanceColumnHeader
                    label="Query complexity"
                    tooltip="How hard the query is to write by hand. Joins, subqueries, window functions, conditional aggregates and calculations raise it. Complex queries come first, because they most need one shared definition."
                />
            ),
            sortDescFirst: true,
            cell: ({ row }) => (
                <Text size="sm" className="block py-1 whitespace-nowrap" render={<span />}>
                    {complexityLabel(row.original.complexity)}
                </Text>
            ),
        },
        {
            id: 'dismiss',
            header: '',
            enableSorting: false,
            meta: { align: 'right' },
            cell: ({ row }) => <DismissButton row={row.original} />,
        },
    ]
}

// Every cell starts at the top of its row, so the one-line cells stay level with the metric name when a row opens.
const topAlignedRow = (): string => '[&>td]:align-top'

// The API and the classic layout name these rows proposed metrics. This layout names them suggested,
// because the Metrics tab already uses Proposed for the status of a metric that waits for approval.
export function CatalogSuggestedMetricsTable(): JSX.Element {
    const { suggestedPage, sorting } = useValues(catalogSuggestedMetricsLogic)
    const { setSorting, setPage } = useActions(catalogSuggestedMetricsLogic)
    const [expandedKeys, setExpandedKeys] = useState<Set<string>>(() => new Set())

    const columns = useMemo(() => proposedColumns(expandedKeys), [expandedKeys])
    const toggle = useCallback((row: SuggestedMetricRow): void => {
        setExpandedKeys((current) => {
            const next = new Set(current)
            if (next.has(row.key)) {
                next.delete(row.key)
            } else {
                next.add(row.key)
            }
            return next
        })
    }, [])

    return (
        // pinned: autocapture reads the data-attr values in this file, so they keep the name of the tab that first held this table
        <div className="@container min-w-0" data-attr="data-catalog-governance-proposed">
            <DataTable
                columns={columns}
                data={suggestedPage.rows}
                getRowId={(row) => row.key}
                // The logic sorts and pages whole entries, so that the variants of an entry stay under its first row.
                sorting={sorting}
                onSortingChange={setSorting}
                size="sm"
                fullWidth
                onRowClick={toggle}
                rowClassName={topAlignedRow}
            />
            {suggestedPage.pageCount > 1 && (
                <QuillTablePagination
                    currentPage={suggestedPage.currentPage}
                    pageCount={suggestedPage.pageCount}
                    pageSize={suggestedPage.pageSize}
                    total={suggestedPage.total}
                    onPageChange={setPage}
                />
            )}
        </div>
    )
}

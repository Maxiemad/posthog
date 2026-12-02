import { useValues } from 'kea'
import posthog from 'posthog-js'
import { useState } from 'react'

import { IconChevronRight } from '@posthog/icons'
import { LemonButton, LemonModal } from '@posthog/lemon-ui'

import { ANALYSIS_TEMPLATES, type AnalysisTemplateKind } from './analysisTemplates'
import { NotebookAnalysisTemplateForm } from './NotebookAnalysisTemplateForm'
import { notebookAppLogic } from './notebookAppLogic'
import { NotebookLaunchReviewForm } from './NotebookLaunchReviewForm'

export function NotebookAppTemplateModal({
    shortId,
    emptyApp,
    onClose,
}: {
    shortId: string
    emptyApp: boolean
    onClose: () => void
}): JSX.Element {
    const [analysis, setAnalysis] = useState<AnalysisTemplateKind | null>(null)
    const [configuringReview, setConfiguringReview] = useState(false)
    const { savedNotebookLoading } = useValues(notebookAppLogic({ shortId }))
    return (
        <LemonModal simple onClose={onClose} closable={!savedNotebookLoading}>
            <LemonModal.Header>
                <h3>
                    {analysis
                        ? ANALYSIS_TEMPLATES[analysis].title
                        : configuringReview
                          ? 'Feature launch review'
                          : 'Choose a template'}
                </h3>
            </LemonModal.Header>
            {analysis ? (
                <NotebookAnalysisTemplateForm
                    shortId={shortId}
                    kind={analysis}
                    saving={savedNotebookLoading}
                    onClose={onClose}
                />
            ) : configuringReview ? (
                <NotebookLaunchReviewForm
                    shortId={shortId}
                    emptyApp={emptyApp}
                    saving={savedNotebookLoading}
                    onClose={onClose}
                />
            ) : (
                <LemonModal.Content>
                    <div className="flex flex-col gap-3">
                        <LemonButton
                            type="secondary"
                            fullWidth
                            aria-label="Feature launch review"
                            aria-describedby="notebook-launch-review-description"
                            sideIcon={<IconChevronRight />}
                            data-attr="notebook-launch-review-start"
                            onClick={() => {
                                setConfiguringReview(true)
                                posthog.capture('notebook app launch review started', { short_id: shortId })
                            }}
                        >
                            <span className="flex flex-col gap-1 py-1">
                                <strong>Feature launch review</strong>
                                <span className="font-normal text-secondary" id="notebook-launch-review-description">
                                    Find where people drop off for a selected flag value, then watch their recordings.
                                </span>
                            </span>
                        </LemonButton>
                        {(Object.keys(ANALYSIS_TEMPLATES) as AnalysisTemplateKind[]).map((kind) => (
                            <LemonButton
                                key={kind}
                                type="secondary"
                                fullWidth
                                sideIcon={<IconChevronRight />}
                                onClick={() => {
                                    setAnalysis(kind)
                                    posthog.capture('notebook app template started', {
                                        short_id: shortId,
                                        template: kind,
                                    })
                                }}
                            >
                                <span className="flex flex-col gap-1 py-1">
                                    <strong>{ANALYSIS_TEMPLATES[kind].title}</strong>
                                    <span className="font-normal text-secondary">
                                        {ANALYSIS_TEMPLATES[kind].description}
                                    </span>
                                </span>
                            </LemonButton>
                        ))}
                    </div>
                </LemonModal.Content>
            )}
        </LemonModal>
    )
}

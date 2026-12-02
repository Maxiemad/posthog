"""The proposed metrics flow: fold the team's SQL into measures, draft the new ones, and store the suggestions.

The flow reads only the team's regional query log, for both human SQL and agent SQL, so it runs in
every region. It shares no step with the usage scan.
"""

import asyncio
import dataclasses
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

import structlog
import posthoganalytics
from pydantic import TypeAdapter
from rest_framework.exceptions import ValidationError
from temporalio.common import RetryPolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.dataclasses import frozen
from posthog.llm.gateway_client import build_async_anthropic_client, team_distinct_id
from posthog.models import Team, User
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.redis import get_client
from posthog.sync import database_sync_to_async
from posthog.temporal.common.client import sync_connect

from ..facade.contracts import ProposedMetric, SuggestedMetric, UncoveredGroup
from ..facade.enums import PROPOSED_METRICS_UI_FLAG_KEY
from ..models import MetricSuggestion
from .agent_query_log import fetch_agent_runs, scout_client_names
from .literal_masking import MASKING_VERSION, LiteralMasker, holds_placeholder
from .metric_fingerprint import CatalogIndex
from .proposed_metrics_gate import project_is_eligible, team_may_compute
from .query_format import readable_sql
from .usage_proposed_metrics import environment_team_ids, proposal_rank
from .usage_snapshots import STORED_SAMPLE_SQL_CHARS, MeasureSample, UsageReader, UsageWindow, visible_suggestions
from .usage_uncovered import (
    DRAFT_MODEL,
    MeasureFolder,
    ProposalDraft,
    apply_drafts,
    draft_and_merge,
    draft_candidates,
    fold_human_shapes,
    proposed_metrics_for,
)
from .validation import table_names_as_written

logger = structlog.get_logger(__name__)

# The limit of one attempt of the team step. Sized to the page cap of human query shapes, which the step parses one
# by one, plus the drafts. The project's run reservation lasts this long, so it outlives the attempt that holds it.
TEAM_RUN_TIMEOUT = timedelta(hours=2)
# The draft_model column of a stored draft. It names the masking version too, so a masker that masks more drafts each
# measure again instead of reusing text that an older masker let through.
DRAFT_CACHE_KEY = f"{DRAFT_MODEL}+masking-{MASKING_VERSION}"
# Each run folds the project's query log and can spend model calls.
MANUAL_RUN_COOLDOWN = timedelta(hours=1)
# A row holds text from the project's queries, so it lives this long after the last run that listed its measure.
SUGGESTION_LIFETIME = timedelta(days=30)
# One delete takes at most a batch, and one cleanup at most this many batches. A row left over waits for the next run.
_EXPIRY_BATCH = 1000
_EXPIRY_MAX_BATCHES = 100
_CLEARED_ON_DISMISS: dict[str, str | bool | None] = {
    "name": "",
    "description": "",
    "definition": "",
    "merge_key": "",
    "proposal": None,
    "edit_before_save": False,
    "sample_sql": "",
}

_PROPOSAL_ADAPTER = TypeAdapter(ProposedMetric)

# Takes the reservation, renews it for its own holder, or takes it over from an earlier attempt of the same step. A
# retry after a heartbeat timeout can start while the earlier attempt still runs, so each attempt holds its own value,
# and the earlier attempt can then neither renew nor release the reservation of the retry.
_RESERVE_RUN_SCRIPT = """
local current = redis.call("get", KEYS[1])
if not current or current == ARGV[1] then
    redis.call("set", KEYS[1], ARGV[1], "EX", ARGV[2])
    return 1
end
local step, attempt = string.match(current, "^(.*)#(%d+)$")
if step == ARGV[3] and tonumber(attempt) < tonumber(ARGV[4]) then
    redis.call("set", KEYS[1], ARGV[1], "EX", ARGV[2])
    return 1
end
return 0
"""
# Only the holder releases, so a run that outlived its reservation cannot free the reservation of a later run.
_RELEASE_RUN_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


class ProjectNotEligible(Exception):
    """The project's organization is not on the compute list, or has not approved AI data processing."""


class ProposedMetricsRunInFlight(Exception):
    """A manual run for this project has not finished yet."""


class ProposedMetricsCooldown(Exception):
    """A manual run for this project started less than ``MANUAL_RUN_COOLDOWN`` ago."""


@frozen
class RunHolder:
    """One attempt of one team step. A retry of the step keeps ``step`` and gets a higher ``attempt``."""

    step: str
    attempt: int

    @property
    def value(self) -> str:
        return f"{self.step}#{self.attempt}"


class DraftsUnavailable(Exception):
    """Every draft call of the run failed, and no candidate measure has a stored draft.

    The run stops before it writes, so the team keeps its stored list. A write would replace that list with an
    empty one, which reads the same as a team with nothing to propose.
    """


@frozen
class SuggestionRun:
    """What one team's run did. Counts only, because the rows stay in Postgres."""

    skipped: bool
    drafted: int = 0
    proposals: int = 0
    draft_failures: int = 0


def stored_drafts(team_id: int, digests: Iterable[str]) -> dict[str, ProposalDraft | None]:
    """The stored draft of each measure, or None for a measure the drafter called noise or a person dismissed.

    A draft from another model or another masking version is not reused, so such a change redrafts every measure once.
    A draft that holds a placeholder is not reused either: each run numbers its placeholders afresh, so the stored
    placeholder can stand for another secret in this run. A dismissed measure counts as stored whatever its model, so a
    run neither drafts it again nor writes text into its row.
    """
    rows = MetricSuggestion.objects.for_team(team_id).filter(
        Q(draft_model=DRAFT_CACHE_KEY) | Q(dismissed=True), fingerprint_digest__in=list(digests)
    )
    return {
        row.fingerprint_digest: None
        if row.noise or row.dismissed
        else ProposalDraft(
            name=row.name, description=row.description, definition=row.definition, merge_key=row.merge_key
        )
        for row in rows
        if row.noise
        or row.dismissed
        or not any(holds_placeholder(text) for text in (row.name, row.description, row.definition))
    }


def _lock_suggestions(canonical_team_id: int) -> None:
    """Hold the team's suggestion writes until the transaction ends. Call it inside ``transaction.atomic``."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            [f"data-catalog-metric-suggestions:{canonical_team_id}"],
        )


def store_suggestions(
    team_id: int,
    drafted: Mapping[str, ProposalDraft | None],
    proposals: list[ProposedMetric],
    sample_sql: Mapping[str, str],
    *,
    renewed: Iterable[str] = (),
) -> None:
    """Store the new drafts and replace the team's list with ``proposals`` in one transaction.

    A reader sees the whole old list or the whole new list. A row from an earlier run keeps its draft for reuse.
    ``sample_sql`` holds an example query of each measure. Each measure of a proposal stores it, because a read of
    the list checks it against the reader's table access.

    ``renewed`` holds the measures that the run listed, and their rows get a new renewal time. A dismissed row gets
    no text. A proposal that holds a placeholder for a secret gets the edit before save mark.
    """
    samples = {
        digest: sample_sql[digest][:STORED_SAMPLE_SQL_CHARS]
        for proposal in proposals
        for digest in proposal.fingerprint_digests
    }
    # The first measure of a proposal ranks highest of its measures, so its row holds the proposal.
    leads = {
        proposal.fingerprint_digests[0]: {
            "proposal": _PROPOSAL_ADAPTER.dump_python(proposal, mode="json"),
            "edit_before_save": any(
                holds_placeholder(text) for text in (proposal.name, proposal.description, proposal.definition)
            ),
        }
        for proposal in proposals
    }
    renewed_at = timezone.now()
    canonical_team_id = resolve_effective_team_id(team_id)
    rows = MetricSuggestion.objects.for_team(canonical_team_id, canonical=True)
    with transaction.atomic():
        # Two overlapping runs for one team would each clear the list and write their own rows, which leaves the
        # union of both lists. This lock holds the second run until the first commits, so the later list wins. A
        # dismissal takes the same lock, so this run reads every dismissal that committed before its writes.
        _lock_suggestions(canonical_team_id)
        dismissed = set(rows.filter(dismissed=True).values_list("fingerprint_digest", flat=True))
        rows.bulk_create(
            [
                MetricSuggestion(
                    team_id=canonical_team_id,
                    fingerprint_digest=digest,
                    noise=draft is None,
                    name=draft.name if draft else "",
                    description=draft.description if draft else "",
                    definition=draft.definition if draft else "",
                    merge_key=draft.merge_key if draft else "",
                    draft_model=DRAFT_CACHE_KEY,
                    renewed_at=renewed_at,
                )
                for digest, draft in drafted.items()
                if digest not in dismissed
            ],
            update_conflicts=True,
            unique_fields=["team", "fingerprint_digest"],
            update_fields=[
                "noise",
                "name",
                "description",
                "definition",
                "merge_key",
                "draft_model",
                "renewed_at",
            ],
        )
        rows.filter(proposal__isnull=False).update(proposal=None, edit_before_save=False)
        changed = list(rows.filter(fingerprint_digest__in=list(samples), dismissed=False))
        for row in changed:
            if lead := leads.get(row.fingerprint_digest):
                row.proposal = lead["proposal"]
                row.edit_before_save = lead["edit_before_save"]
            row.sample_sql = samples[row.fingerprint_digest]
        rows.bulk_update(changed, ["proposal", "edit_before_save", "sample_sql"])
        rows.filter(fingerprint_digest__in=list(renewed)).update(renewed_at=renewed_at)


def suggested_metrics(team_id: int) -> list[SuggestedMetric]:
    """The team's suggestions from the latest run, in list order, before any filter for the reader's access."""
    rows = MetricSuggestion.objects.for_team(team_id).filter(proposal__isnull=False)
    suggestions = [
        SuggestedMetric(
            id=row_id, proposal=_PROPOSAL_ADAPTER.validate_python(payload), edit_before_save=edit_before_save
        )
        for row_id, payload, edit_before_save in rows.filter(proposal__isnull=False).values_list(
            "id", "proposal", "edit_before_save"
        )
    ]
    return sorted(suggestions, key=lambda suggestion: proposal_rank(suggestion.proposal))


def proposed_metrics_enabled(user: User, team: Team) -> bool:
    """The UI gate: whether this person sees the list. The compute gate decides which projects get a run."""
    return bool(
        posthoganalytics.feature_enabled(
            PROPOSED_METRICS_UI_FLAG_KEY,
            str(user.distinct_id),
            groups={"organization": str(team.organization_id), "project": str(team.uuid)},
            send_feature_flag_events=False,
        )
    )


def metric_suggestions_for_reader(team_id: int, reader: UsageReader) -> list[SuggestedMetric]:
    suggestions = suggested_metrics(team_id)
    digests = {digest for suggestion in suggestions for digest in suggestion.proposal.fingerprint_digests}
    measures = [
        MeasureSample(fingerprint_digest=digest, sample_sql=sql, draft_definition=definition)
        for digest, sql, definition in MetricSuggestion.objects.for_team(team_id)
        .filter(fingerprint_digest__in=digests)
        .values_list("fingerprint_digest", "sample_sql", "definition")
    ]
    return visible_suggestions(suggestions, measures, reader)


def dismiss_suggestion(team_id: int, suggestion_id: UUID, reader: UsageReader) -> bool:
    """Dismiss each measure of a suggestion that the reader sees. Returns False when the reader sees no such suggestion.

    The flag is on the measures, and a run rewrites no flag. So a later run that merges one of the measures into a
    proposal does not bring that proposal back. A dismissed row keeps no text from the project's queries.
    """
    suggestion = next(
        (shown for shown in metric_suggestions_for_reader(team_id, reader) if shown.id == suggestion_id), None
    )
    if suggestion is None:
        return False
    with transaction.atomic():
        # A run that stores its list in the same moment holds this lock, so it cannot write text after the clear.
        _lock_suggestions(resolve_effective_team_id(team_id))
        MetricSuggestion.objects.for_team(team_id).filter(
            fingerprint_digest__in=suggestion.proposal.fingerprint_digests
        ).update(dismissed=True, **_CLEARED_ON_DISMISS)
    return True


def delete_expired_suggestions(renewed_before: datetime) -> int:
    """Delete each row of every team that no run renewed since ``renewed_before``. Returns the number of rows deleted.

    A dismissed row stays, so its measure does not come back. A team that left the compute list or withdrew consent
    gets no more runs, so this delete is the end of its rows.
    """
    # The cleanup crosses teams on purpose, because a team with no more runs has no step of its own to delete its rows.
    expired = MetricSuggestion.objects.unscoped().filter(renewed_at__lt=renewed_before, dismissed=False)
    deleted = 0
    for _batch in range(_EXPIRY_MAX_BATCHES):
        ids = list(expired.values_list("id", flat=True)[:_EXPIRY_BATCH])
        if not ids:
            break
        # The filter runs again in the delete, so a row that a run renewed after the read stays.
        deleted += expired.filter(id__in=ids).delete()[0]
    return deleted


def _fold_query_log_agents(
    folder: MeasureFolder, team: Team, window: UsageWindow, team_ids: tuple[int, ...]
) -> list[UncoveredGroup]:
    for run in fetch_agent_runs(
        team=team,
        window_start=window.start,
        window_end=window.end,
        excluded_client_names=scout_client_names(),
        team_ids=team_ids,
    ):
        folder.add_agent(run.query, runs=run.runs)
    return folder.groups(CatalogIndex.for_team(team))


def _same_tables(sql: str, masked_sql: str) -> bool:
    try:
        return table_names_as_written({"query": sql}, keep_table_functions=True) == table_names_as_written(
            {"query": masked_sql}, keep_table_functions=True
        )
    except ValidationError:
        return False


def _masked_candidates(masker: LiteralMasker, groups: list[UncoveredGroup]) -> list[UncoveredGroup]:
    """The groups with their secrets masked. A group whose query does not parse cannot be masked, so it is left out.

    A read checks the stored query's tables against the reader's denied tables. So a group whose masked query names
    other tables than its query, such as a table name with a secret's shape, is left out too.
    """
    queries = masker.mask_queries([group.sample_sql for group in groups])
    return [
        dataclasses.replace(group, sample_sql=sql, measure=masker.mask_text(group.measure))
        for group, sql in zip(groups, queries, strict=True)
        if sql is not None and _same_tables(group.sample_sql, sql)
    ]


def _readable(drafts: Mapping[str, ProposalDraft | None]) -> dict[str, ProposalDraft | None]:
    """The new metric form shows the definition, so a draft is stored with one clause per line."""
    return {
        digest: dataclasses.replace(draft, definition=readable_sql(draft.definition))
        if draft and draft.definition
        else draft
        for digest, draft in drafts.items()
    }


async def _suggest_metrics_for_team(
    *, team_id: int, window: UsageWindow, heartbeat: Callable[[], None]
) -> SuggestionRun:
    """Fold the window's human and agent SQL into measures, draft the top uncovered measures that have no
    stored draft, find where people use each proposal, and store the team's list."""
    # The setting can change after the list was read, so the check comes before any query or model call.
    if not await database_sync_to_async(team_may_compute, thread_sensitive=False)(team_id):
        logger.info("data_catalog_proposed_metrics_team_skipped", team_id=team_id)
        return SuggestionRun(skipped=True)
    team = await database_sync_to_async(Team.objects.get, thread_sensitive=False)(id=team_id)
    team_ids = await database_sync_to_async(environment_team_ids, thread_sensitive=False)(team)
    folder = await fold_human_shapes(team=team, window=window, heartbeat=heartbeat, team_ids=team_ids)
    groups = await database_sync_to_async(_fold_query_log_agents, thread_sensitive=False)(
        folder, team, window, team_ids
    )
    heartbeat()

    listed = draft_candidates(groups)
    stored = await database_sync_to_async(stored_drafts, thread_sensitive=False)(
        team_id, [group.fingerprint_digest for group in listed]
    )
    # The fold can take long. A team whose organization withdrew consent in that time gets no model call and no write.
    if not await database_sync_to_async(team_may_compute, thread_sensitive=False)(team_id):
        logger.info("data_catalog_proposed_metrics_team_skipped_before_drafts", team_id=team_id)
        return SuggestionRun(skipped=True)
    masker = LiteralMasker()
    candidates = await asyncio.to_thread(_masked_candidates, masker, listed)
    # A draft stored by an earlier run can hold a value that this run knows as a secret, so its measure is drafted again.
    stored = {
        digest: draft
        for digest, draft in stored.items()
        if draft is None
        or not any(masker.holds_known_secret(text) for text in (draft.name, draft.description, draft.definition))
    }
    heartbeat()

    async def may_continue() -> bool:
        return await database_sync_to_async(team_may_compute, thread_sensitive=False)(team_id)

    async with build_async_anthropic_client(
        ai_product="data_catalog_proposed_metrics_drafts",
        trace_id=f"data-catalog-proposed-metrics-{team_id}-{window.end.isoformat()}",
        properties={"team_id": str(team_id)},
        distinct_id=team_distinct_id(team_id),
        # The prompts hold the team's SQL, so the generation that the gateway captures leaves them out.
        privacy_mode=True,
    ) as client:
        drafted = await draft_and_merge(
            client,
            candidates=candidates,
            stored=stored,
            heartbeat=heartbeat,
            may_continue=may_continue,
            masker=masker,
        )
    # A round stops when consent goes away. It can also hold no draft, so this check runs first, and the team is
    # skipped instead of raising DraftsUnavailable.
    if drafted.stopped:
        logger.info("data_catalog_proposed_metrics_team_skipped_during_drafts", team_id=team_id)
        return SuggestionRun(skipped=True)
    # A noise verdict is a draft result too, so only a run with no result at all keeps the stored list.
    if drafted.failed and not drafted.drafts:
        raise DraftsUnavailable(f"All {drafted.failed} draft calls failed, and no measure has a stored draft.")

    new_drafts = await asyncio.to_thread(
        _readable, {digest: draft for digest, draft in drafted.drafts.items() if digest not in stored}
    )
    heartbeat()
    drafts = {**drafted.drafts, **new_drafts}
    proposals = await database_sync_to_async(proposed_metrics_for, thread_sensitive=False)(
        team=team,
        window=window,
        uncovered=apply_drafts(candidates, drafts, drafted.merges),
        folder=folder,
        team_ids=team_ids,
    )
    heartbeat()
    # Consent can go away after the last model call. The run then stores none of the model's output.
    if not await database_sync_to_async(team_may_compute, thread_sensitive=False)(team_id):
        logger.info("data_catalog_proposed_metrics_team_skipped_before_write", team_id=team_id)
        return SuggestionRun(skipped=True)
    await database_sync_to_async(store_suggestions, thread_sensitive=False)(
        team_id,
        new_drafts,
        proposals,
        {group.fingerprint_digest: group.sample_sql for group in candidates},
        renewed=[group.fingerprint_digest for group in candidates],
    )
    return SuggestionRun(
        skipped=False, drafted=len(new_drafts), proposals=len(proposals), draft_failures=drafted.failed
    )


def _manual_run_cooldown_key(canonical_team_id: int) -> str:
    return f"data-catalog-proposed-metrics-manual-run:{canonical_team_id}"


def _run_reservation_key(canonical_team_id: int) -> str:
    return f"data-catalog-proposed-metrics-run:{canonical_team_id}"


def _reserve_run(canonical_team_id: int, holder: RunHolder) -> bool:
    return bool(
        get_client().eval(
            _RESERVE_RUN_SCRIPT,
            1,
            _run_reservation_key(canonical_team_id),
            holder.value,
            int(TEAM_RUN_TIMEOUT.total_seconds()),
            holder.step,
            holder.attempt,
        )
    )


def _release_run(canonical_team_id: int, holder: RunHolder) -> None:
    try:
        get_client().eval(_RELEASE_RUN_SCRIPT, 1, _run_reservation_key(canonical_team_id), holder.value)
    except Exception:
        # The reservation expires on its own, so a failed release only delays the next run of the project.
        logger.warning("data_catalog_proposed_metrics_release_failed", team_id=canonical_team_id, exc_info=True)


async def suggest_metrics_for_team(
    *, team_id: int, window: UsageWindow, heartbeat: Callable[[], None], holder: RunHolder
) -> SuggestionRun:
    """Run the team's step while it holds the project's run reservation. Skip the team when another run holds it.

    The weekly run and a manual run both pass here, and two runs for one project would repeat the same model calls.
    ``holder`` names the attempt. A later attempt of the same step takes the reservation over from an earlier one.
    """
    canonical_team_id = await database_sync_to_async(resolve_effective_team_id, thread_sensitive=False)(team_id)
    if not await asyncio.to_thread(_reserve_run, canonical_team_id, holder):
        logger.info("data_catalog_proposed_metrics_team_reserved", team_id=team_id)
        return SuggestionRun(skipped=True)
    try:
        return await _suggest_metrics_for_team(team_id=team_id, window=window, heartbeat=heartbeat)
    finally:
        await asyncio.to_thread(_release_run, canonical_team_id, holder)


def start_proposed_metrics_run(team_id: int, user_id: int) -> None:
    """Start one run for the project of ``team_id``, outside the weekly schedule.

    Raises ProjectNotEligible before it starts anything. The run checks the gate again, so a manual start cannot
    reach a project that the weekly run would skip.
    """
    # The temporal package imports this module through its activities, so a module-level import is a cycle.
    from ..temporal.proposed_metrics.types import ProposedMetricsInput  # noqa: PLC0415
    from ..temporal.proposed_metrics.workflows import (  # noqa: PLC0415
        PROPOSED_METRICS_EXECUTION_TIMEOUT,
        PROPOSED_METRICS_WORKFLOW_NAME,
    )

    canonical_team_id = resolve_effective_team_id(team_id)
    if not project_is_eligible(canonical_team_id):
        raise ProjectNotEligible()
    # One id per project, so a second start while a manual run is in flight fails instead of drafting twice.
    workflow_id = f"{PROPOSED_METRICS_WORKFLOW_NAME}-team-{canonical_team_id}"
    # Temporal accepts the workflow id again once the earlier run closes, so the id alone does not limit how often
    # runs start. Session requests skip the default API throttles, so the cooldown is the only limit for them.
    cooldown_key = _manual_run_cooldown_key(canonical_team_id)
    if not get_client().set(cooldown_key, user_id, nx=True, ex=int(MANUAL_RUN_COOLDOWN.total_seconds())):
        raise ProposedMetricsCooldown()
    try:
        asyncio.run(
            sync_connect().start_workflow(
                PROPOSED_METRICS_WORKFLOW_NAME,
                ProposedMetricsInput(team_ids=[canonical_team_id]),
                id=workflow_id,
                task_queue=settings.WEEKLY_DIGEST_TASK_QUEUE,
                retry_policy=RetryPolicy(maximum_attempts=1),
                execution_timeout=PROPOSED_METRICS_EXECUTION_TIMEOUT,
            )
        )
    except Exception as error:
        # A start that failed spent no compute, so it does not hold back the next start.
        get_client().delete(cooldown_key)
        if isinstance(error, WorkflowAlreadyStartedError):
            raise ProposedMetricsRunInFlight() from error
        raise
    logger.info(
        "data_catalog_proposed_metrics_manual_run_started",
        team_id=canonical_team_id,
        user_id=user_id,
        workflow_id=workflow_id,
    )

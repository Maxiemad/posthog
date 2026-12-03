import re
import math
import uuid
from collections.abc import Callable
from typing import Any, Final

from django.utils import timezone

from rest_framework import serializers

from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.ph_client import feature_enabled_or_false

from products.workflows.backend.facade.enums import HogFlowABTestMetric
from products.workflows.backend.models.team_workflows_config import TeamWorkflowsConfig
from products.workflows.backend.services.timing_reschedule import parse_delay_duration_seconds
from products.workflows.backend.utils.durations import duration_minutes

AB_TEST_ACTION_TYPE: Final = "ab_test"
AB_TESTS_FLAG: Final = "workflows-ab-tests"
AB_TEST_ARM_COUNT: Final = 2
AB_TEST_CONTROL_KEY: Final = "control"
# A test judged on the workflow's 90 day default would take months, so its goal window is shorter.
AB_TEST_DEFAULT_GOAL_WINDOW: Final = "7d"


def ab_tests_enabled(team: Team) -> bool:
    organization_id = str(team.organization_id)
    return feature_enabled_or_false(
        AB_TESTS_FLAG,
        str(team.uuid),
        groups={"organization": organization_id, "project": str(team.id)},
        group_properties={"organization": {"id": organization_id}, "project": {"id": str(team.id)}},
        send_feature_flag_events=False,
    )


def refuse_empty_conversion_goal(config: dict[str, Any]) -> None:
    goal = config.get("goal") or {}
    if config.get("metric") == "conversion" and not (goal.get("events") or goal.get("filters")):
        raise serializers.ValidationError({"goal": "A conversion metric needs a goal with an event or a property."})


class _ArmSerializer(serializers.Serializer):
    key = serializers.RegexField(r"^[a-z0-9_-]{1,64}$", help_text="Lowercase letters, digits, - and _.")
    weight = serializers.IntegerField(min_value=1, max_value=99, help_text="Share of new people, in percent.")
    holdout = serializers.BooleanField(required=False, help_text="Only on the challenger: an arm that sends nothing.")


class ABTestConfigSerializer(serializers.Serializer):
    arms = _ArmSerializer(many=True)
    metric = serializers.ChoiceField(choices=HogFlowABTestMetric.choices)
    goal = serializers.DictField(required=False, allow_null=True)

    def validate_arms(self, arms: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(arms) != AB_TEST_ARM_COUNT:
            raise serializers.ValidationError("An A/B test has exactly two arms: control and one challenger.")
        if arms[0]["key"] != AB_TEST_CONTROL_KEY or arms[1]["key"] == AB_TEST_CONTROL_KEY:
            raise serializers.ValidationError("The first arm is 'control', and the second needs another key.")
        if sum(arm["weight"] for arm in arms) != 100:
            raise serializers.ValidationError("Arm weights must add up to 100.")
        if arms[0].get("holdout"):
            raise serializers.ValidationError("Only the challenger can be a holdout.")
        return arms


class _TestedArmSerializer(serializers.Serializer):
    weight = serializers.IntegerField(min_value=1, max_value=99, help_text="Share of new people when published.")
    holdout = serializers.BooleanField(required=False, help_text="Only on the challenger: an arm that sends nothing.")


class _PublishedABTestConfigSerializer(serializers.Serializer):
    experiment_id = serializers.IntegerField(min_value=1, help_text="The experiment that holds the published test.")
    holdout = serializers.BooleanField(required=False, help_text="Set by publishing when the challenger sends nothing.")
    arms = _TestedArmSerializer(
        many=True, required=False, help_text="The split as published. A ship changes the experiment, not this."
    )


def _draft_from_experiment(
    team_id: int | None,
    experiment_id: int,
    tested_arms: list[dict[str, Any]] | None,
    check_access: Callable[[int, int | None], None],
) -> dict[str, Any]:
    # Imported here because the experiments facade reaches back into workflows while it loads.
    from products.experiments.backend.facade import api as experiments_api  # noqa: PLC0415

    definition = (
        experiments_api.get_experiment_definition(team_id=team_id, experiment_id=experiment_id)
        if team_id is not None
        else None
    )
    if definition is None:
        raise serializers.ValidationError({"config": {"experiment_id": "This project has no such experiment."}})
    check_access(experiment_id, definition.created_by_id)
    if set(definition.variant_rollouts) != {AB_TEST_CONTROL_KEY, "test"}:
        raise serializers.ValidationError(
            {
                "config": {
                    "experiment_id": "An A/B test step needs an experiment with exactly the variants control and test."
                }
            }
        )
    # A ship moves the flag to 100/0, which no draft takes, so a copy starts from the split as tested.
    tested = tested_arms if tested_arms and len(tested_arms) == 2 else None
    arms = [
        {"key": key, **(tested[index] if tested else {"weight": definition.variant_rollouts[key]})}
        for index, key in enumerate((AB_TEST_CONTROL_KEY, "test"))
    ]
    metric = definition.primary_metric or {}
    series = (metric.get("series") or [{}])[0]
    properties = series.get("properties") or []
    # The clicks metric filters its event to the workflow alone, so a click with any other filter is a goal.
    if series.get("event") == _CLICK_EVENT and all(prop.get("key") == "$workflow_id" for prop in properties):
        return {"arms": arms, "metric": HogFlowABTestMetric.CLICKS}
    # The experiment keeps only the judging window, which covers the goal window and the arm waits.
    seconds = (metric.get("conversion_window") or 7) * _WINDOW_UNIT_SECONDS.get(
        metric.get("conversion_window_unit") or "day", 86400
    )
    goal: dict[str, Any] = {"window": f"{min(_MAX_GOAL_DAYS, max(1, math.ceil(seconds / 86400)))}d"}
    if metric.get("metric_type") == "funnel" and series.get("kind") == "ActionsNode" and series.get("id"):
        goal["events"] = [{"filters": {"actions": [{"id": series["id"], "type": "actions", "properties": properties}]}}]
    elif metric.get("metric_type") == "funnel" and series.get("kind") == "EventsNode" and series.get("event"):
        event = {"id": series["event"], "name": series["event"], "type": "events", "properties": properties}
        goal["events"] = [{"filters": {"events": [event]}}]
    elif metric.get("metric_type") == "funnel" and series.get("kind") == "EventsNode" and properties:
        goal["filters"] = properties
    else:
        raise serializers.ValidationError(
            {
                "config": {
                    "experiment_id": "This experiment's primary metric isn't one event, action or set of properties, "
                    "so an A/B test step can't take it."
                }
            }
        )
    return {"arms": arms, "metric": HogFlowABTestMetric.CONVERSION, "goal": goal}


def validate_ab_test_step(
    data: dict[str, Any],
    *,
    unchanged: bool,
    published: bool,
    enabled: Callable[[], bool],
    team_id: int | None = None,
    check_copy_access: Callable[[int, int | None], None] = lambda _experiment_id, _created_by_id: None,
) -> None:
    """Check an ab_test step's config and reduce it to the validated fields, in place.

    A draft step holds its own split, metric and goal. Publishing moves them to an experiment and leaves its id."""
    if not unchanged and not enabled():
        raise serializers.ValidationError({"type": "A/B test steps aren't available for this project."})
    if isinstance(data.get("config"), dict) and "experiment_id" in data["config"]:
        published_config = _PublishedABTestConfigSerializer(data=data["config"])
        if not published_config.is_valid():
            raise serializers.ValidationError({"config": published_config.errors})
        # Only publishing sets the id. Any other id, as in a copied workflow, becomes a draft of that experiment's test.
        if unchanged:
            data["config"] = dict(published_config.validated_data)
            return
        if not published:
            data["config"] = _draft_from_experiment(
                team_id,
                published_config.validated_data["experiment_id"],
                published_config.validated_data.get("arms"),
                check_copy_access,
            )
    if published:
        raise serializers.ValidationError(
            {"config": "This test is running. Change its split, metric and goal in its experiment."}
        )
    config = ABTestConfigSerializer(data=data.get("config"))
    if not config.is_valid():
        raise serializers.ValidationError({"config": config.errors})
    data["config"] = config.validated_data


def ab_test_trigger_has_person(trigger: dict[str, Any]) -> bool:
    """Whether every run of this trigger has a person, which a sticky arm is keyed on."""
    if trigger.get("type") == "batch":
        return (trigger.get("filters") or {}).get("audience_type") in (None, "persons")
    return trigger.get("type") in ("event", "cohort")


def validate_ab_test_flow(actions: list[dict[str, Any]], edges: list[dict[str, Any]], trigger: dict[str, Any]) -> None:
    """Refuse a workflow whose ab_test steps can't split people: a missing arm edge, or runs with no person."""
    steps = [action for action in actions if action.get("type") == AB_TEST_ACTION_TYPE]
    if not steps:
        return
    wired = {(edge.get("from"), edge.get("index")) for edge in edges if edge.get("type") == "branch"}
    for step in steps:
        missing = [str(index) for index in range(AB_TEST_ARM_COUNT) if (step.get("id"), index) not in wired]
        if missing:
            raise serializers.ValidationError(
                {
                    "edges": f"A/B test '{step.get('id')}' needs one 'branch' edge per arm: add index {', '.join(missing)}."
                }
            )
    if not ab_test_trigger_has_person(trigger):
        raise serializers.ValidationError(
            {
                "actions": "An A/B test step needs a trigger whose runs always have a person: "
                "an event, a cohort, or a batch of persons."
            }
        )


AB_TEST_ASSIGNED_EVENT: Final = "$workflows_ab_test_assigned"
_CLICK_EVENT: Final = "$workflows_email_link_clicked"
_CLICK_WINDOW_SECONDS: Final = 86400
_WINDOW_UNIT_SECONDS: Final = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800, "month": 2592000}
_MAX_GOAL_DAYS: Final = 365
# Unsubscribes are no guardrail: no event records them.
_GUARDRAIL_EVENTS: Final = (
    ("$workflows_email_bounced", "Bounces"),
    ("$workflows_email_blocked", "Spam complaints"),
)
# A time window waits at most from its close to its next open day, a week at the outside, plus a clock change.
_TIME_WINDOW_MAX_SECONDS: Final = 7 * 86400 + 3600
_DATE_WAIT_DEFAULT: Final = "30d"
_SENDS: Final = re.compile(r"^function|^email_sandbox$")


def _step_wait_seconds(action: dict[str, Any]) -> float:
    config = action.get("config") or {}
    if action.get("type") == "delay":
        if config.get("delay_until"):
            return parse_delay_duration_seconds(config.get("max_delay_duration"), "max_delay_duration") or (
                parse_delay_duration_seconds(_DATE_WAIT_DEFAULT) or 0
            )
        return parse_delay_duration_seconds(config.get("delay_duration")) or 0
    if action.get("type") == "wait_until_condition":
        return parse_delay_duration_seconds(config.get("max_wait_duration"), "max_wait_duration") or 0
    if action.get("type") == "wait_until_time_window":
        return _TIME_WINDOW_MAX_SECONDS
    return 0


def ab_test_judging_days(actions: list[dict[str, Any]], edges: list[dict[str, Any]], step: dict[str, Any]) -> int:
    """Days after entry that each person is judged: the longer arm's waits plus the goal window, as the editor shows."""
    by_id = {action.get("id"): action for action in actions}
    longest: dict[Any, float] = {}

    def wait_from(action_id: Any, seen: frozenset) -> float:
        if action_id in longest:
            return longest[action_id]
        if action_id in seen or action_id not in by_id:
            return 0
        after = [wait_from(edge.get("to"), seen | {action_id}) for edge in edges if edge.get("from") == action_id]
        longest[action_id] = _step_wait_seconds(by_id[action_id]) + max(after, default=0)
        return longest[action_id]

    arms = [
        wait_from(edge.get("to"), frozenset({step.get("id")}))
        for edge in edges
        if edge.get("from") == step.get("id") and edge.get("type") == "branch"
    ]
    config = step.get("config") or {}
    goal_window = (
        _CLICK_WINDOW_SECONDS
        if config.get("metric") == "clicks"
        else (duration_minutes((config.get("goal") or {}).get("window") or AB_TEST_DEFAULT_GOAL_WINDOW) or 0) * 60
    )
    return max(1, math.ceil((max(arms, default=0) + goal_window) / 86400))


def _workflow_events(event: str, workflow_id: str) -> dict[str, Any]:
    return {
        "kind": "EventsNode",
        "event": event,
        "properties": [{"key": "$workflow_id", "value": workflow_id, "operator": "exact", "type": "event"}],
    }


def _goal_series(goal: dict[str, Any]) -> dict[str, Any]:
    targets = [
        (kind, target, (event_config.get("filters") or {}).get("properties") or [])
        for event_config in goal.get("events") or []
        for kind in ("events", "actions")
        for target in ((event_config.get("filters") or {}).get(kind) or [])
    ]
    if len(targets) > 1:
        raise serializers.ValidationError(
            {"actions": "An A/B test goal can have one event or action to go live. Keep one in the test's goal."}
        )
    properties = list(goal.get("filters") or [])
    if not targets:
        return {"kind": "EventsNode", "event": None, "properties": properties}
    # A workflow converts on the properties or the event, but an experiment series needs both to match.
    if properties:
        raise serializers.ValidationError(
            {"actions": "An A/B test goal can go live with an event or person properties, not both. Keep one."}
        )
    kind, target, entry_properties = targets[0]
    properties = [*entry_properties, *(target.get("properties") or [])]
    if kind == "actions":
        return {"kind": "ActionsNode", "id": target.get("id"), "properties": properties}
    return {"kind": "EventsNode", "event": target.get("id"), "properties": properties}


def _funnel(name: str, series: dict[str, Any], days: int, **extra: Any) -> dict[str, Any]:
    return {
        **extra,
        "kind": "ExperimentMetric",
        "metric_type": "funnel",
        "uuid": str(uuid.uuid4()),
        "name": name,
        "series": [series],
        "conversion_window": days,
        "conversion_window_unit": "day",
    }


def published_ab_test_configs(actions: list) -> dict[str, dict]:
    return {
        action["id"]: action["config"]
        for action in actions or []
        if action.get("type") == AB_TEST_ACTION_TYPE and "experiment_id" in (action.get("config") or {})
    }


def _arm_actions(actions: list[dict[str, Any]], edges: list[dict[str, Any]], step: dict[str, Any], index: int) -> list:
    by_id = {action.get("id"): action for action in actions}
    queue = [
        edge.get("to")
        for edge in edges
        if edge.get("from") == step.get("id") and edge.get("type") == "branch" and edge.get("index") == index
    ]
    seen = {step.get("id")}
    while queue:
        action_id = queue.pop()
        if action_id in seen or action_id not in by_id:
            continue
        seen.add(action_id)
        queue += [edge.get("to") for edge in edges if edge.get("from") == action_id]
    return [by_id[action_id] for action_id in seen if action_id != step.get("id") and action_id in by_id]


def _tracks_clicks(email: dict[str, Any]) -> bool:
    # Keep in sync with isClickTrackingEnabled in nodejs/src/cdp/services/hogflows/hogflow-sensitivity.ts.
    config = email.get("config") or {}
    if config.get("tracking_enabled") is False:
        return False
    if isinstance(config.get("click_tracking_enabled"), bool):
        return config["click_tracking_enabled"]
    return config.get("sensitive") is not True


def _refuse_holdout_sends(arm_actions: list[dict[str, Any]], step: dict[str, Any]) -> None:
    if any(_SENDS.match(action.get("type") or "") for action in arm_actions):
        raise serializers.ValidationError(
            {"actions": f"The holdout arm of '{step['id']}' sends messages. A holdout sends nothing, so remove them."}
        )


def _refuse_go_live(actions: list[dict[str, Any]], edges: list[dict[str, Any]], step: dict[str, Any]) -> None:
    config = step["config"]
    for index, arm in enumerate(config["arms"]):
        arm_actions = _arm_actions(actions, edges, step, index)
        if arm.get("holdout"):
            _refuse_holdout_sends(arm_actions, step)
        if config["metric"] == "clicks" and any(
            action.get("type") == "function_email" and not _tracks_clicks(action) for action in arm_actions
        ):
            raise serializers.ValidationError(
                {
                    "actions": f"An email in an arm of '{step['id']}' has click tracking off. Turn it on to start the test."
                }
            )


def launch_ab_tests(
    *,
    team_id: int,
    user_id: int | None,
    workflow_id: str,
    workflow_name: str,
    actions: list,
    edges: list,
    published: dict[str, dict] | None = None,
) -> list:
    """Create and launch an experiment for each draft ab_test step, and leave the step only its id.

    Runs inside the publish save, so a failure rolls back both the experiments and the publish.
    `published` holds the steps the stored workflow already launched: a request validated before
    an earlier publish still carries their drafts, and they keep their experiment instead."""
    for action in actions:
        if action.get("type") == AB_TEST_ACTION_TYPE and action.get("id") in (published or {}):
            action["config"] = (published or {})[action["id"]]
    # The worker routes a holdout like any challenger, so a step added to its arm after publishing would send.
    for step in actions:
        if step.get("type") == AB_TEST_ACTION_TYPE and (step.get("config") or {}).get("holdout"):
            _refuse_holdout_sends(_arm_actions(actions, edges, step, 1), step)
    drafts = [
        action
        for action in actions
        if action.get("type") == AB_TEST_ACTION_TYPE and "experiment_id" not in (action.get("config") or {})
    ]
    if not drafts:
        return actions
    if user_id is None:
        raise serializers.ValidationError({"actions": "Publish this workflow as a user to start its A/B test."})
    if not TeamWorkflowsConfig.objects.filter(team_id=team_id, capture_workflows_engagement_events=True).exists():
        raise serializers.ValidationError(
            {
                "actions": "An A/B test is judged on engagement events. "
                "Turn on 'Capture email engagement events' in the workflow settings to start it."
            }
        )
    for step in drafts:
        _refuse_go_live(actions, edges, step)
    # Imported here because the experiments facade reaches back into workflows while it loads.
    from products.experiments.backend.facade import api as experiments_api  # noqa: PLC0415
    from products.experiments.backend.facade.contracts import CreateExperimentInput  # noqa: PLC0415

    team = Team.objects.get(id=team_id)
    user = User.objects.get(id=user_id)
    for step in drafts:
        config = step["config"]
        days = ab_test_judging_days(actions, edges, step)
        primary = (
            _funnel("Link clicks", _workflow_events(_CLICK_EVENT, workflow_id), days)
            if config["metric"] == "clicks"
            else _funnel("Goal", _goal_series(config.get("goal") or {}), days)
        )
        control, challenger = config["arms"]
        experiment = experiments_api.create_experiment(
            team=team,
            user=user,
            input_dto=CreateExperimentInput(
                name=f"{workflow_name}: {step.get('name') or step['id']}"[:400],
                # The whole id, since ids made within a minute share their first characters.
                feature_flag_key=re.sub(r"[^a-zA-Z0-9_-]", "-", f"workflow-ab-{workflow_id}-{step['id']}")[:400],
                feature_flag_config={
                    "filters": {
                        "multivariate": {
                            "variants": [
                                {"key": "control", "rollout_percentage": control["weight"]},
                                {"key": "test", "rollout_percentage": challenger["weight"]},
                            ]
                        }
                    },
                    "ensure_experience_continuity": True,
                },
                metrics=[primary],
                metrics_secondary=[
                    _funnel(name, _workflow_events(event, workflow_id), days, goal="decrease")
                    for event, name in _GUARDRAIL_EVENTS
                ],
                exposure_criteria={
                    "exposure_config": {
                        "kind": "ExperimentEventExposureConfig",
                        "event": AB_TEST_ASSIGNED_EVENT,
                        "properties": [
                            {"key": "$workflow_action_id", "value": step["id"], "operator": "exact", "type": "event"}
                        ],
                    }
                },
                only_count_matured_users=True,
                # The worker captures these events once runs reach the step, so a new project has none yet.
                allow_unknown_events=True,
                start_date=timezone.now(),
            ),
        )
        step["config"] = {
            "experiment_id": experiment.id,
            **({"holdout": True} if challenger.get("holdout") else {}),
            "arms": [{name: value for name, value in arm.items() if name != "key"} for arm in config["arms"]],
        }
    return actions

from django.test import SimpleTestCase

from parameterized import parameterized
from prometheus_client import REGISTRY

from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.state_accessors import TASK_OWNERSHIP_VERSION_STATE_KEY, OwnershipVersion, TaskOptions


def _mismatches(model: str, key: str = "ownership_version") -> float:
    sample = {"key": key, "model": model}
    return REGISTRY.get_sample_value("posthog_tasks_state_shadow_mismatch_total", sample) or 0


class TestOwnershipVersion(SimpleTestCase):
    @parameterized.expand(
        [
            ("column_matches_state", "owner", "owner", "owner", 0),
            ("column_wins_over_state", "previous-owner", "owner", "owner", 1),
            ("state_fills_in_for_an_empty_column", "owner", None, "owner", 1),
            ("column_alone", None, "owner", "owner", 1),
            ("never_handed_off", None, None, None, 0),
        ]
    )
    def test_read_prefers_the_column_and_counts_a_disagreement(
        self, _name: str, in_state: str | None, in_column: str | None, expected: str | None, expected_mismatches: int
    ) -> None:
        state = {TASK_OWNERSHIP_VERSION_STATE_KEY: in_state} if in_state is not None else {}
        for model, row in (
            ("task", Task(state=state, stored_ownership_version=in_column)),
            ("taskrun", TaskRun(state=state, stored_ownership_version=in_column)),
        ):
            before = _mismatches(model)

            version = OwnershipVersion.of(row)

            self.assertEqual(version, expected)
            self.assertEqual(_mismatches(model) - before, expected_mismatches)


class TestTaskOptions(SimpleTestCase):
    @parameterized.expand(
        [
            ("options_match_the_run", {"model": "a"}, {"model": "a"}, None, 0),
            ("options_hold_another_model", {"model": "a"}, {"model": "b"}, None, 1),
            ("options_were_never_recorded", {"model": "a"}, None, None, 1),
            ("neither_holds_a_setting", {}, None, None, 0),
            (
                "only_the_asked_setting_counts",
                {"model": "a", "sandbox_template": "t"},
                {"model": "b", "sandbox_template": "t"},
                ("sandbox_template",),
                0,
            ),
            (
                "the_asked_setting_differs",
                {"sandbox_template": "t"},
                {"sandbox_template": "u"},
                ("sandbox_template",),
                1,
            ),
        ]
    )
    def test_inherited_state_counts_options_that_disagree_with_the_run(
        self,
        _name: str,
        run_state: dict,
        recorded: dict | None,
        settings: tuple[str, ...] | None,
        expected_mismatches: int,
    ) -> None:
        task = Task(options=TaskOptions.settings_of(recorded) if recorded is not None else None)
        before = _mismatches("task", "options")

        inherited = (
            TaskOptions.inherited_state(task, run_state, settings=settings)
            if settings is not None
            else TaskOptions.inherited_state(task, run_state)
        )

        self.assertEqual(inherited, run_state)
        self.assertEqual(_mismatches("task", "options") - before, expected_mismatches)

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql.parser import parse_select

from products.data_catalog.backend.logic.literal_masking import LiteralMasker

EVENTS = "SELECT count() FROM events WHERE "


class TestLiteralMasking(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "a_posthog_personal_api_key",
                "properties.header = 'Bearer phx_FakeKeyForTests0123456789'",
                "properties.header = 'Bearer __masked_secret_1__'",
            ),
            (
                "a_github_token",
                "properties.header = 'ghp_FakeTokenFakeToken1234567890ab'",
                "properties.header = '__masked_secret_1__'",
            ),
            (
                "a_password_in_a_url",
                "properties.url = 'https://reader:hunter2@example.com/feed'",
                "properties.url = 'https://__masked_secret_1__@example.com/feed'",
            ),
            (
                "a_field_named_like_a_secret",
                "properties.api_key = 'short'",
                "properties.api_key = '__masked_secret_1__'",
            ),
            (
                "an_empty_value_or_a_wildcard_compared_with_a_secret_field",
                "properties.api_key != '' AND properties.token LIKE '%'",
                "properties.api_key != '' AND properties.token LIKE '%'",
            ),
            (
                "a_secret_field_read_through_a_json_key",
                "JSONExtractString(properties, 'session_cookie') IN ('abc', 'def')",
                "JSONExtractString(properties, 'session_cookie') IN ('__masked_secret_1__', '__masked_secret_2__')",
            ),
            (
                "a_random_string",
                "properties.ref = 'Zq3Lr8Wx2Nk5Tb9Vm1Hc7Yp4Gd6Jf0Ss'",
                "properties.ref = '__masked_secret_1__'",
            ),
            (
                "a_random_value_of_a_url_parameter",
                "properties.url = 'https://example.com/?k=Zq3Lr8Wx2Nk5Tb9Vm1Hc7Yp4Gd6'",
                "properties.url = 'https://example.com/?k=__masked_secret_1__'",
            ),
            (
                "a_secret_in_comments_before_and_after_a_literal",
                "properties.paid = true -- sent with phx_FakeKeyForTests0123456789\n"
                "AND event = 'purchase' -- and phx_FakeKeyForTests0123456789",
                "properties.paid = true -- sent with __masked_secret_1__\n"
                "AND event = 'purchase' -- and __masked_secret_1__",
            ),
            (
                "a_url_parameter_named_like_a_secret_field",
                "properties.url = 'https://example.com/login?user=ann&password=hunter22'",
                "properties.url = 'https://example.com/login?user=ann&password=__masked_secret_1__'",
            ),
            (
                "a_known_secret_repeated_in_a_longer_value_and_in_a_comment",
                "properties.password = 'hunter22' AND properties.header = 'Bearer hunter22' -- staging: hunter22",
                "properties.password = '__masked_secret_1__' AND properties.header = 'Bearer __masked_secret_1__' "
                "-- staging: __masked_secret_1__",
            ),
            (
                "a_random_token_inside_a_longer_value_and_in_a_comment",
                "properties.header = 'Bearer Zq3Lr8Wx2Nk5Tb9Vm1Hc7Yp4Gd6Jf0Ss' -- old Xq3Lr8Wx2Nk5Tb9Vm1Hc7Yp4Gd6Jf0Ss",
                "properties.header = 'Bearer __masked_secret_1__' -- old __masked_secret_2__",
            ),
            (
                "a_comparison_call_in_capitals",
                "EQUALS(properties.token, 'shortish')",
                "EQUALS(properties.token, '__masked_secret_1__')",
            ),
            (
                "a_secret_field_in_camel_case",
                "properties.apiKey = 'shortish'",
                "properties.apiKey = '__masked_secret_1__'",
            ),
            (
                "another_spelling_of_a_secret_field",
                "properties.pwd = 'shortish'",
                "properties.pwd = '__masked_secret_1__'",
            ),
            (
                "a_secret_field_compared_with_is_not_distinct_from",
                "properties.password IS NOT DISTINCT FROM 'shortish'",
                "properties.password IS NOT DISTINCT FROM '__masked_secret_1__'",
            ),
            (
                "personal_values_stay",
                "distinct_id IN ('user-one', 'user-two') AND person.properties.email = 'ann@example.com' "
                "AND properties.$ip = '192.0.2.10' AND properties.origin = '2001:db8::10' "
                "AND properties.contact = '+1 (555) 010-0199' AND properties.record = 'a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d' "
                "-- ask ann@example.com",
                None,
            ),
            (
                "other_values_stay",
                "event = 'checkout_v2_step3_completed_for_web' AND properties.project = 'phc_FakePublicToken0123456789' "
                "AND timestamp > '2026-01-01T00:00:00.000Z'",
                None,
            ),
        ]
    )
    def test_mask_queries_masks_only_secrets_and_the_result_still_parses(
        self, _name: str, condition: str, expected: str | None
    ) -> None:
        [masked] = LiteralMasker().mask_queries([EVENTS + condition])

        assert masked == EVENTS + (expected or condition)
        parse_select(masked)

    def test_one_secret_gets_one_placeholder_in_every_query_and_in_the_measure(self) -> None:
        masker = LiteralMasker()

        first, second = masker.mask_queries(
            [
                EVENTS + "properties.note = 'short' AND properties.header = 'Bearer phx_FakeKeyForTests0123456789'",
                EVENTS + "properties.api_key = 'short' AND properties.backup = 'Token phx_FakeKeyForTests0123456789'",
            ]
        )
        measure = masker.mask_text("count() on events where properties.api_key = 'short'")

        assert first == EVENTS + (
            "properties.note = '__masked_secret_1__' AND properties.header = 'Bearer __masked_secret_2__'"
        )
        assert second == EVENTS + (
            "properties.api_key = '__masked_secret_1__' AND properties.backup = 'Token __masked_secret_2__'"
        )
        assert measure == "count() on events where properties.api_key = '__masked_secret_1__'"

    @parameterized.expand(
        [
            ("an_issued_placeholder", "'__masked_secret_1__'", []),
            ("a_made_up_number", "'__masked_secret_9__'", ["__masked_secret_9__"]),
            ("a_changed_case", "'__MASKED_SECRET_1__'", ["__MASKED_SECRET_1__"]),
        ]
    )
    def test_unknown_placeholders_names_each_placeholder_the_run_did_not_issue(
        self, _name: str, text: str, expected: list[str]
    ) -> None:
        masker = LiteralMasker()
        masker.mask_queries([EVENTS + "properties.api_key = 'short'"])

        assert masker.unknown_placeholders(text) == expected

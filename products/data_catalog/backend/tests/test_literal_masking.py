from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql.parser import parse_select

from products.data_catalog.backend.logic.literal_masking import LiteralMasker

EVENTS = "SELECT count() FROM events WHERE "
LONG = 200_000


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
                "a_password_in_a_url_without_a_user_name",
                "properties.url = 'redis://:hunter22@cache.example:6379/0'",
                "properties.url = 'redis://:__masked_secret_1__@cache.example:6379/0'",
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
                "properties.url = '__masked_secret_1__'",
            ),
            (
                "a_secret_field_masks_every_literal_and_number_and_drops_the_comments",
                "properties.password = 'hunter22' AND properties.header = 'Bearer hunter22' AND properties.tries > 3 "
                "-- staging: hunter22",
                "properties.password = '__masked_secret_1__' AND properties.header = '__masked_secret_2__' "
                "AND properties.tries > __masked_secret_3__ ",
            ),
            (
                "a_simple_case_on_a_secret_field",
                "CASE properties.password WHEN 'hunter22' THEN 1 ELSE 0 END = 1",
                "CASE properties.password WHEN '__masked_secret_2__' THEN __masked_secret_1__ "
                "ELSE __masked_secret_3__ END = __masked_secret_1__",
            ),
            (
                "a_nested_path_through_a_secret_field",
                "properties.credentials.value = 'hunter22'",
                "properties.credentials.value = '__masked_secret_1__'",
            ),
            (
                "a_secret_field_in_a_subquery_comparison",
                "properties.password IN (SELECT 'hunter22')",
                "properties.password IN (SELECT '__masked_secret_1__')",
            ),
            (
                "a_secret_compared_with_a_scalar_alias",
                "properties.password = p",
                "properties.password = p",
                "WITH 'hunter22' AS p SELECT count() FROM events WHERE ",
                "WITH '__masked_secret_1__' AS p SELECT count() FROM events WHERE ",
            ),
            (
                "a_number_compared_with_a_secret_field",
                "properties.token = 9876123456789012",
                "properties.token = __masked_secret_1__",
            ),
            (
                "a_secret_in_the_first_parameter_of_a_url_fragment",
                "properties.url = 'https://example.com/app#access_token=shorttok9'",
                "properties.url = '__masked_secret_1__'",
            ),
            (
                "a_secret_parameter_without_a_scheme",
                "properties.config = 'password=hunter22&user=ann'",
                "properties.config = '__masked_secret_1__'",
            ),
            (
                "a_secret_parameter_in_a_comment",
                "event = 'login' -- password=hunter22",
                "event = '__masked_secret_1__' ",
            ),
            (
                "a_property_key_named_like_a_secret_stays",
                "properties['api_key'] = 'short'",
                "properties['api_key'] = '__masked_secret_1__'",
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
                "a_secret_name_at_the_end_of_a_camel_case_name",
                "properties.accessToken = 'shortish'",
                "properties.accessToken = '__masked_secret_1__'",
            ),
            (
                "a_plural_secret_name",
                "properties.credentials = 'shortish'",
                "properties.credentials = '__masked_secret_1__'",
            ),
            (
                "plural_secret_names",
                "properties.passwords = 'shortish' OR properties.api_keys = 'other' OR properties.secrets = 'third'",
                "properties.passwords = '__masked_secret_1__' OR properties.api_keys = '__masked_secret_2__' "
                "OR properties.secrets = '__masked_secret_3__'",
            ),
            (
                "a_secret_name_before_key",
                "properties.secret_key = 'hunter22'",
                "properties.secret_key = '__masked_secret_1__'",
            ),
            (
                "a_secret_name_before_value_in_camel_case",
                "properties.secretValue = 'hunter22'",
                "properties.secretValue = '__masked_secret_1__'",
            ),
            (
                "a_secret_name_before_field",
                "properties.password_field = 'hunter22'",
                "properties.password_field = '__masked_secret_1__'",
            ),
            (
                "a_secret_access_key",
                "properties.secret_access_key = 'hunter22'",
                "properties.secret_access_key = '__masked_secret_1__'",
            ),
            (
                "a_secret_name_before_two_words",
                "properties.token_hash_values = 'hunter22'",
                "properties.token_hash_values = '__masked_secret_1__'",
            ),
            (
                "a_passcode",
                "properties.passcode = 'hunter22'",
                "properties.passcode = '__masked_secret_1__'",
            ),
            (
                "a_one_time_password",
                "properties.otp_code = 'hunter22'",
                "properties.otp_code = '__masked_secret_1__'",
            ),
            (
                "names_that_only_look_like_compound_secret_names_stay",
                "event = 'secret_santa_signup' AND properties.kind = 'secret_key' AND properties.secret_santa = 'yes' "
                "AND properties.pin = 1234 AND properties.auth = 'sso' AND properties.token_type = 'bearer' "
                "AND properties.sort_key = 'name' AND properties.country_code = 'NL' AND properties.cookie_consent = 'all'",
                None,
            ),
            (
                "a_secret_name_before_a_number",
                "properties.api_key_2 = 'hunter22' OR properties.password1 = 'shortish'",
                "properties.api_key_2 = '__masked_secret_1__' OR properties.password1 = '__masked_secret_2__'",
            ),
            (
                "a_basic_authorization_value",
                "properties.header = 'Basic dXNlcjpodW50ZXIy'",
                "properties.header = 'Basic __masked_secret_1__'",
            ),
            (
                "a_basic_authorization_value_with_padding",
                "event = 'api_request' -- sent basic YW5uOnB3MTI=",
                "event = 'api_request' -- sent basic __masked_secret_1__",
            ),
            (
                "words_behind_basic_stay",
                "properties.plan IN ('Basic plan', 'Basic subscription', 'Basic enterprise') AND properties.name = 'basic'",
                None,
            ),
            (
                "token_counts_are_not_secret_fields",
                "event = '$ai_generation' AND properties.$ai_input_tokens > 100 AND properties.$ai_output_tokens > 5 "
                "AND properties.input_tokens > 1 AND properties.prompt_tokens > 2 AND properties.token_count > 3",
                None,
            ),
            (
                "a_slash_comment_after_a_secret_field",
                "properties.password != '' // staging password: hunter22",
                "properties.password != '' ",
            ),
            (
                "a_hash_comment_after_a_secret_field",
                "properties.password != '' # staging password: hunter22",
                "properties.password != '' ",
            ),
            (
                "a_template_string_compared_with_a_secret_field",
                "properties.password = f'hunter\\'s-pass'",
                "properties.password = f'__masked_secret_1__'",
            ),
            (
                "a_default_value_of_a_json_extract_call",
                "JSONExtractString(properties, 'api_key', 'hunter22') != ''",
                "JSONExtractString(properties, 'api_key', '__masked_secret_1__') != ''",
            ),
            (
                "a_percent_encoded_random_url_parameter",
                "properties.url = 'https://example.com/r?q=%70%30%51%31%72%32%53%33%74%34%55%35%76%36%57%37%78%38%59%39"
                "%70%30%51%31'",
                "properties.url = 'https://example.com/r?q=__masked_secret_1__'",
            ),
            (
                "a_json_path_to_a_secret_field",
                "JSON_VALUE(properties, '$.password') = 'hunter22'",
                "JSON_VALUE(properties, '$.password') = '__masked_secret_1__'",
            ),
            (
                "a_json_path_with_a_secret_key_in_brackets",
                "JSON_VALUE(properties, '$[\\'password\\']') = 'hunter22'",
                "JSON_VALUE(properties, '$[\\'password\\']') = '__masked_secret_1__'",
            ),
            (
                "a_json_path_through_a_secret_field",
                "JSON_VALUE(properties, '$.credentials[0].value') = 'hunter22'",
                "JSON_VALUE(properties, '$.credentials[0].value') = '__masked_secret_1__'",
            ),
            (
                "a_json_path_to_a_secret_field_behind_an_alias",
                "JSON_VALUE(properties, path) = 'hunter22'",
                "JSON_VALUE(properties, path) = '__masked_secret_2__'",
                "WITH '$.auth.password' AS path SELECT count() FROM events WHERE ",
                "WITH '__masked_secret_1__' AS path SELECT count() FROM events WHERE ",
            ),
            (
                "a_json_path_to_a_token_count_stays",
                "JSON_VALUE(properties, '$.usage.input_tokens') = '100'",
                None,
            ),
            (
                "a_binary_number",
                "properties.token = 0b101111000110000101001110",
                "properties.token = __masked_secret_1__",
            ),
            (
                "a_number_with_a_leading_dot",
                "properties.token = .12345678",
                "properties.token = __masked_secret_1__",
            ),
            (
                "a_number_with_a_leading_dot_and_exponent",
                "properties.token = .5E-3",
                "properties.token = __masked_secret_1__",
            ),
            (
                "a_number_with_a_trailing_dot",
                "properties.token = 12345678.",
                "properties.token = __masked_secret_1__",
            ),
            (
                "a_number_with_a_hexadecimal_float",
                "properties.token = 0x1.8p3",
                "properties.token = __masked_secret_1__",
            ),
            (
                "a_number_with_a_plus_sign",
                "properties.token = +12345678",
                "properties.token = __masked_secret_1__",
            ),
            (
                "a_number_that_touches_a_keyword",
                "properties.token = 12345678AND event = 'login'",
                "properties.token = __masked_secret_1__ AND event = '__masked_secret_2__'",
            ),
            (
                "a_secret_key_in_a_map",
                "toJSONString(map('password', 'hunter22')) = properties.p",
                "toJSONString(map('__masked_secret_2__', '__masked_secret_1__')) = properties.p",
            ),
            (
                "a_secret_key_in_a_map_from_arrays",
                "mapFromArrays(['password'], ['hunter22']) = properties.p",
                "mapFromArrays(['__masked_secret_1__'], ['__masked_secret_2__']) = properties.p",
            ),
            (
                "a_secret_key_in_a_dictionary",
                "properties.p = {'password': 'hunter22'}",
                "properties.p = {'__masked_secret_2__': '__masked_secret_1__'}",
            ),
            (
                "a_secret_key_in_a_pair",
                "properties.p = ('password', 'hunter22')",
                "properties.p = ('__masked_secret_1__', '__masked_secret_2__')",
            ),
            (
                "a_secret_key_in_a_list_of_pairs",
                "(event, properties.v) IN (('password', 'hunter22'), ('a', 'b'))",
                "(event, properties.v) IN (('__masked_secret_1__', '__masked_secret_2__'), ('__masked_secret_3__', '__masked_secret_4__'))",
            ),
            (
                "a_secret_key_in_zipped_arrays",
                "arrayZip(['password'], ['hunter22']) = properties.p",
                "arrayZip(['__masked_secret_1__'], ['__masked_secret_2__']) = properties.p",
            ),
            (
                "a_secret_key_as_a_function_argument",
                "extractURLParameter(properties.url, 'password') = 'hunter22'",
                "extractURLParameter(properties.url, 'password') = '__masked_secret_1__'",
            ),
            (
                "a_secret_key_in_a_json_check",
                "JSONHas(properties, 'password') AND properties.v = 'hunter22'",
                "JSONHas(properties, 'password') AND properties.v = '__masked_secret_1__'",
            ),
            (
                "a_secret_key_before_a_colon_in_a_text",
                "properties.body = 'user: ann, password: hunter22'",
                "properties.body = '__masked_secret_1__'",
            ),
            (
                "a_secret_key_in_brackets_in_a_text",
                "properties.body = 'user[password]=hunter22'",
                "properties.body = '__masked_secret_1__'",
            ),
            (
                "a_secret_key_in_a_comment_before_a_colon",
                "event = 'login' -- password: hunter22",
                "event = '__masked_secret_1__' ",
            ),
            (
                "secret_words_in_lists_and_labels_stay",
                "event IN ('reset_password', 'login') AND has(['forgot_password'], event) "
                "AND if(event = 'login', 'password', 'token') = properties.kind AND properties.plan = 'pro'",
                None,
            ),
            (
                "a_secret_key_inside_a_json_literal",
                "event = 'login' AND properties.payload = '{\"password\":\"hunter22\"}'",
                "event = '__masked_secret_1__' AND properties.payload = '__masked_secret_2__'",
            ),
            (
                "other_values_and_numbers_stay",
                "event = 'checkout_v2_step3_completed_for_web' AND properties.project = 'phc_FakePublicToken0123456789' "
                "AND timestamp > '2026-01-01T00:00:00.000Z' AND properties.amount > 100 "
                "AND properties.url = 'redis://cache.example:6379/0'",
                None,
            ),
        ]
    )
    def test_mask_queries_masks_only_secrets_and_the_result_still_parses(
        self, _name: str, condition: str, expected: str | None, prefix: str = EVENTS, masked_prefix: str = EVENTS
    ) -> None:
        [masked] = LiteralMasker().mask_queries([prefix + condition])

        assert masked == masked_prefix + (expected or condition)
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
        numeric_measure = masker.mask_text("count() on events where properties.token = 9876123456789012")

        assert first == EVENTS + (
            "properties.note = '__masked_secret_1__' AND properties.header = 'Bearer __masked_secret_2__'"
        )
        assert second == EVENTS + (
            "properties.api_key = '__masked_secret_1__' AND properties.backup = '__masked_secret_3__'"
        )
        assert measure == "count() on events where properties.api_key = '__masked_secret_1__'"
        assert numeric_measure == "count() on events where properties.token = __masked_secret_4__"

    @parameterized.expand(
        [
            ("number", "properties.token = .98765", "properties.code = .98765", "properties.code = {}"),
            (
                "value_of_a_map",
                "toJSONString(map('api_key', 'hunter22')) = properties.p",
                "properties.note = 'hunter22'",
                "properties.note = '{}'",
            ),
        ]
    )
    def test_a_secret_of_one_query_is_masked_in_a_query_without_a_secret_field(
        self, _name: str, secret: str, neutral: str, expected: str
    ) -> None:
        masked, _ = LiteralMasker().mask_queries([EVENTS + neutral, EVENTS + secret])

        assert masked == EVENTS + expected.format("__masked_secret_1__")

    def test_a_secret_crosses_queries_and_a_value_masked_only_by_the_whole_query_rule_does_not(self) -> None:
        masker = LiteralMasker()

        neutral, secret = masker.mask_queries(
            [
                EVENTS + "event = 'signed_in' AND properties.note = 'hunter22' AND properties.code = 98765",
                EVENTS + "event = 'signed_in' AND properties.password = 'hunter22' AND properties.token = 98765",
            ]
        )

        assert neutral == EVENTS + (
            "event = 'signed_in' AND properties.note = '__masked_secret_1__' AND properties.code = __masked_secret_2__"
        )
        assert secret == EVENTS + (
            "event = '__masked_secret_3__' AND properties.password = '__masked_secret_1__' "
            "AND properties.token = __masked_secret_2__"
        )

    @parameterized.expand(
        [
            ("a_run_without_an_equals_sign", "a" * LONG + " password = 'hunter22'", "a" * LONG + " password = '{}'"),
            ("comment_starts_without_an_end", "/* " * LONG + "password = 'hunter22'", "/* " * LONG + "password = '{}'"),
            (
                "escaped_quotes_without_an_end",
                "password = 'hunter22' and '" + "\\'" * LONG,
                "password = '{}' and '" + "\\'" * LONG,
            ),
            ("json_that_nests_too_deeply_to_read", "payload = '" + "[" * LONG + "'", "payload = '{}'"),
        ]
    )
    def test_a_long_text_is_masked_to_its_end(self, _name: str, text: str, expected: str) -> None:
        assert LiteralMasker().mask_text(text) == expected.format("__masked_secret_1__")

    def test_a_long_run_of_underscores_does_not_hide_a_made_up_placeholder(self) -> None:
        text = "_" * LONG + " masked_secret_9__"

        assert LiteralMasker().unknown_placeholders(text) == ["masked_secret_9__"]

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

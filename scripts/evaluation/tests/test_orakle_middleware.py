import os
import sys
import unittest
from unittest.mock import MagicMock, patch
import random
from typing import Generator

# Add project root to the Python path to allow importing ainara modules
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..')))

from ainara.framework.orakle_middleware import OrakleMiddleware # noqa: 402

# --- Test Helpers ---


def mock_llm_stream(text: str, chunk_min: int = 1, chunk_max: int = 5) -> Generator[str, None, None]:
    """Simulates an LLM stream by yielding a string in random chunks."""
    pos = 0
    while pos < len(text):
        chunk_size = random.randint(chunk_min, chunk_max)
        chunk = text[pos:pos + chunk_size]
        yield chunk
        pos += chunk_size


class TestOrakleMiddleware(unittest.TestCase):
    """
    Test suite for the OrakleMiddleware stream parser.
    This suite focuses on testing the parser's ability to handle various
    stream formats, including malformed and self-correcting commands,
    without making actual LLM calls or network requests.
    """

    def setUp(self):
        """Set up a mocked OrakleMiddleware instance for each test."""
        # Mock dependencies that are not relevant to stream parsing
        mock_llm = MagicMock()
        mock_config_manager = MagicMock()

        # We patch the matcher so it doesn't try to load a real model
        with patch('ainara.framework.orakle_middleware.OrakleMatcherTransformers'):
            self.middleware = OrakleMiddleware(
                llm=mock_llm,
                orakle_servers=[],
                system_message="",
                config_manager=mock_config_manager,
                capabilities=[]  # No capabilities needed for parser logic
            )

        # Mock the command processing method to isolate the parser
        # It must be a generator, just like the real method.
        def mock_process_request(*args, **kwargs):
            yield "[PROCESSED_COMMAND_SUCCESSFULLY]"

        self.middleware._process_orakle_request = mock_process_request
        # The mocked config manager returns MagicMocks; pin the intent
        # word cap to a real value so the overloaded_intent guardrail
        # behaves deterministically (dedicated tests lower it).
        self.middleware.max_intent_words = 12

    def _run_test_stream(self, input_text: str) -> str:
        """Helper to run a stream through the middleware and collect the output."""
        stream_generator = mock_llm_stream(input_text)
        output_generator = self.middleware.process_stream(stream_generator)
        return "".join(list(output_generator))

    def test_pass_through_plain_text(self):
        """Ensures text without Orakle commands is passed through unmodified."""
        print("\n--- Testing: Pass-through plain text ---")
        input_text = "This is a simple sentence.\nIt has multiple lines.\nNo commands here."
        result = self._run_test_stream(input_text)
        self.assertEqual(result, input_text)
        print("PASSED")

    def test_correct_multiline_command(self):
        """Tests a correctly formatted multi-line command."""
        print("\n--- Testing: Correct multi-line command ---")
        input_text = "Here is a command:\n<orakle>\nget_weather(location='New York')\n</orakle>\nAnd some text after."
        result = self._run_test_stream(input_text)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        self.assertIn("Here is a command:", result)
        print("PASSED")

    def test_correct_single_line_command(self):
        """Tests a correctly formatted single-line command."""
        print("\n--- Testing: Correct single-line command ---")
        input_text = "Processing:\n<orakle>get_time()</orakle>\nDone."
        result = self._run_test_stream(input_text)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        self.assertIn("Processing:", result)
        print("PASSED")

    # `query` is the ONE permitted attribute, not a rejected one. It is the
    # documented "data form" in the system prompts the LLM is actually given:
    #
    #     <orakle query="action intent">data payload here</orakle>
    #
    # (framework.chat_manager.system_prompt.mu and framework.agent.system_prompt.mu)
    #
    # This used to be asserted the other way round, which contradicted the
    # prompt, the middleware's own rejection message ("Orakle tags only accept
    # the 'query' attribute") and _check_for_invalid_attributes, which strips a
    # valid query= before deciding. The feature, its prompt documentation and
    # the test asserting its opposite all arrived in the same upstream import,
    # so it had never passed. Rejecting `query` would guardrail the exact syntax
    # we instruct the model to produce.

    def test_query_attribute_is_accepted(self):
        """The documented data form is processed, not guardrailed."""
        print("\n--- Testing: query attribute accepted (data form) ---")
        input_text = '<orakle query="save this">a large data payload</orakle>'
        result = self._run_test_stream(input_text)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        self.assertNotIn("[__AINARA_GUARDRAIL__]", result)
        print("PASSED")

    def test_query_attribute_without_a_data_payload_is_rejected(self):
        """The intent/data split is mandatory: empty content is guardrailed.

        Doctrine revision (2026-12-03): attribute-form tags used to
        accept an empty tag content ("intent-only" emission). The
        HyperLiquid agent incident showed why that fails: a model that
        packs the whole request into the query attribute ("Search the
        web for how HyperLiquid vaults work...") dilutes the intent's
        embedding and the matcher drops the relevant skill from the
        candidate window (search_web scored 0.23 vs the top-12 cutoff
        at 0.28). Every action has at least a subject, so both fields
        are always required — the system now guardrails empty content
        with a corrective retry instead of processing a diluted intent.
        """
        print("\n--- Testing: query attribute without data payload rejected ---")
        input_text = '<orakle query="get weather in Paris"></orakle>'
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")

    def test_query_attribute_splits_intent_from_data(self):
        """The attribute is the intent; the tag content is the data acted upon."""
        print("\n--- Testing: intent/data split ---")
        tags, _, _, guardrail = self.middleware._extract_orakle_tags(
            '<orakle query="save this">a large data payload</orakle>')
        self.assertIsNone(guardrail)
        self.assertEqual(len(tags), 1)
        _, _, intent, data = tags[0]
        self.assertEqual(intent, "save this")
        self.assertEqual(data, "a large data payload")

        # No payload -> the missing_data guardrail fires: the intent
        # alone is no longer processed (2026-12-03 doctrine revision).
        tags, _, _, guardrail = self.middleware._extract_orakle_tags(
            '<orakle query="get weather in Paris"></orakle>')
        self.assertEqual(guardrail, "missing_data")
        self.assertEqual(tags, [])
        print("PASSED")

    def test_duplicated_intent_is_rejected(self):
        """Content that verbatim-duplicates the intent is guardrailed.

        The attribute and the content are different fields: a verbatim
        copy in both means the model did not make the intent/data
        distinction (observed 2026-12-03 as the stuffed-attribute
        variant). Restatements ("current time" vs "get current time")
        are NOT duplicates and must pass.
        """
        print("\n--- Testing: duplicated intent rejected ---")
        input_text = (
            '<orakle query="search the web">search the web</orakle>'
        )
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)

        # Whitespace-normalized equality is enough to fire.
        tags, _, _, guardrail = self.middleware._extract_orakle_tags(
            '<orakle query="search  the  web">\nsearch the web\n</orakle>')
        self.assertEqual(guardrail, "duplicated_intent")
        self.assertEqual(tags, [])

        # A restatement is NOT a duplicate and is processed.
        input_text = (
            '<orakle query="get current time">current time</orakle>'
        )
        result = self._run_test_stream(input_text)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        self.assertNotIn("[__AINARA_GUARDRAIL__]", result)
        print("PASSED")

    def test_overloaded_intent_is_rejected(self):
        """A query attribute beyond the word cap is guardrailed.

        The stuffed-attribute failure (2026-12-03): the whole request in
        the attribute diluted the intent and broke matcher routing. The
        cap (orakle.guardrails.max_intent_words, default 12) is a
        backstop that forces the intent/data split; 0 disables it.
        """
        print("\n--- Testing: overloaded intent rejected ---")
        self.middleware.max_intent_words = 4
        input_text = (
            '<orakle query="search the web for how hyperliquid vaults work">'
            "hyperliquid vaults and copy trading</orakle>"
        )
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)

        # Exactly at the cap is accepted.
        input_text = (
            '<orakle query="search the web vaults">'
            "hyperliquid vaults and copy trading</orakle>"
        )
        result = self._run_test_stream(input_text)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        self.assertNotIn("[__AINARA_GUARDRAIL__]", result)

        # 0 disables the cap.
        self.middleware.max_intent_words = 0
        input_text = (
            '<orakle query="search the web for how hyperliquid vaults work">'
            "hyperliquid vaults and copy trading</orakle>"
        )
        result = self._run_test_stream(input_text)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        self.assertNotIn("[__AINARA_GUARDRAIL__]", result)
        print("PASSED")

    def test_simple_form_remains_accepted(self):
        """The attribute-less form keeps working: the new guardrails
        (missing_data, duplicated_intent, overloaded_intent) apply to
        attribute-form tags only."""
        print("\n--- Testing: simple form still accepted ---")
        input_text = "<orakle>get_time()</orakle>"
        result = self._run_test_stream(input_text)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        self.assertNotIn("[__AINARA_GUARDRAIL__]", result)
        print("PASSED")

    def test_invalid_attribute_alongside_query_is_still_rejected(self):
        """Permitting `query` must not permit anything that travels with it."""
        print("\n--- Testing: query plus an invalid attribute ---")
        input_text = '<orakle query="get weather" type="weather">x</orakle>'
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertIn("attribute", result.lower())
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")

    def test_attribute_rejection_with_content(self):
        """Tests that orakle tags with any attribute are rejected even with content."""
        print("\n--- Testing: Attribute rejection (attribute with content) ---")
        input_text = '<orakle type="weather">get weather in Paris</orakle>'
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertIn("attribute", result.lower())
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")

    def test_consent_markers_are_forbidden_signals(self):
        """Mechanical-channel consent markers (#26 P2) are model-
        unwritable: the guardrail kills the stream. Only the framework
        writes offers (_orakle_consent_card_) and the user's decision
        records (_orakle_consent_decision_)."""
        for marker in (
            "_orakle_consent_card_|abc123",
            "_orakle_consent_decision_|abc123|approved",
            "_orakle_agent_progress_|reading section 2",
        ):
            result = self._run_test_stream(f"Sure, here you go: {marker}")
            self.assertIn("[__AINARA_GUARDRAIL__]", result)
            self.assertIn("forbidden", result.lower())

    def test_consent_close_is_not_forbidden(self):
        """<consent_close> is the model-proposes/framework-executes
        channel — deliberately NOT a forbidden signal. It is stripped
        downstream (chat_manager), not guardrailed here."""
        input_text = (
            "Of course, closing that card for you."
            "<consent_close>abc123</consent_close>"
        )
        result = self._run_test_stream(input_text)
        self.assertNotIn("[__AINARA_GUARDRAIL__]", result)

    def test_unterminated_command(self):
        """Tests that a stream ending with unclosed tag triggers a guardrail."""
        print("\n--- Testing: Unterminated command (unclosed tag) ---")
        input_text = "Here is a command:\n<orakle>get_weather(location='New York')"
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertIn("unclosed", result.lower())
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")

    def test_empty_command(self):
        """Tests that an empty command block triggers the empty-query guardrail."""
        print("\n--- Testing: Empty command block ---")
        input_text = "<orakle></orakle>"
        result = self._run_test_stream(input_text)
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertIn("query is empty", result)
        print("PASSED")

    # --- Malformed shape battery (missing '<', stray whitespace, glued
    # names, encoding). These variants used to bypass the guardrails and
    # stream raw to the user; each must now hit the malformed-tag
    # guardrail and never execute.

    def _assert_malformed(self, input_text):
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        return result

    def test_malformed_missing_open_angle_bracket(self):
        """'orakle>cmd</orakle>' without '<' must hit the guardrail."""
        print("\n--- Testing: Malformed (missing open angle bracket) ---")
        self._assert_malformed("orakle>command</orakle>")
        self._assert_malformed("orakle>command")
        print("PASSED")

    def test_malformed_space_after_open_bracket(self):
        """'< orakle>cmd</orakle>' (space after '<') must hit the guardrail."""
        print("\n--- Testing: Malformed (space after open bracket) ---")
        self._assert_malformed("< orakle>command</orakle>")
        print("PASSED")

    def test_malformed_whitespace_before_close(self):
        """'<orakle >cmd</orakle>' (space before '>') must hit the guardrail."""
        print("\n--- Testing: Malformed (whitespace before close) ---")
        self._assert_malformed("<orakle >command</orakle>")
        self._assert_malformed("<orakle\n>command</orakle>")
        print("PASSED")

    def test_malformed_glued_or_punctuated_name(self):
        """'<oraklecmd...' and '<orakle;>...' must hit the guardrail."""
        print("\n--- Testing: Malformed (glued/punctuated tag name) ---")
        self._assert_malformed("<oraklecmd</orakle>")
        self._assert_malformed("<orakle;>command</orakle>")
        self._assert_malformed("<oraklewhat time</orakle>")
        print("PASSED")

    def test_malformed_close_without_open(self):
        """A lone '</orakle>' must hit the guardrail, not stream raw."""
        print("\n--- Testing: Malformed (close tag without open) ---")
        self._assert_malformed("let me check </orakle> done")
        print("PASSED")

    def test_malformed_entity_encoded(self):
        """Entity-encoded tags must hit the guardrail."""
        print("\n--- Testing: Malformed (entity-encoded brackets) ---")
        self._assert_malformed("&lt;orakle&gt;command&lt;/orakle&gt;")
        print("PASSED")

    def test_extended_typo_variants(self):
        """Typos beyond oracle/oragle (orakel, orcale, ...) are caught."""
        print("\n--- Testing: Extended typo variants ---")
        for wrong in ("orakel", "orcale", "oralce", "oracale", "orakla"):
            result = self._assert_malformed(f"<{wrong}>command</{wrong}>")
            self.assertIn(wrong, result.lower())
        print("PASSED")

    def test_multiple_commands_in_stream(self):
        """Tests a stream with multiple valid commands."""
        print("\n--- Testing: Multiple commands in one stream ---")
        input_text = "First command:\n<orakle>cmd1</orakle>\nSecond command:\n<orakle>cmd2</orakle>\nDone."
        result = self._run_test_stream(input_text)
        self.assertEqual(result.count("[PROCESSED_COMMAND_SUCCESSFULLY]"), 2)
        print("PASSED")

    def test_self_closing_rejection_empty(self):
        """Tests that empty self-closing orakle tags are rejected."""
        print("\n--- Testing: Self-closing rejection (empty) ---")
        input_text = "<orakle/>"
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertIn("self-closing", result.lower())
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")

    def test_self_closing_rejection_with_attribute(self):
        """Tests that self-closing orakle tags with attributes are rejected."""
        print("\n--- Testing: Self-closing rejection (with attribute) ---")
        input_text = '<orakle query="get weather"/>'
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")

    def test_nested_tags_rejection(self):
        """Tests that nested orakle tags are rejected."""
        print("\n--- Testing: Nested tags rejection ---")
        input_text = "<orakle>outer query <orakle>inner query</orakle> more text</orakle>"
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertIn("nested", result.lower())
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")

    def test_forbidden_signal_injection(self):
        """Tests that the internal loading signal is caught and blocked."""
        print("\n--- Testing: Forbidden Signal Injection ---")
        input_text = "I will now simulate execution: _orakle_loading_signal_|skill_id"
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__] Error: You generated a system signal", result)
        self.assertIn("forbidden", result)
        print("PASSED")

    def test_spontaneous_orakle_usage(self):
        """Tests that mentioning 'orakle' as a word is allowed."""
        print("\n--- Testing: Spontaneous orakle usage (word mention) ---")
        input_text = "The orakle system is very useful for automation."
        result = self._run_test_stream(input_text)
        self.assertEqual(result, input_text)
        self.assertNotIn("[__AINARA_GUARDRAIL__]", result)
        print("PASSED")

    def test_case_insensitive_tags(self):
        """Tests that orakle tags work regardless of case."""
        print("\n--- Testing: Case insensitive tags ---")
        input_text = "<ORAKLE>get_weather</ORAKLE>"
        result = self._run_test_stream(input_text)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        self.assertNotIn("[__AINARA_GUARDRAIL__]", result)
        print("PASSED")

    def test_self_correction_after_failure(self):
        """
        Simulates an LLM 'self-correcting' by first sending a malformed
        stream and then a correct one.
        """
        print("\n--- Testing: Self-correction after failure ---")

        # --- Attempt 1: Failure (Unclosed tag) ---
        print("  Attempt 1 (Failure): Running...")
        failed_stream = "Let me try this:\n<orakle>calculate_pi(digits=10"
        failed_result = self._run_test_stream(failed_stream)

        self.assertIn("[__AINARA_GUARDRAIL__]", failed_result)
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", failed_result)
        print("  Attempt 1 (Failure): PASSED")

        # --- Attempt 2: Success (Corrected command) ---
        print("  Attempt 2 (Success): Running...")
        corrected_stream = "My mistake. Let's try again:\n<orakle>calculate_pi(digits=10)</orakle>"
        corrected_result = self._run_test_stream(corrected_stream)

        self.assertNotIn("[__AINARA_GUARDRAIL__]", corrected_result)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", corrected_result)
        print("  Attempt 2 (Success): PASSED")
        print("PASSED")

    def test_typo_start_delimiter(self):
        """Tests that '<oragle>' triggers the specific typo guardrail."""
        print("\n--- Testing: Typo tag (oragle) ---")
        input_text = "<oragle>command</oragle>"
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertIn("oragle", result.lower())
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")

    def test_typo_end_delimiter(self):
        """Tests that '</oracle>' as closing tag triggers the typo guardrail."""
        print("\n--- Testing: Typo closing tag (oracle) ---")
        input_text = "<orakle>command</oracle>"
        result = self._run_test_stream(input_text)
        self.assertIn("[__AINARA_GUARDRAIL__]", result)
        self.assertIn("oracle", result.lower())
        self.assertNotIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")

    def test_content_normalization(self):
        """Tests that content with newlines and extra whitespace is normalized."""
        print("\n--- Testing: Content normalization ---")
        input_text = "<orakle>\n  get weather\n  in Paris\n</orakle>"
        result = self._run_test_stream(input_text)
        self.assertIn("[PROCESSED_COMMAND_SUCCESSFULLY]", result)
        print("PASSED")


if __name__ == '__main__':
    # Create a TestSuite using the modern TestLoader
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromTestCase(TestOrakleMiddleware)
    # Create a TestRunner
    runner = unittest.TextTestRunner(verbosity=0)

    print("="*70)
    print("  Running OrakleMiddleware Stream Parser Test Suite")
    print("="*70)

    # Run the tests
    result = runner.run(suite)

    # Custom summary
    if result.wasSuccessful():
        print("\n" + "="*70)
        print(f"  SUCCESS: All {result.testsRun} tests passed.")
        print("="*70)
    else:
        print("\n" + "="*70)
        print(f"  FAILURE: {len(result.failures)} failed, {len(result.errors)} errors out of {result.testsRun} tests.")
        print("="*70)
        # Detailed error reporting
        if result.failures:
            print("\nFailures:")
            for test, traceback_text in result.failures:
                print(f"- {test.id()}\n{traceback_text}")
        if result.errors:
            print("\nErrors:")
            for test, traceback_text in result.errors:
                print(f"- {test.id()}\n{traceback_text}")

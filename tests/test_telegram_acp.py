import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_antigravity_acp import _load_antigravity_plugin


class TelegramACPTests(unittest.TestCase):
    def setUp(self):
        self.mod, _, bridge = _load_antigravity_plugin()
        self.client = self.mod.AntigravityACPClient(acp_command="cua", acp_cwd=".", timeout=90)
        self.enterContext(patch.dict(sys.modules, {"agent.acp_openai_bridge": bridge}))
        self.enterContext(patch.object(self.mod, "_ensure_cua_credentials", return_value=True))
        self.enterContext(patch.object(self.mod, "_resolve_cua_binary", return_value="cua"))
        self.bridge = bridge

    def relay(self, **result):
        response = SimpleNamespace(returncode=0, stderr="", stdout=self.mod.RESULT_MARKER + json.dumps(result))
        return self.enterContext(patch.object(self.mod.subprocess, "run", return_value=response))

    def assert_route(self, error, reason, fallback):
        verdict = self.mod.antigravity_acp.classify_api_error(error)
        self.assertEqual(verdict["reason"], reason)
        self.assertFalse(verdict["retryable"])
        self.assertEqual(verdict["should_fallback"], fallback)

    def test_login_error_preserves_auth_classification_without_transport_retry(self):
        self.relay(ok=False, error_type="RuntimeError",
                   error="Antigravity ACP session/new failed: Authentication required")
        with self.assertRaises(ConnectionError) as exc:
            self.client.chat.completions.create(messages=[{"role": "user", "content": "hello"}])
        self.assertEqual(exc.exception.status_code, 401)
        self.assert_route(exc.exception, "auth", True)

    def test_photo_goes_directly_to_fallback_without_contacting_relay(self):
        transport = self.relay()
        photo = {"type": "image_url", "image_url": {"url": "https://example.invalid/test.png"}}
        with self.assertRaises(ConnectionError) as exc:
            self.client.chat.completions.create(messages=[{"role": "user", "content": [photo]}])
        self.assert_route(exc.exception, "format_error", True)
        transport.assert_not_called()

    def test_credit_warning_sent_as_plain_text_uses_billing_fallback(self):
        self.relay(ok=True, text="\n\u26a0 Your AI credits balance is too low to continue.\n",
                   stopReason="end_turn")
        with self.assertRaises(ConnectionError) as exc:
            self.client.chat.completions.create(messages=[{"role": "user", "content": "hello"}])
        self.assertEqual(exc.exception.status_code, 402)
        self.assert_route(exc.exception, "billing", True)

    def test_empty_after_completed_tool_can_continue_from_same_history(self):
        transport = self.relay(ok=True, text="", reasoning="internal only", stopReason="end_turn")
        messages = [{"role": "user", "content": "count rows"},
                    {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "count", "arguments": "{}"}}]},
                    {"role": "tool", "tool_call_id": "call_1", "content": "23 rows"}]
        snapshot = json.dumps(messages)
        with self.assertRaises(ConnectionError) as exc:
            self.client.chat.completions.create(messages=messages, stream=True)
        self.assert_route(exc.exception, "incomplete_response", True)
        self.assertEqual(json.dumps(messages), snapshot)
        transport.assert_called_once()

    def test_terminal_acp_stops_preserve_provider_decision(self):
        for stop, reason in (("refusal", "content_policy_blocked"), ("cancelled", "incomplete_response")):
            with self.subTest(stop=stop):
                self.relay(ok=True, text="<tool_call>partial", stopReason=stop)
                with self.assertRaises(ConnectionError) as exc:
                    self.client.chat.completions.create(messages=[{"role": "user", "content": "hello"}])
                self.assert_route(exc.exception, reason, False)

    def test_valid_tool_call_can_have_no_visible_text(self):
        self.relay(ok=True, text="tool response", stopReason="end_turn")
        with patch.object(self.bridge, "extract_tool_calls_from_text", return_value=(["parsed_call"], "")):
            answer = self.client.chat.completions.create(messages=[])
        self.assertEqual(answer.choices[0].finish_reason, "tool_calls")

    def test_xhigh_uses_shorter_request_or_client_budget(self):
        with patch.object(self.client, "_run_prompt", return_value=("ok", "", {})) as run:
            self.client.chat.completions.create(model="gemini-4-neon-xhigh", messages=[])
            self.assertEqual(run.call_args.kwargs["timeout_seconds"], 90)
            self.client.chat.completions.create(timeout=27, messages=[])
            self.assertEqual(run.call_args.kwargs["timeout_seconds"], 27)
            self.client.chat.completions.create(timeout=SimpleNamespace(read=120, write=240), messages=[])
            self.assertEqual(run.call_args.kwargs["timeout_seconds"], 90)

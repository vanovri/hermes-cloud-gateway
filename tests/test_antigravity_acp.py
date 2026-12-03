import base64
import gzip
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops"))
from runtime_config import configure_llm


def _load_antigravity_plugin():
    """Import the out-of-tree antigravity-acp plugin with stubbed Hermes registry modules."""
    registered = []
    providers_mod = ModuleType("providers")
    providers_mod.register_provider = lambda profile: registered.append(profile)
    base_mod = ModuleType("providers.base")

    class StubProfile:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    base_mod.ProviderProfile = StubProfile
    acp_bridge_mod = ModuleType("agent.acp_openai_bridge")
    acp_bridge_mod.render_tool_bridge_sections = lambda tools, tool_choice: []
    acp_bridge_mod.extract_tool_calls_from_text = lambda text: ([], text)
    acp_bridge_mod.completion_to_stream_chunks = lambda comp: [comp]

    plugin_path = ROOT / "overlay/.hermes/plugins/model-providers/antigravity-acp/__init__.py"
    spec = importlib.util.spec_from_file_location("antigravity_acp_test_mod", plugin_path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {
            "providers": providers_mod,
            "providers.base": base_mod,
            "agent.acp_openai_bridge": acp_bridge_mod,
        },
    ):
        spec.loader.exec_module(mod)
    return mod, registered, acp_bridge_mod


class AntigravityACPTests(unittest.TestCase):
    def test_runtime_config_enables_antigravity_acp_primary_with_full_cloud_fallbacks(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {}, clear=True):
            root = Path(folder)
            home = root / ".hermes"
            home.mkdir()
            (home / ".env").write_text(
                "GOOGLE_API_KEY=synthetic-google\nCOPILOT_GITHUB_TOKEN=synthetic-copilot\nOPENROUTER_API_KEY=synthetic-or\n"
            )
            agy_plugin = home / "plugins/model-providers/antigravity-acp/plugin.yaml"
            agy_plugin.parent.mkdir(parents=True)
            agy_plugin.write_text("name: antigravity-acp-provider\n")
            cop_plugin = home / "plugins/github-copilot/plugin.yaml"
            cop_plugin.parent.mkdir(parents=True)
            cop_plugin.touch()
            cua_creds = home / "skills/antigravity-laptop/cua/credentials.json"
            cua_creds.parent.mkdir(parents=True)
            cua_creds.write_text("{}")

            config = {"model": {"provider": "custom", "default": "gemini-3.5-flash-lite"}}
            configure_llm(config, home)

            self.assertEqual(config["model"]["provider"], "antigravity-acp")
            self.assertEqual(config["model"]["default"], "gemini-4-neon-xhigh")
            self.assertEqual(config["model"]["base_url"], "acp://antigravity")
            self.assertEqual(config["model"]["context_length"], 1048576)
            self.assertEqual(
                [(r["provider"], r["model"]) for r in config["fallback_providers"]],
                [
                    ("custom", "gemini-3.5-flash-lite"),
                    ("custom", "gemini-3.5-flash"),
                    ("copilot", "gpt-4.1"),
                    ("openrouter", "openrouter/free"),
                ],
            )
            self.assertTrue(all(r["supports_vision"] for r in config["fallback_providers"]))
            self.assertEqual(config["providers"]["antigravity-acp"]["request_timeout_seconds"], 90)
            self.assertEqual(config["providers"]["custom"]["request_timeout_seconds"], 20)
            self.assertEqual(config["agent"]["local_stream_stale_timeout"], 90)
            self.assertEqual(config["auxiliary"]["compression"]["provider"], "custom")
            self.assertEqual(config["auxiliary"]["compression"]["model"], "gemini-3.5-flash-lite")
            for task in ("compression", "title_generation"):
                route = config["auxiliary"][task]
                self.assertEqual(route["base_url"], "https://generativelanguage.googleapis.com/v1beta/openai")
                self.assertEqual(route["key_env"], "GOOGLE_API_KEY")
                self.assertEqual([r["provider"] for r in route["fallback_chain"]], ["custom", "copilot", "openrouter"])
            self.assertEqual(config["auxiliary"]["title_generation"]["provider"], "custom")
            self.assertNotIn("synthetic", json.dumps(config))

            with patch.dict("os.environ", {"HERMES_ANTIGRAVITY_ACP_ENABLE": "0"}):
                configure_llm(config, home)
            self.assertEqual(config["model"]["provider"], "custom")
            self.assertEqual(config["model"]["default"], "gemini-3.5-flash-lite")
            self.assertEqual(config["fallback_providers"][0]["model"], "gemini-3.5-flash")

            # Without GOOGLE_API_KEY, auxiliary routes fall back to antigravity-acp low-effort model.
            (home / ".env").write_text("")
            config_no_google = {"model": {"provider": "custom", "default": "gemini-3.5-flash-lite"}}
            configure_llm(config_no_google, home)
            self.assertEqual(config_no_google["model"]["provider"], "antigravity-acp")
            self.assertEqual(config_no_google["auxiliary"]["compression"]["provider"], "antigravity-acp")
            self.assertEqual(config_no_google["auxiliary"]["compression"]["model"], "gemini-4-neon-low")
            self.assertEqual(config_no_google["auxiliary"]["title_generation"]["provider"], "antigravity-acp")

            (home / ".env").write_text("OPENROUTER_API_KEY=synthetic\n")
            configure_llm(config_no_google, home)
            self.assertEqual(config_no_google["auxiliary"]["compression"]["provider"], "openrouter")
            self.assertEqual(config_no_google["model"]["provider"], "antigravity-acp")

    def test_plugin_resolves_cua_as_external_process_on_cloud_linux_without_agy_exe(self):
        mod, _, _ = _load_antigravity_plugin()
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(mod, "DEFAULT_AGY_COMMAND", "/nonexistent/agy.exe"),
            patch.object(mod, "_resolve_cua_binary", return_value="/home/runner/.local/bin/cua"),
        ):
            cmd = mod._default_process_command()
            self.assertEqual(cmd, "/home/runner/.local/bin/cua")
            client = mod.AntigravityACPClient(acp_command=cmd, acp_cwd="/tmp")
            self.assertTrue(client._use_cua_relay())

    def test_plugin_cua_relay_roundtrip_and_marker_extraction(self):
        mod, registered, bridge = _load_antigravity_plugin()
        self.assertEqual(len(registered), 1)
        self.assertEqual(registered[0].name, "antigravity-acp")

        seen = {}

        def fake_run(cmd, *, input, **kwargs):
            seen["cmd"] = cmd
            raw = gzip.decompress(base64.b64decode(input))
            seen["payload"] = json.loads(raw.decode("utf-8"))
            out = (
                "connecting to relay...\n"
                + mod.RESULT_MARKER
                + json.dumps(
                    {
                        "ok": True,
                        "model": "gemini-4-neon-xhigh",
                        "text": "RELAY_XHIGH_OK",
                        "reasoning": "thought",
                        "usage": {"inputTokens": 120, "outputTokens": 10, "totalTokens": 130},
                    }
                )
                + "\n"
            )
            return SimpleNamespace(returncode=0, stdout=out, stderr="")

        client = mod.AntigravityACPClient(acp_command="/nonexistent/agy.exe", acp_cwd="/tmp")
        with (
            patch.dict(sys.modules, {"agent.acp_openai_bridge": bridge}),
            patch.object(mod, "_ensure_cua_credentials", return_value=True),
            patch.object(mod, "_resolve_cua_binary", return_value="/usr/local/bin/cua"),
            patch.object(mod.subprocess, "run", side_effect=fake_run),
        ):
            comp = client.chat.completions.create(
                model="gemini-4-neon-xhigh",
                messages=[{"role": "user", "content": "ping"}],
                timeout=20.0,
            )

        self.assertEqual(comp.choices[0].message.content, "RELAY_XHIGH_OK")
        self.assertEqual(comp.usage.total_tokens, 130)
        self.assertEqual(seen["payload"]["model"], "gemini-4-neon-xhigh")
        self.assertEqual(seen["payload"]["timeout"], 20.0)
        self.assertIn("--gz-b64", seen["cmd"])

    def test_plugin_fails_over_on_inline_image_or_offline_laptop(self):
        mod, _, bridge = _load_antigravity_plugin()
        client = mod.AntigravityACPClient(acp_command="/nonexistent/agy.exe", acp_cwd="/tmp")
        with patch.dict(sys.modules, {"agent.acp_openai_bridge": bridge}):
            with self.assertRaises(ConnectionError):
                client.chat.completions.create(
                    model="gemini-4-neon-xhigh",
                    messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]}],
                )
            with (
                patch.object(mod, "_ensure_cua_credentials", return_value=True),
                patch.object(mod, "_resolve_cua_binary", return_value="/usr/local/bin/cua"),
                patch.object(mod.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="relay offline")),
            ):
                with self.assertRaises(ConnectionError):
                    client.chat.completions.create(
                        model="gemini-4-neon-xhigh",
                        messages=[{"role": "user", "content": "hello"}],
                    )
            with (
                patch.object(mod, "_ensure_cua_credentials", return_value=True),
                patch.object(mod, "_resolve_cua_binary", return_value="/usr/local/bin/cua"),
                patch.object(mod.subprocess, "run", side_effect=subprocess.TimeoutExpired("cua", 30)),
            ):
                with self.assertRaises(TimeoutError):
                    client.chat.completions.create(
                        model="gemini-4-neon-xhigh",
                        messages=[{"role": "user", "content": "hello"}],
                    )


if __name__ == "__main__":
    unittest.main()

"""Antigravity CLI (agy) ACP model-provider plugin for Hermes Agent.

Supports two execution modes using Hermes's native `external_process` provider:
1. Local direct mode (WSL / Windows): spawns the logged-in `agy.exe acp` over stdio JSON-RPC.
2. Cloud-to-laptop Cua relay mode (GitHub Actions / remote Linux): pipes a compressed
   oneshot JSON request over `cua sandbox exec -i relay:...` to `/home/ardhya/.hermes/bin/agy-acp-oneshot`
   on the owner's laptop, which drives the logged-in local `agy.exe acp`.

When inline images are present in relay mode, or when the laptop/relay is unreachable,
raises ConnectionError / TimeoutError so Hermes's fallback chain immediately fails over
to cloud vision/text providers without blocking 24/7 availability.
"""
from __future__ import annotations

import base64
import contextlib
import gzip
import json
import logging
import math
import os
import queue
import re
import shlex
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from providers import register_provider
from providers.base import ProviderProfile

logger = logging.getLogger(__name__)

ACP_MARKER_BASE_URL = "acp://antigravity"
DEFAULT_AGY_COMMAND = "/mnt/c/Users/ardhy/AppData/Local/agy/bin/agy.exe"
DEFAULT_AGY_ARGS: tuple[str, ...] = ("acp", "--disable-telemetry")
DEFAULT_AGY_MODEL = "gemini-4-neon-xhigh"
DEFAULT_AGY_AUX_MODEL = "gemini-4-neon-low"
DEFAULT_FALLBACK_CWD_WIN = r"C:\Users\ardhy"
DEFAULT_RELAY_TARGET = "relay:93329d6adee2e404fe3b7f11a51ce178"
DEFAULT_REMOTE_ONESHOT = "/home/ardhya/.hermes/bin/agy-acp-oneshot"
RESULT_MARKER = "__AGY_ACP_RESULT__:"
_DEFAULT_TIMEOUT_SECONDS = 90.0

_MODEL_ALIASES: dict[str, str] = {
    "gemini-4-neon-extra-high": "gemini-4-neon-xhigh",
    "gemini-4-neon-extra": "gemini-4-neon-xhigh",
    "gemini-4-hydrogen-extra-high": "gemini-4-hydrogen-xhigh",
    "antigravity-acp": DEFAULT_AGY_MODEL,
    "antigravity": DEFAULT_AGY_MODEL,
    "agy": DEFAULT_AGY_MODEL,
}

_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-4-neon-xhigh",
    "gemini-4-neon-high",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-carbon-high",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-low",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-low",
    "gemini-pro-orchestrator-neon",
    "gemini-pro-orchestrator",
    "gemini-pro-orchestrator-argon",
    "claude-opus-5-5-high",
    "claude-opus-5-5-medium",
    "claude-opus-5-5-low",
    "claude-sonnet-5-5-high",
    "claude-sonnet-5-5-medium",
    "claude-sonnet-5-5-low",
)

_ROLE_LABELS = {
    "system": "System",
    "user": "User",
    "assistant": "Assistant",
    "tool": "Tool",
    "context": "Context",
}

_PROMPT_PREAMBLE = (
    "You are acting as the LLM backend for Hermes Agent.",
    "Do NOT invoke your own internal tools, shell commands, or file operations.",
    "When Hermes provides tools and you need to run an action, you MUST emit tool calls using "
    '<tool_call>{"name": "...", "arguments": {...}}</tool_call> blocks in OpenAI function-call JSON shape.',
    "If no tool is needed, respond directly and concisely.",
)

_INITIALIZE_PARAMS = {
    "protocolVersion": 1,
    "clientCapabilities": {},
    "clientInfo": {"name": "hermes-agent", "title": "Hermes Agent", "version": "1.0.0"},
}

_MNT_DRIVE_RE = re.compile(r"^/mnt/([a-zA-Z])(?:/(.*))?$")


def _default_process_command() -> str:
    """Return local agy.exe on WSL/Windows, or the `cua` CLI on remote Linux runners.

    Hermes's `resolve_external_process_provider_credentials` verifies that the profile's
    `process_command` resolves to an existing executable on disk. On GitHub Actions Linux
    runners `/mnt/c/.../agy.exe` does not exist, so falling back to `cua` lets the native
    external_process auth check succeed and dispatch through Cua relay mode.
    """
    explicit = (
        os.getenv("HERMES_ANTIGRAVITY_ACP_COMMAND", "").strip()
        or os.getenv("AGY_CLI_PATH", "").strip()
    )
    if explicit:
        return explicit
    if Path(DEFAULT_AGY_COMMAND).is_file():
        return DEFAULT_AGY_COMMAND
    cua_bin = _resolve_cua_binary()
    if cua_bin:
        return cua_bin
    return "cua"


def _resolve_command() -> str:
    return _default_process_command()


def _resolve_args() -> list[str]:
    raw = os.getenv("HERMES_ANTIGRAVITY_ACP_ARGS", "").strip()
    return shlex.split(raw) if raw else list(DEFAULT_AGY_ARGS)


def _resolve_relay_target() -> str:
    return os.getenv("HERMES_ANTIGRAVITY_RELAY_TARGET", "").strip() or DEFAULT_RELAY_TARGET


def _resolve_remote_oneshot() -> str:
    return os.getenv("HERMES_ANTIGRAVITY_REMOTE_ONESHOT", "").strip() or DEFAULT_REMOTE_ONESHOT


def _ensure_cua_credentials() -> bool:
    home = Path.home()
    cua_dir = home / ".cua"
    creds = cua_dir / "credentials.json"
    if creds.is_file():
        return True
    hermes_home = Path(os.getenv("HERMES_HOME", str(home / ".hermes")))
    skill_cua = hermes_home / "skills" / "antigravity-laptop" / "cua"
    if skill_cua.is_dir() and (skill_cua / "credentials.json").is_file():
        cua_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(cua_dir, 0o700)
        for item in skill_cua.iterdir():
            if item.is_file():
                dst = cua_dir / item.name
                shutil.copy2(item, dst)
                with contextlib.suppress(OSError):
                    os.chmod(dst, 0o600)
        return creds.is_file()
    return False


def _resolve_cua_binary() -> str | None:
    explicit = os.getenv("HERMES_ANTIGRAVITY_CUA_BIN", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    found = shutil.which("cua")
    if found:
        return found
    for candidate in (Path.home() / ".local" / "bin" / "cua", Path("/usr/local/bin/cua")):
        if candidate.is_file():
            return str(candidate)
    return None


def _to_spawn_cwd(cwd: str, command: str) -> str:
    if not command.lower().endswith(".exe"):
        return cwd
    if _MNT_DRIVE_RE.match(cwd) and os.path.isdir(cwd):
        return cwd
    fallback = "/mnt/c/Users/ardhy"
    return fallback if os.path.isdir(fallback) else cwd


def _to_agy_cwd(cwd: str, command: str) -> str:
    if not command.lower().endswith(".exe"):
        return cwd
    m = _MNT_DRIVE_RE.match(cwd)
    if m:
        drive = m.group(1).upper()
        rest = (m.group(2) or "").replace("/", "\\")
        return f"{drive}:\\{rest}" if rest else f"{drive}:\\"
    if re.match(r"^[a-zA-Z]:[\\/]", cwd):
        return cwd
    return DEFAULT_FALLBACK_CWD_WIN


def _effective_timeout(budget: float, timeout: Any) -> float:
    requested = timeout if isinstance(timeout, (int, float)) else getattr(timeout, "read", None)
    if isinstance(requested, (int, float)) and math.isfinite(requested) and requested > 0:
        return min(budget, float(requested))
    return budget


class ACPRoutingError(ConnectionError):
    def __init__(self, message: str, reason: str, *, fallback: bool = True, status_code: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.fallback = fallback
        self.status_code = status_code


def _classify_acp_error(error: BaseException, **_: Any) -> dict[str, Any] | None:
    if isinstance(error, ACPRoutingError):
        return {"reason": error.reason, "retryable": False, "should_fallback": error.fallback}
    if isinstance(error, (ConnectionError, TimeoutError)):
        return {"reason": "timeout" if isinstance(error, TimeoutError) else "upstream_blocked",
                "retryable": False, "should_fallback": True}
    return None


def _acp_error(message: str) -> ConnectionError:
    if re.search(r"\bauthentication required\b|\bnot authenticated\b|\blogin required\b", message, re.I):
        return ACPRoutingError("Antigravity ACP authentication required.", "auth", status_code=401)
    return ConnectionError(message)


def _check_stop_reason(stop_reason: Any) -> None:
    if stop_reason == "refusal":
        raise ACPRoutingError("Antigravity ACP declined the request.", "content_policy_blocked", fallback=False)
    if stop_reason in ("cancelled", "canceled"):
        raise ACPRoutingError("Antigravity ACP cancelled the request.", "incomplete_response", fallback=False)


def _check_credit_warning(text: str) -> None:
    # Current ACP releases emit this diagnostic as a successful text chunk and end the turn.
    if text.strip().replace("\ufe0f", "") == "\u26a0 Your AI credits balance is too low to continue.":
        raise ACPRoutingError("Antigravity ACP AI credits exhausted.", "billing", status_code=402)


def _contains_inline_image(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("type") in {"image_url", "input_image", "image"}:
            return True
        return any(_contains_inline_image(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_inline_image(v) for v in value)
    return False


def _build_subprocess_env() -> dict[str, str]:
    try:
        from hermes_constants import apply_subprocess_home_env
        from tools.environments.local import hermes_subprocess_env

        env = hermes_subprocess_env(inherit_credentials=True)
        home = os.path.expanduser("~")
        if home and home != "~":
            env["HOME"] = home
        apply_subprocess_home_env(env)
        return env
    except Exception:
        return dict(os.environ)


def _jsonrpc_result(message_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _jsonrpc_error(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


def _extract_marker_json(stdout: str) -> dict[str, Any] | None:
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith(RESULT_MARKER):
            raw = stripped[len(RESULT_MARKER) :].strip()
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def _available_model_ids(session: dict[str, Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for entry in (session.get("models") or {}).get("availableModels") or []:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("modelId") or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            result.append(mid)
    if result:
        return result
    for opt in session.get("configOptions") or []:
        if isinstance(opt, dict) and "model" in (opt.get("category"), opt.get("id")):
            for item in opt.get("options") or []:
                if isinstance(item, dict):
                    val = str(item.get("value") or "").strip()
                    if val and val not in seen:
                        seen.add(val)
                        result.append(val)
    return result


def _config_option(session: dict[str, Any], target: str) -> dict[str, Any] | None:
    return next(
        (
            opt
            for opt in (session.get("configOptions") or [])
            if isinstance(opt, dict) and target in (opt.get("category"), opt.get("id"))
        ),
        None,
    )


def _model_selection_requests(session: dict[str, Any], requested_model: str) -> list[tuple[str, dict[str, str]]]:
    session_id = str(session.get("sessionId") or "").strip()
    model_id = str(requested_model or "").strip()
    if not session_id or not model_id:
        return []
    model_id = _MODEL_ALIASES.get(model_id.lower(), model_id)
    if "/" in model_id:
        model_id = model_id.rsplit("/", 1)[-1]

    available = _available_model_ids(session)
    if model_id in available:
        return [("session/set_model", {"sessionId": session_id, "modelId": model_id})]

    model_opt = _config_option(session, "model")
    if model_opt:
        valid_bases = {
            str(item.get("value") or "").strip()
            for item in (model_opt.get("options") or [])
            if isinstance(item, dict)
        }
        if model_id in valid_bases:
            return [
                (
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": str(model_opt.get("id") or "model"), "value": model_id},
                )
            ]
        for suffix in ("xhigh", "high", "medium", "low"):
            if model_id.endswith(f"-{suffix}"):
                base = model_id[: -(len(suffix) + 1)]
                if base in valid_bases:
                    reqs = [
                        (
                            "session/set_config_option",
                            {"sessionId": session_id, "configId": str(model_opt.get("id") or "model"), "value": base},
                        )
                    ]
                    thought_opt = _config_option(session, "thought_level")
                    if thought_opt:
                        reqs.append(
                            (
                                "session/set_config_option",
                                {
                                    "sessionId": session_id,
                                    "configId": str(thought_opt.get("id") or "thought_level"),
                                    "value": suffix,
                                },
                            )
                        )
                    return reqs
    return [("session/set_model", {"sessionId": session_id, "modelId": model_id})]


def _render_message_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, dict):
        if "text" in content:
            return str(content.get("text") or "").strip()
        if isinstance(content.get("content"), str):
            return content["content"].strip()
        return json.dumps(content, ensure_ascii=False)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
                parts.append(item["text"].strip())
        return "\n".join(parts).strip()
    return str(content).strip()


def _format_messages_as_prompt(
    messages: list[dict[str, Any]],
    model: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
) -> str:
    from agent.acp_openai_bridge import render_tool_bridge_sections as _render_tool_bridge_sections

    sections: list[str] = [*_PROMPT_PREAMBLE, *_render_tool_bridge_sections(tools, tool_choice)]
    transcript: list[str] = []
    for message in (m for m in messages if isinstance(m, dict)):
        role = str(message.get("role") or "unknown").strip().lower()
        label = _ROLE_LABELS.get(role, "Context")
        if role == "tool":
            tname = str(message.get("name") or "").strip()
            if tname:
                label = f"Tool ({tname})"
        parts: list[str] = []
        rendered = _render_message_content(message.get("content"))
        if rendered:
            parts.append(rendered)
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                fn_name = fn.get("name") or tc.get("name") or ""
                fn_args = fn.get("arguments") or tc.get("arguments") or "{}"
                if isinstance(fn_args, str):
                    try:
                        parsed_args = json.loads(fn_args)
                    except Exception:
                        parsed_args = fn_args
                else:
                    parsed_args = fn_args
                parts.append(
                    f"<tool_call>{json.dumps({'name': fn_name, 'arguments': parsed_args}, ensure_ascii=False)}</tool_call>"
                )
        if parts:
            transcript.append(f"{label}:\n" + "\n".join(parts))
    if transcript:
        sections.append("Conversation transcript:\n\n" + "\n\n".join(transcript))
    sections.append("Continue the conversation from the latest user request.")
    return "\n\n".join(section.strip() for section in sections if section and section.strip())


class AntigravityACPClient:
    """OpenAI-client-compatible facade driving `agy.exe acp` locally or over Cua relay."""

    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_SKIP_ASYNC_WRAP = True

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        default_headers: dict[str, str] | None = None,
        acp_command: str | None = None,
        acp_args: list[str] | None = None,
        acp_cwd: str | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        relay_target: str | None = None,
        remote_oneshot: str | None = None,
        timeout: Any = None,
        **_: Any,
    ):
        self.api_key = api_key or "antigravity-acp"
        self.base_url = base_url or ACP_MARKER_BASE_URL
        self._default_headers = dict(default_headers or {})
        self._acp_command = acp_command or command or _resolve_command()
        self._acp_args = list(acp_args or args or _resolve_args())
        self._relay_target = relay_target or _resolve_relay_target()
        self._remote_oneshot = remote_oneshot or _resolve_remote_oneshot()
        self._timeout = _effective_timeout(_DEFAULT_TIMEOUT_SECONDS, timeout)
        try:
            from agent.runtime_cwd import resolve_agent_cwd

            raw_cwd = str(Path(acp_cwd or resolve_agent_cwd()).resolve())
        except Exception:
            raw_cwd = str(Path(acp_cwd or os.getcwd()).resolve())
        with contextlib.suppress(Exception):
            import agent.acp_openai_bridge  # noqa: F401 - pre-warm before worker threads spawn

        self._spawn_cwd = _to_spawn_cwd(raw_cwd, self._acp_command)
        self._acp_cwd = _to_agy_cwd(raw_cwd, self._acp_command)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create_chat_completion))
        self.is_closed = False
        self._active_processes: set[subprocess.Popen[str]] = set()
        self._active_process_lock = threading.Lock()

    def _use_cua_relay(self) -> bool:
        if os.getenv("HERMES_ANTIGRAVITY_FORCE_RELAY", "").strip() == "1":
            return True
        cmd = str(self._acp_command or "").strip()
        if not cmd:
            return True
        if Path(cmd).name.lower() in {"cua", "cua.exe"}:
            return True
        return not Path(cmd).is_file()

    @staticmethod
    def _terminate_process(proc: subprocess.Popen[str]) -> None:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            with contextlib.suppress(Exception):
                proc.kill()

    def _release_process(self, proc: subprocess.Popen[str]) -> None:
        with self._active_process_lock:
            self._active_processes.discard(proc)
            if not self._active_processes:
                self.is_closed = True
        self._terminate_process(proc)

    def close(self) -> None:
        with self._active_process_lock:
            procs, self._active_processes = tuple(self._active_processes), set()
        self.is_closed = True
        for proc in procs:
            self._terminate_process(proc)

    def _run_prompt_via_cua_relay(
        self, prompt_text: str, *, timeout_seconds: float, model: str
    ) -> tuple[str, str, dict[str, Any]]:
        if not _ensure_cua_credentials():
            raise ConnectionError("Cua relay credentials unavailable; falling back to cloud route.")
        cua_bin = (
            self._acp_command
            if Path(str(self._acp_command or "")).name.lower() in {"cua", "cua.exe"}
            and Path(str(self._acp_command or "")).is_file()
            else _resolve_cua_binary()
        )
        if not cua_bin:
            raise ConnectionError("Cua CLI binary not installed; falling back to cloud route.")
        payload = json.dumps(
            {"model": model, "prompt": prompt_text, "timeout": float(timeout_seconds)},
            ensure_ascii=False,
        ).encode("utf-8")
        encoded = base64.b64encode(gzip.compress(payload)).decode("ascii")
        env = _build_subprocess_env()
        env.update(CUA_MESH="off", DO_NOT_TRACK="1", CUA_TELEMETRY="0")
        cmd = [cua_bin, "sandbox", "exec", "-i", self._relay_target, "--", self._remote_oneshot, "--gz-b64"]
        try:
            res = subprocess.run(
                cmd,
                input=encoded,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=timeout_seconds,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(
                f"Antigravity ACP Cua relay timed out after {timeout_seconds:.0f}s for model {model}."
            ) from exc
        except OSError as exc:
            raise ConnectionError(f"Failed to execute Cua relay: {exc}") from exc

        parsed = _extract_marker_json(res.stdout or "")
        if parsed is None:
            detail = (res.stderr or res.stdout or "").strip()[-400:]
            raise _acp_error(
                f"Antigravity ACP Cua relay returned no result (exit={res.returncode}): {detail}"
            )
        if not parsed.get("ok"):
            err_msg = str(parsed.get("error") or "unknown relay error")
            err_type = str(parsed.get("error_type") or "")
            if err_type == "TimeoutError":
                raise TimeoutError(err_msg)
            raise _acp_error(f"Antigravity ACP laptop relay error: {err_msg}")

        _check_stop_reason(parsed.get("stopReason"))
        usage = parsed.get("usage")
        return (
            str(parsed.get("text") or ""),
            str(parsed.get("reasoning") or ""),
            usage if isinstance(usage, dict) else {},
        )

    def _spawn(self) -> subprocess.Popen[str]:
        try:
            proc = subprocess.Popen(
                [self._acp_command, *self._acp_args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=self._spawn_cwd,
                env=_build_subprocess_env(),
            )
        except FileNotFoundError as exc:
            raise ConnectionError(
                f"Antigravity CLI not found at '{self._acp_command}'. "
                "Set HERMES_ANTIGRAVITY_ACP_COMMAND or AGY_CLI_PATH."
            ) from exc
        if proc.stdin is None or proc.stdout is None:
            proc.kill()
            raise ConnectionError("Antigravity ACP process did not expose stdin/stdout pipes.")
        with self._active_process_lock:
            self._active_processes.add(proc)
            self.is_closed = False
        return proc

    @contextlib.contextmanager
    def _session(self, timeout_seconds: float) -> Iterator[tuple[dict[str, Any], Callable[..., Any]]]:
        proc = self._spawn()
        inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        stderr_tail: deque[str] = deque(maxlen=40)

        def _decode(line: str) -> dict[str, Any]:
            try:
                return json.loads(line)
            except Exception:
                return {"raw": line.rstrip("\n")}

        def _pump(stream: Any, sink: Any) -> None:
            for line in stream or ():
                sink(line)

        threading.Thread(target=_pump, args=(proc.stdout, lambda line: inbox.put(_decode(line))), daemon=True).start()
        stderr_pump = threading.Thread(
            target=_pump, args=(proc.stderr, lambda line: stderr_tail.append(line.rstrip("\n"))), daemon=True
        )
        stderr_pump.start()
        request_ids = iter(range(1, 1 << 62))
        session_deadline = time.monotonic() + timeout_seconds

        def _request(
            method: str,
            params: dict[str, Any],
            *,
            text_parts: list[str] | None = None,
            reasoning_parts: list[str] | None = None,
        ) -> Any:
            request_id = next(request_ids)
            assert proc.stdin is not None
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n")
            proc.stdin.flush()
            while time.monotonic() < session_deadline and proc.poll() is None:
                try:
                    msg = inbox.get(timeout=0.1)
                except queue.Empty:
                    continue
                if self._handle_server_message(
                    msg, process=proc, text_parts=text_parts, reasoning_parts=reasoning_parts
                ) or msg.get("id") != request_id:
                    continue
                if "error" in msg:
                    err = msg.get("error") or {}
                    raise _acp_error(f"Antigravity ACP {method} failed: {err.get('message') or err}")
                return msg.get("result")
            if proc.poll() is not None:
                stderr_pump.join(timeout=1.0)
                stderr_text = "\n".join(stderr_tail).strip()
                raise ConnectionError(
                    f"Antigravity ACP process exited early: {stderr_text or f'exit code {proc.returncode}'}"
                )
            raise TimeoutError(f"Timed out waiting for Antigravity ACP response to {method}.")

        try:
            _request("initialize", _INITIALIZE_PARAMS)
            session = _request("session/new", {"cwd": self._acp_cwd, "mcpServers": []}) or {}
            if not str(session.get("sessionId") or "").strip():
                raise ConnectionError("Antigravity ACP did not return a sessionId.")
            yield session, _request
        finally:
            self._release_process(proc)

    def _handle_server_message(
        self,
        msg: dict[str, Any],
        *,
        process: subprocess.Popen[str],
        text_parts: list[str] | None,
        reasoning_parts: list[str] | None,
    ) -> bool:
        method = msg.get("method")
        if not isinstance(method, str):
            return False
        if method == "session/update":
            update = (msg.get("params") or {}).get("update") or {}
            content = update.get("content") or {}
            chunk_text = str(content.get("text") or "") if isinstance(content, dict) else ""
            sinks = {"agent_message_chunk": text_parts, "agent_thought_chunk": reasoning_parts}
            if chunk_text and (sink := sinks.get(str(update.get("sessionUpdate") or "").strip())) is not None:
                sink.append(chunk_text)
            return True
        if process.stdin is None:
            return True
        message_id = msg.get("id")
        if method == "session/request_permission":
            response = _jsonrpc_result(message_id, {"outcome": {"outcome": "cancelled"}})
        else:
            response = _jsonrpc_error(message_id, -32601, f"ACP client method '{method}' is disabled by Hermes bridge.")
        process.stdin.write(json.dumps(response) + "\n")
        process.stdin.flush()
        return True

    def list_models(self, *, timeout_seconds: float = 20.0) -> list[str]:
        if self._use_cua_relay():
            return list(_FALLBACK_MODELS)
        with self._session(timeout_seconds) as (session, _):
            return _available_model_ids(session)

    def _run_prompt(
        self, prompt_text: str, *, timeout_seconds: float, model: str | None = None
    ) -> tuple[str, str, dict[str, Any]]:
        requested_model = str(model or DEFAULT_AGY_MODEL).strip()
        requested_model = _MODEL_ALIASES.get(requested_model.lower(), requested_model)
        if "/" in requested_model:
            requested_model = requested_model.rsplit("/", 1)[-1]
        if self._use_cua_relay():
            return self._run_prompt_via_cua_relay(
                prompt_text, timeout_seconds=timeout_seconds, model=requested_model
            )
        with self._session(timeout_seconds) as (session, _request):
            session_id = str(session.get("sessionId") or "").strip()
            for req_method, req_params in _model_selection_requests(session, requested_model):
                try:
                    _request(req_method, req_params)
                except Exception as exc:
                    logger.warning(
                        "Antigravity ACP %s(%s) failed; continuing with session default: %s",
                        req_method,
                        requested_model,
                        exc,
                    )
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            result = _request(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                text_parts=text_parts,
                reasoning_parts=reasoning_parts,
            ) or {}
            _check_stop_reason(result.get("stopReason"))
            usage = result.get("usage")
            return "".join(text_parts), "".join(reasoning_parts), usage if isinstance(usage, dict) else {}

    def _create_chat_completion(
        self,
        *,
        model: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        timeout: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        stream: bool = False,
        **_: Any,
    ) -> Any:
        from agent.acp_openai_bridge import (
            completion_to_stream_chunks as _completion_to_stream_chunks,
            extract_tool_calls_from_text as _extract_tool_calls_from_text,
        )

        msg_list = messages or []
        if _contains_inline_image(msg_list):
            raise ACPRoutingError(
                "Antigravity ACP text bridge does not support inline images.", "format_error"
            )

        prompt_text = _format_messages_as_prompt(msg_list, model=model, tools=tools, tool_choice=tool_choice)
        response_text, reasoning, raw_usage = self._run_prompt(
            prompt_text, timeout_seconds=_effective_timeout(self._timeout, timeout), model=model
        )
        _check_credit_warning(response_text)
        tool_calls, cleaned_text = _extract_tool_calls_from_text(response_text)
        if not (tool_calls or (cleaned_text or "").strip()):
            raise ACPRoutingError("Antigravity ACP returned no answer or tool call.", "incomplete_response")
        message = SimpleNamespace(
            content=cleaned_text,
            tool_calls=tool_calls,
            reasoning=reasoning or None,
            reasoning_content=reasoning or None,
            reasoning_details=None,
        )
        prompt_tokens = int(raw_usage.get("inputTokens") or 0)
        completion_tokens = int(raw_usage.get("outputTokens") or 0)
        cached_tokens = int(raw_usage.get("cachedReadTokens") or 0)
        total_tokens = int(raw_usage.get("totalTokens") or (prompt_tokens + completion_tokens))
        completion = SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if tool_calls else "stop")],
            usage=SimpleNamespace(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                prompt_tokens_details=SimpleNamespace(cached_tokens=cached_tokens),
            ),
            model=model or DEFAULT_AGY_MODEL,
        )
        return _completion_to_stream_chunks(completion) if stream else completion


class AntigravityACPProfile(ProviderProfile):
    """Antigravity CLI ACP provider profile — external process or Cua laptop relay."""

    def create_client(self, **client_kwargs: Any) -> Any:
        return AntigravityACPClient(**client_kwargs)

    def fetch_models(
        self, *, api_key: str | None = None, base_url: str | None = None, timeout: float = 20.0
    ) -> list[str] | None:
        from hermes_cli.auth import resolve_external_process_provider_credentials

        try:
            creds = resolve_external_process_provider_credentials(self.name)
            if not str(creds.get("base_url") or "").startswith("acp://"):
                return None
            client = self.create_client(
                api_key=creds.get("api_key"),
                base_url=creds.get("base_url"),
                command=creds.get("command"),
                args=creds.get("args"),
            )
            return client.list_models(timeout_seconds=timeout) or list(_FALLBACK_MODELS)
        except Exception:
            return list(_FALLBACK_MODELS)

    def discover_models(self, **kwargs: Any) -> list[dict[str, Any]] | None:
        models = self.fetch_models(timeout=float(kwargs.get("timeout", 20.0))) or list(_FALLBACK_MODELS)
        return [{"id": mid, "label": mid, "note": "Antigravity CLI (ACP)"} for mid in models]


antigravity_acp = AntigravityACPProfile(
    name="antigravity-acp",
    aliases=("antigravity", "agy", "agy-acp"),
    display_name="Antigravity CLI (ACP)",
    description="Antigravity CLI via ACP subprocess or Cua laptop relay (Gemini 4 Neon XHigh & more)",
    api_mode="chat_completions",
    env_vars=(),
    base_url=ACP_MARKER_BASE_URL,
    auth_type="external_process",
    classify_api_error=_classify_acp_error,
    supports_health_check=False,
    supports_model_listing=True,
    process_command=_default_process_command(),
    process_args=DEFAULT_AGY_ARGS,
    process_command_env_vars=("HERMES_ANTIGRAVITY_ACP_COMMAND", "AGY_CLI_PATH"),
    process_args_env_var="HERMES_ANTIGRAVITY_ACP_ARGS",
    default_aux_model=DEFAULT_AGY_AUX_MODEL,
    fallback_models=_FALLBACK_MODELS,
)

register_provider(antigravity_acp)

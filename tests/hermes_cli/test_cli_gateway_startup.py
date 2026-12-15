"""Gateway-backed classic clients leave unused agent runtime imports to the owner."""
from types import SimpleNamespace

import pytest


@pytest.fixture
def startup(monkeypatch):
    from hermes_cli import cli_tui_runtime_mixin as runtime
    from hermes_cli import model_switch_providers as providers
    from agent import onboarding

    started = []
    warmed = []
    messages = []

    class Thread:
        def __init__(self, *, target, name, daemon):
            self.name = name

        def start(self):
            started.append(self.name)

    monkeypatch.setattr(runtime, "threading", SimpleNamespace(Thread=Thread))
    monkeypatch.setattr(providers, "prewarm_picker_cache_async", lambda: warmed.append("picker"))
    monkeypatch.setattr(onboarding, "is_seen", lambda *args: True)
    monkeypatch.setattr(runtime, "t", lambda key, **kwargs: key)
    monkeypatch.delenv("HERMES_DEFER_AGENT_STARTUP", raising=False)
    monkeypatch.setenv("HERMES_REDACT_SECRETS", "false")
    cli = SimpleNamespace(config={}, _console_print=messages.append, _session_db=None)
    return runtime, cli, started, warmed, messages


def test_gateway_client_does_not_prewarm_local_agent_runtime(startup):
    from hermes_cli.gateway_session_store import GatewaySessionStore

    runtime, cli, started, warmed, messages = startup
    cli._session_db = object.__new__(GatewaySessionStore)
    runtime.CLITuiRuntimeMixin._tui_startup_prewarm_and_warnings(cli, None)

    assert started == []
    assert warmed == ["picker"]
    assert any("cli.tui.redaction_disabled_title" in message for message in messages)


def test_local_client_keeps_runtime_and_picker_prewarm(startup):
    runtime, cli, started, warmed, messages = startup
    runtime.CLITuiRuntimeMixin._tui_startup_prewarm_and_warnings(cli, None)

    assert started == ["agent-runtime-prewarm"]
    assert warmed == ["picker"]
    assert any("cli.tui.redaction_disabled_title" in message for message in messages)


@pytest.mark.parametrize("servers", [None, [], [{"name": "owner-server", "transport": "http", "tools": 3,
                                        "connected": True, "disabled": False, "status": "connected"}]])
def test_banner_preserves_owner_snapshot_and_local_probe_fallback(monkeypatch, servers):
    from io import StringIO
    from rich.console import Console
    from hermes_cli import banner
    from hermes_cli.cli_info_mixin import CLIInfoMixin

    probes = []
    monkeypatch.setattr(banner, "_probe_mcp_status", lambda: probes.append("local") or [])
    monkeypatch.setattr(banner, "_mcp_configured", lambda: True)
    monkeypatch.setattr(banner, "_active_skin", lambda: None)
    monkeypatch.setattr(banner, "_skin_color", lambda key, fallback: fallback)
    monkeypatch.setattr(banner, "_codex_runtime_active", lambda: False)
    monkeypatch.setattr(banner, "_active_profile_name", lambda: "default")
    monkeypatch.setattr(banner, "get_update_result", lambda **kwargs: 0)
    monkeypatch.setattr(banner, "format_banner_version_label", lambda: "Hermes test")
    monkeypatch.setattr(banner, "get_latest_release_tag", lambda: None)
    output = StringIO()
    cli = SimpleNamespace(session_id="test-session")
    inventory = {"tools": [], "get_toolset_for_tool": lambda name: None,
                 "availability": {}, "skills_by_category": {}, "mcp_status": servers,
                 "cwd": "/workspace", "context_length": None}
    options = {"console": Console(file=output, force_terminal=False, width=100), "model": "test-model",
               "cwd": "/workspace", "enabled_toolsets": ["skills"], "session_id": cli.session_id,
               "context_length": None, "provider": "custom"}

    if servers is None:
        banner.build_welcome_banner(tools=[], get_toolset_for_tool=inventory["get_toolset_for_tool"],
                                    availability={}, skills_by_category={}, **options)
        assert probes == ["local"]
    else:
        CLIInfoMixin._show_gateway_banner(cli, banner.build_welcome_banner, inventory, options)
        assert probes == []
    if servers:
        assert "owner-server" in output.getvalue()
        assert "3 tool(s)" in output.getvalue()
    else:
        assert "MCP Servers" not in output.getvalue()

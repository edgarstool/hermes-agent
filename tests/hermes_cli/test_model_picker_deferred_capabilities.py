"""The classic picker resolves effort controls only for the chosen model.

Catalog reads, provider visibility, and refresh remain the inventory's job; the
provider/model rows do not consume the capability map for every catalog model.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hermes_cli.cli_model_switch_mixin import _picker_offers_reasoning, _show_model_picker


def test_picker_defers_capability_work_until_a_model_is_selected():
    rows = [{
        "slug": "example", "name": "Example", "api_url": "https://example.invalid/v1",
        "models": ["plain", "thinking"], "total_models": 2, "is_current": True,
    }]
    cli = SimpleNamespace(model="plain", provider="example", _open_model_picker=MagicMock())
    ctx = SimpleNamespace(user_providers={}, custom_providers=[])
    config = {"model_overrides": {"example": {"plain": {"reasoning": False}}}}
    builds = []
    decorated = []

    def build(_ctx, **kwargs):
        builds.append(kwargs)
        assert not kwargs.get("capabilities"), "opening names must not resolve every model"
        return {"providers": rows}

    def decorate(selected_rows, *, metadata_config=None):
        assert metadata_config is config
        assert len(selected_rows) == 1
        row = selected_rows[0]
        assert row["slug"] == "example"
        assert row["api_url"] == "https://example.invalid/v1"
        assert len(row["models"]) == 1
        model = row["models"][0]
        decorated.append(model)
        row["capabilities"] = {model: {"reasoning": model != "plain", "fast": False}}

    with patch("hermes_cli.inventory.build_models_payload", side_effect=build), \
         patch("hermes_cli.model_catalog.revalidate_if_stale"), \
         patch("hermes_cli.inventory._apply_capabilities", side_effect=decorate), \
         patch("hermes_cli.config.load_config_readonly", return_value=config):
        _show_model_picker(cli, ctx, force_refresh=False)
        cli._open_model_picker.assert_called_once()
        visible = cli._open_model_picker.call_args.args[0]
        assert visible is rows
        assert visible[0]["models"] == ["plain", "thinking"]
        assert decorated == []

        assert _picker_offers_reasoning(visible[0], "plain") is False
        assert decorated == ["plain"]
        assert _picker_offers_reasoning(visible[0], "plain") is False
        assert decorated == ["plain"], "the same selected model can reuse its resolved controls"
        assert _picker_offers_reasoning(visible[0], "thinking") is True
        assert decorated == ["plain", "thinking"]

    assert builds[0]["for_picker"] is True
    assert builds[0]["fast_custom_probe"] is False
    assert builds[0]["probe_current_custom_provider"] is True


def test_deferred_capability_failure_keeps_unknown_effort_controls():
    row = {"slug": "example", "models": ["unknown"], "_deferred_capabilities": True}
    with patch("hermes_cli.inventory._apply_capabilities", side_effect=RuntimeError("offline")), \
         patch("hermes_cli.config.load_config_readonly", return_value={}):
        assert _picker_offers_reasoning(row, "unknown") is True


def test_existing_capability_maps_keep_their_decision():
    row = {"slug": "example", "capabilities": {"plain": {"reasoning": False}}}
    with patch("hermes_cli.inventory._apply_capabilities") as decorate:
        assert _picker_offers_reasoning(row, "plain") is False
        assert _picker_offers_reasoning(row, "unknown") is True
    decorate.assert_not_called()


def test_explicit_refresh_keeps_live_catalog_discovery():
    cli = SimpleNamespace(model="model", provider="example", _open_model_picker=MagicMock())
    ctx = SimpleNamespace(user_providers={}, custom_providers=[])
    rows = [{"slug": "example", "models": ["old", "new"]}]
    with patch("hermes_cli.inventory.build_models_payload", return_value={"providers": rows}) as build, \
         patch("hermes_cli.model_catalog.revalidate_if_stale") as revalidate:
        _show_model_picker(cli, ctx, force_refresh=True)
    revalidate.assert_not_called()
    assert build.call_args.kwargs["probe_custom_providers"] is True
    assert build.call_args.kwargs["probe_current_custom_provider"] is False
    assert build.call_args.kwargs["fast_custom_probe"] is False
    assert build.call_args.kwargs.get("non_blocking_catalogs", False) is False
    assert cli._open_model_picker.call_args.args[0][0]["models"] == ["old", "new"]

"""Local caches that make ``model.options`` fast: one auth.json parse per assembly, and a
TTL/single-flight memo over the finished payload.

Measured on ctb1 before this: a cold ``model.options`` took 4.4-9.3 s over 24-29 providers and
820-1523 models, and ONE assembly opened and re-parsed the same ~1 KB ``auth.json`` 327 times
(~2 s of that stall) because every provider's credential probe read the store again. These tests pin
the two fixes and, just as importantly, the invalidation rules that keep live credential switching
working.
"""
from __future__ import annotations

import json
import threading

import pytest


@pytest.fixture
def profile_home(tmp_path, monkeypatch):
    """A Hermes home with an auth.json holding several providers + a credential pool."""
    home = tmp_path / "home"
    home.mkdir()
    providers = {
        slug: {"access_token": f"tok-{slug}", "refresh_token": f"ref-{slug}", "auth_type": "oauth"}
        for slug in ("nous", "openai-codex", "xai-oauth", "zai", "kimi-coding")
    }
    (home / "auth.json").write_text(json.dumps({
        "version": 1,
        "providers": providers,
        "credential_pool": {"openrouter": [{"id": "id-or", "access_token": "a", "refresh_token": "r"}]},
    }))
    (home / "config.yaml").write_text("model: {default: gpt-5.4, provider: openrouter}\n")
    (home / "skills").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("hermes_cli.config._LOAD_CONFIG_CACHE", {}, raising=False)
    from hermes_cli import inventory as inventory_module

    inventory_module.invalidate_models_payload_cache()
    yield home
    inventory_module.invalidate_models_payload_cache()


def _counting_auth_reads(monkeypatch):
    """Count real auth.json parses (not the scope's memo hits)."""
    from hermes_cli import auth as auth_mod

    reads: list[int] = [0]
    real = auth_mod._load_auth_store_uncached

    def counted(auth_file):
        reads[0] += 1
        return real(auth_file)

    monkeypatch.setattr(auth_mod, "_load_auth_store_uncached", counted)
    return reads


# ─── One parse per assembly ────────────────────────────────────────────────────


def test_one_model_options_assembly_parses_auth_json_a_few_times_not_hundreds(profile_home, monkeypatch):
    """The 327-read stall: nested credential probes must share one parse, not re-open the file each."""
    from hermes_cli.inventory import build_models_payload, load_picker_context

    reads = _counting_auth_reads(monkeypatch)
    # Count the *probe* calls too, so a future refactor that removes the probes cannot make this
    # assertion pass by doing less work than the real picker does.
    from hermes_cli import auth as auth_mod

    probes = [0]
    real_load = auth_mod._load_auth_store

    def counted_load(auth_file=None):
        probes[0] += 1
        return real_load(auth_file)

    monkeypatch.setattr(auth_mod, "_load_auth_store", counted_load)

    ctx = load_picker_context()
    build_models_payload(
        ctx, picker_hints=True, canonical_order=True, pricing=True, capabilities=True,
        featured=True, for_picker=True, non_blocking_catalogs=True, fast_custom_probe=False)

    assert probes[0] > 50, f"expected the picker's many credential probes, saw {probes[0]}"
    # Main-thread assembly must be ONE parse. Background stale-while-revalidate workers get their
    # own scope (one each); bound the total well under the old 327.
    assert reads[0] <= 8, f"auth.json parsed {reads[0]} times for one assembly (was 327)"


def test_auth_read_scope_isolates_callers_that_mutate_their_store(profile_home):
    """Each reader gets a private copy: ``load_pool`` rewrites provider sections as it seeds."""
    from hermes_cli.auth import _auth_store_read_scope, _load_auth_store

    with _auth_store_read_scope():
        first = _load_auth_store()
        first["providers"]["nous"]["access_token"] = "mutated-by-caller"
        first["providers"]["injected"] = {"access_token": "nope"}
        second = _load_auth_store()
        assert second["providers"]["nous"]["access_token"] == "tok-nous"
        assert "injected" not in second["providers"]


def test_auth_read_scope_sees_a_write_it_made_itself(profile_home):
    """A save inside the scope must be visible to the next read (no stale pre-write copy)."""
    from hermes_cli.auth import _auth_store_read_scope, _load_auth_store, _save_auth_store

    with _auth_store_read_scope():
        store = _load_auth_store()
        store["providers"]["zai"]["access_token"] = "rotated"
        _save_auth_store(store)
        assert _load_auth_store()["providers"]["zai"]["access_token"] == "rotated"


def test_auth_read_scope_notices_another_process_writing_auth_json(profile_home):
    """A concurrent CLI login must not be masked by the scope's parse."""
    from hermes_cli.auth import _auth_store_read_scope, _load_auth_store

    with _auth_store_read_scope():
        assert _load_auth_store()["providers"]["nous"]["access_token"] == "tok-nous"
        # Another process replaces the file (distinct size, so stat moves even on coarse FS).
        (profile_home / "auth.json").write_text(json.dumps({
            "version": 1,
            "providers": {"nous": {"access_token": "tok-nous-rotated-elsewhere", "auth_type": "oauth"}},
        }))
        assert _load_auth_store()["providers"]["nous"]["access_token"] == "tok-nous-rotated-elsewhere"


def test_auth_read_scope_is_per_thread(profile_home):
    """A gateway serves several profiles on different threads: never share a parse across them."""
    from hermes_cli.auth import _auth_store_read_scope, _load_auth_store

    seen: list[str] = []

    def other_thread():
        seen.append(_load_auth_store()["providers"]["nous"]["access_token"])

    with _auth_store_read_scope():
        _load_auth_store()
        (profile_home / "auth.json").write_text(json.dumps({
            "version": 1, "providers": {"nous": {"access_token": "written-inside-scope"}},
        }))
        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join()
    assert seen == ["written-inside-scope"], "a sibling thread must read the file, not this thread's parse"


# ─── Payload memo ──────────────────────────────────────────────────────────────


def _payload_kwargs():
    return dict(picker_hints=True, canonical_order=True, pricing=True, capabilities=True,
                featured=True, for_picker=True, non_blocking_catalogs=True, fast_custom_probe=False)


def test_repeated_open_reuses_the_memoized_payload(profile_home, monkeypatch):
    """The warm 0.9-2.7 s stall: an unchanged picker re-open must not re-run the provider sweep."""
    from hermes_cli import inventory as inventory_module
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    builds = [0]
    real_decorate = inventory_module._decorate_model_rows

    def counted_decorate(*args, **kwargs):
        builds[0] += 1
        return real_decorate(*args, **kwargs)

    monkeypatch.setattr(inventory_module, "_decorate_model_rows", counted_decorate)

    first = build_models_payload(ctx, **_payload_kwargs())
    second = build_models_payload(ctx, **_payload_kwargs())

    assert builds[0] == 1, "a second identical open re-assembled the payload instead of reusing it"
    assert second == first


def test_memoized_payload_is_deep_copied_both_ways(profile_home):
    """Callers mutate rows (TUI overlays, tests); one caller's edit must not leak into the next."""
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    first = build_models_payload(ctx, **_payload_kwargs())
    first["providers"][0]["models"].append("injected-by-caller")
    first["providers"][0]["name"] = "hijacked"
    second = build_models_payload(ctx, **_payload_kwargs())
    assert "injected-by-caller" not in second["providers"][0]["models"]
    assert second["providers"][0]["name"] != "hijacked"


def test_auth_json_change_invalidates_the_memo(profile_home):
    """Logging in / out must change the next payload, exactly as before the cache."""
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    before = build_models_payload(ctx, **_payload_kwargs())
    assert not any(row["slug"] == "minimax-oauth" for row in before["providers"])

    store = json.loads((profile_home / "auth.json").read_text())
    store["providers"]["minimax-oauth"] = {
        "access_token": "fresh", "refresh_token": "fresh-r", "auth_type": "oauth"}
    (profile_home / "auth.json").write_text(json.dumps(store))

    after = build_models_payload(ctx, **_payload_kwargs())
    assert any(row["slug"] == "minimax-oauth" for row in after["providers"]), (
        "a new auth.json credential did not invalidate the memoized payload")


def test_env_credential_change_invalidates_the_memo(profile_home, monkeypatch):
    """Pasting a key into the environment must show up on the next open."""
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    before = build_models_payload(ctx, **_payload_kwargs())
    monkeypatch.setenv("STEPFUN_API_KEY", "sk-pasted-into-the-environment")
    after = build_models_payload(ctx, **_payload_kwargs())
    assert any(row["slug"] == "stepfun" for row in after["providers"]) or after != before, (
        "an env credential change did not invalidate the memoized payload")


def test_explicit_refresh_bypasses_and_rewrites_the_memo(profile_home, monkeypatch):
    """``refresh=True`` is the user asking for live data: never answer it from the memo."""
    from hermes_cli import inventory as inventory_module
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    builds = [0]
    real_decorate = inventory_module._decorate_model_rows

    def counted_decorate(*args, **kwargs):
        builds[0] += 1
        return real_decorate(*args, **kwargs)

    monkeypatch.setattr(inventory_module, "_decorate_model_rows", counted_decorate)
    build_models_payload(ctx, **_payload_kwargs())
    assert builds[0] == 1
    build_models_payload(ctx, refresh=True, **_payload_kwargs())
    assert builds[0] == 2, "an explicit refresh was answered from the memo"
    # ...and it warmed the memo for the next normal open.
    build_models_payload(ctx, **_payload_kwargs())
    assert builds[0] == 2


def test_invalidate_models_payload_cache_forces_a_rebuild(profile_home, monkeypatch):
    from hermes_cli import inventory as inventory_module
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    builds = [0]
    real_decorate = inventory_module._decorate_model_rows

    def counted_decorate(*args, **kwargs):
        builds[0] += 1
        return real_decorate(*args, **kwargs)

    monkeypatch.setattr(inventory_module, "_decorate_model_rows", counted_decorate)
    build_models_payload(ctx, **_payload_kwargs())
    inventory_module.invalidate_models_payload_cache()
    build_models_payload(ctx, **_payload_kwargs())
    assert builds[0] == 2


def test_different_picker_shapes_never_share_an_entry(profile_home):
    """The dashboard's shape (no hints) and the TUI's must not serve each other's payload."""
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    hinted = build_models_payload(ctx, picker_hints=True, canonical_order=True)
    plain = build_models_payload(ctx)
    assert hinted["providers"] and plain["providers"]
    assert "authenticated" in hinted["providers"][0]
    assert "authenticated" not in plain["providers"][0]


def test_concurrent_opens_share_one_assembly(profile_home, monkeypatch):
    """A burst of opens (Desktop + TUI + dashboard) must not multiply the cold cost."""
    from hermes_cli import inventory as inventory_module
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    started = threading.Event()
    release = threading.Event()
    builds = [0]
    real_decorate = inventory_module._decorate_model_rows

    def gated_decorate(*args, **kwargs):
        builds[0] += 1
        started.set()
        assert release.wait(10.0), "timed out waiting for the leader"
        return real_decorate(*args, **kwargs)

    monkeypatch.setattr(inventory_module, "_decorate_model_rows", gated_decorate)

    results: list[dict] = []
    leader = threading.Thread(target=lambda: results.append(build_models_payload(ctx, **_payload_kwargs())))
    leader.start()
    assert started.wait(10.0)
    followers = [
        threading.Thread(target=lambda: results.append(build_models_payload(ctx, **_payload_kwargs())))
        for _ in range(4)
    ]
    for thread in followers:
        thread.start()
    release.set()
    for thread in [leader, *followers]:
        thread.join(15.0)

    assert builds[0] == 1, f"concurrent opens ran {builds[0]} assemblies instead of one"
    assert len(results) == 5
    assert all(result["providers"] == results[0]["providers"] for result in results)


def test_a_failed_assembly_is_never_memoized(profile_home, monkeypatch):
    """A broken provider sweep must not pin an empty/partial payload for the whole TTL."""
    from hermes_cli import inventory as inventory_module
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    real_decorate = inventory_module._decorate_model_rows
    calls = [0]

    def failing_decorate(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("provider sweep exploded")
        return real_decorate(*args, **kwargs)

    monkeypatch.setattr(inventory_module, "_decorate_model_rows", failing_decorate)
    with pytest.raises(RuntimeError):
        build_models_payload(ctx, **_payload_kwargs())
    recovered = build_models_payload(ctx, **_payload_kwargs())
    assert recovered["providers"], "the retry after a failure returned the failed (empty) payload"


def test_payload_memo_is_ttl_bounded(profile_home, monkeypatch):
    """An entry older than the TTL is rebuilt, so long-lived gateways still notice slow drift."""
    from hermes_cli import inventory as inventory_module
    from hermes_cli.inventory import build_models_payload, load_picker_context

    ctx = load_picker_context()
    build_models_payload(ctx, **_payload_kwargs())
    builds = [0]
    real_decorate = inventory_module._decorate_model_rows

    def counted_decorate(*args, **kwargs):
        builds[0] += 1
        return real_decorate(*args, **kwargs)

    monkeypatch.setattr(inventory_module, "_decorate_model_rows", counted_decorate)
    real_monotonic = inventory_module.time.monotonic
    monkeypatch.setattr(inventory_module.time, "monotonic",
                        lambda: real_monotonic() + inventory_module._PAYLOAD_CACHE_TTL_S + 1)
    build_models_payload(ctx, **_payload_kwargs())
    assert builds[0] == 1

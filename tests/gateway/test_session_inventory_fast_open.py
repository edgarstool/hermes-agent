"""Opening a conversation must not wait on a cold tool/skill inventory rebuild.

Measured on ctb1: ``session.resume`` took 2.25-22.5 s when the cache key changed or the gateway had
just restarted (empty in-memory cache), versus 0.16-0.6 s warm. Two changes are pinned here:

* a background pre-warm at authority init, so the first conversation after a restart starts from a
  warm profile-level skills walk instead of a cold one;
* ``resume`` answering from any usable entry (fresh, or expired-but-valid via
  stale-while-revalidate) and rebuilding behind the reply.

Just as important are the isolation rules: a warm entry belongs to ONE profile, is invalidated by the
same fingerprints a real entry is, never supplies session-specific fields, and a failed background
rebuild must leave the served entry intact.
"""
from __future__ import annotations

import asyncio
import subprocess
import threading
from types import SimpleNamespace

import pytest



@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "inventory-branch", str(path)], check=True, timeout=30)
    return path


def _skill(home, category, name, description="A skill."):
    path = home / "skills" / category / name
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\nBody.\n")


async def _authority(tmp_path, monkeypatch, *, name="home", extra_config=""):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from hermes_cli import banner

    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    _skill(home, "research", "arxiv")
    (home / "config.yaml").write_text(
        'model: {default: gpt-5.4, provider: custom, base_url: "http://127.0.0.1:9/v1"}\n'
        "platform_toolsets: {cli: [file, terminal]}\n" + extra_config)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(run, "_hermes_home", home)
    monkeypatch.setattr(banner, "_available_skills_cache", None)
    store = SessionStore(tmp_path / f"{name}-sessions", GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={},
                             _draining=False, _cached_agent_for=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id=f"inst-{name}")
    return home, store, authority


async def _call(connection, method, **params):
    reply = await connection.dispatch({"id": 1, "method": method, "params": params})
    assert "result" in reply, reply
    return reply["result"]


# ─── Background pre-warm ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_authority_init_prewarms_inventory_in_the_background(tmp_path, monkeypatch):
    """Init must start the warm without waiting for it, and the warm must land in the profile cache."""
    from gateway import session_local_inventory as inv

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    _home, store, authority = await _authority(tmp_path, monkeypatch)
    try:
        # Nothing was awaited on the boot path: the warm is a task, not a blocking call.
        assert inv._warm_inventory_tasks, "authority init did not start a background prewarm"
        await asyncio.gather(*list(inv._warm_inventory_tasks.values()), return_exceptions=True)
        warm = inv._warm_sections(authority)
        assert warm is not None, "the prewarm produced no usable sections"
        assert warm["skills"].get("research") == ["arxiv"]
        assert warm["version"]
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_prewarm_is_single_flight_per_profile(tmp_path, monkeypatch):
    """A second prewarm request joins the running one instead of starting another walk."""
    from gateway import session_local_inventory as inv

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    _home, store, authority = await _authority(tmp_path, monkeypatch)
    try:
        first = inv.prewarm_session_inventory(authority)
        assert first is not None
        second = inv.prewarm_session_inventory(authority)
        assert second is first, "a second prewarm started a parallel rebuild"
        await asyncio.gather(first, return_exceptions=True)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_prewarm_failure_leaves_no_entry_and_does_not_raise(tmp_path, monkeypatch):
    """A profile that cannot be warmed must still serve conversations, just cold."""
    from gateway import session_local_inventory as inv

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    _home, store, authority = await _authority(tmp_path, monkeypatch)

    def explode(*_args, **_kwargs):
        raise RuntimeError("skills tree unreadable")

    monkeypatch.setattr(inv, "warm_inventory", explode)
    try:
        task = inv.prewarm_session_inventory(authority)
        assert task is not None
        await asyncio.gather(task, return_exceptions=True)  # never raises to the caller
        assert inv._warm_sections(authority) is None, "a failed warm published a partial entry"
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_warm_entry_is_invalidated_by_the_same_fingerprint_as_a_real_entry(tmp_path, monkeypatch):
    """A config edit or a new skill must invalidate the warm sections, not serve stale ones."""
    from gateway import session_local_inventory as inv

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    home, store, authority = await _authority(tmp_path, monkeypatch)
    try:
        await asyncio.gather(*list(inv._warm_inventory_tasks.values()), return_exceptions=True)
        assert inv._warm_sections(authority) is not None
        # Add a skill: the skills section is now stale for this profile.
        _skill(home, "research", "latex")
        from hermes_cli import banner
        monkeypatch.setattr(banner, "_available_skills_cache", None)
        assert inv._warm_sections(authority) is None, (
            "the warm entry survived a skill tree change; it would serve a stale skills list")
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_one_profile_never_serves_another_profiles_warm_entry(tmp_path, monkeypatch):
    """Two profiles in one gateway: the warm key is the profile, so they cannot cross."""
    from gateway import session_local_inventory as inv

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    _home_a, store_a, authority_a = await _authority(tmp_path, monkeypatch, name="alpha")
    try:
        await asyncio.gather(*list(inv._warm_inventory_tasks.values()), return_exceptions=True)
        warm_a = inv._warm_sections(authority_a)
        assert warm_a is not None

        monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
        _home_b, store_b, authority_b = await _authority(tmp_path, monkeypatch, name="beta")
        try:
            assert authority_a is not authority_b
            # The warm key names the owning profile, so beta's authority can never read alpha's entry
            # even while its own warm is still in flight.
            assert inv._warm_inventory_key(authority_a) != inv._warm_inventory_key(authority_b)
            assert inv._warm_sections(authority_b) is None, (
                "beta served alpha's warm sections: a profile's inventory leaked across profiles")
            assert inv._warm_sections(authority_a) is not None
        finally:
            store_b.close_all_db_handles()
    finally:
        store_a.close_all_db_handles()


# ─── resume never waits on a rebuild ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_resume_answers_immediately_from_an_expired_entry_and_refreshes_behind_it(
        tmp_path, monkeypatch):
    """stale-while-revalidate for a FULL snapshot (not just ``omit_messages``)."""
    from gateway import session_local_inventory as inv
    from gateway.session_controls import AuthorityConnection

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    now = [1000.0]
    monkeypatch.setattr(inv, "time", SimpleNamespace(monotonic=lambda: now[0]))
    _home, store, authority = await _authority(tmp_path, monkeypatch)
    connection = AuthorityConnection(authority, object(), {"user_id": "human"})
    try:
        created = await _call(connection, "session.create", request_id="swr", source="gui", cwd=str(tmp_path))
        sid = created["session_id"]
        assert created["info"]["tools"], created["info"]

        rebuilds = []
        real_inventory = inv.session_inventory
        release = asyncio.Event()

        def held_inventory(*args, **kwargs):
            rebuilds.append(1)
            # A blocking gate in the worker thread: the reply must not wait for it.
            import time as _time
            for _ in range(100):
                if release.is_set():
                    break
                _time.sleep(0.01)
            return real_inventory(*args, **kwargs)

        monkeypatch.setattr(inv, "session_inventory", held_inventory)
        now[0] += inv._FRESH_INVENTORY_TTL_S + 60  # past the fresh TTL, inside the stale window

        resumed = await asyncio.wait_for(
            _call(connection, "session.resume", session_id=sid), timeout=5.0)
        assert resumed["info"]["tools"] == created["info"]["tools"], (
            "resume did not answer from the previous inventory")
        assert resumed["info"]["tool_count"] == created["info"]["tool_count"]
        release.set()
        await asyncio.gather(*list(inv._resume_refresh_tasks.values()), return_exceptions=True)
        assert rebuilds, "resume never scheduled the background revalidation"
    finally:
        await connection.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_resume_refresh_is_deduped_per_session(tmp_path, monkeypatch):
    """Several opens in a row must not fork one rebuild each."""
    from gateway import session_local_inventory as inv
    from gateway.session_controls import AuthorityConnection

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    now = [1000.0]
    monkeypatch.setattr(inv, "time", SimpleNamespace(monotonic=lambda: now[0]))
    _home, store, authority = await _authority(tmp_path, monkeypatch)
    connection = AuthorityConnection(authority, object(), {"user_id": "human"})
    try:
        created = await _call(connection, "session.create", request_id="dedupe", source="gui", cwd=str(tmp_path))
        sid = created["session_id"]
        await _call(connection, "session.info", session_id=sid)  # seeds the cache entry resume serves
        # Hold the rebuild so the second open arrives while the first refresh is still running.
        release, entered = threading.Event(), threading.Event()
        real_inventory = inv.session_inventory

        def held_inventory(*args, **kwargs):
            entered.set()
            assert release.wait(10.0)
            return real_inventory(*args, **kwargs)

        monkeypatch.setattr(inv, "session_inventory", held_inventory)
        now[0] += inv._FRESH_INVENTORY_TTL_S + 60
        await _call(connection, "session.resume", session_id=sid)
        assert await asyncio.to_thread(entered.wait, 10.0)
        first = dict(inv._resume_refresh_tasks)
        assert first, "resume scheduled no background refresh"
        await _call(connection, "session.resume", session_id=sid)
        for key, task in first.items():
            assert inv._resume_refresh_tasks.get(key) is task, "a second open started a duplicate refresh"
        release.set()
        await asyncio.gather(*list(inv._resume_refresh_tasks.values()), return_exceptions=True)
    finally:
        await connection.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_failed_background_refresh_keeps_the_served_entry(tmp_path, monkeypatch):
    """A broken probe must degrade to the stale-but-valid inventory, never blank the cache."""
    from gateway import session_local_inventory as inv
    from gateway.session_controls import AuthorityConnection

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    now = [1000.0]
    monkeypatch.setattr(inv, "time", SimpleNamespace(monotonic=lambda: now[0]))
    _home, store, authority = await _authority(tmp_path, monkeypatch)
    connection = AuthorityConnection(authority, object(), {"user_id": "human"})
    try:
        created = await _call(connection, "session.create", request_id="boom", source="gui", cwd=str(tmp_path))
        sid = created["session_id"]
        # session.info is what seeds a cache entry (create only peeks at one).
        await _call(connection, "session.info", session_id=sid)
        key = next(k for k in authority._inventory_cache if k != "warm" and k[0] != "warm")
        before = authority._inventory_cache[key][1]

        def explode(*_args, **_kwargs):
            raise RuntimeError("check_fn probe exploded")

        monkeypatch.setattr(inv, "session_inventory", explode)
        now[0] += inv._FRESH_INVENTORY_TTL_S + 60
        # The open still answers, from the entry it already has.
        resumed = await asyncio.wait_for(
            _call(connection, "session.resume", session_id=sid), timeout=5.0)
        assert resumed["info"]["tools"] == before["tools"]
        await asyncio.gather(*list(inv._resume_refresh_tasks.values()), return_exceptions=True)
        # The failed rebuild must not have replaced (or dropped) the good entry.
        assert key in authority._inventory_cache, "a failed refresh evicted a valid entry"
        assert authority._inventory_cache[key][1]["tools"] == before["tools"], (
            "a failed refresh overwrote a valid entry")
        # ...so a later open is still served the same inventory instead of a blank banner.
        assert inv._peek_inventory(authority, authority_policy(authority, sid),
                                   authority.agent(session_ref(authority, sid)),
                                   created["info"]["cwd"], max_age_s=30.0)["tools"] == before["tools"]
    finally:
        await connection.close()
        store.close_all_db_handles()


def authority_policy(authority, sid):
    from gateway.session_policy import policy_for_source

    return policy_for_source(authority.runner, authority.sessions[sid].source)


def session_ref(authority, sid):
    from gateway.session_contract import SessionRef

    return SessionRef(authority.profile_id, sid)


@pytest.mark.asyncio
async def test_a_cold_resume_still_builds_correctly(tmp_path, monkeypatch):
    """With no entry and no warm sections, resume must fall through to a real build, not a blank."""
    from gateway import session_local_inventory as inv
    from gateway.session_controls import AuthorityConnection

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    _home, store, authority = await _authority(tmp_path, monkeypatch)
    connection = AuthorityConnection(authority, object(), {"user_id": "human"})
    try:
        created = await _call(connection, "session.create", request_id="cold", source="gui", cwd=str(tmp_path))
        sid = created["session_id"]
        # Simulate a gateway restart: every cache is gone.
        authority._inventory_cache.clear()
        authority._inventory_inflight.clear()
        monkeypatch.setattr(inv, "_warm_sections", lambda _authority: None)
        resumed = await asyncio.wait_for(
            _call(connection, "session.resume", session_id=sid), timeout=20.0)
        assert resumed["info"]["tools"] == created["info"]["tools"]
        assert resumed["info"]["skills"].get("research") == ["arxiv"]
    finally:
        await connection.close()
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_cold_build_reuses_the_warm_skills_walk(tmp_path, monkeypatch):
    """The pre-warm's payoff: a cold session build must not re-walk the skills tree."""
    from gateway import session_local_inventory as inv
    from gateway.session_controls import AuthorityConnection
    from hermes_cli import banner

    monkeypatch.setattr(inv, "_warm_inventory_tasks", {})
    _home, store, authority = await _authority(tmp_path, monkeypatch)
    connection = AuthorityConnection(authority, object(), {"user_id": "human"})
    try:
        await asyncio.gather(*list(inv._warm_inventory_tasks.values()), return_exceptions=True)
        assert inv._warm_sections(authority) is not None

        walks = []
        real_available = banner.get_available_skills

        def counted_available():
            walks.append(1)
            return real_available()

        monkeypatch.setattr(banner, "get_available_skills", counted_available)
        created = await _call(connection, "session.create", request_id="warm", source="gui", cwd=str(tmp_path))
        assert created["info"]["skills"].get("research") == ["arxiv"]
        assert not walks, "the cold build re-walked the skills tree despite a warm section"
    finally:
        await connection.close()
        store.close_all_db_handles()

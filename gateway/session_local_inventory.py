"""Main's banner / status-bar inventory for a canonical local session.

``tui_gateway/server.py::_session_info`` on main put the session's tools (by toolset), skills (by
category), MCP servers, version / release date, update notice, git branch, project and provider on
every ``session.info`` / create / resume ``info``; the Ink banner (``components/branding.tsx``) and
the classic CLI banner (``hermes_cli/banner.py::build_welcome_banner``) render them. A canonical
session's agent is built on its first turn, so the inventory is computed here from the session's
frozen policy (the toolsets that turn will run with), with main's own builders, in the owner
process. Every builder does I/O (skills tree walk, tool ``check_fn`` probes, git), so callers run
:func:`session_inventory` off the owner loop (:func:`snapshot_info`).
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import copy
import dataclasses
import logging
import os
import sys
import time
from pathlib import Path

from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)

_update_prefetch_started = False


def _start_update_prefetch():
    """Main's TUI gateway started the passive update check at import; the owner starts it once,
    on the first snapshot, so ``update_behind`` reports like main's banner instead of staying null."""
    global _update_prefetch_started
    if _update_prefetch_started:
        return
    _update_prefetch_started = True
    from hermes_cli.banner import prefetch_update_check
    prefetch_update_check()


def _grouped(tools):
    """``{toolset: [tool names]}`` exactly as main's ``_session_info`` grouped ``agent.tools``."""
    from tools.schemas import get_toolset_for_tool
    grouped: dict[str, list[str]] = {}
    for tool in tools or []:
        name = tool["function"]["name"]
        grouped.setdefault(get_toolset_for_tool(name) or "other", []).append(name)
    return grouped


def _policy_tools(policy, config):
    """The tool list the session's next agent build loads (``agent/agent_init.py`` tool snapshot):
    the policy's toolsets minus the configured, platform-gated and one-shot disabled ones."""
    from tools import schemas as tool_schemas
    from agent.skill_utils import parse_config_string_list
    from tools.toolsets import session_disabled_toolsets, session_platform_tool_drops
    enabled = list(policy.current_toolsets(config))
    disabled = session_disabled_toolsets(
        parse_config_string_list((config.get("agent") or {}).get("disabled_toolsets")) or None, policy.platform,
        oneshot=policy.source == "oneshot")
    tools = tool_schemas.get_tool_definitions(enabled_toolsets=enabled, disabled_toolsets=disabled, quiet_mode=True)
    drops = set(session_platform_tool_drops(policy.platform))
    return enabled, [tool for tool in tools or [] if tool["function"]["name"] not in drops]


def _project(cwd):
    """``tui_gateway/server.py::_project_info_for_cwd``: the named project owning *cwd*, or None."""
    if not str(cwd or "").strip():
        return None
    from hermes_cli import projects_db as pdb
    try:
        with pdb.connect_closing() as conn:
            project = pdb.project_for_path(conn, cwd)
    except Exception:  # health: allow BLE001 -- main's resolver: an unreadable projects.db names no project
        logger.debug("failed to resolve project for cwd", exc_info=True)
        return None
    return None if project is None else {
        "id": project.id, "slug": project.slug, "name": project.name, "primary_path": project.primary_path}


def _cli_startup_notices(enabled):
    """The lines main's HermesCLI printed under its banner, computed where the tools run: the toolset
    availability warning (``cli.py::_show_tool_availability_warnings``). The classic CLI renders them
    with its own console."""
    notices: dict = {"tool_availability_warnings": []}
    with contextlib.suppress(Exception):
        from hermes_cli.tool_availability_notices import (
            current_terminal_backend, filter_to_enabled_toolsets, tool_availability_warning_lines)
        from tools.schemas import check_tool_availability
        from tools.terminal_tool import terminal_backend_unavailable_reason
        from tools.toolsets import resolve_toolset
        _, unavailable = check_tool_availability()
        unavailable = filter_to_enabled_toolsets(unavailable, enabled or [], resolve_toolset)
        notices["tool_availability_warnings"] = tool_availability_warning_lines(
            unavailable, terminal_reason=terminal_backend_unavailable_reason(),
            terminal_backend=current_terminal_backend())
    return notices


def _unknown_toolsets(enabled, config):
    """Main's "Unknown toolsets" startup warning (``HermesCLI._init_toolsets``), judged where the plugins
    load: the session's toolset names the profile's registry, MCP servers, plugin toolsets and platform
    bundles cannot place (an uninstalled plugin's stale ``platform_toolsets`` entry)."""
    if "all" in enabled or "*" in enabled:
        return []
    with contextlib.suppress(Exception):
        from hermes_cli.toolset_validation import saved_toolset_resolver
        known = saved_toolset_resolver(config)
        return [name for name in enabled if not known(name)]
    return []


def _cli_skills():
    """``hermes_cli.banner.get_available_skills`` as main's classic CLI computed it: ``cmd_chat`` pins
    ``HERMES_KANBAN_BOARD`` before HermesCLI starts, so ``environments: [kanban]`` skills are offered.
    The owner never sets that env; the kanban relevance is scoped to this scan (a ContextVar) and the
    catalog cache entry it would poison is restored, so other surfaces keep their own view."""
    from tools import skills_tool
    from tools.kanban_toolset_context import scoped_kanban_toolset_selection
    key = ("filtered", False)
    saved = skills_tool._SKILLS_CACHE.pop(key, None)
    try:
        with scoped_kanban_toolset_selection(["kanban"]):
            found = skills_tool.find_all_skills()
    finally:
        skills_tool._SKILLS_CACHE.pop(key, None)
        if saved is not None:
            skills_tool._SKILLS_CACHE[key] = saved
    grouped: dict[str, list[str]] = {}
    for skill in found:
        grouped.setdefault(skill.get("category") or "general", []).append(skill["name"])
    return grouped


def _session_provider(view, config=None):
    from hermes_cli.runtime_provider_custom import session_provider_identity
    return session_provider_identity(getattr(view, "provider", None), getattr(view, "requested_provider", None),
                                     getattr(view, "base_url", None), getattr(view, "model", None), config=config)


_INVENTORY_CACHE_MAX = 32
_FRESH_INVENTORY_TTL_S = 30.0  # matches tools.registry._CHECK_FN_TTL_SECONDS for fresh opens / info polls
_RECONNECT_INVENTORY_TTL_S = 300.0  # bounded reuse window for live same-epoch WS reconnects (#165070)


def _policy_inventory_key(policy):
    if policy is None:
        return None
    if dataclasses.is_dataclass(policy) and not isinstance(policy, type):
        return (
            policy.source, policy.platform, policy.cwd, policy.model, policy.toolsets,
            policy.config_json, policy.request_json, policy.safe_mode, policy.ignore_user_config,
            policy.coding_posture, policy.editor_mcp_json,
        )
    return (
        id(policy), getattr(policy, 'source', None), getattr(policy, 'platform', None),
        getattr(policy, 'cwd', None), getattr(policy, 'model', None),
        tuple(getattr(policy, 'toolsets', None) or ()),
    )


def _agent_inventory_key(agent):
    if agent is None:
        return None
    tools = getattr(agent, 'tools', None)
    tool_names = tuple(
        t['function']['name'] for t in tools
        if isinstance(t, dict) and isinstance(t.get('function'), dict) and 'name' in t['function']
    ) if isinstance(tools, (list, tuple)) else None
    compressor = getattr(agent, 'context_compressor', None)
    enabled = getattr(agent, 'enabled_toolsets', None)
    return (
        id(agent), tool_names, getattr(agent, '_cached_system_prompt', '') or '',
        getattr(agent, 'provider', None), getattr(agent, 'requested_provider', None),
        getattr(agent, 'base_url', None), getattr(agent, 'model', None),
        getattr(compressor, 'context_length', None) if compressor is not None else None,
        tuple(sorted(str(x) for x in enabled)) if isinstance(enabled, (list, tuple, set, frozenset)) else None,
    )


def _config_file_fingerprint(profile_id):
    if not profile_id:
        return None
    try:
        from hermes_cli.config_backend import config_cache_version
        return config_cache_version(Path(str(profile_id)) / 'config.yaml')
    except (FileNotFoundError, OSError, ImportError):
        return None


_EMPTY_MCP_RUNTIME_SIG = (frozenset(), frozenset(), frozenset(), frozenset())


def _mcp_runtime_signature():
    """Cheap in-memory signature of MCP server runtime state (never imports or probes MCP)."""
    manager = sys.modules.get('tools.mcp.manager')
    store = getattr(manager, '_store', None) if manager is not None else None
    if store is None:
        return _EMPTY_MCP_RUNTIME_SIG
    with store.lock:
        servers = frozenset(
            (
                key, server.session is not None,
                str(server._park_reason) if getattr(server, '_park_reason', None) is not None else None,
                getattr(server, '_auth_park', None) is not None,
                len(getattr(server, '_registered_tool_names', ())),
            )
            for key, server in store.servers.items()
        )
        return (
            servers,
            frozenset(store.connecting),
            frozenset((k, str(v)) for k, v in store.connect_errors.items()),
            frozenset((k, len(v)) for k, v in store.lazy_tool_names.items() if k in store.lazy_configs),
        )


def _inventory_cache_key(authority, policy, agent, cwd):
    from tools.registry import check_fn_cache_epoch, registry
    return (
        str(cwd or ''),
        _policy_inventory_key(policy),
        _agent_inventory_key(agent),
        registry._generation,
        check_fn_cache_epoch(),
        _config_file_fingerprint(getattr(authority, 'profile_id', None)),
        (os.environ.get('HERMES_KANBAN_TASK') or '') != '',
        _mcp_runtime_signature(),
    )


def _consume_unobserved(done: asyncio.Task) -> None:
    if not done.cancelled():
        done.exception()


def volatile_inventory(cwd) -> dict:
    """The banner fields that move without any config/tool/agent change (git branch, project,
    update notice): built fresh on every snapshot, cached inventory or not. Update fields degrade
    to main's empty values on their own; two assignments, as on main, so a failing command lookup
    still reports ``update_behind``."""
    from tui_gateway import git_probe
    fields: dict = {"branch": git_probe.branch(cwd) if cwd else "", "project": _project(cwd)}
    with contextlib.suppress(Exception):
        from hermes_cli.banner import get_update_result
        from hermes_cli.config import recommended_update_command
        _start_update_prefetch()
        fields["update_behind"] = get_update_result(timeout=0.5)
        fields["update_command"] = recommended_update_command()
    return fields


def session_inventory(authority, policy, agent, cwd):
    """Main's banner/status fields for one session. Each section degrades to main's empty value on
    its own, so one failing builder never blanks the others (main wrapped each in ``suppress``)."""
    from gateway.session_authorities import owner_scope
    info: dict = {"tools": {}, "skills": {}, "mcp_servers": [], "version": "", "release_date": "",
                  "update_behind": None, "update_command": "", "branch": "", "project": None}
    with owner_scope(authority):
        config = policy.config(authority, secrets=False) if policy is not None else {}
        if agent is not None:
            from agent.voice_turn_route import session_runtime_view
            info["provider"] = _session_provider(session_runtime_view(agent), config if policy is not None else None)
            info["tools"] = _grouped(getattr(agent, "tools", None))
            info["system_prompt"] = getattr(agent, "_cached_system_prompt", "") or ""
            compressor = getattr(agent, "context_compressor", None)
            if compressor is not None and getattr(compressor, "context_length", None):
                info["context_length"] = compressor.context_length
            enabled = list(getattr(agent, "enabled_toolsets", None) or [])
        else:
            info["provider"] = str((config.get("model") or {}).get("provider") or "")
            enabled = []
            if policy is not None:
                try:
                    enabled, tools = _policy_tools(policy, config)
                    info["tools"] = _grouped(tools)
                except Exception:  # health: allow BLE001 -- main's suppress: the banner shows no tools, not an error
                    logger.warning("session inventory: tool snapshot failed", exc_info=True)
        info["enabled_toolsets"] = sorted(enabled)
        with contextlib.suppress(Exception):
            # The classic CLI banner colours lazy (yellow) / disabled (red) tools from this.
            from hermes_cli.banner import compute_toolset_availability
            info["tool_availability"] = compute_toolset_availability(enabled)
        if policy is not None and policy.source == "cli":
            info.update(_cli_startup_notices(enabled), unknown_toolsets=_unknown_toolsets(enabled, config))
        with contextlib.suppress(Exception):
            if policy is not None and policy.source == "cli":
                info["skills"] = _cli_skills()
            else:
                # A prewarmed profile already walked the skills tree for this fingerprint; reuse it
                # instead of re-walking it on the first conversation after a gateway restart. Same
                # builder, same key inputs — a config edit or a new skill invalidates it.
                warm = _warm_sections(authority) or {}
                if isinstance(warm.get("skills"), dict):
                    info["skills"] = warm["skills"]
                else:
                    from hermes_cli.banner import get_available_skills
                    info["skills"] = get_available_skills()
        with contextlib.suppress(Exception):
            from tools.mcp.manager import get_mcp_status
            info["mcp_servers"] = get_mcp_status()
    with contextlib.suppress(Exception):
        from hermes_cli import __release_date__
        from hermes_cli.version_info import get_version_info
        info.update(version=get_version_info().base_version, release_date=__release_date__)
    info.update(volatile_inventory(cwd))
    return info


async def _cached_session_inventory(authority, policy, agent, cwd, *, max_age_s: float = _FRESH_INVENTORY_TTL_S,
                                    serve_stale: bool = False) -> tuple[dict, bool]:
    """Reuse banner/toolset inventory within *max_age_s* and coalesce concurrent builds (#165070).
    *serve_stale*: an expired entry for the same key answers at once while the rebuild refreshes the
    cache in the background (#166279).

    Returns ``(inventory, from_cache)`` so callers can overlay cheap volatile fields on cache hits.
    """
    cache = getattr(authority, '_inventory_cache', None)
    if cache is None:
        cache = authority._inventory_cache = collections.OrderedDict()
    inflight = getattr(authority, '_inventory_inflight', None)
    if inflight is None:
        inflight = authority._inventory_inflight = {}
    key = _inventory_cache_key(authority, policy, agent, cwd)
    now = time.monotonic()
    entry = cache.get(key)
    if entry is not None:
        cached_at, cached_val = entry
        if now - cached_at < max_age_s:
            cache.move_to_end(key)
            return copy.deepcopy(cached_val), True
    loop = asyncio.get_running_loop()
    task = inflight.get(key)
    if task is not None and (task.get_loop() is not loop or task.done()):
        inflight.pop(key, None)
        task = None
    if task is None:
        schemas_loaded_before = 'tools.schemas' in sys.modules
        # A cold build starts from the profile's prewarmed sections when it can. They are a starting
        # point only — every session-specific field below still comes from this session's policy — and
        # a failed build never publishes them as this key's entry.
        base = _warm_base_inventory(authority, policy, agent, cwd)

        async def _build():
            try:
                if base is None:
                    result = await asyncio.to_thread(session_inventory, authority, policy, agent, cwd)
                else:
                    def _compose():
                        return {**base, **session_inventory(authority, policy, agent, cwd)}

                    result = await asyncio.to_thread(_compose)
                post_key = _inventory_cache_key(authority, policy, agent, cwd)
                if post_key == key or not schemas_loaded_before:
                    cache[post_key] = (time.monotonic(), copy.deepcopy(result))
                    cache.move_to_end(post_key)
                    while len(cache) > _INVENTORY_CACHE_MAX:
                        cache.popitem(last=False)
                return result
            finally:
                if inflight.get(key) is task:
                    inflight.pop(key, None)

        task = loop.create_task(_build())
        task.add_done_callback(_consume_unobserved)
        inflight[key] = task
    if entry is not None and serve_stale:
        return copy.deepcopy(entry[1]), True
    return copy.deepcopy(await asyncio.shield(task)), False


# ── Cross-session warm inventory ──────────────────────────────────────────────
# ``_cached_session_inventory`` keys on the session (policy, agent, registry generation, ...), so a
# gateway restart starts with an empty cache and the FIRST conversation opened afterwards pays the
# whole tool/skill walk — 2.25-22.5 s on ctb1 versus 0.16-0.6 s warm. Most of that work is identical
# across sessions of one profile: the skills tree walk and the tool ``check_fn`` probes depend on the
# profile's config and the registry, not on which chat is opening.
#
# The warm below assembles one "anonymous" inventory (no policy, no agent) per profile and files its
# per-section results under the profile's cache. ``snapshot_info`` then has a warm section cache for a
# cold session open, and only has to add what the session itself contributes.
#
# Isolation is the point, so the boundaries are explicit:
#   * One entry per ``hermes_home_key()`` — a profile's warm sections are never served to another.
#   * The warm key carries the same config/registry/check_fn/MCP fingerprint the real key uses, so a
#     config edit, a plugin load or an MCP state change invalidates it exactly like a real entry.
#   * Sections only. Session-specific fields (provider, tools of a frozen policy, tool_count) are
#     never taken from the warm entry; a session's own assembly still computes them.
#   * Failures are swallowed and leave no entry: a broken profile must never break a session open.
_WARM_INVENTORY_TTL_S = 300.0
_warm_inventory_tasks: dict[tuple, asyncio.Task] = {}
_WARM_SECTIONS = ("skills",)


def _profile_identity(authority) -> tuple:
    """The profile an authority owns, as a cache key.

    ``authority.profile_id`` is the authority's OWN home — the thing the warm sections are derived
    from. Never ``get_hermes_home()``: a gateway serves several profiles from one process, and the
    process-wide home is whichever profile the current thread happens to be bound to.
    """
    return ("profile", str(getattr(authority, 'profile_id', '') or ''))


def _profile_skills_root(authority) -> Optional[Path]:
    """The profile's own ``skills/`` directory, resolved from the authority (never the ambient home)."""
    profile_id = str(getattr(authority, 'profile_id', '') or '')
    if not profile_id:
        return None
    return Path(profile_id) / 'skills'


def _skills_tree_fingerprint(authority) -> tuple:
    """Content signature of the profile's skill index files (the warm skills list's only input).

    A new, edited or removed SKILL.md / DESCRIPTION.md must invalidate the warm skills list, exactly
    as it invalidates ``agent.prompt_builder``'s snapshot. Two deliberate choices:

    * Built from the index FILES' signatures, not a directory's mtime: a directory's mtime moves for
      reasons that do not change the list (and is coarse on many filesystems), which would make a
      freshly warmed entry look stale to itself. Adding or removing a skill adds or removes its
      SKILL.md, so the file list covers it.
    * Rooted at the AUTHORITY's profile, never ``get_all_skills_dirs()``'s ambient resolution: one
      gateway serves several profiles from one process, so the ambient home would key one profile's
      warm entry on another profile's tree (and serve its skills to the wrong chat).
    """
    from utils import file_signature

    root = _profile_skills_root(authority)
    if root is None:
        return ()
    parts: list[tuple] = []
    try:
        from agent.skill_utils import get_external_skills_dirs, iter_skill_index_files

        roots = [root, *get_external_skills_dirs()]
    except Exception:
        roots = [root]
    for base in roots:
        for filename in ("SKILL.md", "DESCRIPTION.md"):
            try:
                paths = list(iter_skill_index_files(base, filename))
            except OSError:
                continue
            for path in paths:
                try:
                    parts.append((filename, str(path), file_signature(path.stat())))
                except OSError:
                    continue
    return tuple(parts)


def _warm_inventory_key(authority) -> tuple:
    """Profile identity + everything that would invalidate the warm sections.

    Mirrors :func:`_inventory_cache_key`'s volatile half — the parts that do NOT depend on the session
    (config file, tool registry, check_fn epoch, MCP runtime) — plus the skills tree itself, which is
    the one input only the warm sections read. A change in any of them means the warm entry is as
    stale as a real one and must not be reused.
    """
    from tools.registry import check_fn_cache_epoch, registry

    return (
        _profile_identity(authority),
        registry._generation,
        check_fn_cache_epoch(),
        _config_file_fingerprint(getattr(authority, 'profile_id', None)),
        (os.environ.get('HERMES_KANBAN_TASK') or '') != '',
        _mcp_runtime_signature(),
        _skills_tree_fingerprint(authority),
    )


def warm_inventory(authority, cwd=None) -> dict:
    """Build the session-independent half of the banner inventory for one profile.

    Runs off the owner loop (it does the same I/O a real assembly does). Returns the section dict;
    :func:`prewarm_session_inventory` is the async, fire-and-forget entry point.

    Runs under the AUTHORITY's home override — the same mechanism ``_make_agent`` uses for a resumed
    profile — because the skills scan resolves ``HERMES_HOME`` and a multiplexed gateway would
    otherwise warm whichever profile the worker thread happened to be bound to.

    Also pays the one-off module-import cost of the tool layer (``tools.schemas`` imports the whole
    built-in tool registry, ~5 s cold on a 1-vCPU host and the largest single term in a cold
    ``session.resume``). Importing is idempotent and side-effect-free for the caller's answer, so
    doing it here moves that cost off the user's first open without changing what any build computes.
    """
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    info: dict = {}
    profile_id = str(getattr(authority, 'profile_id', '') or '')
    token = set_hermes_home_override(profile_id) if profile_id else None
    try:
        with contextlib.suppress(Exception):
            from hermes_cli.banner import get_available_skills

            info["skills"] = get_available_skills()
    finally:
        if token is not None:
            reset_hermes_home_override(token)
    with contextlib.suppress(Exception):
        # Import-only: the registry walk a cold tool snapshot would otherwise pay on the open path.
        from tools import schemas as tool_schemas

        tool_schemas.get_tool_definitions(enabled_toolsets=["file", "terminal"], quiet_mode=True)
    with contextlib.suppress(Exception):
        from tools.mcp.manager import get_mcp_status

        info["mcp_servers"] = get_mcp_status()
    with contextlib.suppress(Exception):
        from hermes_cli import __release_date__
        from hermes_cli.version_info import get_version_info

        info["version"] = get_version_info().base_version
        info["release_date"] = __release_date__
    with contextlib.suppress(Exception):
        info.update(volatile_inventory(cwd))
    return info


def _store_warm_sections(authority, sections: dict) -> None:
    """File *sections* under the profile's warm key, replacing an older warm entry."""
    if not sections:
        return
    cache = getattr(authority, '_inventory_cache', None)
    if cache is None:
        cache = authority._inventory_cache = collections.OrderedDict()
    key = ('warm', _warm_inventory_key(authority))
    cache[key] = (time.monotonic(), copy.deepcopy(sections))
    cache.move_to_end(key)
    while len(cache) > _INVENTORY_CACHE_MAX:
        cache.popitem(last=False)


def _warm_sections(authority) -> Optional[dict]:
    """The profile's warm sections when the current fingerprint still matches, else ``None``."""
    cache = getattr(authority, '_inventory_cache', None)
    if not cache:
        return None
    entry = cache.get(('warm', _warm_inventory_key(authority)))
    if entry is None:
        return None
    cached_at, sections = entry
    if time.monotonic() - cached_at >= _WARM_INVENTORY_TTL_S:
        return None
    return copy.deepcopy(sections)


def prewarm_session_inventory(authority, cwd=None) -> Optional[asyncio.Task]:
    """Start (once per profile) the background warm of a profile's inventory sections.

    Single-flight per profile: a second call while one is running returns that task instead of
    starting another walk. Fire-and-forget and fully exception-isolated — a gateway that cannot warm
    must still serve conversations, just with the pre-existing cold-open cost.
    """
    try:
        key = _profile_identity(authority)
    except Exception:
        return None
    existing = _warm_inventory_tasks.get(key)
    if existing is not None and not existing.done():
        return existing
    if _warm_sections(authority) is not None:
        return None  # already warm for this fingerprint

    async def _warm():
        try:
            sections = await asyncio.to_thread(warm_inventory, authority, cwd)
            _store_warm_sections(authority, sections)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("session inventory prewarm failed", exc_info=True)
        finally:
            if _warm_inventory_tasks.get(key) is task:
                _warm_inventory_tasks.pop(key, None)

    task = asyncio.create_task(_warm())
    _warm_inventory_tasks[key] = task
    task.add_done_callback(_consume_unobserved)
    return task


def _warm_base_inventory(authority, policy, agent, cwd) -> Optional[dict]:
    """The profile's prewarmed sections a session's own assembly may reuse as a starting point.

    Only when the session has no agent of its own yet (a lazy open): a built agent's tool list and
    system prompt must come from the agent, never from a profile-wide warm entry. Only the sections
    whose inputs are profile-wide (the skills tree walk) are offered — the tool list and provider
    always come from the session's own policy.
    """
    if agent is not None:
        return None
    warm = _warm_sections(authority)
    if not warm:
        return None
    base = {section: warm[section] for section in _WARM_SECTIONS if section in warm}
    return base or None


# Compact clients page history independently. Keep display inventory off the
# first attachment's critical path, including a completely cold cache.
_paged_inventory_tasks = {}
_PAGED_INVENTORY_LIMIT = 2
_PAGED_DISPLAY_FIELDS = frozenset({
    "tools", "skills", "mcp_servers", "version", "release_date",
    "update_behind", "update_command", "branch", "project", "context_length",
    "enabled_toolsets", "tool_availability", "tool_availability_warnings",
    "unknown_toolsets", "tool_count",
})
# Refreshes started by a fast resume; keyed like ``_paged_inventory_tasks`` so one open never stacks
# rebuilds. Bounded: a burst of opens must not fork a rebuild per session.
_resume_refresh_tasks = {}
_RESUME_REFRESH_LIMIT = 4


def _resume_fast_inventory(authority, policy, agent, cwd, *, max_age_s: float) -> Optional[dict]:
    """The inventory a ``session.resume`` can answer with RIGHT NOW, or ``None`` if it must build.

    Only a cache entry for this exact key qualifies — it is the session's own previously published
    inventory, so it is always correct to show (stale-while-revalidate: an expired entry answers at
    once while the rebuild runs behind it). The profile's prewarmed sections are NOT an answer on
    their own: they carry the skills walk and version, not this session's tool list or provider, and
    handing them to a full-snapshot client would drop fields the banner renders. They only seed a
    cold build (:func:`_warm_base_inventory`).

    Whenever the served entry was expired, a rebuild is scheduled in the background so the next open
    is warm.
    """
    inventory = _peek_inventory(authority, policy, agent, cwd, max_age_s=max_age_s)
    if inventory is None:
        return None
    _schedule_resume_refresh(authority, policy, agent, cwd, max_age_s=max_age_s)
    return inventory


def _schedule_resume_refresh(authority, policy, agent, cwd, *, max_age_s: float) -> None:
    """Rebuild this session's inventory in the background, deduped per session.

    A failed refresh leaves the previous entry untouched (``_cached_session_inventory`` only stores a
    successful result), so a broken provider probe degrades to the stale-but-valid inventory the
    caller just received rather than blanking the banner.
    """
    key = (id(authority), str(getattr(policy, 'cwd', '') or cwd or ''))
    existing = _resume_refresh_tasks.get(key)
    if existing is not None and not existing.done():
        return
    if len(_resume_refresh_tasks) >= _RESUME_REFRESH_LIMIT:
        return
    if _inventory_is_fresh(authority, policy, agent, cwd, max_age_s=max_age_s):
        return  # already fresh: nothing to revalidate

    async def _refresh():
        try:
            await _cached_session_inventory(authority, policy, agent, cwd, max_age_s=max_age_s)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("resume inventory refresh failed; keeping the served entry", exc_info=True)
        finally:
            _resume_refresh_tasks.pop(key, None)

    task = asyncio.create_task(_refresh())
    _resume_refresh_tasks[key] = task
    task.add_done_callback(_consume_unobserved)


def _peek_inventory(authority, policy, agent, cwd, *, max_age_s: float) -> Optional[dict]:
    """This key's cache entry, fresh or expired, without ever starting a build."""
    cache = getattr(authority, '_inventory_cache', None)
    if not cache:
        return None
    try:
        key = _inventory_cache_key(authority, policy, agent, cwd)
    except Exception:
        return None
    entry = cache.get(key)
    if entry is None:
        return None
    cached_at, cached_val = entry
    if time.monotonic() - cached_at >= _WARM_INVENTORY_TTL_S:
        return None  # too old to stand in for a real answer; let the caller build
    cache.move_to_end(key)
    return copy.deepcopy(cached_val)


def _inventory_is_fresh(authority, policy, agent, cwd, *, max_age_s: float) -> bool:
    """Whether this key's entry is inside *max_age_s* (no revalidation needed)."""
    cache = getattr(authority, '_inventory_cache', None)
    if not cache:
        return False
    try:
        key = _inventory_cache_key(authority, policy, agent, cwd)
    except Exception:
        return False
    entry = cache.get(key)
    return entry is not None and time.monotonic() - entry[0] < max_age_s


def _schedule_compact_inventory(authority, ref, live, *, live_reconnect):
    from gateway.session_local import publish_local_session_info
    key = (id(authority), ref.session_id)
    if key in _paged_inventory_tasks or len(_paged_inventory_tasks) >= _PAGED_INVENTORY_LIMIT:
        return
    handle = authority._handle(ref)
    fence = (handle.authority_epoch, handle.revision, handle.execution_generation)

    async def enrich():
        try:
            full = await snapshot_info(authority, ref, live_reconnect=live_reconnect)
            if getattr(authority, 'retired', False) or authority.sessions.get(ref.session_id) is not live:
                return
            current = authority._handle(ref)
            if (current.authority_epoch, current.revision, current.execution_generation) != fence:
                return
            display = {k: v for k, v in full.items() if k in _PAGED_DISPLAY_FIELDS}
            if display:
                publish_local_session_info(authority, ref, display, live=live)
        except Exception:
            logger.debug("compact session inventory refresh failed", exc_info=True)

    task = asyncio.create_task(enrich())
    _paged_inventory_tasks[key] = task
    task.add_done_callback(lambda done: _paged_inventory_tasks.pop(key, None))


async def snapshot_info(authority, ref, *, live_reconnect: bool = False, resume: bool = False, compact: bool = False):
    """``local_session_info`` plus main's inventory, every read off the owner loop. The inventory is
    cached and single-flight (:func:`_cached_session_inventory`); a cache hit still overlays fresh
    :func:`volatile_inventory`. *live_reconnect*: a live same-epoch WS reconnect, which reuses the
    inventory for the longer reconnect window (#165070). *resume*: never wait on a rebuild when an
    expired inventory for the same key exists (#166279).

    A delete or prune can retire *ref* between the caller's ``authorize`` and the off-loop read; that
    answers ``not_found`` (a ``KeyError`` here would escape the RPC)."""
    from gateway.session_local import local_session_info
    from gateway.session_policy import policy_for_source
    from gateway.session_usage import snapshot_usage
    live = authority.sessions.get(ref.session_id)
    if live is None:
        raise AuthorityRefusal('not_found')
    policy = policy_for_source(authority.runner, live.source)
    agent = authority.agent(ref)

    def _read_local_and_usage():
        try:
            return local_session_info(authority, ref), snapshot_usage(authority, ref, agent)
        except KeyError:
            if ref.session_id not in authority.sessions:
                raise AuthorityRefusal('not_found') from None
            raise

    info, usage = await asyncio.to_thread(_read_local_and_usage)
    if compact:
        if usage is not None:
            info['usage'] = usage
        _schedule_compact_inventory(authority, ref, live, live_reconnect=live_reconnect)
        return info
    cwd = info.get("cwd")
    max_age_s = _RECONNECT_INVENTORY_TTL_S if live_reconnect else _FRESH_INVENTORY_TTL_S
    if resume:
        # A human is waiting on this open. Never make them sit through a cold tool/skill rebuild:
        # answer from any usable entry (fresh, or expired-but-valid via stale-while-revalidate) and
        # let the rebuild land in the background, publishing when it does. ``compact`` clients
        # already took this path above; this covers full-snapshot clients too.
        served = _resume_fast_inventory(authority, policy, agent, cwd, max_age_s=max_age_s)
        if served is not None:
            inventory = served
            inventory.update(await asyncio.to_thread(volatile_inventory, cwd))
            if info.get('tool_count') is None:
                info['tool_count'] = sum(len(names) for names in (inventory.get('tools') or {}).values())
            if usage is not None:
                info['usage'] = usage
            return {**inventory, **info}
    inventory, from_cache = await _cached_session_inventory(authority, policy, agent, cwd, max_age_s=max_age_s,
                                                              serve_stale=resume)
    if from_cache:
        inventory.update(await asyncio.to_thread(volatile_inventory, cwd))
    if info.get('tool_count') is None:
        # A lazy session: the tools its first turn loads (the banner's own count).
        info['tool_count'] = sum(len(names) for names in (inventory.get('tools') or {}).values())
    if usage is not None:
        info['usage'] = usage
    return {**inventory, **info}


def agent_inventory(agent) -> dict:
    """The banner fields only a built agent knows (main's ``_session_info`` read them off it): the
    tools it loaded, its cached system prompt (the ``▸ System Prompt`` row), provider and context
    length. Cheap attribute reads, safe on the agent thread at turn end."""
    info: dict = {}
    with contextlib.suppress(Exception):
        from agent.voice_turn_route import session_runtime_view
        info["provider"] = _session_provider(session_runtime_view(agent))
    with contextlib.suppress(Exception):
        info["tools"] = _grouped(getattr(agent, "tools", None))
    info["system_prompt"] = getattr(agent, "_cached_system_prompt", "") or ""
    compressor = getattr(agent, "context_compressor", None)
    if compressor is not None and getattr(compressor, "context_length", None):
        info["context_length"] = compressor.context_length
    return info


def publish_settled_info(turn, agent) -> None:
    """Main's end-of-turn ``session.info`` (``session_workdir._emit_settled_session_info``) for a local
    viewer: the first turn builds the agent, so this is when the banner's ``▸ System Prompt`` row, the
    agent's tool list and provider first become known. Never breaks the turn.

    A ``model_override`` admission (``/model --once``, ``/moa``) built its agent on the one-turn
    route. That agent must not become the route Desktop, the TUI, and resume read. Drop it from
    the cache (released once this turn's running slot clears) and publish the model and provider
    of the policy route, both from one read of the profile."""
    if agent is None:
        return
    with contextlib.suppress(Exception):
        from gateway.session_cli_turn import cli_turn
        from gateway.session_contract import SessionRef
        from gateway.session_local import local_session_info
        from gateway.session_policy import policy_for_source
        authority, session_id, _generation = turn._approval_owner
        message_id = getattr(getattr(turn, "_ctx", None), "inbound_message_id", None)
        one_turn = bool(cli_turn(message_id).get("model_override"))
        live = None
        if one_turn:
            sessions = getattr(authority, "sessions", None)
            live = sessions.get(session_id) if hasattr(sessions, "get") else None
            evict = getattr(getattr(turn, "_runner", None), "_evict_cached_agent", None)
            if live is not None and callable(evict):
                try:
                    evict(live.route, release_after_turn=True)
                except Exception:
                    logger.debug("one-turn agent cache drop failed", exc_info=True)
        ref = SessionRef(authority.profile_id, session_id)
        info = {**agent_inventory(agent), **local_session_info(authority, ref)}
        if one_turn and live is not None:
            try:
                runner = getattr(authority, "runner", None) or turn._runner
                policy = policy_for_source(runner, live.source)
            except Exception:
                logger.debug("one-turn policy route unavailable", exc_info=True)
                policy = None
            if policy is not None:
                config, info["model"] = policy.effective(authority, secrets=False)
                section = config.get("model")
                provider = section.get("provider") if isinstance(section, dict) else None
                if provider:
                    info["provider"] = provider
        turn._publish_execution("session.info", info)

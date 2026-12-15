"""Session-open retries are idempotent even when a retiring owner loses its first reply."""
import asyncio
from contextlib import asynccontextmanager
import types

import pytest

from hermes_cli.gateway_client import (
    DISCONNECTED, GatewayClientError, GatewayRPCError, GatewayUnavailableError,
)
from hermes_cli.gateway_connection import GatewayConnection
from hermes_cli.gateway_session_store import GatewaySessionStore
from tests.hermes_cli.test_cli_owner_restart_wait import _snapshot


@pytest.fixture
def session_owner(monkeypatch):
    import hermes_cli.gateway_owner_restart as restart
    monkeypatch.setattr(restart, "restart_wait_budget", lambda: 30.0)
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: 0)
    monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)

    class Owner:
        def __init__(self):
            self.events = asyncio.Queue()
            self.requests = []
            self.committed = {}

        async def rpc(self, method, *, _timeout=None, **params):
            if method == "runtime.describe":
                return {"session_create": {"parameters": []}}
            assert method == "session.create"
            self.requests.append(dict(params))
            request_id = params["request_id"]
            if len(self.requests) == 1:
                self.committed[request_id] = _snapshot("local-committed-before-stop")
                raise GatewayClientError(DISCONNECTED)
            if len(self.requests) == 2:
                raise GatewayUnavailableError("Gateway starting", "starting", "not_ready")
            return self.committed[request_id]

    owner = Owner()

    @asynccontextmanager
    async def connect():
        yield owner

    connection = GatewayConnection(connect=connect)
    connection.start(5)
    store = GatewaySessionStore(connection)
    yield store, owner
    store.connection.close()
    if store.connection is not connection:
        connection.close()


def test_first_lost_reply_waits_for_successor_and_reuses_committed_request(session_owner, capsys):
    from hermes_cli.gateway_owner_restart import through_owner_restart
    store, owner = session_owner
    cli = types.SimpleNamespace()
    sid = through_owner_restart(cli, store, lambda: store.create({"model": "m"}))
    assert sid == "local-committed-before-stop"
    assert len(owner.requests) == 3
    assert all(params == owner.requests[0] for params in owner.requests)
    assert len(owner.committed) == 1
    assert store.retry is None
    assert capsys.readouterr().err.count("Hermes is restarting") == 1


def test_plain_wait_keeps_unknown_outcome_protection():
    from hermes_cli.gateway_owner_restart import wait_for_successor
    attempts, notices = [], []

    def lost(_remaining):
        attempts.append(True)
        raise GatewayClientError(DISCONNECTED)

    with pytest.raises(GatewayClientError, match="turn outcome is unknown"):
        wait_for_successor(lost, announce=lambda: notices.append(True), budget=1)
    assert attempts == [True] and notices == []


@pytest.mark.parametrize("reason", ["invalid_params", "unauthorized", "policy_mismatch"])
def test_explicit_nonrestart_refusal_is_not_retried(reason):
    from hermes_cli.gateway_owner_restart import through_owner_restart
    store = types.SimpleNamespace(connection=object(), retry=None)
    attempts = []

    def refused():
        attempts.append(True)
        raise GatewayRPCError(reason)

    with pytest.raises(GatewayRPCError, match=reason):
        through_owner_restart(types.SimpleNamespace(), store, refused)
    assert attempts == [True] and store.retry is None


def test_initial_transport_wait_has_a_deadline(monkeypatch):
    from hermes_cli.gateway_owner_restart import wait_for_successor
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: 0)
    ticks = iter([0, 0, 1, 1, 3, 3, 3])
    attempts = []

    def lost(_remaining):
        attempts.append(True)
        raise GatewayClientError(DISCONNECTED)

    with pytest.raises(GatewayClientError) as failure:
        wait_for_successor(lost, announce=lambda: None, budget=2,
                           clock=lambda: next(ticks), retry_initial_transport=True)
    assert str(failure.value) != DISCONNECTED
    assert len(attempts) == 2


def test_keyboard_interrupt_before_wait_is_not_swallowed():
    from hermes_cli.gateway_owner_restart import through_owner_restart
    store = types.SimpleNamespace(connection=object(), retry=None)

    def interrupted():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        through_owner_restart(types.SimpleNamespace(), store, interrupted)
    assert store.retry is None


def test_keyboard_interrupt_after_first_loss_stops_wait(monkeypatch, capsys):
    from hermes_cli.gateway_owner_restart import SuccessorWaitStopped, through_owner_restart
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: 0)
    store = types.SimpleNamespace(connection=object(), retry=None)
    attempts = []

    def interrupted():
        attempts.append(True)
        if len(attempts) == 1:
            raise GatewayClientError(DISCONNECTED)
        raise KeyboardInterrupt

    with pytest.raises(SuccessorWaitStopped):
        through_owner_restart(types.SimpleNamespace(), store, interrupted)
    assert len(attempts) == 2 and store.retry is None
    assert capsys.readouterr().err.count("Hermes is restarting") == 1

"""On-demand (lazy) built-in MCP startup coverage.

Built-in MCP servers (email/memory/rag/image_gen/builtin_browser) boot in a
zero-process *standby* state by default (ODYSSEUS_BUILTIN_MCP_LAZY=1):

  * registration never spawns a subprocess; tool schemas come from the bundled
    ``src/builtin_mcp_catalog.json`` (refreshed from live discovery once the
    server actually connects),
  * the first tool call single-flights the real stdio connect under a lock,
    preserves the sealed standby incarnation across the standby -> connected
    transition, and persists discovered schemas into
    ``$ODYSSEUS_DATA_DIR/local/builtin_mcp_schemas.json``,
  * a hanging connect is bounded by ODYSSEUS_BUILTIN_MCP_START_TIMEOUT_S with
    an actionable error, a failing precheck never reaches connect_server, and
    an idle connection returns to standby after ODYSSEUS_BUILTIN_MCP_IDLE_TTL_S
    with a fresh incarnation,
  * crashes reconnect through the standby launcher (including builtin_browser)
    and rotate the incarnation,
  * ODYSSEUS_BUILTIN_MCP_LAZY=0 keeps the legacy eager startup.

Everything here is hermetic: ``McpManager.connect_server`` is replaced by a
fixture that simulates a successful stdio boot (no npm/chromium/python
subprocesses), ``_do_call`` runs against a fake session, and ODYSSEUS_DATA_DIR
is pointed at ``tmp_path`` so the schema cache never leaves the test's private
directory.
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import builtin_mcp
from src.mcp_manager import McpManager, _persist_builtin_tool_catalog

CATALOG_PATH = Path(__file__).resolve().parent.parent / "src" / "builtin_mcp_catalog.json"

# Simulated live-discovered tool list for a connected built-in. Deliberately
# smaller than the bundled email catalog so tests can prove the schema cache
# reflects the *live* discovery rather than the bundled catalog.
FAKE_TOOLS = [
    {
        "name": "list_emails",
        "description": "List emails (fixture discovery)",
        "input_schema": {
            "type": "object",
            "properties": {"limit": {"type": "integer"}},
        },
    },
    {
        "name": "send_email",
        "description": "Send an email (fixture discovery)",
        "input_schema": {
            "type": "object",
            "properties": {"to": {"type": "string"}},
            "required": ["to"],
        },
    },
]

STANDBY_SERVER_IDS = {"image_gen", "memory", "rag", "email", "builtin_browser"}

# Live-discovered tool list for the browser built-in reconnect test.
BROWSER_FIXTURE_TOOLS = [
    {
        "name": "browser_close",
        "description": "Close the page (fixture discovery)",
        "input_schema": {"type": "object", "properties": {}},
    },
]


class FakeSession:
    """Stand-in for an MCP ClientSession: no subprocess, deterministic reply."""

    def __init__(self):
        self.calls = []

    async def call_tool(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        return SimpleNamespace(
            content=[SimpleNamespace(text="fixture result")], isError=False
        )


class RecordingManager:
    """Records what register_builtin_servers would launch, without connecting."""

    def __init__(self):
        self.launches = {}
        self.standby = []
        self.holds = []

    async def connect_server(self, **kwargs):
        self.launches[kwargs["server_id"]] = kwargs
        return True

    async def hold_owned_connection(self, server_id):
        self.holds.append(server_id)

    def register_standby_builtin(self, **kwargs):
        self.standby.append(kwargs["server_id"])


def install_fake_connect(manager, *, gate=None, calls=None, hang=False, tools=None):
    """Return a connect_server stand-in that simulates a successful stdio boot.

    The fake performs the same manager-side side effects the real stdio path
    performs for built-ins: register the resource connection (which preserves
    the sealed standby incarnation when the endpoints match) and persist the
    discovered tool catalog under ODYSSEUS_DATA_DIR. ``*args`` absorbs the
    bound ``self`` when patched onto the class.
    """
    recorded = calls if calls is not None else []
    discovered = tools if tools is not None else FAKE_TOOLS

    async def fake_connect_server(*args, **kwargs):
        server_id = kwargs["server_id"]
        recorded.append(server_id)
        if hang:
            # Simulate a wedged subprocess handshake: never returns on its own.
            await asyncio.sleep(3600)
            return True
        if gate is not None:
            gate["started"].set()
            await gate["release"].wait()
        session = FakeSession()
        manager._sessions[server_id] = session
        manager._tools[server_id] = [dict(tool) for tool in discovered]
        manager._connections[server_id] = {
            "status": "connected",
            "name": kwargs.get("name", server_id),
            "transport": "stdio",
            "tool_count": len(discovered),
            "identity": "",
        }
        manager._register_resource_connection(server_id, session)
        _persist_builtin_tool_catalog(server_id, manager._tools[server_id])
        manager._generation += 1
        return True

    return fake_connect_server


async def _shutdown_manager(manager):
    """Close fixture connections and cancel leftover owner/reaper tasks."""
    for server_id in list(manager._sessions):
        await manager.disconnect_server(server_id)
    leftovers = [
        task for task in list(manager._owner_tasks.values()) if not task.done()
    ]
    for task in leftovers:
        task.cancel()
    if leftovers:
        await asyncio.gather(*leftovers, return_exceptions=True)
    for task in list(manager._idle_reaper_tasks.values()):
        if not task.done():
            task.cancel()


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    """Per-test data dir and fast lifecycle knobs; reapers stay disabled."""
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ODYSSEUS_BUILTIN_MCP_LAZY", "1")
    # 0 disables idle reaping so unrelated tests never leave pending reaper
    # tasks behind; the reaper test opts back in with a short TTL.
    monkeypatch.setenv("ODYSSEUS_BUILTIN_MCP_IDLE_TTL_S", "0")
    # Keep the Playwright cache directory inside the private test tree.
    monkeypatch.setenv("ODYSSEUS_BROWSER_MCP_CACHE", str(tmp_path / "browser-cache"))
    monkeypatch.delenv("ODYSSEUS_DISABLE_MCP", raising=False)
    monkeypatch.delenv("ODYSSEUS_BROWSER_MCP_REQUIRE_CACHE", raising=False)
    monkeypatch.setattr(builtin_mcp, "MCP_DISABLED", False)
    monkeypatch.setattr(builtin_mcp, "BROWSER_MCP_REQUIRE_CACHE", False)
    monkeypatch.setattr(builtin_mcp, "_find_npx", lambda: "npx-fixture")
    return tmp_path


@pytest.fixture
async def lazy_manager(isolated_env):
    manager = McpManager()
    try:
        yield manager
    finally:
        await _shutdown_manager(manager)


def _register_email_standby(manager, tmp_path):
    manager.register_standby_builtin(
        server_id="email",
        name="Built-in: Email",
        command=sys.executable,
        args=[str(tmp_path / "email_server.py")],
        env={},
    )


# ---------------------------------------------------------------------------
# 1. Lazy registration: standby state, catalog schemas, deterministic identity
# ---------------------------------------------------------------------------

async def test_lazy_registration_registers_standby_without_spawning(
    monkeypatch, lazy_manager, isolated_env, tmp_path
):
    manager = lazy_manager

    async def forbidden_connect(*args, **kwargs):
        raise AssertionError(
            f"lazy registration must not connect any server: {kwargs}"
        )

    async def forbidden_subprocess(*args, **kwargs):
        raise AssertionError("lazy registration must not spawn subprocesses")

    monkeypatch.setattr(McpManager, "connect_server", forbidden_connect)
    monkeypatch.setattr(
        builtin_mcp.asyncio, "create_subprocess_exec", forbidden_subprocess
    )

    await builtin_mcp.register_builtin_servers(manager)

    # Every built-in is registered, in standby, with zero live sessions.
    assert STANDBY_SERVER_IDS <= set(manager._builtin_launchers)
    for server_id in STANDBY_SERVER_IDS:
        assert manager.get_server_status(server_id)["status"] == "standby"
    assert manager._sessions == {}
    assert manager._stacks == {}

    # Standby schemas are loaded from the bundled catalog, not discovered.
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    assert [tool["name"] for tool in manager._tools["email"]] == [
        tool["name"] for tool in catalog["email"]
    ]
    assert manager._tools["builtin_browser"]  # NPX built-in also preloaded

    # Email + browser participate in the native function-calling contract;
    # the code-block built-ins (memory/rag/image_gen) stay out of the schemas.
    qualified = {
        schema["function"]["name"] for schema in manager.get_all_openai_schemas()
    }
    assert {f"mcp__email__{tool['name']}" for tool in catalog["email"]} <= qualified
    assert {
        f"mcp__builtin_browser__{tool['name']}" for tool in catalog["builtin_browser"]
    } <= qualified
    for skipped in ("memory", "rag", "image_gen"):
        assert not any(
            name.startswith(f"mcp__{skipped}__") for name in qualified
        ), skipped

    # Deterministic standby resource identity for a catalog-listed tool.
    identity = manager.resource_identity("mcp__email__list_emails")
    assert identity is not None
    # Stable across repeated lookups while the server stays in standby.
    assert identity == manager.resource_identity("mcp__email__list_emails")
    assert identity.namespace == "mcp"
    assert identity.endpoint_id == "stdio:email"
    assert identity.server_id == "email"
    assert identity.tool_id == "mcp__email__list_emails"
    assert identity.external is True
    assert identity.incarnation == manager._standby_incarnations["email"][1]
    # Tools outside the standby catalog do not resolve.
    assert manager.resource_identity("mcp__email__not_a_real_tool") is None


# ---------------------------------------------------------------------------
# 2. Concurrent call_tool: single-flight connect, incarnation preservation,
#    schema-cache refresh
# ---------------------------------------------------------------------------

async def test_concurrent_call_tool_connects_once_and_preserves_sealed_incarnation(
    monkeypatch, lazy_manager, isolated_env, tmp_path
):
    manager = lazy_manager
    _register_email_standby(manager, tmp_path)
    sealed_incarnation = manager._standby_incarnations["email"][1]
    sealed_identity = manager.resource_identity("mcp__email__list_emails")
    assert sealed_identity is not None
    assert sealed_identity.incarnation == sealed_incarnation

    gate = {"started": asyncio.Event(), "release": asyncio.Event()}
    connect_calls = []
    monkeypatch.setattr(
        McpManager,
        "connect_server",
        install_fake_connect(manager, gate=gate, calls=connect_calls),
    )

    do_call_names = []
    real_do_call = manager._do_call

    async def spy_do_call(session, tool_name, arguments):
        do_call_names.append(tool_name)
        return await real_do_call(session, tool_name, arguments)

    monkeypatch.setattr(manager, "_do_call", spy_do_call)

    qualified = "mcp__email__list_emails"
    first = asyncio.create_task(manager.call_tool(qualified, {"limit": 5}))
    second = asyncio.create_task(manager.call_tool(qualified, {"limit": 5}))
    await asyncio.wait_for(gate["started"].wait(), timeout=5)
    # Give the second caller a chance to reach the single-flight lock. While
    # the first connect is wedged, it must park on the lock, not connect again.
    await asyncio.sleep(0.05)
    assert connect_calls == ["email"]
    assert manager._connect_locks["email"].locked()
    assert not first.done() and not second.done()

    gate["release"].set()
    results = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)

    # Exactly one connect_server for two concurrent calls; both calls executed.
    assert connect_calls == ["email"]
    assert sorted(do_call_names) == ["list_emails", "list_emails"]
    for result in results:
        assert result["exit_code"] == 0
        assert result["stdout"] == "fixture result"
    assert manager.get_server_status("email")["status"] == "connected"

    # The sealed standby incarnation survives the standby -> connected
    # transition instead of being rotated away.
    record = manager._resource_connections["email"]
    assert record[1] == sealed_incarnation
    identity = manager.resource_identity(qualified)
    assert identity is not None
    assert identity.incarnation == sealed_incarnation
    assert identity == sealed_identity

    # Live discovery refreshed the on-demand schema cache under
    # ODYSSEUS_DATA_DIR (fixture tools, not the bundled catalog).
    cache_path = tmp_path / "data" / "local" / "builtin_mcp_schemas.json"
    assert cache_path.is_file()
    persisted = json.loads(cache_path.read_text(encoding="utf-8"))
    assert [tool["name"] for tool in persisted["email"]] == [
        tool["name"] for tool in FAKE_TOOLS
    ]
    assert persisted["email"][0]["description"] == FAKE_TOOLS[0]["description"]


# ---------------------------------------------------------------------------
# 3. Startup timeout: actionable error, 'timeout' status, no hung task left
# ---------------------------------------------------------------------------

async def test_start_timeout_is_actionable_and_marks_status(
    monkeypatch, lazy_manager, isolated_env, tmp_path
):
    monkeypatch.setenv("ODYSSEUS_BUILTIN_MCP_START_TIMEOUT_S", "0.05")
    manager = lazy_manager
    _register_email_standby(manager, tmp_path)

    connect_calls = []
    monkeypatch.setattr(
        McpManager,
        "connect_server",
        install_fake_connect(manager, calls=connect_calls, hang=True),
    )

    result = await manager.call_tool("mcp__email__list_emails", {})

    assert result["exit_code"] == 1
    assert "ODYSSEUS_BUILTIN_MCP_START_TIMEOUT_S" in result["error"]
    status = manager.get_server_status("email")
    assert status["status"] == "timeout"
    assert "ODYSSEUS_BUILTIN_MCP_START_TIMEOUT_S" in status["error"]
    # The connect was attempted exactly once and then torn down.
    assert connect_calls == ["email"]
    assert "email" not in manager._sessions
    assert all(task.done() for task in manager._owner_tasks.values())


# ---------------------------------------------------------------------------
# 4. Precheck failure: fail fast, never invoke connect_server
# ---------------------------------------------------------------------------

async def test_precheck_failure_fails_fast_without_connecting(
    monkeypatch, lazy_manager, isolated_env, tmp_path
):
    manager = lazy_manager
    precheck_message = (
        "Built-in: Browser is not available.\n"
        "  Reason: npm package '@playwright/mcp@latest' is not installed."
    )

    async def failing_precheck():
        return precheck_message

    manager.register_standby_builtin(
        server_id="builtin_browser",
        name="Built-in: Browser",
        command="npx-fixture",
        args=["-y", "@playwright/mcp@latest", "--headless"],
        env=None,
        describe_env_identity=True,
        precheck=failing_precheck,
    )

    connect_calls = []

    async def forbidden_connect(*args, **kwargs):
        connect_calls.append(kwargs.get("server_id"))
        raise AssertionError(
            "connect_server must not run when the precheck fails"
        )

    monkeypatch.setattr(McpManager, "connect_server", forbidden_connect)

    result = await manager.call_tool("mcp__builtin_browser__browser_close", {})

    assert result["exit_code"] == 1
    assert result["error"] == precheck_message
    assert connect_calls == []
    status = manager.get_server_status("builtin_browser")
    assert status["status"] == "error"
    assert status["error"] == precheck_message


# ---------------------------------------------------------------------------
# 5. Idle reaper: connected built-in returns to standby with a fresh incarnation
# ---------------------------------------------------------------------------

async def test_idle_reaper_restores_standby_with_fresh_incarnation(
    monkeypatch, lazy_manager, isolated_env, tmp_path
):
    monkeypatch.setenv("ODYSSEUS_BUILTIN_MCP_IDLE_TTL_S", "0.05")
    manager = lazy_manager
    _register_email_standby(manager, tmp_path)

    connect_calls = []
    monkeypatch.setattr(
        McpManager,
        "connect_server",
        install_fake_connect(manager, calls=connect_calls),
    )

    ok, err = await manager.ensure_builtin_connected("email")
    assert ok, err
    assert connect_calls == ["email"]
    connected_incarnation = manager._resource_connections["email"][1]
    assert manager.get_server_status("email")["status"] == "connected"

    # Wait well past the idle TTL; the reaper must disconnect and re-standby.
    await asyncio.sleep(0.3)

    assert connect_calls == ["email"]  # no reconnect storms
    assert "email" not in manager._sessions
    status = manager.get_server_status("email")
    assert status["status"] == "standby"
    fresh = manager._standby_incarnations.get("email")
    assert fresh is not None
    assert fresh[1] != connected_incarnation
    identity = manager.resource_identity("mcp__email__list_emails")
    assert identity is not None
    assert identity.incarnation == fresh[1]
    # Standby schemas survive the round trip via the persisted cache.
    assert [tool["name"] for tool in manager._tools["email"]] == [
        tool["name"] for tool in FAKE_TOOLS
    ]


# ---------------------------------------------------------------------------
# 6. _reconnect_builtin for standby-registered servers (incl. builtin_browser)
# ---------------------------------------------------------------------------

async def test_reconnect_builtin_rotates_incarnation_after_crash(
    monkeypatch, lazy_manager, isolated_env, tmp_path
):
    manager = lazy_manager
    _register_email_standby(manager, tmp_path)

    connect_calls = []
    monkeypatch.setattr(
        McpManager,
        "connect_server",
        install_fake_connect(manager, calls=connect_calls),
    )

    qualified = "mcp__email__list_emails"
    assert await manager.ensure_builtin_connected("email") == (True, None)
    first_incarnation = manager.resource_identity(qualified).incarnation
    assert first_incarnation == manager._resource_connections["email"][1]

    # The subprocess "dies": the session vanishes while the manager still
    # believes the server is live.
    manager._sessions.pop("email")
    assert manager.resource_identity(qualified) is None

    assert await manager._reconnect_builtin("email") is True
    assert connect_calls == ["email", "email"]
    assert manager.get_server_status("email")["status"] == "connected"
    assert "email" in manager._sessions

    # Reconnection rotates the incarnation: bindings pinned to the crashed
    # process can no longer authenticate.
    second_incarnation = manager.resource_identity(qualified).incarnation
    assert second_incarnation is not None
    assert second_incarnation != first_incarnation
    assert second_incarnation == manager._resource_connections["email"][1]


async def test_reconnect_builtin_works_for_standby_browser_builtin(
    monkeypatch, lazy_manager, isolated_env, tmp_path
):
    # A precheck-passing npx path so the real browser precheck succeeds
    # without any Node.js installation.
    monkeypatch.setattr(builtin_mcp, "_find_npx", lambda: sys.executable)
    manager = lazy_manager

    connect_calls = []
    monkeypatch.setattr(
        McpManager,
        "connect_server",
        install_fake_connect(
            manager, calls=connect_calls, tools=BROWSER_FIXTURE_TOOLS
        ),
    )

    await builtin_mcp.register_builtin_servers(manager)
    assert manager.get_server_status("builtin_browser")["status"] == "standby"

    qualified = "mcp__builtin_browser__browser_close"
    ok, err = await manager.ensure_builtin_connected("builtin_browser")
    assert ok, err
    first_incarnation = manager.resource_identity(qualified).incarnation
    assert first_incarnation is not None

    manager._sessions.pop("builtin_browser")  # simulated crash
    assert await manager._reconnect_builtin("builtin_browser") is True

    second_incarnation = manager.resource_identity(qualified).incarnation
    assert second_incarnation is not None
    assert second_incarnation != first_incarnation
    assert manager.get_server_status("builtin_browser")["status"] == "connected"
    assert connect_calls == ["builtin_browser", "builtin_browser"]


# ---------------------------------------------------------------------------
# 7. ODYSSEUS_BUILTIN_MCP_LAZY=0 keeps eager startup
# ---------------------------------------------------------------------------

async def test_lazy_flag_zero_keeps_eager_startup(
    monkeypatch, isolated_env, tmp_path
):
    monkeypatch.setenv("ODYSSEUS_BUILTIN_MCP_LAZY", "0")
    manager = RecordingManager()

    # Collapse the built-in 3s NPX stagger without slowing the test down.
    recorded_sleeps = []
    real_sleep = asyncio.sleep

    async def fast_sleep(delay, *args, **kwargs):
        recorded_sleeps.append(delay)
        return await real_sleep(0)

    monkeypatch.setattr(builtin_mcp.asyncio, "sleep", fast_sleep)

    spawned = []

    def spawn(coro):
        task = asyncio.create_task(coro)
        spawned.append(task)
        return task

    monkeypatch.setattr(builtin_mcp, "_spawn_bg", spawn)

    await builtin_mcp.register_builtin_servers(manager)
    await asyncio.wait_for(asyncio.gather(*spawned), timeout=10)

    # Eager mode connects every built-in up front and registers no standby.
    assert manager.standby == []
    assert set(manager.launches) == STANDBY_SERVER_IDS
    for server_id in ("image_gen", "memory", "rag", "email"):
        launch = manager.launches[server_id]
        assert launch["transport"] == "stdio"
        assert launch["describe_env_identity"] is False
    browser_launch = manager.launches["builtin_browser"]
    assert browser_launch["command"] == "npx-fixture"
    assert browser_launch.get("describe_env_identity", True) is True
    assert 3 in recorded_sleeps  # the NPX stagger still runs, just fast
    # Successful eager connects hand the owner task to hold_owned_connection.
    assert set(manager.holds) == STANDBY_SERVER_IDS


async def test_lazy_flag_one_registers_standby_and_never_connects(
    monkeypatch, isolated_env, tmp_path
):
    monkeypatch.setenv("ODYSSEUS_BUILTIN_MCP_LAZY", "1")
    manager = RecordingManager()

    await builtin_mcp.register_builtin_servers(manager)

    # The flag flips behavior on the same registration entry point: standby
    # registrations only, zero connects, zero held connections.
    assert manager.launches == {}
    assert manager.holds == []
    assert set(manager.standby) == STANDBY_SERVER_IDS
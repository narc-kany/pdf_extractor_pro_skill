"""MCP client router: breaker -> token bucket -> adaptive limiter -> hedge -> typed fallback.

Every external I/O call goes through :meth:`MCPClientRouter.dispatch` (Rule 4):

    bucket.acquire()            token bucket (per server, refill r, capacity C)
    limiter.slot()              Little's-Law governed AIMD pool (max 16 workers)
    breaker.call()              EWMA failure-rate breaker (threshold 0.05)
    retry                       decorrelated-jitter backoff; 429 honours Retry-After

Credentials and endpoints are resolved ONLY from environment variables (Rule 5): the manifest
stores variable *names* (``endpoint_env``), never values. Transports:

* ``McpSdkTransport``   - real MCP over stdio / streamable HTTP using the ``mcp`` SDK.
* ``InProcessMCPTransport`` - deterministic fake (handlers, latency, failure and 429 injection).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import tempfile
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, BinaryIO, Awaitable, Callable, Final, Protocol

from scripts.circuit_breaker import BreakerConfig, BreakerRegistry, BreakerState, CircuitBreaker
from scripts.concurrency_controller import (
    AdaptiveConcurrencyLimiter, LittlesLawGovernor, TokenBucket, decorrelated_jitter, execute_with_hedge, parse_retry_after,
)
from scripts.telemetry_logger import DEFAULT_HUB, TelemetryHub
from tools.mcp_schemas import FailurePolicy, FallbackEnvelope, SinkResult, SourceDescriptor, ToolResult

__all__ = [
    "HardAbortError", "ToolInvocationError", "ToolHttpError", "MCPTransport", "InProcessMCPTransport", "McpSdkTransport",
    "ToolSettings", "ServerSettings", "RouterConfig", "MCPClientRouter", "SourceConnector", "TokenProvider", "EnvTokenProvider",
    "fetch_binary", "env_required", "PROTOCOL_VERSION", "DEFAULT_SKILL_JSON",
]

PROTOCOL_VERSION: Final = "2025-11-25"
DEFAULT_SKILL_JSON: Final = Path(__file__).resolve().parent.parent / "skill.json"
CHUNK_BYTES: Final = 4 * 1024 * 1024
SPOOL_MAX: Final = 64 * 1024 * 1024


class HardAbortError(Exception):
    """Raised when a HARD_ABORT tool cannot be served (circuit open / retries exhausted)."""


class ToolInvocationError(Exception):
    def __init__(self, tool: str, message: str) -> None:
        self.tool = tool
        super().__init__(f"{tool}: {message}")


class ToolHttpError(Exception):
    def __init__(self, status: int, message: str = "", retry_after_s: float | None = None) -> None:
        self.status, self.retry_after_s = status, retry_after_s
        super().__init__(f"HTTP {status} {message}".strip())


def env_required(name: str) -> str:
    """Resolve a required environment variable (never hardcode endpoints or secrets)."""
    val = os.environ.get(name)
    if not val:
        raise ToolInvocationError("config", f"environment variable {name} is not set")
    return val


class TokenProvider(Protocol):
    async def get_token(self) -> str: ...


class EnvTokenProvider:
    def __init__(self, var: str) -> None:
        self.var = var

    async def get_token(self) -> str:
        return env_required(self.var)


class MCPTransport(Protocol):
    async def call(self, server_id: str, tool: str, arguments: dict[str, Any], *, timeout_s: float) -> dict[str, Any]: ...

    async def close(self) -> None: ...


# ---------------------------------------------------------------- configuration
@dataclass(frozen=True)
class ServerSettings:
    server_id: str
    transport: str = "stdio"
    endpoint_env: str | None = None
    command: str | None = None
    args: tuple[str, ...] = ()
    env_passthrough: tuple[str, ...] = ()
    token_env: str | None = None
    rate_per_s: float = 10.0
    burst: float = 20.0
    c_min: int = 1
    c_max: int = 16
    c_init: int = 4
    breaker: BreakerConfig = field(default_factory=BreakerConfig)


@dataclass(frozen=True)
class ToolSettings:
    server_id: str
    default_timeout_ms: int = 30_000
    idempotent: bool = True
    failure_policy: FailurePolicy = FailurePolicy.DEGRADE_WITH_FALLBACK
    hedge_after_ms: float | None = None
    max_attempts: int = 4


@dataclass(frozen=True)
class RouterConfig:
    servers: dict[str, ServerSettings]
    tools: dict[str, ToolSettings]

    @classmethod
    def from_skill_json(cls, path: str | Path = DEFAULT_SKILL_JSON) -> "RouterConfig":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        servers: dict[str, ServerSettings] = {}
        for sid, s in data["mcp_servers"].items():
            b = s.get("circuit_breaker", {})
            servers[sid] = ServerSettings(
                server_id=sid, transport=s["transport"], endpoint_env=s.get("endpoint_env"), command=s.get("command"),
                args=tuple(s.get("args", ())), env_passthrough=tuple(s.get("env_passthrough", ())), token_env=s.get("token_env"),
                rate_per_s=s["rate_limit"]["rate_per_s"], burst=s["rate_limit"]["burst"],
                c_min=s["concurrency"]["c_min"], c_max=s["concurrency"]["c_max"], c_init=s["concurrency"]["c_init"],
                breaker=BreakerConfig(**b) if b else BreakerConfig())
        tools = {
            name: ToolSettings(server_id=t["server_id"], default_timeout_ms=t["default_timeout_ms"], idempotent=t["idempotent"],
                               failure_policy=FailurePolicy(t["default_failure_policy"]), hedge_after_ms=t.get("hedge_after_ms"),
                               max_attempts=t.get("max_attempts", 4))
            for name, t in data["tools"].items()}
        return cls(servers, tools)

    @classmethod
    def default(cls) -> "RouterConfig":
        return cls.from_skill_json(DEFAULT_SKILL_JSON)

    def with_tool(self, name: str, settings: ToolSettings) -> "RouterConfig":
        return RouterConfig(self.servers, {**self.tools, name: settings})


# ---------------------------------------------------------------- transports
class InProcessMCPTransport:
    """Deterministic fake MCP: ``set_handler``, ``set_latency``, ``set_failure``, 429 storms."""

    def __init__(self) -> None:
        self._handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]] = {}
        self._latency: dict[str, float] = {}
        self._failures: dict[str, list[BaseException]] = {}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.in_flight = 0
        self.max_in_flight = 0

    def set_handler(self, tool: str, fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]) -> None:
        self._handlers[tool] = fn

    def set_latency(self, tool: str, seconds: float) -> None:
        self._latency[tool] = seconds

    def set_failure(self, tool: str, exc: BaseException, times: int = 1) -> None:
        self._failures.setdefault(tool, []).extend([exc] * times)

    def storm_429(self, tool: str, times: int, retry_after_s: float | None = 0.01) -> None:
        self.set_failure(tool, ToolHttpError(429, "Too Many Requests", retry_after_s), times)

    async def call(self, server_id: str, tool: str, arguments: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        self.calls.append((server_id, tool, dict(arguments)))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self._latency.get(tool, 0.0))
            queue = self._failures.get(tool)
            if queue:
                raise queue.pop(0)
            handler = self._handlers.get(tool)
            if handler is None:
                raise ToolInvocationError(tool, "no handler registered")
            out = handler(arguments)
            return await out if asyncio.iscoroutine(out) else out  # type: ignore[return-value]
        finally:
            self.in_flight -= 1

    async def close(self) -> None:
        return None


class McpSdkTransport:
    """Real MCP client over stdio or streamable HTTP (``mcp`` SDK), one session per server."""

    def __init__(self, servers: dict[str, ServerSettings], token_providers: dict[str, TokenProvider] | None = None) -> None:
        self._servers = servers
        self._tokens = token_providers or {}
        self._stack = AsyncExitStack()
        self._sessions: dict[str, Any] = {}
        self._lock = asyncio.Lock()

    async def _session(self, server_id: str) -> Any:
        async with self._lock:
            if server_id in self._sessions:
                return self._sessions[server_id]
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            from mcp.client.streamable_http import streamablehttp_client

            s = self._servers[server_id]
            if s.transport == "stdio":
                if not s.command:
                    raise ToolInvocationError(server_id, "stdio server has no command in skill.json")
                env = {k: os.environ[k] for k in s.env_passthrough if k in os.environ}
                params = StdioServerParameters(command=s.command, args=list(s.args), env={**os.environ, **env})
                read, write = await self._stack.enter_async_context(stdio_client(params))
            elif s.transport == "streamable_http":
                url = env_required(s.endpoint_env or "")
                headers: dict[str, str] = {}
                provider = self._tokens.get(server_id) or (EnvTokenProvider(s.token_env) if s.token_env else None)
                if provider is not None:
                    headers["Authorization"] = f"Bearer {await provider.get_token()}"
                read, write, _ = await self._stack.enter_async_context(streamablehttp_client(url, headers=headers or None))
            else:
                raise ToolInvocationError(server_id, f"unsupported transport {s.transport}")
            session = await self._stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            self._sessions[server_id] = session
            return session

    async def call(self, server_id: str, tool: str, arguments: dict[str, Any], *, timeout_s: float) -> dict[str, Any]:
        session = await self._session(server_id)
        result = await asyncio.wait_for(session.call_tool(tool, arguments), timeout=timeout_s)
        if getattr(result, "isError", False):
            text = " ".join(getattr(c, "text", "") for c in result.content)
            status = 429 if "429" in text else 500 if "5" == text[:1] else 400
            raise ToolHttpError(status, text[:300])
        structured = getattr(result, "structuredContent", None)
        if isinstance(structured, dict):
            return structured
        text = "".join(getattr(c, "text", "") for c in result.content)
        try:
            val = json.loads(text)
            return val if isinstance(val, dict) else {"result": val}
        except ValueError:
            return {"text": text}

    async def close(self) -> None:
        await self._stack.aclose()
        self._sessions.clear()


# ---------------------------------------------------------------- router
class MCPClientRouter:
    def __init__(self, transport: MCPTransport, config: RouterConfig | None = None, *, hub: TelemetryHub = DEFAULT_HUB,
                 rng: random.Random | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.transport = transport
        self._sleep = sleep
        self.config = config or RouterConfig.default()
        self.hub = hub
        self._rng = rng or random.Random(0x5EED)
        self._clock = clock
        self.breakers = BreakerRegistry({k: v.breaker for k, v in self.config.servers.items()}, clock=clock, rng=self._rng)
        self.limiters: dict[str, AdaptiveConcurrencyLimiter] = {}
        self.buckets: dict[str, TokenBucket] = {}

    def _limiter(self, server_id: str) -> AdaptiveConcurrencyLimiter:
        if server_id not in self.limiters:
            s = self.config.servers[server_id]
            self.limiters[server_id] = AdaptiveConcurrencyLimiter(
                server_id, c_min=s.c_min, c_max=s.c_max, c_init=s.c_init,
                governor=LittlesLawGovernor(s.c_min, s.c_max, c_init=s.c_init), clock=self._clock)
        return self.limiters[server_id]

    def _bucket(self, server_id: str) -> TokenBucket:
        if server_id not in self.buckets:
            s = self.config.servers[server_id]
            self.buckets[server_id] = TokenBucket(s.rate_per_s, s.burst, clock=self._clock)
        return self.buckets[server_id]

    def breaker(self, server_id: str) -> CircuitBreaker:
        return self.breakers.get(server_id)

    @staticmethod
    def _is_failure(exc: BaseException) -> bool:
        if isinstance(exc, ToolHttpError):
            return exc.status >= 500 or exc.status == 429
        return not isinstance(exc, ToolInvocationError)

    async def dispatch(self, tool: str, arguments: dict[str, Any], *, timeout_ms: int | None = None) -> ToolResult:
        ts = self.config.tools.get(tool)
        if ts is None:
            raise ToolInvocationError(tool, "tool is not declared in skill.json")
        server_id = ts.server_id
        breaker, limiter, bucket = self.breaker(server_id), self._limiter(server_id), self._bucket(server_id)
        timeout_s = (timeout_ms or ts.default_timeout_ms) / 1000.0
        t0 = time.perf_counter()
        prev_sleep = 0.05
        last_exc: BaseException | None = None

        def fallback(reason: str) -> FallbackEnvelope:
            snap = breaker.snapshot()
            return FallbackEnvelope(tool=tool, reason=reason, breaker_state=snap.state.value, retry_after_s=snap.retry_after_s or None)

        async def single() -> dict[str, Any]:
            await bucket.acquire(max_wait_s=max(timeout_s, 1.0))
            async with limiter.slot() as handle:
                try:
                    return await self.transport.call(server_id, tool, arguments, timeout_s=timeout_s)
                except ToolHttpError as exc:
                    if exc.status == 429:
                        handle.throttled = True
                        bucket.penalize(exc.retry_after_s or 0.5)
                    raise
                except asyncio.TimeoutError:
                    handle.timed_out = True
                    raise

        async def guarded() -> dict[str, Any] | FallbackEnvelope:
            async def run() -> dict[str, Any]:
                if ts.idempotent and ts.hedge_after_ms:
                    return (await execute_with_hedge(single, single, idempotent=True, hedge_after_ms=ts.hedge_after_ms)).value
                return await single()

            return await breaker.call(run, fallback_factory=fallback, is_failure=self._is_failure)

        for attempt in range(1, ts.max_attempts + 1):
            try:
                out = await guarded()
            except ToolHttpError as exc:
                last_exc = exc
                if not self._is_failure(exc):
                    if ts.failure_policy is FailurePolicy.HARD_ABORT:
                        raise HardAbortError(f"{tool}: {exc}") from exc
                    return ToolResult(tool=tool, ok=False, latency_ms=(time.perf_counter() - t0) * 1000.0, attempts=attempt, error=str(exc))
                wait = exc.retry_after_s if exc.retry_after_s is not None else decorrelated_jitter(0.05, 5.0, prev_sleep, self._rng)
                prev_sleep = max(wait, 0.05)
            except (asyncio.TimeoutError, ConnectionError, OSError) as exc:
                last_exc = exc
                prev_sleep = decorrelated_jitter(0.05, 5.0, prev_sleep, self._rng)
                wait = prev_sleep
            else:
                if isinstance(out, FallbackEnvelope):
                    self.hub.incr(f"mcp.{tool}.fallback")
                    if ts.failure_policy is FailurePolicy.HARD_ABORT:
                        raise HardAbortError(f"{tool}: {out.reason}")
                    return ToolResult(tool=tool, ok=False, latency_ms=(time.perf_counter() - t0) * 1000.0, attempts=attempt,
                                      from_fallback=True, error=out.reason)
                ms = (time.perf_counter() - t0) * 1000.0
                self.hub.record(f"mcp.{tool}", ms)
                return ToolResult(tool=tool, ok=True, payload=out, latency_ms=ms, attempts=attempt)
            if attempt < ts.max_attempts:
                await self._sleep(wait)
        self.hub.incr(f"mcp.{tool}.exhausted")
        if ts.failure_policy is FailurePolicy.HARD_ABORT:
            raise HardAbortError(f"{tool}: retries exhausted ({last_exc})")
        return ToolResult(tool=tool, ok=False, latency_ms=(time.perf_counter() - t0) * 1000.0, attempts=ts.max_attempts,
                          from_fallback=False, error=str(last_exc))

    async def call_ok(self, tool: str, arguments: dict[str, Any], *, timeout_ms: int | None = None) -> dict[str, Any]:
        """Dispatch and return the payload; raises ToolInvocationError when the call degraded."""
        res = await self.dispatch(tool, arguments, timeout_ms=timeout_ms)
        if not res.ok:
            raise ToolInvocationError(tool, res.error or "call failed")
        return res.payload

    def breaker_states(self) -> dict[str, BreakerState]:
        return {s.name: s.state for s in self.breakers.snapshots()}


# ---------------------------------------------------------------- shared connector helpers
class SourceConnector(Protocol):
    scheme: str

    def list_sources(self, uri: str) -> AsyncIterator[SourceDescriptor]: ...

    async def fetch(self, desc: SourceDescriptor) -> bytes: ...

    async def push_pair(self, target_uri: str, doc_id: str, md: bytes, js: bytes) -> SinkResult: ...


async def fetch_binary(router: MCPClientRouter, tool: str, base_args: dict[str, Any], *, chunk_bytes: int = CHUNK_BYTES,
                       expected_size: int | None = None) -> BinaryIO:
    """Stream a binary through chunked MCP calls into a spooled buffer (spills to disk above 64 MiB).

    The tool contract: arguments ``offset`` / ``length``; reply ``{"data_b64" | "chunk_b64", "eof": bool}``.
    The spool file lives in the OS temp dir only when the PDF is large and is deleted on close.
    """
    spool: BinaryIO = tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX)  # type: ignore[assignment]
    offset = 0
    try:
        while True:
            payload = await router.call_ok(tool, {**base_args, "offset": offset, "length": chunk_bytes})
            b64 = payload.get("data_b64") or payload.get("chunk_b64") or ""
            raw = base64.b64decode(b64)
            spool.write(raw)
            offset += len(raw)
            if payload.get("eof", True) or not raw:
                break
            if expected_size is not None and offset >= expected_size:
                break
        spool.seek(0)
        return spool
    except BaseException:
        spool.close()
        raise

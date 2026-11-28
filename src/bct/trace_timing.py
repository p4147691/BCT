"""Request-local, non-persistent MCP timing metadata only."""
from __future__ import annotations
import asyncio
import json
import logging
import time
from contextvars import ContextVar
from collections import deque
from threading import Lock

TRACE_ID: ContextVar[str | None] = ContextVar("bct_mcp_trace_id", default=None)
_LOG = logging.getLogger("bct.mcp.trace")

# Bounded request metadata only; no operation body, credentials, or disk writes.
_RECENT: deque[dict[str, object]] = deque(maxlen=128)
_RECENT_LOCK = Lock()


def recent_stages(limit: int = 32) -> list[dict[str, object]]:
    """Return immutable-to-caller copies of recent, non-sensitive timing stages."""
    bounded = max(0, min(int(limit), 128))
    if bounded == 0:
        return []
    with _RECENT_LOCK:
        return [dict(item) for item in list(_RECENT)[-bounded:]]


def trace_stage(stage: str, *, tool_kind: str | None = None, **durations_ms: float) -> None:
    trace_id = TRACE_ID.get()
    if trace_id is None:
        return
    payload = {
        "trace_id": trace_id,
        "stage": stage,
        # Wall-clock milliseconds are deliberately coarse enough to correlate
        # with RCC's Date.now() telemetry without recording request content.
        "observed_at_unix_ms": time.time_ns() // 1_000_000,
    }
    if tool_kind is not None:
        payload["tool_kind"] = tool_kind
    payload.update({key: round(value, 3) for key, value in durations_ms.items()})
    with _RECENT_LOCK:
        _RECENT.append(dict(payload))
    _LOG.info("MCP_TIMING %s", json.dumps(payload, separators=(",", ":")))


def completed_request_timings(stages: list[dict[str, object]]) -> list[dict[str, object]]:
    """Join only completed observations using the server-generated request ID."""
    by_id: dict[str, dict[str, object]] = {}
    finished: list[dict[str, object]] = []
    for event in stages:
        trace_id = event.get("trace_id")
        if not isinstance(trace_id, str):
            continue
        stage = event.get("stage")
        if stage == "request_ingress":
            by_id[trace_id] = {
                "trace_id": trace_id, "tool_kind": None, "tunnel_ms": None,
                "queue_ms": None, "execution_ms": None,
                "receipt_wait_ms": None, "core_http_ms": None, "attention": None,
            }
        row = by_id.get(trace_id)
        if row is None:
            continue
        if stage == "handler_done":
            row["tool_kind"] = event.get("tool_kind")
            if row["execution_ms"] is None and row["queue_ms"] is None:
                row["execution_ms"] = event.get("execution_ms")
            if event.get("tool_kind") == "operation_get":
                row["receipt_wait_ms"] = event.get("wait_ms")
        elif stage == "queue_acquired":
            row["queue_ms"] = event.get("queue_ms")
        elif stage == "feature_execution":
            row["execution_ms"] = event.get("elapsed_ms")
        elif stage == "approval_required":
            row["attention"] = "APPROVAL_REQUIRED"
        elif stage == "response_complete":
            row["core_http_ms"] = event.get("asgi_total_ms")
            finished.append(by_id.pop(trace_id))
    return finished


async def traced_dispatch(function, *args, **kwargs):
    """Observe executor wait separately from execution; do not change dispatch."""
    submitted_ns = time.perf_counter_ns()

    def measured():
        trace_stage("queue_acquired", queue_ms=(time.perf_counter_ns() - submitted_ns) / 1e6)
        return function(*args, **kwargs)

    return await asyncio.to_thread(measured)

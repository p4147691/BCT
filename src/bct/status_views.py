"""Read-only user-facing BCT status views; never changes node identity or state."""
from __future__ import annotations

from typing import Any

STATUS_SCOPES = ("bct", "node", "rcc", "monitor")


def with_current_node_details(snapshot: dict[str, Any], *, sort_by: str = "number") -> dict[str, Any]:
    """Add the same fresh node/network projection to a full BCT snapshot.

    This does not perform another runtime read.  It projects only the exact
    open RCC tabs already present in ``snapshot`` so the default status view
    can be the common, complete "current state" block.
    """
    node_view = status_view(snapshot, "node", sort_by=sort_by)
    current = node_view.get("current_nodes") if node_view.get("status") == "OK" else None
    monitor = snapshot.get("monitor")
    if not isinstance(current, dict) or not isinstance(monitor, dict):
        return snapshot
    return {**snapshot, "monitor": {**monitor, "current_nodes": current}}


def status_view(snapshot: dict[str, Any], scope: str, sort_by: str = "number") -> dict[str, Any]:
    if scope not in STATUS_SCOPES:
        raise ValueError("BCT_STATUS_SCOPE_INVALID")
    if scope == "bct":
        return snapshot
    monitor = snapshot.get("monitor")
    if not isinstance(monitor, dict):
        return {"status": "UNAVAILABLE", "scope": scope, "reason": "MONITOR_SNAPSHOT_UNAVAILABLE"}
    if scope == "node":
        current = monitor.get("current_nodes")
        if not isinstance(current, dict):
            return {"status": "UNAVAILABLE", "scope": scope, "reason": "CURRENT_NODES_UNAVAILABLE"}
        # Join only exact fresh RCC tabs already present in the same Monitor snapshot.
        # The Monitor right-click editor writes scope/name/roles into BCT; no new
        # registry or second authority is created here.
        lookup: dict[tuple[object, object, object], dict[str, Any]] = {}
        rcc = monitor.get("rcc")
        for instance in (rcc.get("instances") or []) if isinstance(rcc, dict) else []:
            if not isinstance(instance, dict) or instance.get("state") != "OPEN" or instance.get("cached") is True:
                continue
            for tab in instance.get("tabs") or []:
                if not isinstance(tab, dict) or tab.get("presence") != "OPEN":
                    continue
                key = (tab.get("tab_id"), tab.get("window_id"), str(tab.get("conversation_key") or "").lower())
                lookup[key] = tab
        projected = []
        for item in current.get("items") or []:
            if not isinstance(item, dict):
                continue
            # No closed or cached rows appear in the current-node view.
            if item.get("status") == "UNAVAILABLE":
                continue
            row = dict(item)
            if row.get("status") == "CONFIRMED":
                key = (row.get("tab_id"), row.get("window_id"), str(row.get("conversation_uuid") or "").lower())
                tab = lookup.get(key)
                if tab is not None:
                    scope_data = tab.get("conversation_scope") if isinstance(tab.get("conversation_scope"), dict) else {}
                    row.update({
                        "name": str(tab.get("title") or ""),
                        "network": str(scope_data.get("scope_name") or ""),
                        "network_id": str(scope_data.get("scope_id") or ""),
                        "roles": list(scope_data.get("role_tags") or []),
                        "node_memo": str(scope_data.get("node_memo") or ""),
                        "assigned_task": str(scope_data.get("assigned_task") or ""),
                        "display_order": scope_data.get("display_order"),
                        "active": tab.get("active") is True,
                        # Existing RCC activity signals are read-only node
                        # evidence.  Expose them in the common node view so
                        # Check Node does not create another observer, receipt,
                        # or authority layer.
                        "connection": dict(tab.get("connection") or {})
                        if isinstance(tab.get("connection"), dict) else {},
                        "telemetry": dict(tab.get("telemetry") or {})
                        if isinstance(tab.get("telemetry"), dict) else {},
                    })
            projected.append(row)
        if sort_by not in ("number", "network", "role", "activity"):
            raise ValueError("BCT_NODE_SORT_INVALID")
        def sort_key(row: dict[str, Any]):
            number = str(row.get("node_number") or "")
            numeric = int(number.lstrip("Nn")) if number.lstrip("Nn").isdigit() else 10**12
            if sort_by == "network":
                return (str(row.get("network") or "").casefold(), numeric)
            if sort_by == "role":
                return (str((row.get("roles") or [""])[0]).casefold(), numeric)
            if sort_by == "activity":
                return (not bool(row.get("generating")), not bool(row.get("active")), numeric)
            return (numeric,)
        projected.sort(key=sort_key)
        visible = dict(current)
        visible["items"] = projected
        visible["counts"] = {name: sum(x.get("status") == name.upper() for x in projected)
                             for name in ("confirmed", "temporary", "unresolved")}
        return {"status": "OK", "scope": scope, "current_nodes": visible}
    if scope == "rcc":
        return {"status": "OK", "scope": scope, "rcc": monitor.get("rcc")}
    return {"status": "OK", "scope": scope, "monitor": {
        key: monitor.get(key) for key in ("current_nodes", "service", "observability", "schema", "generated_at")
    }}


def receipt_attention(outcome: object, error: object = None) -> str | None:
    """Project evidence without creating an approval or relaxing the replay fence."""
    if outcome == "UNKNOWN":
        return "RESULT_UNKNOWN"
    if outcome in (None, "NOT_APPLIED") and error in (
        "APPROVAL_REQUIRED", "SIGNED_USER_APPROVAL_REQUIRED", "EXPLICIT_APPROVAL_REQUIRED",
        "APPROVAL_SIGNED_GRANT_REQUIRED",
    ):
        return "APPROVAL_REQUIRED"
    return None


def coordination_attention(snapshot: dict[str, Any], branches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    monitor = snapshot.get("monitor") or {}
    rows = []
    for item in monitor.get("claim_diagnostics", []):
        if receipt_attention(item.get("outcome")) == "RESULT_UNKNOWN":
            rows.append({"state": "RESULT_UNKNOWN", "work_id": item.get("work_id"),
                         "operation_id": item.get("operation_id"), "next": "RECONCILE_SAME_RECEIPT_ONLY"})
    for item in branches:
        step = item.get("next_safe_step")
        if item.get("watch_state") == "WATCHING" and step == "WAIT_FOR_EXACT_RESPONSE":
            rows.append({"state": "AWAITING_WORKER_RESPONSE", "work_id": item.get("work_id"),
                         "operation_id": item.get("send_operation_id"), "next": step})
        elif item.get("watch_state") in ("RETURNED_TO_MANAGER", "MANAGER_DECISION_REQUIRED"):
            rows.append({"state": "AWAITING_MANAGER", "work_id": item.get("work_id"),
                         "operation_id": item.get("send_operation_id"), "next": step})
    return rows

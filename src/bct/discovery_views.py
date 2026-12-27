"""Read-only discovery views assembled without MCP registration or execution."""
from __future__ import annotations

from typing import Any

from .chain_entry_policy import public_entry_policy
from .component_library import discover


# Guidance only: preserve the complete registry and exact existing call schemas.
# Ordinary local reads use scoped_read, not the separately approved desktop read.
_BASIC_COMMANDS = (
    "bct_capabilities", "bct_status", "bct_create_work", "bct_operation",
    "bct_context", "bct_chain_recipe", "bct_loop_recipe", "bct_scoped_read",
    "bct_execute", "bct_write", "bct_test", "bct_verify", "bct_browser",
    "bct_project_context", "bct_github_inbox", "bct_desktop_emergency_stop",
    "bct_approval_challenge",
)
# Existing aliases only. A disabled/unregistered name must never be advertised.
_GUIDE_ALIASES = {
    "bct_work_create": "bct_create_work",
    "bct_operation_get": "bct_operation",
    "bct_execution_context": "bct_context",
    "bct_task_run": "bct_run_task",
    "bct_delayed_send_cancel": "bct_cancel_delayed_send",
    "bct_github_inbox_get": "bct_github_inbox",
    "bct_inbox": "bct_github_inbox",
    "bct_run_plan": "bct_set_project_plan",
    "bct_plan_run": "bct_set_project_plan",
}


def _command_guide(names: list[str]) -> dict[str, Any]:
    available = set(names)
    aliases = {old: preferred for old, preferred in _GUIDE_ALIASES.items()
               if old in available and preferred in available}
    basic: list[str] = []
    for preferred in _BASIC_COMMANDS:
        if preferred in available:
            basic.append(preferred)
        else:
            # Older/custom catalogues may expose just a compatibility name.
            fallback = next((old for old, target in _GUIDE_ALIASES.items()
                             if target == preferred and old in available), None)
            if fallback is not None:
                basic.append(fallback)
    if "bct_dispatch" in available:
        basic.append("bct_dispatch")
    return {
        "schema": 1,
        "basic": basic,
        "aliases": aliases,
        "specialist_count": len(available - set(basic) - set(aliases)),
        "registered_count": len(available),
        "note": ("Selection guidance only; all registered tools remain in tools. "
                 "Use exact tool_name lookup for specialist commands and schemas. "
                 "Chain is the ordinary entry; Solo Loop is explicit. "
                 "Plan aliases save only; GitHub inbox aliases are GitHub-only. "
                 "No change to Work, Operation, approval or recovery contracts."),
    }


def capability_view(
    *, tool_metadata: list[dict[str, Any]], capabilities: tuple[str, ...],
    usage: dict[str, str], catalogue_warning: Any = None,
    query: str = "", tool_name: str = "", component_id: str = "",
    include_manual: bool = False, limit: int = 8, offset: int = 0,
) -> dict[str, Any]:
    from bct.features.rcc import command_catalog
    value = {
        "capabilities": list(capabilities),
        "tools": [tool["name"] for tool in tool_metadata],
        # The live runtime contract takes precedence over client-cached tool descriptions.
        "browser_usage": usage["browser"],
        "browser_contract_version": "rcc-browser-command-v2",
        "browser_public_commands": [item["command"] for item in command_catalog()],
        "message_entry_policy": public_entry_policy(),
        **discover(tools=tool_metadata, capabilities=capabilities, usage=usage,
                   query=query, tool_name=tool_name, component_id=component_id,
                   include_manual=include_manual, limit=limit, offset=offset),
    }
    # Do not inflate exact lookups or paginated search responses.
    if (not query and not tool_name and not component_id and not include_manual
            and offset == 0 and value.get("status") == "OK"):
        value["command_guide"] = _command_guide(value["tools"])
    if catalogue_warning:
        value["catalogue_warning"] = catalogue_warning
    return value


def rcc_command_view() -> dict[str, Any]:
    from bct.features.rcc import command_catalog
    return {
        "tool": "bct_browser",
        "invocation": {
            "required": ["work_id", "operation_id", "arguments.command"],
            "note": ("Each command validates its own exact identifiers, target and receipt "
                     "contract. An UNKNOWN effect is never automatically replayed."),
        },
        "commands": command_catalog(),
    }


def rcc_recipe_view() -> dict[str, Any]:
    from bct.features.rcc import recipe_catalog
    return {
        "tool": "bct_browser",
        "invocation": {"required": ["work_id", "operation_id", "arguments.command"]},
        "recipes": recipe_catalog(),
    }

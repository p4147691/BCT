from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from typing import Any

from bct.features.rcc_latency import send_latency_evidence
from bct.core.delivery_ledger import DeliveryLedger
from bct.relay_settings import utf16_units
from bct.core.delivery_state import DeliveryEvent, DeliveryState
from bct.core.rcc_result import rcc_result_hash
from bct.core.store import Store
from bct.core.models import (
    ConfirmedFailure,
    ConflictError,
    FeatureRequest,
    FeatureResult,
    Outcome,
    PreconditionError,
    UnknownEffectError,
    Work,
)
from bct.integrations.rcc import (
    NamedPipeRelayClient,
    RelayClient,
    RelayEffectUnknown,
    RelayUnavailable,
    validate_instance_id,
)


_READ_COMMANDS = {
    "state", "presence", "result", "result-of-create-and-send", "target-discover",
    "tab-get", "windows-list", "window-get", "tab-groups-list", "tab-group-get", "read-latest-assistant",
    "ping", "probe", "probe-tabs", "diagnose-activity", "diagnose-composer",
    "diagnose-conversation-ui", "api-probe", "main-capture-get", "rename-receipt",
    "delivery-result",
}
_RECONCILE_COMMANDS = {
    "reconcile-send-to-created-tab", "reconcile-create-and-send",
    "reconcile-send",
    "reconcile-rename-conversation", "reclassify-rename-claim",
}
_RENAME_INSPECTION_COMMAND = "inspect-rename-receipt"
_OPERATOR_QUARANTINE_COMMAND = "quarantine-legacy-rename-claim"
_MUTATING_COMMANDS = {
    "create-chat-tab", "create-chat-window", "send-to-created-tab", "move-tab",
    "create-tab-group", "add-tab-to-group", "remove-tab-from-group", "move-tab-group",
    "update-tab-group", "close-conversation-tab",
    "rename-conversation", "rename-dot", "reload-extension", "send", "send-to-tab", "send-to-self",
    "node-continue", "create-and-send", "new-chat-send", "send-message",
    "conversation-bind",
    "simple-relay-bind", "simple-relay-send", "simple-relay-return",
    "delivery-start", "delivery-cancel", "delivery-status", "delivery-return",
    "retire-composer-draft", "retire-recovered-execution",
    "node-label-notify",
}
_COMMANDS = _READ_COMMANDS | _MUTATING_COMMANDS | _RECONCILE_COMMANDS | {
    _RENAME_INSPECTION_COMMAND, _OPERATOR_QUARANTINE_COMMAND,
    "delivery-manager-status", "delivery-recovery-inspect", "delivery-response-read", "delivery-preview",
}

# RCC owns the commands in this set: they are implemented by the Chrome
# extension's native command dispatcher.  BCT owns the remaining entries in
# ``_COMMANDS`` (composition, receipt, and reconciliation helpers).  The
# external name makes that boundary visible without changing the installed
# extension's wire spelling during the compatibility period.
_RCC_NATIVE_COMMANDS = {
    "add-tab-to-group", "api-probe", "close-conversation-tab", "conversation-bind",
    "create-chat-tab", "create-chat-window", "create-tab-group", "delivery-cancel",
    "delivery-manager-status", "delivery-recovery-inspect", "delivery-response-read",
    "delivery-return", "delivery-start", "delivery-status", "diagnose-activity",
    "diagnose-composer", "diagnose-conversation-ui", "main-capture-get", "move-tab",
    "move-tab-group", "new-chat-send", "node-label-notify", "ping", "presence",
    "probe", "probe-tabs", "read-latest-assistant", "reload-extension",
    "remove-tab-from-group", "rename-conversation", "rename-dot", "rename-receipt", "result",
    "retire-composer-draft", "retire-recovered-execution", "send", "send-to-created-tab",
    "send-to-tab", "simple-relay-bind", "simple-relay-return", "simple-relay-send",
    "state", "tab-get", "tab-group-get", "tab-groups-list", "update-tab-group",
    "window-get", "windows-list",
}
_RCC_CANONICAL_PUBLIC_BY_NATIVE = {
    "add-tab-to-group": "rcc_move_tab_to_group",
    "api-probe": "rcc_get_conversation_api_response",
    "close-conversation-tab": "rcc_close_conversation_tab",
    "conversation-bind": "rcc_bind_conversation_to_node",
    "create-chat-tab": "rcc_create_chat_tab",
    "create-chat-window": "rcc_create_chat_window",
    "create-tab-group": "rcc_create_tab_group_from_tabs",
    "delivery-cancel": "rcc_cancel_delivery",
    "delivery-manager-status": "rcc_get_delivery_manager_response",
    "delivery-recovery-inspect": "rcc_get_delivery_recovery_evidence",
    "delivery-response-read": "rcc_get_delivery_response",
    "delivery-return": "rcc_return_delivery_to_manager",
    "delivery-start": "rcc_start_delivery_to_worker",
    "delivery-status": "rcc_get_delivery_evidence",
    "diagnose-activity": "rcc_get_conversation_activity",
    "diagnose-composer": "rcc_get_composer_state",
    "diagnose-conversation-ui": "rcc_get_conversation_ui_diagnostics",
    "main-capture-get": "rcc_get_conversation_capture",
    "move-tab": "rcc_move_tab_to_window",
    "move-tab-group": "rcc_move_tab_group_to_window",
    "new-chat-send": "rcc_create_chat_and_send_message",
    "node-label-notify": "rcc_update_conversation_favicon",
    "ping": "rcc_get_extension_connection",
    "presence": "rcc_get_target_availability",
    "probe": "rcc_check_target_tab_response",
    "probe-tabs": "rcc_check_chat_tab_responses",
    "read-latest-assistant": "rcc_get_latest_assistant_message",
    "reload-extension": "rcc_reload_extension",
    "remove-tab-from-group": "rcc_move_tab_from_group",
    "rename-conversation": "rcc_rename_conversation",
    "rename-dot": "rcc_rename_dot",
    "rename-receipt": "rcc_get_conversation_rename_evidence",
    "result": "rcc_get_operation_result",
    "retire-composer-draft": "rcc_retire_delivery_draft",
    "retire-recovered-execution": "rcc_retire_recovered_delivery_execution",
    "send": "rcc_send_message",
    "send-to-created-tab": "rcc_send_message_to_created_tab",
    "send-to-tab": "rcc_send_message_to_tab",
    "simple-relay-bind": "rcc_bind_simple_relay",
    "simple-relay-return": "rcc_return_simple_relay_response",
    "simple-relay-send": "rcc_send_simple_relay_message",
    "state": "rcc_get_extension_state",
    "tab-get": "rcc_get_tab",
    "tab-group-get": "rcc_get_tab_group",
    "tab-groups-list": "rcc_list_tab_groups",
    "update-tab-group": "rcc_update_tab_group",
    "window-get": "rcc_get_window",
    "windows-list": "rcc_list_windows",
}
assert set(_RCC_CANONICAL_PUBLIC_BY_NATIVE) == _RCC_NATIVE_COMMANDS
_RCC_PUBLIC_TO_NATIVE_COMMAND = {
    public: native for native, public in _RCC_CANONICAL_PUBLIC_BY_NATIVE.items()
}
# Public spellings before the vocabulary pass and the unprefixed wire spellings
# remain accepted.  They are compatibility aliases only: catalogues advertise
# the canonical names above, while installed RCC extensions continue to receive
# their unchanged, versioned wire command.
_RCC_COMPAT_PUBLIC_TO_NATIVE_COMMAND = {
    "rcc_" + command.replace("-", "_"): command for command in _RCC_NATIVE_COMMANDS
}
_RCC_NATIVE_TO_PUBLIC_COMMAND = {
    native: public for public, native in _RCC_PUBLIC_TO_NATIVE_COMMAND.items()
}
_RCC_NATIVE_TO_WIRE_COMMAND = {
    native: public for native, public in _RCC_CANONICAL_PUBLIC_BY_NATIVE.items()
}
_BCT_COMMANDS = _COMMANDS - _RCC_NATIVE_COMMANDS
_BCT_CANONICAL_PUBLIC_BY_INTERNAL = {
    "create-and-send": "bct_create_chat_and_send_message",
    "delivery-preview": "bct_preview_delivery_message",
    "delivery-result": "bct_get_delivery_result",
    "inspect-rename-receipt": "bct_get_conversation_rename_evidence",
    "node-continue": "bct_continue_node_message",
    "quarantine-legacy-rename-claim": "bct_quarantine_legacy_rename_claim",
    "reclassify-rename-claim": "bct_reclassify_rename_claim",
    "reconcile-create-and-send": "bct_reconcile_created_chat_and_send",
    "reconcile-rename-conversation": "bct_reconcile_conversation_rename",
    "reconcile-send": "bct_reconcile_message_send",
    "reconcile-send-to-created-tab": "bct_reconcile_created_chat_message_send",
    "result-of-create-and-send": "bct_get_created_chat_send_result",
    "send-message": "bct_send_message",
    "send-to-self": "bct_send_message_to_self",
    "target-discover": "bct_discover_target",
}
assert set(_BCT_CANONICAL_PUBLIC_BY_INTERNAL) == _BCT_COMMANDS
_BCT_PUBLIC_TO_INTERNAL_COMMAND = {
    public: internal for internal, public in _BCT_CANONICAL_PUBLIC_BY_INTERNAL.items()
}
_BCT_COMPAT_PUBLIC_TO_INTERNAL_COMMAND = {
    "bct_" + command.replace("-", "_"): command for command in _BCT_COMMANDS
}
_BCT_INTERNAL_TO_PUBLIC_COMMAND = {
    internal: public for public, internal in _BCT_PUBLIC_TO_INTERNAL_COMMAND.items()
}

# Presentation metadata is intentionally adjacent to the command maps.  It is
# read-only catalogue data shared by MCP and Monitor; it does not participate
# in command preparation, identity checks, or execution policy.  The exact-set
# test below keeps a renamed or newly exposed command from silently losing its
# human-readable explanation.
_COMMAND_CATALOG_PRESENTATION: dict[str, tuple[str, str, str, str]] = {
    # display group, concise purpose, external effect, exact target class
    "state": ("상태·대상", "RCC 확장에 연결된 세션·탭·창의 현재 상태를 읽습니다.", "조회만", "RCC 인스턴스"),
    "presence": ("상태·대상", "지정한 대화가 현재 RCC 관측에 있는지 확인합니다.", "조회만", "대화 UUID"),
    "ping": ("상태·대상", "RCC 확장이 지금 한 번 응답하는지 확인합니다.", "조회만", "RCC 인스턴스"),
    "probe": ("상태·대상", "지정 탭이 지금 응답하는지 확인합니다.", "조회만", "탭·창"),
    "probe-tabs": ("상태·대상", "열린 ChatGPT 탭들의 응답 상태를 일괄 확인합니다.", "조회만", "RCC 인스턴스"),
    "api-probe": ("진단·대화 읽기", "대화 API 응답 진단 정보를 읽습니다.", "조회만", "대화 UUID·탭·창"),
    "diagnose-activity": ("진단·대화 읽기", "한 대화의 생성·활동 상태를 읽습니다.", "조회만", "대화 UUID·탭·창"),
    "diagnose-composer": ("진단·대화 읽기", "지정 탭의 메시지 입력창 상태를 진단합니다.", "조회만", "대화 UUID·탭·창"),
    "diagnose-conversation-ui": ("진단·대화 읽기", "지정 대화 화면의 식별·표시 상태를 진단합니다.", "조회만", "대화 UUID·탭·창"),
    "main-capture-get": ("진단·대화 읽기", "이미 수집된 대화 캡처를 읽습니다.", "조회만", "RCC 인스턴스"),
    "read-latest-assistant": ("진단·대화 읽기", "정확한 UUID 대화의 마지막 AI 답변만 읽습니다.", "조회만", "대화 UUID·탭·창·세션"),
    "windows-list": ("탭·창·그룹", "관측된 Chrome 창 목록과 식별 정보를 읽습니다.", "조회만", "RCC 인스턴스"),
    "window-get": ("탭·창·그룹", "지정 Chrome 창의 식별 정보와 상태를 읽습니다.", "조회만", "창"),
    "tab-get": ("탭·창·그룹", "지정 탭의 식별 정보와 상태를 읽습니다.", "조회만", "탭·창"),
    "tab-groups-list": ("탭·창·그룹", "탭 그룹 목록과 현재 구성을 읽습니다.", "조회만", "창"),
    "tab-group-get": ("탭·창·그룹", "지정 탭 그룹의 식별 정보와 상태를 읽습니다.", "조회만", "탭 그룹·창"),
    "create-chat-tab": ("탭·창·그룹", "새 ChatGPT 탭을 만듭니다.", "Chrome 상태 변경", "RCC 인스턴스·창"),
    "create-chat-window": ("탭·창·그룹", "새 ChatGPT 창을 만듭니다.", "Chrome 상태 변경", "RCC 인스턴스"),
    "close-conversation-tab": ("탭·창·그룹", "정확히 지정한 대화 탭 하나를 닫습니다.", "Chrome 상태 변경", "대화 UUID·탭·창"),
    "move-tab": ("탭·창·그룹", "정확히 지정한 탭을 다른 창으로 옮깁니다.", "Chrome 상태 변경", "탭·대상 창"),
    "move-tab-group": ("탭·창·그룹", "지정 탭 그룹을 다른 창으로 옮깁니다.", "Chrome 상태 변경", "탭 그룹·대상 창"),
    "create-tab-group": ("탭·창·그룹", "정확한 탭들로 새 탭 그룹을 만듭니다.", "Chrome 상태 변경", "탭·창"),
    "update-tab-group": ("탭·창·그룹", "지정 탭 그룹의 이름·색상·접힘 상태를 바꿉니다.", "Chrome 상태 변경", "탭 그룹·창"),
    "add-tab-to-group": ("탭·창·그룹", "정확히 지정한 탭을 탭 그룹에 넣습니다.", "Chrome 상태 변경", "탭·탭 그룹·창"),
    "remove-tab-from-group": ("탭·창·그룹", "정확히 지정한 탭을 탭 그룹에서 뺍니다. 탭은 삭제하지 않습니다.", "Chrome 상태 변경", "탭·창"),
    "send": ("메시지·새 대화", "지정된 RCC 전송 계약으로 메시지를 보냅니다.", "메시지 전송", "정확한 대상 식별자"),
    "send-to-tab": ("메시지·새 대화", "검증된 기존 탭의 입력창으로 메시지를 한 번 보냅니다.", "메시지 전송", "대화 UUID·탭·창·세션"),
    "send-to-created-tab": ("메시지·새 대화", "생성 영수증으로 확인한 새 탭에 첫 메시지를 보냅니다.", "메시지 전송", "생성 영수증·탭·창"),
    "new-chat-send": ("메시지·새 대화", "새 대화를 만들고 첫 메시지를 보냅니다.", "메시지 전송", "창·생성/전송 영수증"),
    "conversation-bind": ("대화 식별·표시", "열린 대화 UUID를 정확한 탭·창·세션에 결합 기록합니다.", "기록·영수증 처리", "대화 UUID·탭·창·세션"),
    "rename-conversation": ("대화 식별·표시", "정확히 지정한 ChatGPT 대화의 이름을 바꿉니다.", "Chrome 상태 변경", "대화 UUID·탭·창·세션"),
    "rename-dot": ("대화 식별·표시", "정확히 지정한 Dot 화면의 이름을 바꿉니다.", "Chrome 상태 변경", "Dot 복합 참조·탭·창·세션"),
    "rename-receipt": ("결과·영수증", "대화명 변경 영수증의 결과를 읽습니다.", "조회만", "이름변경 영수증"),
    "node-label-notify": ("대화 식별·표시", "대화에 연결된 노드 라벨 변경을 알립니다.", "Chrome 상태 변경", "대화 UUID·탭·창"),
    "simple-relay-bind": ("호환 릴레이", "단순 릴레이 전달을 위한 정확한 대상 결합을 기록합니다.", "기록·영수증 처리", "대화 UUID·탭·창·세션"),
    "simple-relay-send": ("호환 릴레이", "기록된 단순 릴레이 대상으로 메시지를 보냅니다.", "메시지 전송", "결합 영수증"),
    "simple-relay-return": ("호환 릴레이", "단순 릴레이의 반환 대상을 기록합니다.", "기록·영수증 처리", "반환 영수증"),
    "delivery-start": ("전달 프로세스", "Manager에서 Worker로 하나의 전달과 응답 감시를 시작합니다.", "기록·영수증 처리", "대화 UUID·전달 영수증"),
    "delivery-status": ("전달 프로세스", "기존 전달 영수증의 현재 증빙과 상태를 읽습니다.", "조회만", "전달 영수증"),
    "delivery-response-read": ("전달 프로세스", "전달 대상 Worker의 최근 응답 원문과 해시를 읽습니다.", "조회만", "전달 영수증·대화 UUID"),
    "delivery-return": ("전달 프로세스", "기존 전달의 결과를 정확한 Manager 반환 대상으로 기록합니다.", "기록·영수증 처리", "전달 영수증·반환 대상"),
    "delivery-manager-status": ("전달 프로세스", "Manager 반환 관점에서 전달 상태를 읽습니다.", "조회만", "전달 영수증"),
    "delivery-cancel": ("전달 프로세스", "아직 전송 전인 전달을 취소 기록합니다.", "기록·영수증 처리", "전달 영수증"),
    "delivery-recovery-inspect": ("전달 프로세스", "기존 전달의 복구 가능 상태만 점검합니다.", "조회만", "전달 영수증"),
    "delivery-result": ("결과·영수증", "전달 영수증을 결합해 APPLIED·NOT_APPLIED·UNKNOWN·PENDING을 판정합니다.", "조회만", "전달 영수증"),
    "result": ("결과·영수증", "원래 Operation 영수증과 결과를 읽습니다.", "조회만", "Operation ID"),
    "result-of-create-and-send": ("결과·영수증", "생성·첫 전송 Operation의 결과를 읽습니다.", "조회만", "Operation ID"),
    "delivery-preview": ("결과·영수증", "전달 전에 사용할 대상·내용 요약을 읽기 전용으로 확인합니다.", "조회만", "전달 입력"),
    "inspect-rename-receipt": ("결과·영수증", "대화명 변경 영수증의 상태와 대상 일치를 읽습니다.", "조회만", "이름변경 영수증"),
    "retire-composer-draft": ("복구·정리", "중단된 입력 초안 기록을 안전하게 정리합니다.", "기록·영수증 처리", "대화 UUID·영수증"),
    "retire-recovered-execution": ("복구·정리", "이미 복구된 실행 기록을 종료 상태로 정리합니다.", "기록·영수증 처리", "Operation ID·영수증"),
    "reload-extension": ("복구·정리", "설치된 RCC 확장을 다시 로드합니다.", "Chrome 상태 변경", "RCC 인스턴스"),
    "create-and-send": ("BCT 전송 조합", "새 대화 생성과 첫 전송을 하나의 BCT 영수증 흐름으로 조합합니다.", "메시지 전송", "생성·전송 영수증"),
    "send-message": ("BCT 전송 조합", "대상 검증과 영수증 기록을 포함해 메시지 전송을 조합합니다.", "메시지 전송", "대화 UUID·탭·창·세션"),
    "send-to-self": ("BCT 전송 조합", "같은 정확한 대화로 후속 메시지를 보냅니다.", "메시지 전송", "대화 UUID·탭·창·세션"),
    "node-continue": ("BCT 전송 조합", "기존 노드에 이어서 처리할 메시지를 기록·전달합니다.", "기록·영수증 처리", "대화 UUID·영수증"),
    "target-discover": ("BCT 대상 탐색", "현재 RCC 상태에서 정확한 대상 후보를 읽어 제공합니다.", "조회만", "RCC 인스턴스"),
    "reconcile-send": ("BCT 재조정·복구", "기존 전송 영수증으로 결과를 재확인합니다. UNKNOWN에서 새 전송을 만들지 않습니다.", "기록·영수증 처리", "원래 Operation·영수증"),
    "reconcile-send-to-created-tab": ("BCT 재조정·복구", "새 탭 첫 전송의 기존 영수증만 재확인합니다.", "기록·영수증 처리", "원래 Operation·생성 영수증"),
    "reconcile-create-and-send": ("BCT 재조정·복구", "생성·첫 전송 조합의 기존 결과를 재확인합니다.", "기록·영수증 처리", "원래 Operation·영수증"),
    "reconcile-rename-conversation": ("BCT 재조정·복구", "대화명 변경 영수증으로 실제 결과를 재확인합니다.", "기록·영수증 처리", "원래 Operation·영수증"),
    "quarantine-legacy-rename-claim": ("BCT 재조정·복구", "기존 이름변경 Claim을 격리 기록으로 보존합니다.", "기록·영수증 처리", "기존 Claim·영수증"),
    "reclassify-rename-claim": ("BCT 재조정·복구", "기존 이름변경 Claim의 결과 분류를 영수증 기준으로 바로잡습니다.", "기록·영수증 처리", "기존 Claim·영수증"),
}
assert set(_COMMAND_CATALOG_PRESENTATION) == _COMMANDS
_COMMON = {"command", "instance_id", "timeout_s"}
_SENSITIVE_KEYS = {"token", "secret", "password", "authorization"}
_BOOTSTRAP_RESULT_READBACK_TIMEOUT_S = 15.0


def command_catalog() -> list[dict[str, Any]]:
    """Return public names with an explicit RCC-versus-BCT ownership boundary."""
    special = {
        _RENAME_INSPECTION_COMMAND: "recovery-read",
        _OPERATOR_QUARANTINE_COMMAND: "recovery-effect",
        "delivery-manager-status": "delivery-read",
        "delivery-recovery-inspect": "recovery-read",
        "delivery-response-read": "delivery-read",
        "delivery-preview": "delivery-read",
    }
    rows: list[dict[str, Any]] = []
    for command in sorted(_COMMANDS):
        category = (
            "read" if command in _READ_COMMANDS
            else "effect" if command in _MUTATING_COMMANDS
            else "reconcile" if command in _RECONCILE_COMMANDS
            else special[command]
        )
        display_group, summary, effect, target = _COMMAND_CATALOG_PRESENTATION[command]
        if command in _RCC_NATIVE_COMMANDS:
            rows.append({
                "command": _RCC_NATIVE_TO_PUBLIC_COMMAND[command],
                "category": category,
                "origin": "rcc-native",
                "group": _command_group(command),
                "display_group": display_group,
                "summary": summary,
                "effect": effect,
                "target": target,
                "source": "modules/rcc/extension",
                "legacy_alias": command,
                "compatibility_alias": "rcc_" + command.replace("-", "_"),
            })
        else:
            rows.append({
                "command": _BCT_INTERNAL_TO_PUBLIC_COMMAND[command],
                "category": category,
                "origin": "bct",
                "group": _command_group(command),
                "display_group": display_group,
                "summary": summary,
                "effect": effect,
                "target": target,
                "source": "src/bct/features/rcc.py",
                "legacy_alias": command,
                "compatibility_alias": "bct_" + command.replace("-", "_"),
            })
    return rows


def _command_group(command: str) -> str:
    """Return a stable display group; this never changes execution semantics."""
    if command.startswith("simple-relay-"):
        return "compatibility-legacy-relay"
    if command.startswith("delivery-") or command == "delivery-result":
        return "delivery-process"
    if command in {
        "state", "presence", "ping", "probe", "probe-tabs", "result",
        "target-discover", "tab-get", "windows-list", "window-get",
        "tab-groups-list", "tab-group-get",
    }:
        return "status-and-targets"
    if command in {
        "diagnose-activity", "diagnose-composer", "diagnose-conversation-ui",
        "api-probe", "main-capture-get", "read-latest-assistant",
    }:
        return "diagnostics-and-reading"
    if command in {
        "create-chat-tab", "create-chat-window", "create-tab-group", "move-tab",
        "move-tab-group", "add-tab-to-group", "remove-tab-from-group",
        "update-tab-group", "close-conversation-tab", "reload-extension",
    }:
        return "chrome-layout-and-maintenance"
    if command in {
        "conversation-bind", "rename-conversation", "rename-dot", "rename-receipt",
        "node-label-notify", "inspect-rename-receipt", "reconcile-rename-conversation",
        "reclassify-rename-claim", "quarantine-legacy-rename-claim",
    }:
        return "conversation-identity-and-display"
    if command in {
        "send", "send-to-tab", "send-to-created-tab", "new-chat-send",
        "create-and-send", "send-message", "send-to-self", "node-continue",
    }:
        return "message-and-new-chat"
    return "recovery-and-reconciliation"


def recipe_catalog() -> list[dict[str, Any]]:
    """Describe visible RCC command sequences without adding a hidden executor.

    Recipes are discovery records only.  A caller invokes every listed command
    explicitly through ``bct_browser`` and receives its own Operation receipt.
    """
    return [
        {
            "recipe": "inspect-target",
            "purpose": "Read the current RCC endpoint and choose one exact target.",
            "steps": ["rcc_get_extension_state", "rcc_list_windows", "rcc_get_tab"],
        },
        {
            "recipe": "read-latest-assistant",
            "purpose": "Read only the latest assistant response from one exact conversation.",
            "steps": ["rcc_get_extension_state", "rcc_get_latest_assistant_message"],
        },
        {
            "recipe": "send-existing-conversation",
            "purpose": "Send once to an already identified conversation and read its receipt.",
            "steps": ["rcc_get_extension_state", "rcc_send_message_to_tab", "rcc_get_operation_result"],
        },
        {
            "recipe": "create-chat-and-send",
            "purpose": "Create one tab, send its first message once, then inspect the receipt.",
            "steps": ["bct_discover_target", "rcc_create_chat_and_send_message", "rcc_get_operation_result"],
        },
        {
            "recipe": "bind-existing-conversation",
            "purpose": "Record one exact opened conversation under a caller-chosen workflow label.",
            "steps": ["rcc_get_extension_state", "rcc_get_tab", "rcc_bind_conversation_to_node"],
        },
        {
            "recipe": "rename-conversation",
            "purpose": "Confirm one target then rename it; an UNKNOWN result is reconciled, never resent.",
            "steps": ["rcc_get_extension_state", "rcc_rename_conversation", "bct_get_conversation_rename_evidence", "bct_reconcile_conversation_rename"],
        },
        {
            "recipe": "arrange-tabs",
            "purpose": "Inspect a target, then move or group exactly the selected tab.",
            "steps": ["rcc_get_extension_state", "rcc_move_tab_to_window", "rcc_create_tab_group_from_tabs", "rcc_move_tab_to_group"],
        },
        {
            "recipe": "recover-unknown-send",
            "purpose": "Read the original receipt and reconcile the same operation without a second send.",
            "steps": ["rcc_get_operation_result", "bct_reconcile_message_send"],
        },
        {
            "recipe": "reload-installed-extension",
            "purpose": "Reload an already installed RCC payload; installation and reload remain separate effects.",
            "steps": ["rcc_reload_extension", "rcc_state"],
        },
    ]


def _target_snapshot_fingerprint(tabs: list[dict[str, Any]]) -> str:
    """Return a stable fingerprint for the RCC-visible Chrome target topology."""
    identity = sorted(
        (
            int(tab.get("tabId") or 0), int(tab.get("windowId") or 0),
            str(tab.get("conversationKey") or ""),
        )
        for tab in tabs
        if isinstance(tab, dict)
    )
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode("utf-8")).hexdigest()


def _positive_int(value: object, code: str) -> int:
    if isinstance(value, bool):
        raise PreconditionError(code)
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise PreconditionError(code) from exc
    if parsed <= 0:
        raise PreconditionError(code)
    return parsed


def _nonnegative_int(value: object, code: str) -> int:
    if isinstance(value, bool):
        raise PreconditionError(code)
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise PreconditionError(code) from exc
    if parsed < 0:
        raise PreconditionError(code)
    return parsed


def _sanitize(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _sanitize(item)
            for key, item in value.items()
            if str(key).casefold() not in _SENSITIVE_KEYS
        }
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    return value


def _readback_request_id(operation_id: str) -> str:
    digest = hashlib.sha256(operation_id.encode("utf-8")).hexdigest()[:16]
    return operation_id[:55] + ".rb." + digest


def _exact_bootstrap_terminal_success(
    result: dict[str, Any], *, operation_id: str, values: dict[str, Any]
) -> bool:
    receipt = result.get("result") if isinstance(result.get("result"), dict) else {}
    try:
        fingerprint = json.loads(str(receipt.get("fingerprint") or ""))
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    extra = values["extra"]
    expected = [
        extra.get("createOperationId"), values["instance_id"], extra.get("sessionId"),
        extra.get("tabId"), extra.get("windowId"), values["text"],
    ]
    return (
        result.get("ok") is True
        and str(result.get("relayId") or "") == operation_id
        and result.get("found") is True
        and result.get("completed") is True
        and result.get("pending") is False
        and str(receipt.get("id") or "") == operation_id
        and receipt.get("ok") is True
        and receipt.get("ambiguous") is False
        and str(receipt.get("resultState") or "") == "RESULT_PERSISTED"
        and bool(str(receipt.get("conversationKey") or "").strip())
        and bool(str(receipt.get("resultHash") or "").strip())
        and bool(str(receipt.get("reply") or "").strip())
        and fingerprint == expected
        and int(receipt.get("tabId") or 0) == int(extra.get("tabId") or 0)
    )


def _exact_created_tab_submission(result, operation_id, values):
    """Submission proof is not a final assistant response or Loop completion."""
    extra = values["extra"]
    try:
        fingerprint = json.loads(str(result.get("fingerprint") or ""))
    except (ValueError, TypeError):
        return False
    text_sha = hashlib.sha256(values["text"].encode("utf-8")).hexdigest()
    expected = [extra.get("createOperationId"), values["instance_id"], extra.get("sessionId"),
                extra.get("tabId"), extra.get("windowId"), values["text"]]
    if (fingerprint != expected or result.get("requestId") != operation_id
            or result.get("operationId") != operation_id or result.get("id") != operation_id
            or result.get("command") != "send-to-created-tab"
            or result.get("instanceId") != expected[1] or result.get("sessionId") != expected[2]
            or result.get("tabId") != expected[3] or result.get("windowId") != expected[4]
            or result.get("textSha256") != text_sha):
        return False
    if result.get("submissionOnly") is not (extra.get("submissionOnly") is True):
        return False
    if result.get("state") == "NOT_APPLIED":
        return (result.get("ok") is False and result.get("effectState") == "NOT_APPLIED"
                and result.get("ambiguous") is False and result.get("submitted") is False
                and result.get("conversationKey") == "" and result.get("notAppliedProof") == {
                    "stage": "BEFORE_ACTIVATION", "relayId": operation_id,
                    "textSha256": text_sha, "reason": "RELAY_COMPOSER_NOT_EMPTY"}
                and result.get("error") == "RELAY_COMPOSER_NOT_EMPTY")
    proof = result.get("submissionProof")
    key = result.get("conversationKey")
    if not (result.get("ok") is True and result.get("state") in {"SUBMITTED", "RESULT_PERSISTED"}
            and result.get("effectState") == "APPLIED_CONFIRMED" and result.get("ambiguous") is False
            and result.get("submitted") is True and result.get("submissionOnly") is True
            and isinstance(key, str) and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", key)
            and isinstance(proof, dict) and proof.get("userTextSha256") == text_sha
            and isinstance(proof.get("userTurnKey"), str) and proof["userTurnKey"]):
        return False
    digest = hashlib.sha256(json.dumps([operation_id, *expected[1:5], key, text_sha,
                                      proof["userTurnKey"]], ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()
    return proof.get("sha256") == digest


def _exact_new_chat_terminal_success(
    result: dict[str, Any], *, operation_id: str, instance_id: str
) -> bool:
    receipt = result.get("result") if isinstance(result.get("result"), dict) else {}
    reply = receipt.get("reply")
    text_sha256 = receipt.get("textSha256")
    supplied_hash = receipt.get("resultHash")
    try:
        tab_id = _positive_int(receipt.get("tabId"), "RCC_NEW_CHAT_TAB_INVALID")
        window_id = _positive_int(receipt.get("windowId"), "RCC_NEW_CHAT_WINDOW_INVALID")
    except PreconditionError:
        return False
    if not (
        result.get("ok") is True
        and str(result.get("relayId") or "") == operation_id
        and result.get("found") is True
        and result.get("completed") is True
        and result.get("pending") is False
        and receipt.get("ok") is True
        and receipt.get("command") == "new-chat-send"
        and str(receipt.get("operationId") or "") == operation_id
        and receipt.get("state") == "RESULT_PERSISTED"
        and receipt.get("effectState") == "APPLIED_CONFIRMED"
        and receipt.get("resultState") == "RESULT_PERSISTED"
        and receipt.get("instanceId") == instance_id
        and bool(str(receipt.get("sessionId") or "").strip())
        and bool(str(receipt.get("conversationKey") or "").strip())
        and isinstance(text_sha256, str)
        and re.fullmatch(r"[a-f0-9]{64}", text_sha256) is not None
        and isinstance(reply, str) and bool(reply.strip())
        and isinstance(supplied_hash, str)
        and re.fullmatch(r"[a-f0-9]{64}", supplied_hash) is not None
    ):
        return False
    expected_hash = hashlib.sha256(json.dumps([
        operation_id, instance_id, receipt["sessionId"], tab_id, window_id,
        receipt["conversationKey"], text_sha256, reply,
    ], ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    return supplied_hash == expected_hash


class BrowserFeature:
    capability = "browser"

    def __init__(
        self, client: RelayClient | None = None,
        store: Store | None = None,
        *, result_readback_timeout_s: float = _BOOTSTRAP_RESULT_READBACK_TIMEOUT_S,
        recovery_retry_interval_s: float = 0.5,
    ):
        self.client = client or NamedPipeRelayClient()
        self.store = store
        self.delivery_ledger = DeliveryLedger(store) if store is not None else None
        self.result_readback_timeout_s = result_readback_timeout_s
        self.recovery_retry_interval_s = max(0.01, recovery_retry_interval_s)
        # Target references deliberately live only in this Core process.  A
        # restart is therefore another safe expiry boundary, never a reason to
        # revive a stale numeric Chrome/RCC identifier.
        self._target_refs: dict[str, dict[str, Any]] = {}
        self._target_epochs: dict[tuple[str, str], str] = {}
        self._target_snapshots: dict[tuple[str, str], str] = {}

    def _request_rcc(self, **kwargs: Any) -> dict[str, Any]:
        """Send the installed RCC wire alias while retaining canonical public names.

        ``prepare`` stores the long-standing internal command spelling so its
        receipt and recovery rules remain stable.  Installed extension builds
        speak the canonical public spelling.  The extension maps old wire
        aliases to the same native key only for historical compatibility.
        """
        command = str(kwargs.get("command") or "")
        kwargs["command"] = _RCC_NATIVE_TO_WIRE_COMMAND.get(command, command)
        return self.client.request(**kwargs)

    def _solo_wake_origin(self, operation_id, extra, text, instance_id=None):
        """Bind app selection to the reserved solo send and its original Watch."""
        if not self.store or not re.fullmatch(r"loop-send-[0-9a-f]{32}", operation_id or ""):
            return None
        recovery = getattr(self, "solo_start_recovery", None)
        if recovery:
            origin = recovery.origin_for_send(operation_id, extra, text, instance_id)
            if origin:
                return origin
        with self.store._readonly() as db:
            row = db.execute("""SELECT n.conversation_key, run.work_id, o.assignment_epoch,
                    w.context_json AS current_watch, first_watch.context_json AS first_watch
                FROM loop_recipe_turns n
                JOIN loop_recipe_solo solo ON solo.loop_id=n.loop_id
                JOIN loop_recipe_objectives o ON o.loop_id=n.loop_id
                JOIN loop_recipe_v2_runs run ON run.loop_id=n.loop_id
                LEFT JOIN delayed_send_watches w ON w.task_id=n.watch_id AND w.generation=1
                    AND w.source_send_receipt=n.watch_operation_id
                LEFT JOIN loop_recipe_turns f ON f.loop_id=n.loop_id AND f.turn=1
                    AND f.conversation_key=n.conversation_key
                LEFT JOIN delayed_send_watches first_watch ON first_watch.task_id=f.watch_id
                    AND first_watch.generation=1 AND first_watch.source_send_receipt=f.watch_operation_id
                WHERE n.send_operation_id=? AND n.turn>1""", (operation_id,)).fetchone()
        if not row:
            return None
        from bct.send_delayed_message import _rcc_submitted_text_sha256
        first = json.loads(row["first_watch"] or "{}")
        current = json.loads(row["current_watch"] or "{}")
        if (row["work_id"] != extra["workId"] or row["conversation_key"] != extra["conversationKey"]
                or first.get("source_proof_kind") != "RCC_PREARM_USER_TURN"
                or current.get("source_send_operation_id") != operation_id
                or current.get("source_send_sha256") != _rcc_submitted_text_sha256(text)
                or any(c.get("work_id") != row["work_id"] or c.get("assignment_epoch") != row["assignment_epoch"]
                       for c in (first, current))
                or any(current.get("watched_" + field) != extra[key] for field, key in (
                    ("tab_id", "tabId"), ("session_id", "sessionId"), ("window_id", "windowId")))
                or not first.get("source_user_turn_key")
                or not re.fullmatch(r"[0-9a-f]{64}", first.get("source_user_sha256", ""))):
            raise ConfirmedFailure("LOOP_SOLO_WAKE_ORIGIN_UNVERIFIED", release_claims=True)
        if recovery:
            origin = recovery.origin_for_send(operation_id, extra, text, instance_id, first_watch=first)
            if origin:
                return origin
        return {"turnKey": first["source_user_turn_key"], "sha256": first["source_user_sha256"]}

    def _self_attachment(
        self, *, work: Work, instance_id: str, orchestration_session_id: object,
        node_id: object,
    ) -> dict[str, Any]:
        if self.store is None:
            raise PreconditionError("RCC_SELF_ATTACHMENT_STORE_UNAVAILABLE")
        session_id = str(orchestration_session_id or "").strip()
        resolved_node_id = str(node_id or "").strip()
        if (not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", session_id)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", resolved_node_id)):
            raise PreconditionError("RCC_SELF_IDENTITY_REQUIRED")
        try:
            attachment = self.store.active_rcc_attachment_for_node(
                work_id=work.work_id, orchestration_session_id=session_id,
                node_id=resolved_node_id, instance_id=instance_id,
            )
        except KeyError as exc:
            raise PreconditionError("RCC_SELF_ATTACHMENT_NOT_FOUND") from exc
        except ConflictError as exc:
            raise PreconditionError(str(exc)) from exc
        external_session = str(attachment.get("external_session_id") or "").strip()
        key = str(attachment.get("conversation_key") or "").strip().lower()
        if (not re.fullmatch(r"[a-f0-9]{32}", external_session)
                or not re.fullmatch(
                    r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", key
                )):
            raise PreconditionError("RCC_SELF_ATTACHMENT_IDENTITY_INVALID")
        try:
            tab_id = _positive_int(attachment.get("tab_id"), "RCC_SELF_ATTACHMENT_IDENTITY_INVALID")
            window_id = _positive_int(attachment.get("window_id"), "RCC_SELF_ATTACHMENT_IDENTITY_INVALID")
        except PreconditionError:
            raise PreconditionError("RCC_SELF_ATTACHMENT_IDENTITY_INVALID") from None
        return {
            "orchestrationSessionId": session_id,
            "nodeId": resolved_node_id,
            "attachmentId": str(attachment["attachment_id"]),
            "attachmentGeneration": int(attachment["generation"]),
            "sessionId": external_session,
            "tabId": tab_id,
            "windowId": window_id,
            "conversationKey": key,
            "raw": attachment,
        }

    def _wait_for_self_idle(self, *, values: dict[str, Any], request_id: str) -> bool:
        """Wait only for the exact bound ChatGPT tab; never queue a blind send."""
        extra = values["extra"]
        deadline = time.monotonic() + float(extra["idleTimeoutS"])
        probe_id = "self-idle." + hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:32]
        while True:
            try:
                observed = self._request_rcc(
                    instance_id=values["instance_id"], request_id=probe_id,
                    command="state", timeout_s=min(2.0, max(0.1, deadline - time.monotonic())),
                )
            except RelayEffectUnknown as exc:
                raise UnknownEffectError("RCC_SELF_IDLE_STATE_UNKNOWN") from exc
            except RelayUnavailable as exc:
                raise ConfirmedFailure("RCC_SELF_IDLE_STATE_UNAVAILABLE", release_claims=True) from exc
            state = observed.get("state") if isinstance(observed, dict) else None
            tabs = state.get("tabs") if isinstance(state, dict) else None
            endpoints = state.get("endpoints") if isinstance(state, dict) else None
            if not (isinstance(observed, dict) and observed.get("ok") is True
                    and isinstance(state, dict) and state.get("instanceId") == values["instance_id"]
                    and state.get("sessionId") == extra["sessionId"] and isinstance(tabs, list)
                    and isinstance(endpoints, list)):
                raise ConfirmedFailure("RCC_SELF_IDLE_STATE_INVALID", release_claims=True)
            tab_matches = [tab for tab in tabs if isinstance(tab, dict)
                           and int(tab.get("tabId") or 0) == extra["tabId"]]
            if len(tab_matches) != 1:
                raise ConfirmedFailure("RCC_SELF_TARGET_NOT_PRESENT", release_claims=True)
            # ``tabs`` is a Chrome-only observation: it deliberately carries
            # tab/window/url but not page-derived UUID or activity.  Those
            # fields are captured independently in ``endpoints``.  Reading a
            # UUID from ``tabs`` made every valid node-continue attempt fail
            # against the real RCC state contract as TARGET_CHANGED.
            endpoint_matches = [endpoint for endpoint in endpoints if isinstance(endpoint, dict)
                                and int(endpoint.get("tabId") or 0) == extra["tabId"]]
            if len(endpoint_matches) != 1:
                raise ConfirmedFailure("RCC_SELF_TARGET_NOT_PRESENT", release_claims=True)
            endpoint = endpoint_matches[0]
            if (str(endpoint.get("conversationKey") or "").lower() != extra["conversationKey"]
                    or int(endpoint.get("windowId") or 0) <= 0):
                raise ConfirmedFailure("RCC_SELF_TARGET_CHANGED", release_claims=True)
            if not isinstance(endpoint.get("generating"), bool):
                raise ConfirmedFailure("RCC_SELF_IDLE_ACTIVITY_UNKNOWN", release_claims=True)
            if endpoint["generating"] is not True:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(0.25, max(0.01, deadline - time.monotonic())))

    def _execute_self_command(self, request: FeatureRequest) -> FeatureResult:
        """Implement exact B->B transmission without making the caller guess IDs."""
        values = request.arguments
        command = values["command"]
        extra = values["extra"]
        continuation: dict[str, Any] | None = None
        phase = str(extra.get("phase") or "")
        if command == "node-continue":
            if self.store is None:
                raise ConfirmedFailure("NODE_CONTINUATION_STORE_UNAVAILABLE", release_claims=True)
            if phase == "close":
                try:
                    closed = self.store.close_node_continuation(
                        continuation_id=extra["continuationId"], work_id=extra["workId"],
                    )
                except KeyError as exc:
                    raise ConfirmedFailure("NODE_CONTINUATION_NOT_FOUND", release_claims=True) from exc
                except ConflictError as exc:
                    raise ConfirmedFailure(str(exc), release_claims=True) from exc
                return FeatureResult(Outcome.APPLIED, {
                    "command": command, "phase": "close",
                    "continuation_id": extra["continuationId"],
                    "continuation_state": closed["state"],
                }, release_claims=True, output={"continuation": closed})
            deadline_at = (time.time() + float(extra["totalTimeoutS"])
                           if phase == "open" else 0.0)
            attachment = {
                "attachment_id": extra["attachmentId"],
                "generation": extra["attachmentGeneration"],
                "instance_id": values["instance_id"],
                "external_session_id": extra["sessionId"],
                "tab_id": extra["tabId"], "window_id": extra["windowId"],
                "conversation_key": extra["conversationKey"],
            }
            try:
                continuation = self.store.reserve_node_continuation(
                    continuation_id=extra["continuationId"], work_id=extra["workId"],
                    orchestration_session_id=extra["orchestrationSessionId"],
                    node_id=extra["nodeId"], attachment=attachment,
                    max_self_turns=int(extra["maxSelfTurns"] or 0), deadline_at=deadline_at,
                    phase=phase, operation_id=request.operation_id,
                )
            except KeyError as exc:
                raise ConfirmedFailure("NODE_CONTINUATION_NOT_FOUND", release_claims=True) from exc
            except (ValueError, ConflictError) as exc:
                raise ConfirmedFailure(str(exc), release_claims=True) from exc
        try:
            if not self._wait_for_self_idle(values=values, request_id=request.operation_id):
                result = FeatureResult(Outcome.NOT_APPLIED, {
                    "command": command, "reason": "RCC_SELF_IDLE_TIMEOUT",
                    "idle_timeout_s": extra["idleTimeoutS"],
                }, release_claims=True)
            else:
                direct = FeatureRequest(
                    self.capability, request.target,
                    {**values, "command": "send-to-tab"}, request.resources, request.preconditions,
                    request.operation_id,
                )
                result = self.execute(direct)
        except UnknownEffectError:
            if continuation is not None:
                self.store.finish_node_continuation(
                    continuation_id=extra["continuationId"], operation_id=request.operation_id,
                    phase=phase, outcome=Outcome.UNKNOWN,
                )
            raise
        except ConfirmedFailure:
            if continuation is not None:
                self.store.finish_node_continuation(
                    continuation_id=extra["continuationId"], operation_id=request.operation_id,
                    phase=phase, outcome=Outcome.NOT_APPLIED,
                )
            raise
        if continuation is not None:
            continuation = self.store.finish_node_continuation(
                continuation_id=extra["continuationId"], operation_id=request.operation_id,
                phase=phase, outcome=result.outcome,
            )
        return FeatureResult(
            result.outcome,
            {**result.evidence, "command": command,
             "self_target": {"node_id": extra["nodeId"], "tab_id": extra["tabId"],
                             "conversation_key": extra["conversationKey"]},
             **({"continuation_id": extra["continuationId"],
                 "continuation_state": continuation["state"],
                 "used_self_turns": continuation["used_self_turns"],
                 "max_self_turns": continuation["max_self_turns"]} if continuation else {})},
            release_claims=result.release_claims,
            output={**result.output, **({"continuation": continuation} if continuation else {})},
        )

    def _read_target_state(self, *, instance_id: str, request_id: str) -> tuple[str, list[dict[str, Any]]]:
        """Read and validate the one RCC state snapshot used for a target ref.

        This is intentionally called from ``prepare`` for a mutating command:
        validation happens before Operations reserves the external-effect
        claim, so an expired/wrong transport reference cannot become UNKNOWN.
        """
        try:
            response = self._request_rcc(
                instance_id=instance_id, request_id=request_id, command="state",
                timeout_s=2.0,
            )
        except (RelayUnavailable, RelayEffectUnknown) as exc:
            raise PreconditionError("RCC_TARGET_REFERENCE_STATE_UNAVAILABLE") from exc
        state = response.get("state") if isinstance(response, dict) else None
        if not (
            isinstance(response, dict) and response.get("ok") is True
            and isinstance(state, dict) and state.get("instanceId") == instance_id
            and isinstance(state.get("sessionId"), str) and state["sessionId"].strip()
            and isinstance(state.get("tabs"), list)
        ):
            raise PreconditionError("RCC_TARGET_REFERENCE_STATE_INVALID")
        tabs = [tab for tab in state["tabs"] if isinstance(tab, dict)]
        # RCC state is a protocol projection, not a raw Chrome Tabs API
        # response.  `tabId` is the one canonical spelling of Chrome's
        # ephemeral tab identifier everywhere above the browser adapter.
        # Reject an old/raw `id` shape here rather than silently returning an
        # empty target list that makes a valid compose operation look absent.
        for tab in tabs:
            try:
                _positive_int(tab.get("tabId"), "RCC_TARGET_REFERENCE_STATE_INVALID")
                _positive_int(tab.get("windowId"), "RCC_TARGET_REFERENCE_STATE_INVALID")
            except PreconditionError as exc:
                raise PreconditionError("RCC_TARGET_REFERENCE_STATE_INVALID") from exc
        return state["sessionId"].strip(), tabs

    def _refresh_target_epoch(
        self, *, instance_id: str, session_id: str, tabs: list[dict[str, Any]]
    ) -> str:
        identity = (instance_id, session_id)
        snapshot = _target_snapshot_fingerprint(tabs)
        if self._target_snapshots.get(identity) != snapshot:
            self._target_snapshots[identity] = snapshot
            self._target_epochs[identity] = secrets.token_urlsafe(18)
        return self._target_epochs[identity]

    def _issue_target_refs(
        self, *, work_id: str, instance_id: str, session_id: str, tabs: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        epoch = self._refresh_target_epoch(
            instance_id=instance_id, session_id=session_id, tabs=tabs,
        )
        targets: list[dict[str, Any]] = []
        windows: set[int] = set()
        for tab in tabs:
            try:
                tab_id = _positive_int(tab.get("tabId"), "RCC_TARGET_DISCOVERY_INVALID")
                window_id = _positive_int(tab.get("windowId"), "RCC_TARGET_DISCOVERY_INVALID")
            except PreconditionError:
                continue
            windows.add(window_id)
            token = "rcc-target-v1." + secrets.token_urlsafe(32)
            self._target_refs[token] = {
                "workId": work_id, "instanceId": instance_id, "sessionId": session_id,
                "windowId": window_id, "tabId": tab_id, "epoch": epoch,
            }
            targets.append({
                "target_ref": token, "target_kind": "tab", "tab_id": tab_id,
                "window_id": window_id,
                "conversation_key": str(tab.get("conversationKey") or ""),
            })
        for window_id in sorted(windows):
            token = "rcc-target-v1." + secrets.token_urlsafe(32)
            self._target_refs[token] = {
                "workId": work_id, "instanceId": instance_id, "sessionId": session_id,
                "windowId": window_id, "tabId": None, "epoch": epoch,
            }
            targets.append({
                "target_ref": token, "target_kind": "window", "window_id": window_id,
            })
        return targets

    def _resolve_target_ref(
        self, *, work: Work, instance_id: str, target_ref: object, require_tab: bool
    ) -> dict[str, Any]:
        token = str(target_ref or "").strip()
        if not token:
            raise PreconditionError("RCC_TARGET_REFERENCE_REQUIRED")
        record = self._target_refs.get(token)
        if record is None:
            raise PreconditionError("RCC_TARGET_REFERENCE_UNKNOWN_OR_EXPIRED")
        if record["workId"] != work.work_id or record["instanceId"] != instance_id:
            raise PreconditionError("RCC_TARGET_REFERENCE_BINDING_MISMATCH")
        request_id = "rcc-target-check-" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]
        session_id, tabs = self._read_target_state(instance_id=instance_id, request_id=request_id)
        if session_id != record["sessionId"]:
            raise PreconditionError("RCC_TARGET_REFERENCE_SESSION_EXPIRED")
        epoch = self._refresh_target_epoch(
            instance_id=instance_id, session_id=session_id, tabs=tabs,
        )
        if epoch != record["epoch"]:
            raise PreconditionError("RCC_TARGET_REFERENCE_EPOCH_EXPIRED")
        if require_tab and record["tabId"] is None:
            raise PreconditionError("RCC_TARGET_REFERENCE_TAB_REQUIRED")
        matching = [
            tab for tab in tabs
            if int(tab.get("windowId") or 0) == record["windowId"]
            and (record["tabId"] is None or int(tab.get("tabId") or 0) == record["tabId"])
        ]
        if not matching:
            raise PreconditionError("RCC_TARGET_REFERENCE_TARGET_EXPIRED")
        return dict(record)

    def _prepare_send_message(self, *, work: Work, arguments: dict[str, Any]) -> FeatureRequest:
        """Single public alias, resolved before ONE Operation is reserved.

        The old RCC commands remain the transport; neither command is retried.
        """
        allowed = {"command", "instance_id", "timeout_s", "session_id",
                   "tab_id", "window_id", "conversation_key", "create_operation_id", "text", "submission_only"}
        unknown = set(arguments) - allowed
        if unknown:
            raise PreconditionError("RCC_ARGUMENT_NOT_ALLOWED:" + ",".join(sorted(unknown)))
        instance = validate_instance_id(arguments.get("instance_id"))
        session = str(arguments.get("session_id") or "").strip()
        tab_id = _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID")
        window_id = _positive_int(arguments.get("window_id"), "RCC_WINDOW_ID_INVALID")
        text = arguments.get("text")
        if not isinstance(text, str) or not text or len(text) > 12000:
            raise PreconditionError("RCC_DIRECT_TAB_TEXT_INVALID")
        if not re.fullmatch(r"[a-f0-9]{32}", session):
            raise PreconditionError("RCC_DIRECT_TAB_SESSION_ID_REQUIRED")
        create_id = str(arguments.get("create_operation_id") or "").strip()
        key = str(arguments.get("conversation_key") or "").strip().lower()
        if create_id and key:
            raise PreconditionError("RCC_SEND_MESSAGE_IDENTITY_AMBIGUOUS")
        if "submission_only" in arguments and not create_id:
            raise PreconditionError("RCC_BOOTSTRAP_SUBMISSION_MODE_REQUIRES_CREATION")
        if create_id:
            if self.store is None:
                raise PreconditionError("RCC_SEND_MESSAGE_CREATION_STORE_REQUIRED")
            try:
                creation = self.store.get_operation_for(
                    operation_id=create_id, work_id=work.work_id,
                    principal_id=work.owner_principal_id,
                )
            except (KeyError, ConflictError) as exc:
                raise PreconditionError("RCC_SEND_MESSAGE_CREATION_NOT_VERIFIED") from exc
            proof = creation.evidence
            if not (
                creation.state.value == "FINISHED"
                and creation.outcome == Outcome.APPLIED
                and proof.get("command") in {"create-chat-tab", "create-chat-window"}
                and proof.get("instance_id") == instance
                and proof.get("created_tab_id") == tab_id
                and proof.get("created_window_id") == window_id
                and proof.get("created_request_id") == create_id
            ):
                raise PreconditionError("RCC_SEND_MESSAGE_CREATION_NOT_VERIFIED")
            underlying = "send-to-created-tab"
        else:
            if "conversation_key" not in arguments:
                raise PreconditionError("RCC_SEND_MESSAGE_CONVERSATION_REQUIRED")
            underlying = "send-to-tab"
        # READ before Operation reservation. Never infer a candidate or fall back
        # to another transport on a failed precondition.
        state_read_started = time.monotonic()
        observed_session, tabs = self._read_target_state(
            instance_id=instance,
            request_id="rcc-target-send-message-" + secrets.token_hex(12),
        )
        state_read_ms = round((time.monotonic() - state_read_started) * 1000, 3)
        matches = [t for t in tabs if int(t.get("tabId") or 0) == tab_id]
        if (observed_session != session or len(matches) != 1
                or int(matches[0].get("windowId") or 0) != window_id):
            raise PreconditionError("RCC_SEND_MESSAGE_TARGET_CHANGED_OR_AMBIGUOUS")
        # Chrome tabs alone do not carry a trusted page UUID. The existing
        # direct-send RCC contract rechecks the UUID at the effect boundary.
        legacy = {k:v for k,v in arguments.items() if k != "conversation_key" or not create_id}
        legacy["command"] = underlying
        if not create_id:
            legacy.pop("create_operation_id", None)
        prepared = self.prepare(work=work, arguments=legacy)
        # Local pre-submit observation; never passed to RCC as a command.
        if prepared.arguments["extra"].get("submissionOnly") is not True:
            prepared.preconditions["send_message_state_read_ms"] = state_read_ms
        return prepared

    def _prepare_delayed_cancel(self, *, work: Work, arguments: dict[str, Any]) -> FeatureRequest:
        if set(arguments) != {"command","task_id","generation"}:
            raise PreconditionError("DELAYED_CANCEL_FIELDS_INVALID")
        task_id = str(arguments["task_id"]).strip()
        generation = arguments["generation"]
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}",task_id):
            raise PreconditionError("DELAYED_TASK_ID_INVALID")
        if type(generation) is not int or generation < 1:
            raise PreconditionError("DELAYED_GENERATION_INVALID")
        return FeatureRequest(
            self.capability,f"delayed-send:{work.work_id}:{task_id}",
            {"command":"delayed-send-cancel","task_id":task_id,
             "generation":generation,"work_id":work.work_id},
            (f"delayed-send:{work.work_id}:{task_id}",),
            {"command":"delayed-send-cancel","mutating":True},
        )

    def _prepare_send_delayed_message(
        self, *, work: Work, arguments: dict[str, Any]
    ) -> FeatureRequest:
        allowed = {"command","task_id","instance_id","conversation_key",
                   "manager_conversation_key","manager_instance_id",
                   "supervisor_conversation_key","supervisor_instance_id",
                   "planned_send_operation_id", "planned_send_text",
                   "bootstrap_create_operation_id",
                   "exclusive_conversation_watch", "max_generations",
                   "execution_path", "chain_direction_id",
                   "watched_session_id", "watched_tab_id", "watched_window_id"}
        if set(arguments) - allowed:
            raise PreconditionError("DELAYED_ARGUMENT_NOT_ALLOWED")
        task_id = str(arguments.get("task_id") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", task_id):
            raise PreconditionError("DELAYED_TASK_ID_INVALID")
        plan_id = str(arguments.get("planned_send_operation_id") or "").strip()
        plan_text = str(arguments.get("planned_send_text") or "")
        bootstrap_create_id = str(
            arguments.get("bootstrap_create_operation_id") or ""
        ).strip()
        exclusive = arguments.get("exclusive_conversation_watch", False)
        if type(exclusive) is not bool:
            raise PreconditionError("DELAYED_EXCLUSIVE_WATCH_INVALID")
        max_generations = arguments.get("max_generations", 0)
        if type(max_generations) is not int or not 0 <= max_generations <= 12:
            raise PreconditionError("DELAYED_MAX_GENERATIONS_INVALID")
        if bool(plan_id) != bool(plan_text) or (plan_id and
                (not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", plan_id)
                 or len(plan_text) > 12000)):
            raise PreconditionError("DELAYED_PLANNED_SOURCE_INVALID")
        if bootstrap_create_id and (
                not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", bootstrap_create_id)
                or not plan_id):
            raise PreconditionError("DELAYED_BOOTSTRAP_CREATION_INVALID")
        execution_path = str(arguments.get("execution_path") or "")
        direction_id = str(arguments.get("chain_direction_id") or "")
        if execution_path not in {"", "DIRECTION_DECLARED", "DIRECT_EXACT_TARGET", "LOOP"}:
            raise PreconditionError("DELAYED_EXECUTION_PATH_INVALID")
        if direction_id and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", direction_id):
            raise PreconditionError("DELAYED_CHAIN_DIRECTION_ID_INVALID")
        if (execution_path == "DIRECTION_DECLARED") != bool(direction_id):
            raise PreconditionError("DELAYED_EXECUTION_PATH_DIRECTION_MISMATCH")
        return FeatureRequest(
            self.capability, f"delayed-send:{work.work_id}:{task_id}",
            {"command":"send-delayed-message","task_id":task_id,
             "work_id":work.work_id,
             "instance_id":str(arguments.get("instance_id") or "").strip(),
             "conversation_key":str(arguments.get("conversation_key") or "").strip().lower(),
             "manager_conversation_key":str(
                 arguments.get("manager_conversation_key") or "").strip().lower(),
             "manager_instance_id":str(arguments.get("manager_instance_id") or "").strip(),
             "supervisor_conversation_key":str(
                 arguments.get("supervisor_conversation_key") or "").strip().lower(),
             "supervisor_instance_id":str(
                 arguments.get("supervisor_instance_id") or "").strip(),
             "planned_send_operation_id":plan_id,"planned_send_text":plan_text,
             "bootstrap_create_operation_id":bootstrap_create_id,
             "execution_path":execution_path,"chain_direction_id":direction_id,
             "exclusive_conversation_watch":exclusive,
             "max_generations":max_generations,
             "watched_session_id":str(arguments.get("watched_session_id") or ""),
             "watched_tab_id":int(arguments.get("watched_tab_id") or 0),
             "watched_window_id":int(arguments.get("watched_window_id") or 0)},
            (f"delayed-send:{work.work_id}:{task_id}",),
            {"command":"send-delayed-message","mutating":True},
        )

    def prepare(self, *, work: Work, arguments: dict[str, Any]) -> FeatureRequest:
        requested_command = str(arguments.get("command") or "").strip().lower()
        # ``rcc_*`` is the public spelling for an extension-native command.
        # Canonical public names describe the action and its target.  Older
        # public spellings and the extension's unprefixed wire spelling remain
        # compatibility aliases until every installed RCC version has moved.
        command = _RCC_PUBLIC_TO_NATIVE_COMMAND.get(
            requested_command,
            _RCC_COMPAT_PUBLIC_TO_NATIVE_COMMAND.get(
                requested_command,
                _BCT_PUBLIC_TO_INTERNAL_COMMAND.get(
                    requested_command,
                    _BCT_COMPAT_PUBLIC_TO_INTERNAL_COMMAND.get(
                        requested_command, requested_command,
                    ),
                ),
            ),
        )
        if command == "delayed-send-cancel":
            return self._prepare_delayed_cancel(work=work,arguments=arguments)
        if command == "send-delayed-message":
            return self._prepare_send_delayed_message(work=work, arguments=arguments)
        if command == "send-message":
            return self._prepare_send_message(work=work, arguments=arguments)
        if command not in _COMMANDS:
            raise PreconditionError("RCC_COMMAND_NOT_ALLOWED")
        try:
            instance_id = validate_instance_id(arguments.get("instance_id"))
        except ValueError as exc:
            raise PreconditionError(str(exc)) from exc
        try:
            timeout_s = float(arguments.get("timeout_s", 30.0))
        except (TypeError, ValueError) as exc:
            raise PreconditionError("RCC_TIMEOUT_INVALID") from exc
        if not 0.1 <= timeout_s <= 360.0:
            raise PreconditionError("RCC_TIMEOUT_INVALID")

        allowed = set(_COMMON)
        prepared: dict[str, Any] = {
            "command": command, "instance_id": instance_id,
            "timeout_s": timeout_s, "to": "", "text": "", "extra": {},
        }
        if command == "delivery-result":
            allowed.add("delivery_id")
            delivery_id = str(arguments.get("delivery_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", delivery_id):
                raise PreconditionError("RCC_DELIVERY_ID_INVALID")
            prepared["extra"].update({
                "deliveryId": delivery_id,
                "workId": work.work_id,
            })
        elif (command in {"result", "result-of-create-and-send", _RENAME_INSPECTION_COMMAND,
                          _OPERATOR_QUARANTINE_COMMAND}
                or command in _RECONCILE_COMMANDS):
            allowed.add("relay_id")
            relay_id = str(arguments.get("relay_id") or "").strip()
            if not relay_id or len(relay_id) > 80:
                raise PreconditionError("RCC_RESULT_OPERATION_ID_REQUIRED")
            prepared["text"] = relay_id
            if command == "reconcile-send-to-created-tab":
                allowed.add("original_submission")
                if "original_submission" in arguments and not isinstance(arguments["original_submission"], dict):
                    raise PreconditionError("RCC_BOOTSTRAP_ORIGINAL_SUBMISSION_INVALID")
            if command == "reconcile-send":
                allowed.update({"original_to", "original_text", "original_timeout_s"})
                original_to = arguments.get("original_to")
                original_text = arguments.get("original_text")
                try:
                    original_timeout = float(arguments.get("original_timeout_s"))
                except (ValueError, TypeError):
                    raise PreconditionError("RCC_RECONCILE_SEND_ORIGINAL_TIMEOUT_INVALID") from None
                if (not isinstance(original_to, str) or not original_to.strip()
                        or not isinstance(original_text, str) or not original_text
                        or not 0.1 <= original_timeout <= 360.0):
                    raise PreconditionError("RCC_RECONCILE_SEND_ORIGINAL_INVALID")
                prepared["extra"] = {
                    "originalTo": original_to.strip(),
                    "originalText": original_text,
                    "originalTimeoutS": original_timeout,
                }
            if command == _RENAME_INSPECTION_COMMAND:
                # This is the first, read-only step for historical rename recovery.
                # The receipt is the durable source of the original session and title,
                # so neither may be required before it is read.
                allowed.update({"tab_id", "conversation_key"})
                conversation_key = str(arguments.get("conversation_key") or "").strip()
                if not conversation_key:
                    raise PreconditionError("RCC_RENAME_INSPECTION_IDENTITY_REQUIRED")
                prepared["extra"].update({
                    "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                    "conversationKey": conversation_key,
                })
            if command == _OPERATOR_QUARANTINE_COMMAND:
                # This is an exceptional, audited containment action for a
                # historical receipt that has already been evicted.  It never
                # decides whether the rename applied and never releases the
                # original UNKNOWN claim.
                allowed.update({"session_id", "tab_id", "conversation_key", "title",
                                "original_timeout_s", "operator_justification",
                                "operator_acknowledgement"})
                session_id = str(arguments.get("session_id") or "").strip()
                conversation_key = str(arguments.get("conversation_key") or "").strip()
                title = str(arguments.get("title") or "").strip()
                justification = str(arguments.get("operator_justification") or "").strip()
                acknowledgement = str(arguments.get("operator_acknowledgement") or "").strip()
                if (not session_id or not conversation_key or not title or len(title) > 100
                        or not justification or not acknowledgement or len(justification) > 500
                        or len(acknowledgement) > 200):
                    raise PreconditionError("RCC_RENAME_OPERATOR_QUARANTINE_ACK_REQUIRED")
                prepared["extra"].update({
                    "sessionId": session_id,
                    "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                    "conversationKey": conversation_key,
                    "title": title,
                    "originalTimeoutS": float(arguments.get("original_timeout_s", 30.0)),
                    "operatorJustification": justification,
                    "operatorAcknowledgement": acknowledgement,
                })
            if command in {"reconcile-rename-conversation", "reclassify-rename-claim"}:
                allowed.update({"relay_id", "session_id", "tab_id", "conversation_key", "title", "original_timeout_s"})
                relay_id = str(arguments.get("relay_id") or "").strip()
                session_id = str(arguments.get("session_id") or "").strip()
                conversation_key = str(arguments.get("conversation_key") or "").strip()
                title = str(arguments.get("title") or "").strip()
                if (not relay_id or len(relay_id) > 80 or not session_id or
                        not conversation_key or not title or len(title) > 100):
                    raise PreconditionError("RCC_RENAME_RECONCILE_EXACT_IDENTITY_REQUIRED")
                prepared["text"] = relay_id
                prepared["extra"].update({
                    "sessionId": session_id,
                    "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                    "conversationKey": conversation_key,
                    "title": title,
                    "originalTimeoutS": float(arguments.get("original_timeout_s", 30.0)),
                })
        elif command in _READ_COMMANDS:
            if command in {"ping", "probe-tabs", "diagnose-composer"}:
                pass
            elif command in {"probe", "api-probe", "main-capture-get"}:
                allowed.add("to")
                target = str(arguments.get("to") or "").strip()
                if not target or len(target) > 80:
                    raise PreconditionError("RCC_READ_TARGET_REQUIRED")
                prepared["to"] = target
            elif command in {"diagnose-activity", "diagnose-conversation-ui"}:
                allowed.add("conversation_key")
                key = str(arguments.get("conversation_key") or "").strip().lower()
                if key and not re.fullmatch(
                    r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", key
                ):
                    raise PreconditionError("RCC_DIAGNOSTIC_CONVERSATION_KEY_INVALID")
                prepared["text"] = key
                if command == "diagnose-conversation-ui":
                    prepared["extra"]["conversationKey"] = key
            elif command == "rename-receipt":
                allowed.update({"relay_id", "tab_id", "conversation_key"})
                relay_id = str(arguments.get("relay_id") or "").strip()
                key = str(arguments.get("conversation_key") or "").strip().lower()
                if (not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", relay_id)
                        or not re.fullmatch(
                            r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", key
                        )):
                    raise PreconditionError("RCC_RENAME_RECEIPT_IDENTITY_REQUIRED")
                prepared["text"] = relay_id
                prepared["extra"].update({
                    "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                    "conversationKey": key,
                })
            elif command == "target-discover":
                prepared["extra"]["workId"] = work.work_id
            elif command == "tab-get":
                allowed.add("tab_id")
                prepared["extra"]["tabId"] = _positive_int(
                    arguments.get("tab_id"), "RCC_TAB_ID_INVALID"
                )
            elif command == "window-get":
                allowed.add("window_id")
                prepared["extra"]["windowId"] = _positive_int(
                    arguments.get("window_id"), "RCC_WINDOW_ID_INVALID"
                )
            elif command in {"tab-groups-list", "tab-group-get"}:
                # Groups are ordinary Chrome state, but their numeric IDs are
                # scoped to the current RCC endpoint lifetime.  Require the
                # session observed from `state` so a reconnect cannot make a
                # stale group lookup appear current.
                allowed.add("session_id")
                session = str(arguments.get("session_id") or "").strip()
                if not re.fullmatch(r"[a-f0-9]{32}", session):
                    raise PreconditionError("RCC_TAB_GROUP_SESSION_ID_REQUIRED")
                prepared["extra"]["sessionId"] = session
                if command == "tab-groups-list":
                    pass
                else:
                    allowed.add("group_id")
                    prepared["extra"]["groupId"] = _nonnegative_int(
                        arguments.get("group_id"), "RCC_TAB_GROUP_ID_INVALID"
                    )
            elif command == "read-latest-assistant":
                allowed.update({"session_id", "tab_id", "window_id", "conversation_key"})
                session = str(arguments.get("session_id") or "").strip()
                key = str(arguments.get("conversation_key") or "").strip().lower()
                if (not re.fullmatch(r"[a-f0-9]{32}", session)
                        or not re.fullmatch(
                            r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", key
                        )):
                    raise PreconditionError("RCC_READ_LATEST_ASSISTANT_IDENTITY_REQUIRED")
                prepared["extra"].update({
                    "sessionId": session,
                    "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                    "windowId": _positive_int(arguments.get("window_id"), "RCC_WINDOW_ID_INVALID"),
                    "conversationKey": key,
                })
        elif command in {"create-chat-window", "reload-extension"}:
            pass
        elif command in {"create-and-send", "new-chat-send"}:
            # The opaque target reference is resolved before reservation. A
            # terminal prior RCC claim, if any, is handled by the coordinator's
            # common read-only live-proof path and never authorizes a retry.
            if any(key in arguments for key in {"window_id", "tab_id", "session_id"}):
                raise PreconditionError("RCC_LEGACY_NUMERIC_TARGET_REJECTED")
            allowed.update({"mode", "text", "target_ref"})
            mode = str(arguments.get("mode") or "").strip().lower()
            message = str(arguments.get("text") or "")
            if mode != "tab" or not message:
                raise PreconditionError("RCC_COMPOSE_MODE_OR_TEXT_REQUIRED")
            if timeout_s < 30.0:
                raise PreconditionError("RCC_NEW_CHAT_TIMEOUT_TOO_SHORT")
            prepared["text"] = message
            prepared["extra"]["mode"] = mode
            target = self._resolve_target_ref(
                work=work, instance_id=instance_id,
                target_ref=arguments.get("target_ref"), require_tab=False,
            )
            prepared["extra"].update({
                "windowId": target["windowId"], "targetRef": str(arguments["target_ref"]),
                "targetEpoch": target["epoch"],
            })
        elif command == "conversation-bind":
            # Binding records one logical label against one already observed
            # endpoint. The label is workflow metadata, not an execution
            # rank; RCC independently verifies the exact tab/UUID/session.
            allowed.update({
                "to", "session_id", "tab_id", "conversation_key", "binding_receipt_id",
                "replace_stale", "expected_current_conversation_key",
                "expected_current_binding_receipt_id",
            })
            role = str(arguments.get("to") or "").strip()
            session = str(arguments.get("session_id") or "").strip()
            key = str(arguments.get("conversation_key") or "").strip().lower()
            receipt_id = str(arguments.get("binding_receipt_id") or "").strip()
            key_pattern = r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
            if (not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", role)
                    or not session or len(session) > 128
                    or not re.fullmatch(key_pattern, key)
                    or not re.fullmatch(r"RCB-[A-Z0-9]{12,40}", receipt_id)):
                raise PreconditionError("RCC_CONVERSATION_BIND_IDENTITY_REQUIRED")
            replace_stale = arguments.get("replace_stale") is True
            expected_key = str(arguments.get("expected_current_conversation_key") or "").strip().lower()
            expected_receipt = str(arguments.get("expected_current_binding_receipt_id") or "").strip()
            if replace_stale and (
                not re.fullmatch(key_pattern, expected_key)
                or not re.fullmatch(r"RCB-[A-Z0-9]{12,40}", expected_receipt)
            ):
                raise PreconditionError("RCC_CONVERSATION_BIND_REPLACEMENT_FENCE_REQUIRED")
            prepared["to"] = role
            prepared["extra"].update({
                "sessionId": session,
                "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                "conversationKey": key,
                "bindingReceiptId": receipt_id,
                "replaceStale": replace_stale,
                "expectedCurrentConversationKey": expected_key,
                "expectedCurrentBindingReceiptId": expected_receipt,
            })
        elif command == "create-chat-tab":
            allowed.add("window_id")
            if arguments.get("window_id") is not None:
                prepared["extra"]["windowId"] = _positive_int(
                    arguments["window_id"], "RCC_WINDOW_ID_INVALID"
                )
        elif command == "send":
            allowed.update({"to", "text"})
            prepared["to"] = str(arguments.get("to") or "").strip()
            prepared["text"] = str(arguments.get("text") or "")
            if not prepared["to"] or not prepared["text"]:
                raise PreconditionError("RCC_SEND_TARGET_AND_TEXT_REQUIRED")
        elif command == "simple-relay-bind":
            allowed.update({"manager_conversation_key", "worker_conversation_key"})
            manager_key = str(arguments.get("manager_conversation_key") or "").strip().lower()
            worker_key = str(arguments.get("worker_conversation_key") or "").strip().lower()
            key_pattern = r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
            if (not re.fullmatch(key_pattern, manager_key) or not re.fullmatch(key_pattern, worker_key)
                    or manager_key == worker_key):
                raise PreconditionError("RCC_SIMPLE_RELAY_BINDING_INVALID")
            prepared["extra"].update({
                "managerConversationKey": manager_key,
                "workerConversationKey": worker_key,
            })
        elif command == "simple-relay-send":
            allowed.update({"from", "text"})
            source = str(arguments.get("from") or "").strip().lower()
            body = str(arguments.get("text") or "")
            if source not in {"manager", "worker"} or not body or len(body) > 12000:
                raise PreconditionError("RCC_SIMPLE_RELAY_SEND_INVALID")
            prepared["text"] = body
            prepared["extra"]["from"] = source
        elif command == "simple-relay-return":
            allowed.add("source_operation_id")
            source_operation_id = str(arguments.get("source_operation_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", source_operation_id):
                raise PreconditionError("RCC_SIMPLE_RELAY_SOURCE_OPERATION_INVALID")
            prepared["extra"]["sourceOperationId"] = source_operation_id
        elif command == "delivery-preview":
            allowed.update({
                "delivery_id", "manager_conversation_key",
                "worker_conversation_key", "text", "scope_id",
                "worker_result_preview",
            })
            delivery_id = str(arguments.get("delivery_id") or "").strip()
            manager_key = str(arguments.get("manager_conversation_key") or "").strip().lower()
            worker_key = str(arguments.get("worker_conversation_key") or "").strip().lower()
            body = str(arguments.get("text") or "")
            scope_id = str(arguments.get("scope_id") or "")
            worker_result_preview = str(arguments.get("worker_result_preview") or "")
            key_pattern = r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
            if (not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", delivery_id)
                    or not re.fullmatch(key_pattern, manager_key)
                    or not re.fullmatch(key_pattern, worker_key)
                    or manager_key == worker_key or not body or "\x00" in body
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", scope_id)
                    or not worker_result_preview.strip() or "\x00" in worker_result_preview
                    or utf16_units(worker_result_preview) > 12000):
                raise PreconditionError("RCC_DELIVERY_PREVIEW_INVALID")
            if self.delivery_ledger is None:
                raise PreconditionError("RCC_DELIVERY_COMPOSE_STORE_REQUIRED")
            prepared["text"] = body
            prepared["extra"].update({
                "deliveryId": delivery_id,
                "managerConversationKey": manager_key,
                "workerConversationKey": worker_key,
                "scopeId": scope_id,
                "workerResultPreview": worker_result_preview,
                "workId": work.work_id,
            })
        elif command == "delivery-start":
            allowed.update({
                "delivery_id", "manager_conversation_key",
                "worker_conversation_key", "text", "scope_id",
            })
            delivery_id = str(arguments.get("delivery_id") or "").strip()
            manager_key = str(arguments.get("manager_conversation_key") or "").strip().lower()
            worker_key = str(arguments.get("worker_conversation_key") or "").strip().lower()
            body = str(arguments.get("text") or "")
            key_pattern = r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
            if (not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", delivery_id)
                    or not re.fullmatch(key_pattern, manager_key)
                    or not re.fullmatch(key_pattern, worker_key)
                    or manager_key == worker_key or not body or utf16_units(body) > 12000):
                raise PreconditionError("RCC_DELIVERY_START_INVALID")
            original_task = body
            from bct.relay_settings import read_relay_settings
            try:
                delivery_settings = read_relay_settings(
                    str(arguments.get("scope_id") or "")
                )
            except (ValueError, OSError, UnicodeError) as exc:
                raise PreconditionError("RCC_DELIVERY_SETTINGS_INVALID") from exc
            # Opt in to BCT's canonical roster + editable Worker note without
            # changing RCC's native command, return path or Delivery schema.
            # Prepare the exact bytes once BEFORE hashing/fencing the effect.
            if "scope_id" in arguments:
                if self.delivery_ledger is None:
                    raise PreconditionError("RCC_DELIVERY_COMPOSE_STORE_REQUIRED")
                from bct.relay_prompt import compose_worker_delivery
                try:
                    body = compose_worker_delivery(
                        store=self.delivery_ledger.store,
                        scope_id=arguments["scope_id"],
                        manager_conversation_key=manager_key,
                        worker_conversation_key=worker_key,
                        task=body,
                        work_id=work.work_id,
                    )
                except ValueError as exc:
                    raise PreconditionError(str(exc)) from exc
                prepared["extra"]["scopeId"] = arguments["scope_id"]
                prepared["extra"]["originalTask"] = original_task
            prepared["text"] = body
            prepared["extra"].update({
                "deliveryId": delivery_id,
                "managerConversationKey": manager_key,
                "workerConversationKey": worker_key,
                "requestSha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                "workId": work.work_id,
                "targetBusyPolicy": delivery_settings["target_busy_policy"],
                "continuationMode": delivery_settings["continuation_mode"],
                "composerWakeMode": delivery_settings["composer_wake_mode"],
                "sendButtonWaitMs": delivery_settings["send_button_wait_ms"],
                "deliverySettingsSha256": delivery_settings["config_sha256"],
            })
        elif command in {"delivery-cancel", "delivery-status", "delivery-return", "delivery-manager-status",
                        "delivery-recovery-inspect"}:
            allowed.add("delivery_id")
            delivery_id = str(arguments.get("delivery_id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", delivery_id):
                raise PreconditionError("RCC_DELIVERY_ID_INVALID")
            prepared["extra"].update({
                "deliveryId": delivery_id,
                "workId": work.work_id,
            })
        elif command == "retire-composer-draft":
            allowed.update({
                "conversation_key", "expected_draft_sha256", "resume_delivery_id",
                "superseded_work_id", "superseded_delivery_id",
            })
            conversation_key = str(arguments.get("conversation_key") or "").strip().lower()
            expected_sha = str(arguments.get("expected_draft_sha256") or "").strip().lower()
            resume_delivery_id = str(arguments.get("resume_delivery_id") or "").strip()
            superseded_work_id = str(arguments.get("superseded_work_id") or "").strip()
            superseded_delivery_id = str(arguments.get("superseded_delivery_id") or "").strip()
            key_pattern = r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
            if (not re.fullmatch(key_pattern, conversation_key)
                    or not re.fullmatch(r"[a-f0-9]{64}", expected_sha)
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", resume_delivery_id)
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", superseded_work_id)
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", superseded_delivery_id)):
                raise PreconditionError("RCC_DRAFT_RETIRE_ARGUMENT_INVALID")
            if self.delivery_ledger is None:
                raise PreconditionError("RCC_DELIVERY_LEDGER_UNAVAILABLE")
            try:
                superseded_work = self.delivery_ledger.store.get_work(superseded_work_id)
                superseded = self.delivery_ledger.get_for_work(
                    delivery_id=superseded_delivery_id, work_id=superseded_work_id,
                )
            except (KeyError, ConflictError) as exc:
                raise PreconditionError("RCC_DRAFT_RETIRE_SUPERSEDED_NOT_FOUND") from exc
            if (superseded_work.owner_principal_id != work.owner_principal_id
                    or superseded["state"] != DeliveryState.NEEDS_REVIEW.value
                    or superseded["worker_conversation_key"] != conversation_key
                    or superseded["request_sha256"] != expected_sha):
                raise PreconditionError("RCC_DRAFT_RETIRE_SUPERSEDED_IDENTITY_INVALID")
            prepared["extra"].update({
                "conversationKey": conversation_key,
                "expectedDraftSha256": expected_sha,
                "resumeDeliveryId": resume_delivery_id,
                "supersededWorkId": superseded_work_id,
                "supersededDeliveryId": superseded_delivery_id,
                "workId": work.work_id,
            })
        elif command == "retire-recovered-execution":
            allowed.update({
                "conversation_key", "delivery_id", "expected_request_sha256",
                "expected_response_sha256", "expected_response_length",
            })
            conversation_key = str(arguments.get("conversation_key") or "").strip().lower()
            delivery_id = str(arguments.get("delivery_id") or "").strip()
            request_sha = str(arguments.get("expected_request_sha256") or "").strip().lower()
            response_sha = str(arguments.get("expected_response_sha256") or "").strip().lower()
            try:
                response_length = int(arguments.get("expected_response_length"))
            except (TypeError, ValueError) as exc:
                raise PreconditionError("RCC_RECOVERED_RETIRE_ARGUMENT_INVALID") from exc
            key_pattern = r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}"
            if (not re.fullmatch(key_pattern, conversation_key)
                    or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", delivery_id)
                    or not re.fullmatch(r"[a-f0-9]{64}", request_sha)
                    or not re.fullmatch(r"[a-f0-9]{64}", response_sha)
                    or response_length <= 0):
                raise PreconditionError("RCC_RECOVERED_RETIRE_ARGUMENT_INVALID")
            if self.delivery_ledger is None:
                raise PreconditionError("RCC_DELIVERY_LEDGER_UNAVAILABLE")
            try:
                recovered = self.delivery_ledger.get_for_work(
                    delivery_id=delivery_id, work_id=work.work_id,
                )
            except (KeyError, ConflictError) as exc:
                raise PreconditionError("RCC_RECOVERED_RETIRE_DELIVERY_NOT_FOUND") from exc
            if (recovered["state"] != DeliveryState.NEEDS_REVIEW.value
                    or recovered["worker_conversation_key"] != conversation_key
                    or recovered["request_sha256"] != request_sha):
                raise PreconditionError("RCC_RECOVERED_RETIRE_IDENTITY_INVALID")
            prepared["extra"].update({
                "conversationKey": conversation_key, "deliveryId": delivery_id,
                "expectedRequestSha256": request_sha,
                "expectedResponseSha256": response_sha,
                "expectedResponseLength": response_length, "workId": work.work_id,
            })
        elif command in {"send-to-self", "node-continue"}:
            allowed.update({"orchestration_session_id", "node_id", "text", "idle_timeout_s"})
            phase = ""
            continuation_id = ""
            if command == "node-continue":
                allowed.update({"continuation_id", "phase", "max_self_turns", "total_timeout_s"})
                phase = str(arguments.get("phase") or "").strip().lower()
                continuation_id = str(arguments.get("continuation_id") or "").strip()
                if phase not in {"open", "continue", "close"}:
                    raise PreconditionError("NODE_CONTINUATION_PHASE_INVALID")
                if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", continuation_id):
                    raise PreconditionError("NODE_CONTINUATION_ID_INVALID")
            text = str(arguments.get("text") or "")
            if command == "node-continue" and phase == "close":
                if text:
                    raise PreconditionError("NODE_CONTINUATION_CLOSE_TEXT_FORBIDDEN")
            elif not text or len(text) > 12000:
                raise PreconditionError("RCC_SELF_TEXT_INVALID")
            try:
                idle_timeout_s = float(arguments.get("idle_timeout_s", 90.0))
            except (TypeError, ValueError) as exc:
                raise PreconditionError("RCC_SELF_IDLE_TIMEOUT_INVALID") from exc
            if not 0.1 <= idle_timeout_s <= 360.0:
                raise PreconditionError("RCC_SELF_IDLE_TIMEOUT_INVALID")
            target = self._self_attachment(
                work=work, instance_id=instance_id,
                orchestration_session_id=arguments.get("orchestration_session_id"),
                node_id=arguments.get("node_id"),
            )
            if command == "node-continue" and phase == "open":
                try:
                    max_self_turns = int(arguments.get("max_self_turns"))
                    total_timeout_s = float(arguments.get("total_timeout_s"))
                except (TypeError, ValueError) as exc:
                    raise PreconditionError("NODE_CONTINUATION_BUDGET_INVALID") from exc
                if not 1 <= max_self_turns <= 8 or not 1.0 <= total_timeout_s <= 3600.0:
                    raise PreconditionError("NODE_CONTINUATION_BUDGET_INVALID")
            elif command == "node-continue" and phase == "continue":
                if "max_self_turns" in arguments or "total_timeout_s" in arguments:
                    raise PreconditionError("NODE_CONTINUATION_BUDGET_IMMUTABLE")
                max_self_turns = None
                total_timeout_s = None
            else:
                max_self_turns = None
                total_timeout_s = None
            prepared["text"] = text
            prepared["extra"].update({
                "workId": work.work_id,
                "sessionId": target["sessionId"], "tabId": target["tabId"],
                "windowId": target["windowId"], "conversationKey": target["conversationKey"],
                "orchestrationSessionId": target["orchestrationSessionId"],
                "nodeId": target["nodeId"], "attachmentId": target["attachmentId"],
                "attachmentGeneration": target["attachmentGeneration"],
                "idleTimeoutS": idle_timeout_s,
            })
            if command == "node-continue":
                prepared["extra"].update({
                    "continuationId": continuation_id, "phase": phase,
                    "maxSelfTurns": max_self_turns, "totalTimeoutS": total_timeout_s,
                })
        elif command == "send-to-tab":
            allowed.update({"session_id", "tab_id", "window_id", "conversation_key", "text"})
            session = str(arguments.get("session_id") or "").strip()
            key = str(arguments.get("conversation_key") or "").strip().lower()
            body = str(arguments.get("text") or "")
            if not session or not re.fullmatch(r"[a-f0-9]{32}", session):
                raise PreconditionError("RCC_DIRECT_TAB_SESSION_ID_REQUIRED")
            if (key and not re.fullmatch(
                    r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", key)):
                raise PreconditionError("RCC_DIRECT_TAB_CONVERSATION_KEY_INVALID")
            if not body or len(body) > 12000:
                raise PreconditionError("RCC_DIRECT_TAB_TEXT_INVALID")
            prepared["text"] = body
            prepared["extra"].update({
                "sessionId": session, "workId": work.work_id,
                "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                "windowId": _positive_int(arguments.get("window_id"), "RCC_WINDOW_ID_INVALID"),
                "conversationKey": key, "instanceId": instance_id,
            })
        elif command == "send-to-created-tab":
            allowed.update({
                "session_id", "tab_id", "window_id", "create_operation_id", "text", "submission_only",
            })
            session_id = str(arguments.get("session_id") or "").strip()
            create_id = str(arguments.get("create_operation_id") or "").strip()
            text = str(arguments.get("text") or "")
            if not session_id or not create_id or not text:
                raise PreconditionError("RCC_BOOTSTRAP_IDENTITY_REQUIRED")
            prepared["text"] = text
            prepared["extra"].update({
                "instanceId": instance_id, "sessionId": session_id,
                "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                "windowId": _positive_int(arguments.get("window_id"), "RCC_WINDOW_ID_INVALID"),
                "createOperationId": create_id,
            })
            if "submission_only" in arguments:
                if type(arguments["submission_only"]) is not bool:
                    raise PreconditionError("RCC_BOOTSTRAP_SUBMISSION_MODE_INVALID")
                if arguments["submission_only"]:
                    if timeout_s < 45:
                        raise PreconditionError("RCC_BOOTSTRAP_SUBMISSION_TIMEOUT_TOO_SHORT")
                    prepared["extra"]["submissionOnly"] = True
        elif command == "move-tab":
            allowed.update({
                "session_id", "tab_id", "window_id", "target_window_id", "index",
                "conversation_key", "create_operation_id",
            })
            session_id = str(arguments.get("session_id") or "").strip()
            conversation_key = str(arguments.get("conversation_key") or "").strip()
            create_id = str(arguments.get("create_operation_id") or "").strip()
            try:
                index = int(arguments.get("index"))
            except (TypeError, ValueError) as exc:
                raise PreconditionError("RCC_TAB_INDEX_INVALID") from exc
            if not session_id or index < -1 or not (conversation_key or create_id):
                raise PreconditionError("RCC_MOVE_IDENTITY_REQUIRED")
            prepared["extra"].update({
                "instanceId": instance_id, "sessionId": session_id,
                "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                "windowId": _positive_int(arguments.get("window_id"), "RCC_WINDOW_ID_INVALID"),
                "targetWindowId": _positive_int(
                    arguments.get("target_window_id"), "RCC_TARGET_WINDOW_ID_INVALID"
                ),
                "index": index, "conversationKey": conversation_key,
                "createOperationId": create_id,
            })
        elif command == "close-conversation-tab":
            allowed.update({"session_id", "tab_id", "window_id", "conversation_key"})
            session_id = str(arguments.get("session_id") or "").strip().lower()
            conversation_key = str(arguments.get("conversation_key") or "").strip().lower()
            if (not re.fullmatch(r"[a-f0-9]{32}", session_id)
                    or not re.fullmatch(
                        r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}",
                        conversation_key,
                    )):
                raise PreconditionError("RCC_CLOSE_CONVERSATION_IDENTITY_REQUIRED")
            prepared["extra"].update({
                "instanceId": instance_id, "sessionId": session_id,
                "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                "windowId": _positive_int(arguments.get("window_id"), "RCC_WINDOW_ID_INVALID"),
                "conversationKey": conversation_key,
            })
        elif command == "create-tab-group":
            allowed.update({"session_id", "tab_ids", "title", "color", "collapsed"})
            session = str(arguments.get("session_id") or "").strip()
            raw_tab_ids = arguments.get("tab_ids")
            if not re.fullmatch(r"[a-f0-9]{32}", session) or not isinstance(raw_tab_ids, list):
                raise PreconditionError("RCC_TAB_GROUP_CREATE_IDENTITY_REQUIRED")
            tab_ids = [_positive_int(value, "RCC_TAB_ID_INVALID") for value in raw_tab_ids]
            title = str(arguments.get("title") or "").strip()
            color = str(arguments.get("color") or "").strip().lower()
            collapsed = arguments.get("collapsed", False)
            if (not tab_ids or len(tab_ids) > 32 or len(set(tab_ids)) != len(tab_ids)
                    or not title or len(title) > 100 or color not in {
                        "grey", "blue", "red", "yellow", "green", "pink", "purple", "cyan", "orange"
                    } or not isinstance(collapsed, bool)):
                raise PreconditionError("RCC_TAB_GROUP_CREATE_ARGUMENT_INVALID")
            prepared["extra"].update({"sessionId": session, "tabIds": tab_ids, "title": title,
                                      "color": color, "collapsed": collapsed})
        elif command in {"add-tab-to-group", "remove-tab-from-group"}:
            allowed.update({"session_id", "group_id", "tab_id"})
            session = str(arguments.get("session_id") or "").strip()
            if not re.fullmatch(r"[a-f0-9]{32}", session):
                raise PreconditionError("RCC_TAB_GROUP_SESSION_ID_REQUIRED")
            prepared["extra"].update({
                "sessionId": session,
                "groupId": _nonnegative_int(arguments.get("group_id"), "RCC_TAB_GROUP_ID_INVALID"),
                "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
            })
        elif command == "move-tab-group":
            allowed.update({"session_id", "group_id", "window_id", "target_window_id", "index"})
            session = str(arguments.get("session_id") or "").strip()
            try:
                index = int(arguments.get("index"))
            except (TypeError, ValueError) as exc:
                raise PreconditionError("RCC_TAB_GROUP_INDEX_INVALID") from exc
            if not re.fullmatch(r"[a-f0-9]{32}", session) or index < -1:
                raise PreconditionError("RCC_TAB_GROUP_MOVE_IDENTITY_REQUIRED")
            prepared["extra"].update({
                "sessionId": session,
                "groupId": _nonnegative_int(arguments.get("group_id"), "RCC_TAB_GROUP_ID_INVALID"),
                "windowId": _positive_int(arguments.get("window_id"), "RCC_WINDOW_ID_INVALID"),
                "targetWindowId": _positive_int(
                    arguments.get("target_window_id"), "RCC_TARGET_WINDOW_ID_INVALID"
                ), "index": index,
            })
        elif command == "update-tab-group":
            allowed.update({"session_id", "group_id", "title", "color", "collapsed"})
            session = str(arguments.get("session_id") or "").strip()
            title = arguments.get("title")
            color = arguments.get("color")
            collapsed = arguments.get("collapsed")
            if not re.fullmatch(r"[a-f0-9]{32}", session):
                raise PreconditionError("RCC_TAB_GROUP_SESSION_ID_REQUIRED")
            if title is not None and (not isinstance(title, str) or not title.strip() or len(title.strip()) > 100):
                raise PreconditionError("RCC_TAB_GROUP_TITLE_INVALID")
            if color is not None and (not isinstance(color, str) or color.strip().lower() not in {
                    "grey", "blue", "red", "yellow", "green", "pink", "purple", "cyan", "orange"}):
                raise PreconditionError("RCC_TAB_GROUP_COLOR_INVALID")
            if collapsed is not None and not isinstance(collapsed, bool):
                raise PreconditionError("RCC_TAB_GROUP_COLLAPSED_INVALID")
            if title is None and color is None and collapsed is None:
                raise PreconditionError("RCC_TAB_GROUP_UPDATE_EMPTY")
            prepared["extra"].update({"sessionId": session,
                "groupId": _nonnegative_int(arguments.get("group_id"), "RCC_TAB_GROUP_ID_INVALID"),
                "title": title.strip() if isinstance(title, str) else None,
                "color": color.strip().lower() if isinstance(color, str) else None,
                "collapsed": collapsed})
        elif command == "node-label-notify":
            allowed.update({"session_id", "tab_id", "window_id", "conversation_key", "event_id"})
            uuid = str(arguments.get("conversation_key") or "").strip().lower()
            if not re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", uuid):
                raise PreconditionError("RCC_NODE_LABEL_UUID_INVALID")
            event_id = _positive_int(arguments.get("event_id"), "RCC_NODE_LABEL_EVENT_ID_INVALID")
            if self.store is None:
                raise PreconditionError("RCC_NODE_LABEL_STORE_REQUIRED")
            event = self.store.node_label_notification(event_id)
            if event is None or event["conversation_key"] != uuid or event["status"] != "STARTED":
                raise PreconditionError("RCC_NODE_LABEL_EVENT_NOT_COMMITTED")
            session = str(arguments.get("session_id") or "").strip()
            if not re.fullmatch(r"[a-f0-9]{32}", session):
                raise PreconditionError("RCC_NODE_LABEL_SESSION_INVALID")
            prepared["extra"].update({
                "sessionId": session,
                "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                "windowId": _positive_int(arguments.get("window_id"), "RCC_WINDOW_ID_INVALID"),
                "conversationKey": uuid,
                "eventId": event_id,
            })
        elif command == "rename-conversation":
            allowed.update({"session_id", "tab_id", "conversation_key", "title"})
            session_id = str(arguments.get("session_id") or "").strip()
            conversation_key = str(arguments.get("conversation_key") or "").strip()
            title = str(arguments.get("title") or "").strip()
            if not session_id or not conversation_key or not title or len(title) > 100:
                raise PreconditionError("RCC_RENAME_IDENTITY_REQUIRED")
            prepared["extra"].update({
                "sessionId": session_id,
                "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                "conversationKey": conversation_key,
                "title": title,
            })
        elif command == "rename-dot":
            allowed.update({"session_id", "tab_id", "dot_key", "title"})
            session_id = str(arguments.get("session_id") or "").strip()
            dot_reference = str(arguments.get("dot_key") or "").strip()
            title = str(arguments.get("title") or "").strip()
            if (not session_id or
                    not re.fullmatch(r"[A-Za-z0-9_-]{1,160}~[A-Za-z0-9_-]{1,160}", dot_reference) or
                    not title or len(title) > 100):
                raise PreconditionError("RCC_DOT_RENAME_IDENTITY_REQUIRED")
            prepared["extra"].update({
                "sessionId": session_id,
                "tabId": _positive_int(arguments.get("tab_id"), "RCC_TAB_ID_INVALID"),
                "dotKey": dot_reference,
                "title": title,
            })
        unknown = set(arguments) - allowed
        if unknown:
            raise PreconditionError("RCC_ARGUMENT_NOT_ALLOWED:" + ",".join(sorted(unknown)))
        resource = "rcc-instance:" + instance_id
        if command == "reload-extension":
            # Reload is maintenance for the already-running RCC identity, not
            # another browser/message effect.  Keep it mutually exclusive with
            # live RCC-wide execution in Store, while allowing immutable
            # FINISHED/UNKNOWN effect history to remain recorded.
            resource += ":maintenance:reload-extension"
        elif command in {"send-to-tab", "send-to-self", "node-continue", "node-label-notify"}:
            resource += ":direct-tab:" + str(prepared["extra"]["tabId"])
        elif command == "close-conversation-tab":
            resource += (":close:" + str(prepared["extra"]["tabId"]) + ":"
                         + str(prepared["extra"]["conversationKey"]))
        elif command in {"add-tab-to-group", "remove-tab-from-group", "move-tab-group", "update-tab-group"}:
            resource += ":tab-group:" + str(prepared["extra"]["groupId"])
        elif command == "create-tab-group":
            resource += ":tab-group-create:" + ",".join(map(str, prepared["extra"]["tabIds"]))
        elif command == "simple-relay-bind":
            resource += ":simple-relay:binding"
        elif command == "simple-relay-send":
            resource += ":simple-relay:" + str(prepared["extra"]["from"])
        elif command == "simple-relay-return":
            resource += ":simple-relay:return:" + str(prepared["extra"]["sourceOperationId"])
        elif command in {"delivery-start", "delivery-cancel", "delivery-status", "delivery-return",
                         "delivery-manager-status"}:
            resource += ":delivery:" + str(prepared["extra"]["deliveryId"])
        elif command == "retire-composer-draft":
            resource += ":composer-draft:" + prepared["extra"]["conversationKey"]
        elif command == "retire-recovered-execution":
            resource += ":recovered-execution:" + prepared["extra"]["deliveryId"]
        if command == "rename-conversation":
            # Cosmetic effects must not claim the entire RCC instance.
            resource += ":rename:" + str(prepared["extra"]["tabId"]) + ":" + str(
                prepared["extra"]["conversationKey"])
        elif command == "rename-dot":
            resource += ":dot-rename:" + str(prepared["extra"]["tabId"]) + ":" + str(
                prepared["extra"]["dotKey"])
        elif (command in _READ_COMMANDS or command in {"delivery-preview", "delivery-response-read"}
              or command in _RECONCILE_COMMANDS
              or command in {_RENAME_INSPECTION_COMMAND, _OPERATOR_QUARANTINE_COMMAND}):
            resource += ":read:" + command
        return FeatureRequest(
            self.capability, instance_id, prepared, (resource,),
            {"command": command, "mutating": command in _MUTATING_COMMANDS},
        )

    def _execute_delivery(self, request: FeatureRequest) -> FeatureResult:
        if self.delivery_ledger is None:
            raise ConfirmedFailure("RCC_DELIVERY_LEDGER_UNAVAILABLE", release_claims=True)
        values = request.arguments
        command = values["command"]
        extra = dict(values["extra"])
        delivery_id = extra["deliveryId"]
        work_id = extra["workId"]

        if command == "delivery-start":
            try:
                _created, delivery = self.delivery_ledger.create_or_get(
                    delivery_id=delivery_id,
                    work_id=work_id,
                    instance_id=values["instance_id"],
                    manager_conversation_key=extra["managerConversationKey"],
                    worker_conversation_key=extra["workerConversationKey"],
                    request_sha256=extra["requestSha256"],
                    scope_id=str(extra.get("scopeId") or ""),
                    original_task=str(extra.get("originalTask") or ""),
                    continuation_mode=str(extra.get("continuationMode") or "manual"),
                )
            except ConflictError as exc:
                if str(exc) != "DELIVERY_ID_REUSE_MISMATCH":
                    raise
                # The immutable ledger identity is checked before the RCC
                # client is called.  A mismatched reuse is therefore a proven
                # pre-dispatch rejection, not an UNKNOWN browser effect.
                raise ConfirmedFailure(
                    "DELIVERY_ID_REUSE_MISMATCH", release_claims=True,
                ) from exc
            if delivery["state"] != DeliveryState.NOT_SENT.value:
                replay_outcome = {
                    DeliveryState.RETURNED.value: Outcome.APPLIED,
                    DeliveryState.NOT_APPLIED.value: Outcome.NOT_APPLIED,
                    DeliveryState.FAILED.value: Outcome.FAILED,
                    DeliveryState.NEEDS_REVIEW.value: Outcome.UNKNOWN,
                }.get(delivery["state"], Outcome.APPLIED)
                return FeatureResult(replay_outcome, {
                    "command": command, "delivery_id": delivery_id,
                    "delivery_state": delivery["state"], "replayed": True,
                }, release_claims=True, output={"delivery": delivery})
        else:
            try:
                delivery = self.delivery_ledger.get_for_work(
                    delivery_id=delivery_id, work_id=work_id,
                )
            except ConflictError as exc:
                raise ConfirmedFailure(
                    "RCC_DELIVERY_ACCESS_DENIED", release_claims=True,
                ) from exc
            except KeyError as exc:
                # Status/cancel/return requests for an ID that was never
                # recorded cannot have produced a browser-side effect.  Keep
                # this a confirmed pre-dispatch failure so the operation does
                # not become UNKNOWN or retain an unnecessary resource claim.
                raise ConfirmedFailure(
                    "RCC_DELIVERY_NOT_FOUND", release_claims=True,
                ) from exc
            if delivery["instance_id"] != values["instance_id"]:
                raise ConfirmedFailure("RCC_DELIVERY_INSTANCE_MISMATCH", release_claims=True)
            extra.update({
                "managerConversationKey": delivery["manager_conversation_key"],
                "workerConversationKey": delivery["worker_conversation_key"],
                "requestSha256": delivery["request_sha256"],
            })
            if command not in {"delivery-cancel", "delivery-manager-status", "delivery-recovery-inspect", "delivery-response-read"} and delivery["state"] in {
                DeliveryState.RETURNED.value, DeliveryState.NOT_APPLIED.value,
                DeliveryState.FAILED.value, DeliveryState.NEEDS_REVIEW.value,
            }:
                replay_outcome = {
                    DeliveryState.RETURNED.value: Outcome.APPLIED,
                    DeliveryState.NOT_APPLIED.value: Outcome.NOT_APPLIED,
                    DeliveryState.FAILED.value: Outcome.FAILED,
                    DeliveryState.NEEDS_REVIEW.value: Outcome.UNKNOWN,
                }[delivery["state"]]
                return FeatureResult(replay_outcome, {
                    "command": command, "delivery_id": delivery_id,
                    "delivery_state": delivery["state"], "replayed": True,
                }, release_claims=True, output={"delivery": delivery})
            if command == "delivery-recovery-inspect" and delivery["state"] != DeliveryState.NEEDS_REVIEW.value:
                raise ConfirmedFailure(
                    "RCC_DELIVERY_RECOVERY_NOT_UNKNOWN", release_claims=True
                )
            if (command == "delivery-manager-status"
                    and delivery["state"] not in {
                        DeliveryState.RETURNED.value,
                        DeliveryState.NEEDS_REVIEW.value,
                    }):
                return FeatureResult(Outcome.APPLIED, {
                    "command": command, "delivery_id": delivery_id,
                    "delivery_state": delivery["state"], "pending": True,
                }, release_claims=True, output={"delivery": delivery})
            if (command == "delivery-manager-status"
                    and delivery["state"] == DeliveryState.RETURNED.value):
                cached = delivery["observation"]
                cached_body = cached.get("manager_response_text")
                cached_digest = cached.get("manager_response_sha256")
                cached_length = cached.get("manager_response_length")
                if (isinstance(cached_body, str) and cached_body
                        and isinstance(cached_digest, str)
                        and hashlib.sha256(cached_body.encode("utf-8")).hexdigest()
                            == cached_digest
                        and cached_length == utf16_units(cached_body)):
                    result = {
                        "ok": True, "pending": False,
                        "deliveryId": delivery_id, "state": delivery["state"],
                        "managerResponseText": cached_body,
                        "managerResponseSha256": cached_digest,
                        "managerResponseLength": cached_length,
                    }
                    return FeatureResult(Outcome.APPLIED, {
                        "command": command, "delivery_id": delivery_id,
                        "delivery_state": delivery["state"], "pending": False,
                        "manager_reply_sha256": cached_digest,
                        "durable_replay": True,
                    }, release_claims=True,
                        output={"delivery": delivery, "result": result})
            if (command == "delivery-cancel"
                    and delivery["state"] not in {
                        DeliveryState.WAITING_TARGET.value,
                        DeliveryState.NOT_APPLIED.value,
                    }):
                raise ConfirmedFailure(
                    "RCC_DELIVERY_CANCEL_STATE_INVALID", release_claims=True,
                )
            if (command == "delivery-status"
                    and delivery["state"] not in {
                        DeliveryState.WAITING_TARGET.value,
                        DeliveryState.SENT_WAITING.value,
                    }):
                raise ConfirmedFailure(
                    "RCC_DELIVERY_STATUS_STATE_INVALID", release_claims=True,
                )
            if (command == "delivery-return"
                    and delivery["state"] != DeliveryState.REPLY_CAPTURED.value):
                raise ConfirmedFailure(
                    "RCC_DELIVERY_RETURN_STATE_INVALID", release_claims=True,
                )

        if command == "delivery-return" and delivery["observation"].get("scope_id"):
            from bct.relay_prompt import compose_manager_return_frame
            context = delivery["observation"]
            try:
                header, footer, settings_sha = compose_manager_return_frame(
                    store=self.delivery_ledger.store, work_id=work_id,
                    delivery_id=delivery_id,
                    manager_conversation_key=delivery["manager_conversation_key"],
                    worker_conversation_key=delivery["worker_conversation_key"],
                    scope_id=context.get("scope_id") or "",
                    original_task=context.get("original_task") or "",
                    worker_result_sha256=delivery.get("response_sha256") or "",
                )
            except (ValueError, OSError, UnicodeError) as exc:
                raise ConfirmedFailure(
                    "RCC_MANAGER_RETURN_SETTINGS_INVALID", release_claims=True
                ) from exc
            if utf16_units(header) + utf16_units(footer) >= 12000:
                raise ConfirmedFailure(
                    "RCC_MANAGER_RETURN_FRAME_TOO_LARGE", release_claims=True
                )
            extra.update({
                "managerReturnHeader": header,
                "managerReturnFooter": footer,
                "managerReturnSettingsSha256": settings_sha,
            })

        try:
            result = self._request_rcc(
                instance_id=values["instance_id"],
                request_id=request.operation_id,
                command=command,
                text=values["text"],
                extra=extra,
                timeout_s=values["timeout_s"],
            )
        except RelayUnavailable as exc:
            # The named pipe was never written: no Chrome submission happened.
            # Keep captured Worker text returnable, do not mark a false UNKNOWN.
            if command == "delivery-start":
                unchanged = self.delivery_ledger.observe(
                    delivery_id=delivery_id, work_id=work_id,
                    event=DeliveryEvent.PRE_SUBMIT_REJECTED,
                    observation={"error_code": "RCC_PIPE_PRE_SUBMIT_UNAVAILABLE"},
                )
                return FeatureResult(Outcome.NOT_APPLIED, {
                    "command": command, "delivery_id": delivery_id,
                    "delivery_state": unchanged["state"], "not_submitted": True,
                }, release_claims=True, output={"delivery": unchanged})
            if command == "delivery-return":
                return FeatureResult(Outcome.NOT_APPLIED, {
                    "command": command, "delivery_id": delivery_id,
                    "delivery_state": delivery["state"], "not_submitted": True,
                }, release_claims=True, output={"delivery": delivery})
            if command == "delivery-response-read":
                return FeatureResult(Outcome.NOT_APPLIED, {
                    "command": command, "delivery_id": delivery_id, "code": "UNAVAILABLE",
                }, release_claims=True, output={"code": "UNAVAILABLE", "delivery_id": delivery_id})
            if command in {"delivery-cancel", "delivery-status", "delivery-manager-status", "delivery-recovery-inspect"}:
                raise ConfirmedFailure(
                    ("RCC_DELIVERY_MANAGER_STATUS_UNAVAILABLE"
                     if command == "delivery-manager-status"
                     else "RCC_DELIVERY_STATUS_UNAVAILABLE"), release_claims=True,
                ) from exc
            raise UnknownEffectError(
                "RCC_DELIVERY_TRANSPORT_UNKNOWN", release_claims=True,
            ) from exc
        except RelayEffectUnknown as exc:
            if command in {"delivery-start", "delivery-return"}:
                self.delivery_ledger.observe(
                    delivery_id=delivery_id, work_id=work_id,
                    event=DeliveryEvent.EFFECT_BOUNDARY_UNPROVEN,
                    observation={"error_code": "RCC_DELIVERY_EFFECT_UNKNOWN"},
                )
            if command == "delivery-response-read":
                return FeatureResult(Outcome.NOT_APPLIED, {
                    "command": command, "delivery_id": delivery_id, "code": "UNAVAILABLE",
                }, release_claims=True, output={"code": "UNAVAILABLE", "delivery_id": delivery_id})
            if command in {"delivery-cancel", "delivery-status", "delivery-manager-status", "delivery-recovery-inspect"}:
                raise ConfirmedFailure(
                    ("RCC_DELIVERY_MANAGER_STATUS_UNAVAILABLE"
                     if command == "delivery-manager-status"
                     else "RCC_DELIVERY_STATUS_UNAVAILABLE"), release_claims=True,
                ) from exc
            raise UnknownEffectError(
                "RCC_DELIVERY_EFFECT_UNKNOWN", release_claims=True,
            ) from exc

        if result.get("deliveryId") != delivery_id:
            if command == "delivery-response-read":
                return FeatureResult(Outcome.NOT_APPLIED, {
                    "command": command, "delivery_id": delivery_id, "code": "UNAVAILABLE",
                }, release_claims=True, output={"code": "UNAVAILABLE", "delivery_id": delivery_id})
            if command in {"delivery-start", "delivery-return"}:
                self.delivery_ledger.observe(
                    delivery_id=delivery_id, work_id=work_id,
                    event=DeliveryEvent.EFFECT_BOUNDARY_UNPROVEN,
                    observation={"error_code": "RCC_DELIVERY_ACK_ID_MISMATCH"},
                )
            if command == "delivery-response-read":
                return FeatureResult(Outcome.NOT_APPLIED, {
                    "command": command, "delivery_id": delivery_id, "code": "UNAVAILABLE",
                }, release_claims=True, output={"code": "UNAVAILABLE", "delivery_id": delivery_id})
            if command in {"delivery-cancel", "delivery-status", "delivery-manager-status", "delivery-recovery-inspect"}:
                raise ConfirmedFailure(
                    "RCC_DELIVERY_READ_ID_MISMATCH", release_claims=True,
                )
            raise UnknownEffectError(
                "RCC_DELIVERY_ACK_ID_MISMATCH", release_claims=True,
            )

        state = str(result.get("state") or "")
        if command == "delivery-response-read":
            if result.get("ok") is not True:
                code = str(result.get("code") or "UNAVAILABLE")
                if code not in {"NOT_FOUND", "NOT_RETAINED", "UNAVAILABLE",
                                "ACCESS_DENIED", "INTEGRITY_MISMATCH"}:
                    code = "UNAVAILABLE"
                return FeatureResult(Outcome.NOT_APPLIED, {
                    "command": command, "delivery_id": delivery_id, "code": code,
                }, release_claims=True, output={"code": code, "delivery_id": delivery_id})
            body = result.get("responseText")
            digest = result.get("responseSha256")
            length = result.get("responseLength")
            if (not isinstance(body, str) or not body
                    or len(body.encode("utf-16-le", errors="surrogatepass")) // 2 != length
                    or hashlib.sha256(body.encode("utf-8")).hexdigest() != digest):
                raise ConfirmedFailure("RCC_DELIVERY_READ_INTEGRITY_INVALID", release_claims=True)
            if (digest != delivery["response_sha256"] or length != delivery["response_length"]):
                raise ConfirmedFailure("RCC_DELIVERY_READ_LEDGER_MISMATCH", release_claims=True)
            return FeatureResult(Outcome.APPLIED, {
                "command": command, "delivery_id": delivery_id,
                "response_sha256": digest, "response_length": length,
                "ledger_match": True,
            }, release_claims=True, output={
                "delivery_id": delivery_id, "responseText": body,
                "responseSha256": digest, "responseLength": length, "ledgerMatch": True,
            })
        if command == "delivery-recovery-inspect":
            response = result.get("responseText")
            digest = result.get("responseSha256")
            length = result.get("responseLength")
            turn_key = result.get("originalTurnKey")
            if (result.get("ok") is not True
                    or state != DeliveryState.NEEDS_REVIEW.value
                    or result.get("deliveryId") != delivery_id
                    or result.get("managerConversationKey") != delivery["manager_conversation_key"]
                    or result.get("workerConversationKey") != delivery["worker_conversation_key"]
                    or result.get("requestSha256") != delivery["request_sha256"]
                    or result.get("reconciled") is not False
                    or not isinstance(turn_key, str) or not turn_key or len(turn_key) > 256
                    or result.get("recordPhase") not in
                       {"submit-activated", "submitted", "completed"}
                    or not isinstance(response, str) or not response or len(response) > 12000
                    or hashlib.sha256(response.encode("utf-8")).hexdigest() != digest
                    or length != utf16_units(response)
                    or not isinstance(result.get("workerTabId"), int)
                    or not isinstance(result.get("managerTabId"), int)):
                raise ConfirmedFailure(
                    "RCC_DELIVERY_RECOVERY_PROOF_INSUFFICIENT", release_claims=True
                )
            # This exact operation is the independent durable inspection
            # receipt. The original NEEDS_REVIEW delivery is never updated.
            return FeatureResult(Outcome.APPLIED, {
                "command": command, "delivery_id": delivery_id,
                "delivery_state": state, "reconciled": False,
                "request_sha256": delivery["request_sha256"],
                "response_sha256": digest, "response_length": length,
                "original_turn_key": turn_key,
            }, release_claims=True,
                output={"original_delivery": delivery, "proof": _sanitize(result)})
        if command == "delivery-manager-status":
            if state != DeliveryState.RETURNED.value:
                raise ConfirmedFailure(
                    "RCC_DELIVERY_MANAGER_STATE_MISMATCH", release_claims=True,
                )
            if delivery["state"] == DeliveryState.NEEDS_REVIEW.value:
                if result.get("reconciled") is not True:
                    raise ConfirmedFailure(
                        "RCC_DELIVERY_MANAGER_RECONCILIATION_UNPROVEN",
                        release_claims=True,
                    )
                delivery = self.delivery_ledger.observe(
                    delivery_id=delivery_id, work_id=work_id,
                    event=DeliveryEvent.MANAGER_TURN_RECONCILED,
                    observation={
                        "host_state": state,
                        "manager_return_reconciled": True,
                        "manager_tab_id": result.get("managerTabId"),
                        "manager_window_id": result.get("managerWindowId"),
                        "error_code": "",
                    },
                )
            pending = result.get("pending") is True
            if not pending:
                body = result.get("managerResponseText")
                digest = result.get("managerResponseSha256")
                length = result.get("managerResponseLength")
                if (result.get("ok") is not True or not isinstance(body, str)
                        or not body or len(body) > 12000
                        or hashlib.sha256(body.encode("utf-8")).hexdigest() != digest
                        or length != utf16_units(body)):
                    raise ConfirmedFailure(
                        "RCC_DELIVERY_MANAGER_REPLY_INVALID", release_claims=True,
                    )
                delivery = self.delivery_ledger.observe(
                    delivery_id=delivery_id, work_id=work_id,
                    event=DeliveryEvent.MANAGER_TURN_CONFIRMED,
                    observation={
                        "manager_response_text": body,
                        "manager_response_sha256": digest,
                        "manager_response_length": length,
                    },
                )
            return FeatureResult(Outcome.APPLIED, {
                "command": command, "delivery_id": delivery_id,
                "delivery_state": state, "pending": pending,
                "manager_reply_sha256": str(result.get("managerResponseSha256") or ""),
            }, release_claims=True,
                output={"delivery": delivery, "result": _sanitize(result)})
        if command == "delivery-cancel":
            if (result.get("ok") is not True or result.get("cancelled") is not True
                    or state != DeliveryState.NOT_APPLIED.value
                    or result.get("error") != "DELIVERY_CANCELLED_PRE_SUBMIT"):
                raise ConfirmedFailure(
                    "RCC_DELIVERY_CANCEL_PROOF_INVALID", release_claims=True,
                )
            updated = self.delivery_ledger.observe(
                delivery_id=delivery_id, work_id=work_id,
                event=DeliveryEvent.PRE_SUBMIT_REJECTED,
                observation={
                    "host_state": state,
                    "error_code": "DELIVERY_CANCELLED_PRE_SUBMIT",
                    "rcc_session_id": str(result.get("sessionId") or ""),
                },
            )
            return FeatureResult(Outcome.APPLIED, {
                "command": command, "delivery_id": delivery_id,
                "delivery_state": state, "cancelled": True,
            }, release_claims=True,
                output={"delivery": updated, "result": _sanitize(result)})
        observation = {
            "manager_return_sha256": str(result.get("managerReturnSha256") or ""),
            "manager_return_length": result.get("managerReturnLength"),
            "settings_sha256": str(
                result.get("managerReturnSettingsSha256")
                or result.get("deliverySettingsSha256") or ""
            ),
            "rcc_session_id": str(result.get("sessionId") or ""),
            "worker_tab_id": result.get("workerTabId"),
            "worker_window_id": result.get("workerWindowId"),
            "manager_tab_id": result.get("managerTabId"),
            "manager_window_id": result.get("managerWindowId"),
            "host_state": state,
            "error_code": str(result.get("error") or "")[:128],
        }
        event = None
        if state == DeliveryState.WAITING_TARGET.value:
            event = DeliveryEvent.TARGET_QUEUED
        elif state == DeliveryState.SENT_WAITING.value:
            event = DeliveryEvent.WORKER_TURN_CONFIRMED
        elif state == DeliveryState.REPLY_CAPTURED.value:
            event = DeliveryEvent.WORKER_REPLY_CAPTURED
        elif state == DeliveryState.RETURNED.value:
            event = DeliveryEvent.MANAGER_TURN_CONFIRMED
        elif state == DeliveryState.NOT_APPLIED.value:
            event = DeliveryEvent.PRE_SUBMIT_REJECTED
        elif state == DeliveryState.FAILED.value:
            event = DeliveryEvent.WORKER_TURN_FAILED
        elif state == DeliveryState.NEEDS_REVIEW.value:
            event = DeliveryEvent.EFFECT_BOUNDARY_UNPROVEN
        if event is None:
            raise ConfirmedFailure("RCC_DELIVERY_STATE_INVALID", release_claims=True)

        # RCC can resume a queued target from its browser activity event and
        # capture a very fast reply before BCT performs its next read. Preserve
        # the authoritative ordered ledger by recording the proven submission
        # boundary before the captured-reply boundary.
        if (delivery["state"] == DeliveryState.WAITING_TARGET.value
                and state == DeliveryState.REPLY_CAPTURED.value):
            delivery = self.delivery_ledger.observe(
                delivery_id=delivery_id, work_id=work_id,
                event=DeliveryEvent.WORKER_TURN_CONFIRMED,
                observation=observation,
            )

        response_sha256 = str(result.get("responseSha256") or "") or None
        response_length = result.get("responseLength")
        updated = self.delivery_ledger.observe(
            delivery_id=delivery_id, work_id=work_id, event=event,
            response_sha256=response_sha256,
            response_length=response_length if isinstance(response_length, int) else None,
            observation=observation,
        )
        if state == DeliveryState.NOT_APPLIED.value:
            return FeatureResult(Outcome.NOT_APPLIED, {
                "command": command, "delivery_id": delivery_id,
                "delivery_state": state,
            }, output={"delivery": updated, "result": _sanitize(result)})
        if state == DeliveryState.NEEDS_REVIEW.value:
            return FeatureResult(Outcome.UNKNOWN, {
                "command": command, "delivery_id": delivery_id,
                "delivery_state": state,
            }, release_claims=True,
                output={"delivery": updated, "result": _sanitize(result)})
        if result.get("ok") is not True:
            raise ConfirmedFailure("RCC_DELIVERY_RESULT_INVALID", release_claims=True)
        return FeatureResult(Outcome.APPLIED, {
            "command": command, "delivery_id": delivery_id,
            "delivery_state": state,
            "pending": result.get("pending") is True or state in {
                DeliveryState.WAITING_TARGET.value,
                DeliveryState.SENT_WAITING.value,
            },
            "queued": result.get("queued") is True
                      or state == DeliveryState.WAITING_TARGET.value,
        }, output={"delivery": updated, "result": _sanitize(result)})

    def _execute_create_and_send(self, request: FeatureRequest) -> FeatureResult:
        """Execute one durable RCC new-chat product operation.

        RCC owns the tab-create/first-submit/UUID/result state machine. BCT
        sends one operation ID and never exposes or retries its internal
        browser effects as separate legacy commands.
        """
        values = request.arguments
        public_command = values["command"]
        instance_id, extra = values["instance_id"], values["extra"]
        began = time.monotonic()
        # The Native Host must return terminal evidence before the outer pipe
        # deadline. Keeping a two-second margin avoids converting an RCC
        # terminal timeout into a transport-level UNKNOWN at the same instant.
        response_timeout_ms = max(15000, int((float(values["timeout_s"]) - 2.0) * 1000))
        try:
            result = self._request_rcc(
                instance_id=instance_id,
                request_id=request.operation_id,
                command="new-chat-send",
                text=values["text"],
                extra={
                    "operationId": request.operation_id,
                    "instanceId": instance_id,
                    "windowId": extra.get("windowId"),
                    "responseTimeoutMs": response_timeout_ms,
                },
                timeout_s=float(values["timeout_s"]),
            )
        except RelayUnavailable as exc:
            raise ConfirmedFailure(str(exc), release_claims=True) from exc
        except RelayEffectUnknown as exc:
            raise UnknownEffectError("RCC_NEW_CHAT_EFFECT_UNKNOWN:" + str(exc)) from exc
        if (result.get("ok") is False and result.get("effectState") == "NOT_APPLIED"):
            return FeatureResult(
                Outcome.NOT_APPLIED,
                {"command": public_command, "phase": "NOT_APPLIED"},
                output={"result": _sanitize(result)},
            )
        try:
            tab = _positive_int(result.get("tabId"), "RCC_COMPOSE_TAB_INVALID")
            window = _positive_int(result.get("windowId"), "RCC_COMPOSE_WINDOW_INVALID")
        except PreconditionError as exc:
            raise UnknownEffectError("RCC_NEW_CHAT_IDENTITY_UNVERIFIED") from exc
        session = str(result.get("sessionId") or "")
        conversation_key = str(result.get("conversationKey") or "")
        if not (
            result.get("ok") is True
            and result.get("command") == "new-chat-send"
            and result.get("operationId") == request.operation_id
            and result.get("state") == "RESULT_PERSISTED"
            and result.get("resultState") == "RESULT_PERSISTED"
            and result.get("instanceId") == instance_id
            and session
            and conversation_key
            and isinstance(result.get("reply"), str)
            and bool(result["reply"].strip())
            and isinstance(result.get("resultHash"), str)
            and re.fullmatch(r"[a-f0-9]{64}", result["resultHash"])
            and ("windowId" not in extra or extra["windowId"] == window)
        ):
            raise UnknownEffectError("RCC_NEW_CHAT_TERMINAL_EVIDENCE_MISMATCH")
        stage_timing = result.get("stageTiming") if isinstance(
            result.get("stageTiming"), dict) else {}
        return FeatureResult(
            Outcome.APPLIED,
            {
                "command": public_command,
                "rcc_command": "new-chat-send",
                "operation_id": request.operation_id,
                "instance_id": instance_id,
                "session_id": session,
                "tab_id": tab,
                "window_id": window,
                "conversation_key": conversation_key,
                "result_state": "RESULT_PERSISTED",
                "result_hash": result["resultHash"],
                "stage_timing": stage_timing,
                "total_ms": round((time.monotonic() - began) * 1000, 2),
            },
            output={"result": _sanitize(result)},
        )

    def _execute_target_discover(self, request: FeatureRequest) -> FeatureResult:
        """Issue opaque target handles from one exact RCC state snapshot.

        This command is read-only.  The numeric Chrome IDs are returned only as
        observation evidence; later mutations receive the opaque handle, not
        those numbers.
        """
        instance_id = request.arguments["instance_id"]
        request_id = "rcc-target-discover-" + hashlib.sha256(
            request.operation_id.encode("utf-8")
        ).hexdigest()[:24]
        session_id, tabs = self._read_target_state(
            instance_id=instance_id, request_id=request_id,
        )
        targets = self._issue_target_refs(
            work_id=request.arguments["extra"]["workId"], instance_id=instance_id,
            session_id=session_id, tabs=tabs,
        )
        if not targets:
            return FeatureResult(Outcome.NOT_APPLIED, {
                "command": "target-discover", "instance_id": instance_id,
                "session_id": session_id, "reason": "RCC_TARGET_DISCOVERY_EMPTY",
            }, output={"targets": []})
        return FeatureResult(Outcome.APPLIED, {
            "command": "target-discover", "instance_id": instance_id,
            "session_id": session_id, "target_count": len(targets),
        }, output={"targets": targets})

    def execute(self, request: FeatureRequest) -> FeatureResult:
        if request.arguments["command"] == "delayed-send-cancel":
            if self.store is None:
                raise PreconditionError("DELAYED_STORE_UNAVAILABLE")
            from bct.send_delayed_message import DurableWatchLedger
            values=request.arguments
            work=self.store.get_work(values["work_id"])
            try:
                result=DurableWatchLedger(self.store).cancel_task(
                    task_id=values["task_id"],generation=values["generation"],
                    work_id=work.work_id,principal_id=work.owner_principal_id,
                    assignment_epoch=work.assignment_epoch)
            except ValueError as exc:
                raise PreconditionError(str(exc)) from exc
            return FeatureResult(Outcome.APPLIED,{"command":"delayed-send-cancel",**result},
                                 output=result)
        # Decode already-prepared historical requests without offering the old
        # spelling for new prepare/MCP calls. Keep original IDs and receipts.
        if request.arguments["command"] in {"send-delayed-message", "delayed-send-message"}:
            if self.store is None:
                raise PreconditionError("DELAYED_STORE_UNAVAILABLE")
            from bct.send_delayed_message import SendDelayedMessageService
            from bct.core.models import Work
            values = request.arguments
            work = self.store.get_work(values["work_id"])
            service = SendDelayedMessageService(
                store=self.store, browser_feature=self, operations=None)
            try:
                result = service.prearm(
                    task_id=values["task_id"],work=work,
                    instance_id=values["instance_id"],
                    conversation_key=values["conversation_key"],
                    manager_conversation_key=values["manager_conversation_key"],
                    manager_instance_id=values["manager_instance_id"],
                    supervisor_conversation_key=values.get(
                        "supervisor_conversation_key", ""),
                    supervisor_instance_id=values.get("supervisor_instance_id", ""),
                    operation_id=request.operation_id,
                    planned_send_operation_id=values.get("planned_send_operation_id",""),
                    planned_send_text=values.get("planned_send_text",""),
                    bootstrap_create_operation_id=values.get(
                        "bootstrap_create_operation_id", ""),
                    execution_path=values.get("execution_path", ""),
                    chain_direction_id=values.get("chain_direction_id", ""),
                    exclusive_conversation_watch=values.get(
                        "exclusive_conversation_watch", False),
                    max_generations=values.get("max_generations", 0),
                    watched_session_id=values.get("watched_session_id", ""),
                    watched_tab_id=values.get("watched_tab_id", 0),
                    watched_window_id=values.get("watched_window_id", 0),
                )
            except (ValueError, KeyError) as exc:
                raise PreconditionError(str(exc)) from exc
            return FeatureResult(Outcome.APPLIED, {
                "command":request.arguments["command"],**result,
                "watch_registered":True,
            }, output=result)
        if request.arguments["command"] in {"send-to-self", "node-continue"}:
            return self._execute_self_command(request)
        if request.arguments["command"] == "delivery-result":
            if self.delivery_ledger is None:
                raise ConfirmedFailure("RCC_DELIVERY_LEDGER_UNAVAILABLE", release_claims=True)
            extra = request.arguments["extra"]
            try:
                delivery = self.delivery_ledger.get_for_work(
                    delivery_id=extra["deliveryId"], work_id=extra["workId"],
                )
            except (KeyError, ConflictError) as exc:
                raise PreconditionError("RCC_DELIVERY_NOT_FOUND") from exc
            state = str(delivery["state"])
            # This is a read-only conclusion from the durable delivery ledger.
            # A failed or review-required boundary remains UNKNOWN rather than
            # encouraging a second send under a new operation id.
            result_status = (
                "APPLIED" if state == DeliveryState.RETURNED.value
                else "NOT_APPLIED" if state == DeliveryState.NOT_APPLIED.value
                else "UNKNOWN" if state in {
                    DeliveryState.NEEDS_REVIEW.value, DeliveryState.FAILED.value,
                }
                else "PENDING"
            )
            return FeatureResult(
                Outcome.APPLIED,
                {
                    "command": "delivery-result",
                    "delivery_id": extra["deliveryId"],
                    "delivery_state": state,
                    "result_status": result_status,
                },
                release_claims=True,
                output={"delivery": delivery, "result_status": result_status},
            )
        if request.arguments["command"] == "delivery-preview":
            if self.delivery_ledger is None:
                raise ConfirmedFailure(
                    "RCC_DELIVERY_LEDGER_UNAVAILABLE", release_claims=True
                )
            from bct.relay_prompt import preview_delivery_messages
            values = request.arguments
            extra = values["extra"]
            try:
                preview = preview_delivery_messages(
                    store=self.delivery_ledger.store,
                    work_id=extra["workId"], delivery_id=extra["deliveryId"],
                    scope_id=extra["scopeId"],
                    manager_conversation_key=extra["managerConversationKey"],
                    worker_conversation_key=extra["workerConversationKey"],
                    task=values["text"],
                    worker_result_preview=extra["workerResultPreview"],
                )
            except (ValueError, OSError, UnicodeError) as exc:
                raise ConfirmedFailure(
                    "RCC_DELIVERY_PREVIEW_INVALID", release_claims=True
                ) from exc
            return FeatureResult(
                Outcome.APPLIED,
                {
                    "command": "delivery-preview",
                    "effect": "NONE_PREVIEW_ONLY",
                    "settings_sha256": preview["settings_sha256"],
                },
                release_claims=True,
                output={"preview": preview},
            )
        if request.arguments["command"] in {
            "delivery-start", "delivery-cancel", "delivery-status", "delivery-return",
            "delivery-manager-status", "delivery-recovery-inspect", "delivery-response-read",
        }:
            return self._execute_delivery(request)
        if request.arguments["command"] == "retire-composer-draft":
            values = request.arguments
            extra = dict(values["extra"])
            if self.delivery_ledger is None:
                raise ConfirmedFailure("RCC_DELIVERY_LEDGER_UNAVAILABLE", release_claims=True)
            queued = self.delivery_ledger.get_for_work(
                delivery_id=extra["resumeDeliveryId"], work_id=extra["workId"],
            )
            if (queued["state"] != DeliveryState.WAITING_TARGET.value
                    or queued["worker_conversation_key"] != extra["conversationKey"]):
                raise ConfirmedFailure(
                    "RCC_DRAFT_RETIRE_RESUME_IDENTITY_INVALID", release_claims=True,
                )
            try:
                current_work = self.delivery_ledger.store.get_work(extra["workId"])
                superseded_work = self.delivery_ledger.store.get_work(extra["supersededWorkId"])
                superseded = self.delivery_ledger.get_for_work(
                    delivery_id=extra["supersededDeliveryId"],
                    work_id=extra["supersededWorkId"],
                )
            except (KeyError, ConflictError) as exc:
                raise ConfirmedFailure(
                    "RCC_DRAFT_RETIRE_SUPERSEDED_NOT_FOUND", release_claims=True,
                ) from exc
            if (current_work.owner_principal_id != superseded_work.owner_principal_id
                    or superseded["state"] != DeliveryState.NEEDS_REVIEW.value
                    or superseded["worker_conversation_key"] != extra["conversationKey"]
                    or superseded["request_sha256"] != extra["expectedDraftSha256"]):
                raise ConfirmedFailure(
                    "RCC_DRAFT_RETIRE_SUPERSEDED_IDENTITY_INVALID", release_claims=True,
                )
            try:
                result = self._request_rcc(
                    instance_id=values["instance_id"], request_id=request.operation_id,
                    command="retire-composer-draft", extra=extra,
                    timeout_s=values["timeout_s"],
                )
            except RelayUnavailable as exc:
                raise ConfirmedFailure(str(exc), release_claims=True) from exc
            except RelayEffectUnknown as exc:
                raise UnknownEffectError("RCC_DRAFT_RETIRE_EFFECT_UNKNOWN") from exc
            resumed = result.get("resumedDelivery") if isinstance(
                result.get("resumedDelivery"), dict) else {}
            if (result.get("ok") is not True or result.get("retired") is not True
                    or result.get("effectState") != "APPLIED"
                    or result.get("conversationKey") != extra["conversationKey"]
                    or result.get("draftSha256") != extra["expectedDraftSha256"]
                    or str(result.get("supersededDeliveryId") or "")
                       != extra["supersededDeliveryId"]
                    or str(result.get("retiredExecutionId") or "")
                       not in {"", extra["supersededDeliveryId"]}
                    or result.get("composerEmpty") is not True
                    or resumed.get("deliveryId") != extra["resumeDeliveryId"]
                    or resumed.get("state") not in {
                        DeliveryState.WAITING_TARGET.value,
                        DeliveryState.SENT_WAITING.value,
                        DeliveryState.REPLY_CAPTURED.value,
                    }):
                if result.get("effectState") == "NOT_APPLIED":
                    return FeatureResult(Outcome.NOT_APPLIED, {
                        "command": "retire-composer-draft",
                        "conversation_key": extra["conversationKey"],
                        "error": str(result.get("error") or "RCC_DRAFT_RETIRE_NOT_APPLIED")[:128],
                    }, release_claims=True, output={"result": _sanitize(result)})
                raise UnknownEffectError("RCC_DRAFT_RETIRE_ACK_UNVERIFIED")
            return FeatureResult(Outcome.APPLIED, {
                "command": "retire-composer-draft",
                "conversation_key": extra["conversationKey"],
                "retired_draft_sha256": extra["expectedDraftSha256"],
                "retired_draft_length": result.get("draftLength"),
                "retired_execution_id": str(result.get("retiredExecutionId") or ""),
                "superseded_delivery_id": extra["supersededDeliveryId"],
                "resumed_delivery_id": extra["resumeDeliveryId"],
                "resumed_delivery_state": resumed["state"],
            }, output={"result": _sanitize(result)})
        if request.arguments["command"] == "retire-recovered-execution":
            values = request.arguments
            extra = dict(values["extra"])
            if self.delivery_ledger is None:
                raise ConfirmedFailure("RCC_DELIVERY_LEDGER_UNAVAILABLE", release_claims=True)
            recovered = self.delivery_ledger.get_for_work(
                delivery_id=extra["deliveryId"], work_id=extra["workId"],
            )
            if (recovered["state"] != DeliveryState.NEEDS_REVIEW.value
                    or recovered["worker_conversation_key"] != extra["conversationKey"]
                    or recovered["request_sha256"] != extra["expectedRequestSha256"]):
                raise ConfirmedFailure(
                    "RCC_RECOVERED_RETIRE_IDENTITY_INVALID", release_claims=True,
                )
            try:
                result = self._request_rcc(
                    instance_id=values["instance_id"], request_id=request.operation_id,
                    command="retire-recovered-execution", extra=extra,
                    timeout_s=values["timeout_s"],
                )
            except RelayUnavailable as exc:
                raise ConfirmedFailure(str(exc), release_claims=True) from exc
            except RelayEffectUnknown as exc:
                raise UnknownEffectError("RCC_RECOVERED_RETIRE_EFFECT_UNKNOWN") from exc
            if (result.get("ok") is not True or result.get("retired") is not True
                    or result.get("effectState") != "APPLIED"
                    or result.get("deliveryId") != extra["deliveryId"]
                    or result.get("conversationKey") != extra["conversationKey"]
                    or result.get("requestSha256") != extra["expectedRequestSha256"]
                    or result.get("responseSha256") != extra["expectedResponseSha256"]
                    or result.get("responseLength") != extra["expectedResponseLength"]
                    or result.get("executionAbsent") is not True):
                if result.get("effectState") == "NOT_APPLIED":
                    return FeatureResult(Outcome.NOT_APPLIED, {
                        "command": "retire-recovered-execution",
                        "delivery_id": extra["deliveryId"],
                        "error": str(result.get("error") or "RCC_RECOVERED_RETIRE_NOT_APPLIED")[:128],
                    }, release_claims=True, output={"result": _sanitize(result)})
                raise UnknownEffectError("RCC_RECOVERED_RETIRE_ACK_UNVERIFIED")
            return FeatureResult(Outcome.APPLIED, {
                "command": "retire-recovered-execution",
                "delivery_id": extra["deliveryId"],
                "conversation_key": extra["conversationKey"],
                "response_sha256": extra["expectedResponseSha256"],
                "response_length": extra["expectedResponseLength"],
                "execution_absent": True,
            }, output={"result": _sanitize(result)})
        if request.arguments["command"] == "target-discover":
            return self._execute_target_discover(request)
        if request.arguments["command"] in {"create-and-send", "new-chat-send"}:
            return self._execute_create_and_send(request)
        values = request.arguments
        extra = dict(values["extra"])
        if values["command"] == "reload-extension":
            # The maintenance claim has already been reserved atomically. Do
            # one final read-only runtime check before the reload side effect.
            # Duplicate operation IDs never reach execute, so neither this
            # probe nor the reload is repeated.
            try:
                # A newly installed extension is not active until the reload
                # itself succeeds.  Use the established wire spelling for
                # this bootstrap proof so an already-running prior extension
                # can authorize its own upgrade.  The reload request below
                # uses the same compatibility spelling; after it succeeds,
                # every ordinary command crosses the canonical ``rcc_*``
                # wire boundary.
                state_reply = self.client.request(
                    instance_id=values["instance_id"],
                    request_id="rcc-reload-idle-" + hashlib.sha256(
                        request.operation_id.encode("utf-8")
                    ).hexdigest()[:24],
                    command="state",
                    timeout_s=2.0,
                )
            except (RelayUnavailable, RelayEffectUnknown) as exc:
                raise ConfirmedFailure(
                    "RCC_RELOAD_IDLE_PROOF_UNAVAILABLE", release_claims=True
                ) from exc
            observed_state = (
                state_reply.get("state")
                if isinstance(state_reply, dict)
                and isinstance(state_reply.get("state"), dict)
                else {}
            )
            endpoints = observed_state.get("endpoints")
            if (
                state_reply.get("ok") is not True
                or observed_state.get("instanceId") != values["instance_id"]
                or not str(observed_state.get("sessionId") or "").strip()
                or not isinstance(endpoints, list)
            ):
                raise ConfirmedFailure(
                    "RCC_RELOAD_IDLE_PROOF_INVALID", release_claims=True
                )
            # Ordinary ChatGPT streaming is not an RCC submission.  Only an
            # unfinished *exact* Delivery waiting for its Worker/Manager
            # response may turn a generating page into an RCC reload fence.
            # Store's active-operation/maintenance Claim gate independently
            # protects writes crossing their actual execution boundary.
            if self.delivery_ledger is not None:
                generating_keys = {
                    str(endpoint.get("conversationKey") or "").lower()
                    for endpoint in endpoints if isinstance(endpoint, dict)
                    and endpoint.get("generating") is True
                }
                if generating_keys:
                    db = self.delivery_ledger.store._connect()
                    try:
                        live_rows = db.execute(
                            "SELECT state,worker_conversation_key,"
                            "manager_conversation_key FROM relay_deliveries "
                            "WHERE instance_id=? AND state IN "
                            "('SENT_WAITING','REPLY_CAPTURED')",
                            (values["instance_id"],),
                        ).fetchall()
                    finally:
                        db.close()
                    if any(
                        (row["state"] == "SENT_WAITING"
                         and row["worker_conversation_key"] in generating_keys)
                        or (row["state"] == "REPLY_CAPTURED"
                            and row["manager_conversation_key"] in generating_keys)
                        for row in live_rows
                    ):
                        raise ConfirmedFailure(
                            "RCC_RELOAD_ACTIVE_DELIVERY_GENERATING",
                            release_claims=True,
                        )
        if values["command"] == "send":
            # Transport-only option: do not change the persisted request digest.
            # Legacy UNKNOWN sends must retain their exact original fingerprint
            # for read-only receipt reconciliation after this code upgrade.
            extra["returnOnAck"] = True
        compose_parent_id = ""
        if values["command"] in {
            "result-of-create-and-send", "reconcile-create-and-send",
        }:
            # The coordinator has already authorized this exact original
            # operation under the same work, principal, and RCC instance.
            # Query the durable receipt by that original ID.  Re-keying it to
            # a synthetic child ID makes a successfully persisted new-chat
            # receipt permanently unreachable.
            compose_parent_id = values["text"]
        if request.preconditions["mutating"]:
            extra["operationId"] = request.operation_id
            if values["command"] in {"create-chat-window", "create-chat-tab",
                                     "create-tab-group", "add-tab-to-group",
                                     "remove-tab-from-group", "move-tab-group",
                                     "update-tab-group", "close-conversation-tab",
                                     "conversation-bind"}:
                extra["instanceId"] = values["instance_id"]
        if values["command"] == "read-latest-assistant":
            extra["instanceId"] = values["instance_id"]
        host_request_started = time.monotonic()
        try:
            host_command = (
                "rename-receipt" if values["command"] in {
                    _RENAME_INSPECTION_COMMAND, "reconcile-rename-conversation",
                    "reclassify-rename-claim", _OPERATOR_QUARANTINE_COMMAND,
                }
                else "result"
                if values["command"] == "reconcile-create-and-send"
                else "result"
                if values["command"] in
                (_RECONCILE_COMMANDS | {"result-of-create-and-send"})
                else values["command"]
            )
            if host_command == "send-to-tab":
                origin = self._solo_wake_origin(request.operation_id, extra, values["text"], values["instance_id"])
                if origin:
                    # Older receivers must reject the operation before touching the editor.
                    host_command = "rcc_send_solo_app_wake"
                    extra["soloWakeOrigin"] = origin
            if host_command == "send-to-created-tab" and extra.get("submissionOnly") is True:
                extra["responseTimeoutMs"] = max(15000, int((float(values["timeout_s"]) - 20) * 1000))
            request_values = {
                "instance_id": values["instance_id"], "request_id": request.operation_id,
                "command": host_command, "to": values["to"], "text": values["text"],
                "extra": ({} if values["command"] == "reconcile-send" else extra),
                "timeout_s": values["timeout_s"],
            }
            # The public action is rcc_reload_extension, but an installed
            # previous extension cannot understand that new wire value until
            # it has reloaded its newly installed files.  This is the one
            # intentional bootstrap alias at the wire boundary.
            result = (self.client.request(**request_values)
                      if values["command"] == "reload-extension"
                      else self._request_rcc(**request_values))
        except RelayUnavailable as exc:
            raise ConfirmedFailure(str(exc), release_claims=True) from exc
        except RelayEffectUnknown as exc:
            # An observation does not cross a browser-effect boundary.  A
            # lost read response is therefore an unavailable read, never an
            # UNKNOWN send/creation that can leave a durable execution claim.
            if values["command"] in _READ_COMMANDS:
                raise ConfirmedFailure("RCC_READ_UNAVAILABLE", release_claims=True) from exc
            raise UnknownEffectError(str(exc)) from exc
        host_request_ms = round((time.monotonic() - host_request_started) * 1000, 3)
        if values["command"] in _READ_COMMANDS and result.get("ok") is not True:
            return FeatureResult(Outcome.NOT_APPLIED, {
                "instance_id": values["instance_id"], "command": values["command"],
                "read": True,
                "error": str(result.get("error") or "RCC_READ_NOT_APPLIED")[:128],
            }, release_claims=True, output={"result": _sanitize(result)})
        if values["command"] == _RENAME_INSPECTION_COMMAND:
            observed = result.get("observed") if isinstance(result.get("observed"), dict) else {}
            if not (
                result.get("ok") is True
                and result.get("relayId") == values["text"]
                and result.get("instanceId") == values["instance_id"]
                and observed.get("tabId") == extra["tabId"]
                and observed.get("conversationKey") == extra["conversationKey"]
            ):
                raise ConfirmedFailure("RCC_RENAME_INSPECTION_IDENTITY_MISMATCH",
                                       release_claims=True)
            return FeatureResult(Outcome.APPLIED, {
                "command": _RENAME_INSPECTION_COMMAND,
                "original_operation_id": values["text"],
                "instance_id": values["instance_id"],
                "tab_id": extra["tabId"],
                "conversation_key": extra["conversationKey"],
                "receipt_found": isinstance(result.get("receipt"), dict),
            }, output={"result": _sanitize(result)})
        if values["command"] == _OPERATOR_QUARANTINE_COMMAND:
            observed = result.get("observed") if isinstance(result.get("observed"), dict) else {}
            # An absent terminal receipt is the point of this containment path.
            # Treat any other receipt state as evidence that canonical
            # reconciliation, rather than operator quarantine, must be used.
            missing_receipt = (
                result.get("receipt") is None and result.get("receiptState") == "MISSING"
            )
            exact_observation = (
                result.get("ok") is True
                and result.get("relayId") == values["text"]
                and result.get("instanceId") == values["instance_id"]
                and observed.get("tabId") == extra["tabId"]
                and observed.get("conversationKey") == extra["conversationKey"]
                and observed.get("presence") == "OPEN"
            )
            if not (missing_receipt and exact_observation):
                raise ConfirmedFailure("RCC_RENAME_OPERATOR_QUARANTINE_EVIDENCE_INSUFFICIENT",
                                       release_claims=True)
            return FeatureResult(Outcome.APPLIED, {
                "command": _OPERATOR_QUARANTINE_COMMAND,
                "audit_kind": "OPERATOR_QUARANTINE_NOT_RECONCILIATION",
                "original_operation_id": values["text"],
                "expected_original_digest": str(
                    request.preconditions.get("original_request_digest") or ""),
                "instance_id": values["instance_id"],
                "new_resource_key": ("rcc-instance:" + values["instance_id"]
                                     + ":rename:" + str(extra["tabId"])
                                     + ":" + extra["conversationKey"]),
                "observed_tab_id": observed["tabId"],
                "observed_conversation_key": observed["conversationKey"],
                "observed_presence": observed["presence"],
                "receipt_state": "MISSING",
                "operator_justification": extra["operatorJustification"],
                "operator_acknowledgement": extra["operatorAcknowledgement"],
            }, output={"result": _sanitize(result)})
        if values["command"] in {"reconcile-rename-conversation", "reclassify-rename-claim"}:
            expected = extra
            observed = result.get("observed") if isinstance(result.get("observed"), dict) else {}
            receipt = result.get("receipt") if isinstance(result.get("receipt"), dict) else {}
            expected_fingerprint = json.dumps(
                [expected["conversationKey"], expected["tabId"],
                 expected["sessionId"], expected["title"]],
                separators=(",", ":"), ensure_ascii=False)
            exact_identity = (
                result.get("ok") is True
                and result.get("relayId") == values["text"]
                and result.get("instanceId") == values["instance_id"]
                and observed.get("tabId") == expected["tabId"]
                and observed.get("conversationKey") == expected["conversationKey"]
                and isinstance(observed.get("currentSessionId"), str)
                and bool(observed.get("currentSessionId"))
                and observed.get("presence") == "OPEN"
            )
            applied = (
                exact_identity
                and receipt.get("command") == "rename-conversation"
                and receipt.get("fingerprint") == expected_fingerprint
                and isinstance(receipt.get("result"), dict)
                and receipt["result"].get("ok") is True
                and receipt["result"].get("operationId") == values["text"]
                and receipt["result"].get("savedTitle") == expected["title"]
                and receipt["result"].get("tabId") == expected["tabId"]
                and receipt["result"].get("conversationKey") == expected["conversationKey"]
                and observed.get("title") == expected["title"]
            )
            if (values["command"] == "reclassify-rename-claim" and exact_identity):
                return FeatureResult(Outcome.APPLIED, {
                    "command": "reclassify-rename-claim",
                    "instance_id": values["instance_id"],
                    "original_operation_id": values["text"],
                    "expected_original_digest": str(
                        request.preconditions.get("original_request_digest") or ""),
                    "new_resource_key": ("rcc-instance:" + values["instance_id"]
                                         + ":rename:" + str(expected["tabId"])
                                         + ":" + expected["conversationKey"]),
                    "observed_conversation_key": observed["conversationKey"],
                    "observed_tab_id": observed["tabId"],
                    "observed_title": observed.get("title"),
                    "observed_session_id": observed["currentSessionId"],
                }, output={"result": _sanitize(result)})
            if not applied:
                # Missing evidence or an old title cannot prove the request was never applied.
                raise ConfirmedFailure("RCC_RENAME_RECONCILIATION_EVIDENCE_INSUFFICIENT",
                                       release_claims=True)
            return FeatureResult(
                Outcome.APPLIED,
                {"command": "reconcile-rename-conversation",
                 "instance_id": values["instance_id"],
                 "reconciled_operation_id": values["text"],
                 "tab_id": expected["tabId"], "conversation_key": expected["conversationKey"],
                 "saved_title": expected["title"]},
                output={"result": _sanitize(result)},
                reconciled_operation_ids=(values["text"],),
            )
        if values["command"] == "reconcile-send":
            # Result-only recovery of a generic RCC send whose BCT response was
            # lost. The coordinator has already fenced the exact original
            # request digest, owner, instance and UNKNOWN error BEFORE this read.
            receipt = result.get("result") if isinstance(result.get("result"), dict) else {}
            try:
                fingerprint = json.loads(str(receipt.get("fingerprint") or ""))
                verified_hash = rcc_result_hash(receipt)
            except (ValueError, TypeError, UnicodeError):
                fingerprint, verified_hash = None, ""
            expected_fingerprint = [
                extra["originalTo"], extra["originalText"], False,
                "", "", "", "", "", 0, "", 0,
            ]
            terminal = (
                result.get("ok") is True
                and result.get("relayId") == values["text"]
                and result.get("found") is True
                and result.get("completed") is True
                and result.get("pending") is False
                and receipt.get("id") == values["text"]
                and receipt.get("ok") is True
                and receipt.get("ambiguous") is False
                and receipt.get("resultState") == "RESULT_PERSISTED"
                and receipt.get("submitState") in {
                    "SUBMITTED_CONFIRMED", "SUBMITTED",
                }
                and isinstance(receipt.get("reply"), str)
                and bool(receipt["reply"].strip())
                and fingerprint == expected_fingerprint
                and receipt.get("messageHash") in {
                    "", receipt.get("fingerprint"),
                }
                and isinstance(receipt.get("tabId"), int)
                and not isinstance(receipt.get("tabId"), bool)
                and receipt["tabId"] > 0
                and isinstance(receipt.get("conversationKey"), str)
                and bool(receipt["conversationKey"])
                and isinstance(receipt.get("resultHash"), str)
                and re.fullmatch(r"[a-f0-9]{64}", receipt["resultHash"]) is not None
                and receipt["resultHash"] == verified_hash
            )
            if not terminal:
                raise ConfirmedFailure(
                    "RCC_GENERIC_SEND_RECEIPT_NOT_PROVEN", release_claims=True,
                )
            return FeatureResult(
                Outcome.APPLIED,
                {"command": "reconcile-send",
                 "original_operation_id": values["text"],
                 "instance_id": values["instance_id"],
                 "result_state": "RESULT_PERSISTED",
                 "result_hash": verified_hash,
                 "tab_id": receipt["tabId"],
                 "conversation_key": receipt["conversationKey"],
                 "original_outcome_preserved": "UNKNOWN",
                 "no_resend": True},
                reconciled_operation_ids=(values["text"],),
            )
        if values["command"] == "reconcile-create-and-send":
            relay_id = compose_parent_id or values["text"]
            if not _exact_new_chat_terminal_success(
                result, operation_id=relay_id, instance_id=values["instance_id"]
            ):
                raise ConfirmedFailure(
                    "RCC_NEW_CHAT_RECEIPT_NOT_PROVEN", release_claims=True,
                )
            receipt = result["result"]
            return FeatureResult(
                Outcome.APPLIED,
                {
                    "instance_id": values["instance_id"],
                    "command": "reconcile-create-and-send",
                    "reconciled_operation_id": relay_id,
                    "result_state": "RESULT_PERSISTED",
                    "result_hash": receipt["resultHash"],
                    "text_sha256": receipt["textSha256"],
                    "tab_id": receipt["tabId"],
                    "window_id": receipt["windowId"],
                    "conversation_key": receipt["conversationKey"],
                    "original_outcome_preserved": "UNKNOWN",
                    "no_resend": True,
                },
                output={"result": _sanitize(result)},
                reconciled_operation_ids=(relay_id,),
            )
        if values["command"] == "reconcile-send-to-created-tab" and request.preconditions.get("original_submission"):
            relay_id = values["text"]
            original = request.preconditions["original_submission"]
            terminal = result.get("result")
            pending = result.get("pendingStatus")
            receipt = terminal if isinstance(terminal, dict) else (
                pending.get("submissionReceipt") if isinstance(pending, dict) else None)
            exact_wrapper = (result.get("ok") is True and result.get("relayId") == relay_id
                and ((isinstance(terminal, dict) and result.get("found") is True
                      and result.get("completed") is True and result.get("pending") is False)
                     or (terminal is None and result.get("found") is False
                         and result.get("completed") is False and result.get("pending") is True)))
            if not (exact_wrapper and isinstance(receipt, dict)
                    and _exact_created_tab_submission({**receipt, "requestId": relay_id}, relay_id, original)):
                raise ConfirmedFailure("RCC_BOOTSTRAP_SUBMISSION_RECONCILIATION_UNPROVEN", release_claims=True)
            rejected = receipt["state"] == "NOT_APPLIED"
            return FeatureResult(Outcome.APPLIED, {
                "command": values["command"], "reconciled_operation_id": relay_id,
                "instance_id": values["instance_id"],
                "reconciled_effect": "NOT_APPLIED" if rejected else "SUBMITTED",
                "original_outcome_preserved": "UNKNOWN", "no_resend": True,
                "conversation_key": receipt.get("conversationKey", ""),
                **({"draft_preserved": True} if rejected else {
                    "submission_proof_sha256": receipt["submissionProof"]["sha256"],
                    "user_turn_key": receipt["submissionProof"]["userTurnKey"]}),
            }, reconciled_operation_ids=(relay_id,))
        if values["command"] in _RECONCILE_COMMANDS:
            relay_id = values["text"]
            receipt = result.get("result") if isinstance(result.get("result"), dict) else {}
            if receipt.get("submissionOnly") is True or receipt.get("submissionProof"):
                raise ConfirmedFailure("RCC_BOOTSTRAP_ORIGINAL_SUBMISSION_REQUIRED", release_claims=True)
            try:
                fingerprint = json.loads(str(receipt.get("fingerprint") or ""))
            except (TypeError, ValueError, json.JSONDecodeError):
                fingerprint = None
            expected_create_id = (
                "bct-compose-c-" + hashlib.sha256(
                    compose_parent_id.encode("utf-8")
                ).hexdigest()[:24]
                if compose_parent_id else ""
            )
            bootstrap_fingerprint = (
                isinstance(fingerprint, list)
                and len(fingerprint) == 6
                and bool(str(fingerprint[0] or "").strip())
                and str(fingerprint[1] or "") == values["instance_id"]
                and bool(str(fingerprint[2] or "").strip())
                and isinstance(fingerprint[3], int) and fingerprint[3] > 0
                and isinstance(fingerprint[4], int) and fingerprint[4] > 0
                and bool(str(fingerprint[5] or ""))
                and int(receipt.get("tabId") or 0) == fingerprint[3]
                and (not expected_create_id or fingerprint[0] == expected_create_id)
            )
            submit_state = str(receipt.get("submitState") or "")
            # RCC 1.0.1 persisted this field but did not expose it from the
            # read-only result projection. The coordinator has already proved
            # that the exact original BCT operation ended in SUBMIT_UNKNOWN;
            # all other terminal/bootstrap fences below still apply.
            submit_state_compatible = submit_state in {"", "SUBMIT_UNKNOWN"}
            terminal = (
                result.get("ok") is True
                and str(result.get("relayId") or "") == relay_id
                and result.get("found") is True
                and result.get("completed") is True
                and result.get("pending") is False
                and str(receipt.get("id") or "") == relay_id
                and submit_state_compatible
                and str(receipt.get("resultState") or "") == "RESULT_PERSISTED"
                and bool(str(receipt.get("conversationKey") or "").strip())
                and bootstrap_fingerprint
            )
            if not terminal:
                raise ConfirmedFailure(
                    "RCC_RECONCILIATION_EVIDENCE_INSUFFICIENT",
                    release_claims=True,
                )
            return FeatureResult(
                Outcome.APPLIED,
                {
                    "instance_id": values["instance_id"],
                    "command": values["command"],
                    "reconciled_operation_id": compose_parent_id or relay_id,
                    "terminal_relay_id": relay_id,
                    "result_state": "RESULT_PERSISTED",
                    "submit_state": submit_state or "LEGACY_OMITTED_VERIFIED_BY_ORIGINAL",
                    "pending": False,
                    "conversation_key": str(receipt["conversationKey"]),
                },
                output={"result": _sanitize(result)},
                reconciled_operation_ids=(compose_parent_id or relay_id,),
            )
        raw_state = result.get("state")
        state = str(raw_state or "").upper() if not isinstance(raw_state, dict) else "STATE_RETURNED"
        # RCC native send failures use effectState, not state. Missing this field
        # erased the original failure (MISSING) and quarantined proven pre-submit
        # NOT_APPLIED failures as UNKNOWN. Never infer NOT_APPLIED from a draft.
        effect_state = str(result.get("effectState") or "").upper()
        if values["command"] == "send" and effect_state:
            state = effect_state
        if values["command"] == "send-to-created-tab":
            explicit = extra.get("submissionOnly") is True
            proven_rejection = state == "NOT_APPLIED" and _exact_created_tab_submission(result, request.operation_id, values)
            if explicit or (state == "NOT_APPLIED" and result.get("error") == "RELAY_COMPOSER_NOT_EMPTY"):
                if not _exact_created_tab_submission(result, request.operation_id, values):
                    raise UnknownEffectError("RCC_BOOTSTRAP_SUBMISSION_PROOF_UNVERIFIED")
                if proven_rejection:
                    return FeatureResult(Outcome.NOT_APPLIED, {
                        "command": values["command"], "host_state": state,
                        "instance_id": values["instance_id"], "host_request_id": request.operation_id,
                        "error": "RELAY_COMPOSER_NOT_EMPTY", "draft_preserved": True,
                    }, output={"result": _sanitize(result)})
                from bct.send_delayed_message import _rcc_submitted_text_sha256
                return FeatureResult(Outcome.APPLIED, {
                    "command": values["command"], "host_state": "SUBMITTED",
                    "instance_id": values["instance_id"], "host_request_id": request.operation_id,
                    "conversation_key": result["conversationKey"], "tab_id": extra["tabId"],
                    "source_message_sha256": _rcc_submitted_text_sha256(values["text"]),
                    "submission_proof_sha256": result["submissionProof"]["sha256"],
                    "user_turn_key": result["submissionProof"]["userTurnKey"],
                    "reply_pending": state != "RESULT_PERSISTED",
                }, output={"result": _sanitize(result)})
        if values["command"] == "send-to-created-tab" and state == "SUBMIT_UNKNOWN":
            readback_started = time.monotonic()
            readback_attempts = 0
            deadline = time.monotonic() + min(
                self.result_readback_timeout_s, float(values["timeout_s"])
            )
            readback_id = _readback_request_id(request.operation_id)
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                readback_attempts += 1
                try:
                    terminal = self._request_rcc(
                        instance_id=values["instance_id"], request_id=readback_id,
                        command="result", text=request.operation_id,
                        timeout_s=max(0.1, min(2.0, remaining)),
                    )
                except (RelayUnavailable, RelayEffectUnknown):
                    terminal = {}
                if _exact_bootstrap_terminal_success(
                    terminal, operation_id=request.operation_id, values=values
                ):
                    receipt = terminal["result"]
                    from bct.send_delayed_message import _rcc_submitted_text_sha256
                    return FeatureResult(Outcome.APPLIED, {
                        "instance_id": values["instance_id"],
                        "command": values["command"],
                        "host_request_id": request.operation_id,
                        "host_state": "SUBMITTED_CONFIRMED_BY_TERMINAL_RESULT",
                        "conversation_key": str(receipt["conversationKey"]),
                        "source_message_sha256": _rcc_submitted_text_sha256(values["text"]),
                        "result_state": "RESULT_PERSISTED",
                        **send_latency_evidence(
                            command=values["command"],
                            preflight_state_ms=request.preconditions.get("send_message_state_read_ms"),
                            host_request_ms=host_request_ms,
                            stage_timing=receipt.get("stageTiming"),
                            readback_ms=(time.monotonic() - readback_started) * 1000,
                            readback_attempts=readback_attempts,
                        ),
                    }, output={"result": _sanitize(terminal)})
                if (
                    terminal.get("found") is True
                    and terminal.get("completed") is True
                    and terminal.get("pending") is False
                ):
                    break
                time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        if values["command"] == "node-label-notify":
            matches = (
                result.get("operationId") == request.operation_id
                and result.get("instanceId") == values["instance_id"]
                and result.get("sessionId") == extra["sessionId"]
                and result.get("tabId") == extra["tabId"]
                and result.get("windowId") == extra["windowId"]
                and result.get("conversationKey") == extra["conversationKey"]
                and result.get("eventId") == extra["eventId"]
            )
            if not matches:
                raise UnknownEffectError("RCC_NODE_LABEL_ACK_IDENTITY_UNKNOWN")
            if result.get("ok") is True and result.get("state") == "DELIVERED":
                return FeatureResult(Outcome.APPLIED, {
                    "command": "node-label-notify", "event_id": extra["eventId"],
                    "tab_id": extra["tabId"], "conversation_key": extra["conversationKey"],
                }, output={"result": _sanitize(result)})
            if result.get("effectState") == "NOT_APPLIED":
                return FeatureResult(Outcome.NOT_APPLIED, {
                    "command": "node-label-notify",
                    "event_id": extra["eventId"], "reason": str(result.get("error") or "")[:80],
                }, release_claims=True)
            raise UnknownEffectError("RCC_NODE_LABEL_DELIVERY_UNCONFIRMED")
        if values["command"] == "send-to-tab" and result.get("ok") is True:
            correct = (
                str(result.get("operationId") or "") == request.operation_id
                and result.get("instanceId") == values["instance_id"]
                and result.get("sessionId") == extra["sessionId"]
                and result.get("tabId") == extra["tabId"]
                # windowId is reported context, not the tab identity: a tab
                # may move between Chrome windows while retaining tabId.
                and isinstance(result.get("windowId"), int)
                and result.get("windowId") > 0
                and result.get("state") == "SUBMITTED"
                and result.get("submitted") is True
            )
            if not correct:
                raise UnknownEffectError("RCC_DIRECT_TAB_ACK_UNVERIFIED")
        if values["command"] == "close-conversation-tab":
            exact = (
                str(result.get("operationId") or "") == request.operation_id
                and result.get("instanceId") == values["instance_id"]
                and result.get("sessionId") == extra["sessionId"]
                and result.get("tabId") == extra["tabId"]
                and result.get("expectedWindowId") == extra["windowId"]
                and result.get("conversationKey") == extra["conversationKey"]
            )
            if (result.get("ok") is True and result.get("closed") is True
                    and result.get("state") == "CLOSED_CONFIRMED"
                    and result.get("effectState") == "APPLIED_CONFIRMED"
                    and result.get("tabPresence") == "ABSENT" and exact):
                return FeatureResult(Outcome.APPLIED, {
                    "instance_id": values["instance_id"],
                    "command": values["command"], "host_request_id": request.operation_id,
                    "tab_id": extra["tabId"], "window_id": extra["windowId"],
                    "conversation_key": extra["conversationKey"],
                    "tab_presence": "ABSENT",
                }, output={"result": _sanitize(result)})
            if result.get("effectState") == "NOT_APPLIED" and exact:
                return FeatureResult(Outcome.NOT_APPLIED, {
                    "instance_id": values["instance_id"],
                    "command": values["command"], "host_request_id": request.operation_id,
                    "tab_id": extra["tabId"], "conversation_key": extra["conversationKey"],
                    "error": str(result.get("error") or "RCC_CLOSE_NOT_APPLIED")[:128],
                }, release_claims=True, output={"result": _sanitize(result)})
            raise UnknownEffectError("RCC_CLOSE_ACK_UNVERIFIED")
        if values["command"] == "conversation-bind" and result.get("ok") is True:
            binding = result.get("binding") if isinstance(result.get("binding"), dict) else {}
            if not (
                binding.get("logicalNode") == values["to"]
                and binding.get("instanceId") == values["instance_id"]
                and binding.get("sessionId") == extra["sessionId"]
                and binding.get("tabId") == extra["tabId"]
                and binding.get("conversationKey") == extra["conversationKey"]
                and binding.get("bindingReceiptId") == extra["bindingReceiptId"]
            ):
                raise UnknownEffectError("RCC_CONVERSATION_BIND_ACK_UNVERIFIED")
        if values["command"] == "simple-relay-bind" and result.get("ok") is True:
            binding = result.get("binding") if isinstance(result.get("binding"), dict) else {}
            if not (
                binding.get("managerConversationKey") == extra["managerConversationKey"]
                and binding.get("workerConversationKey") == extra["workerConversationKey"]
            ):
                raise ConfirmedFailure("RCC_SIMPLE_RELAY_BINDING_ACK_UNVERIFIED", release_claims=True)
        if values["command"] == "simple-relay-send" and result.get("ok") is True:
            receipt = result.get("receipt") if isinstance(result.get("receipt"), dict) else {}
            if not (
                receipt.get("operationId") == request.operation_id
                and receipt.get("from") == extra["from"]
                and receipt.get("state") == "SUBMITTED"
            ):
                raise UnknownEffectError("RCC_SIMPLE_RELAY_ACK_UNVERIFIED")
        if values["command"] == "simple-relay-return" and result.get("ok") is True:
            receipt = result.get("receipt") if isinstance(result.get("receipt"), dict) else {}
            if not (
                receipt.get("operationId") == request.operation_id
                and receipt.get("sourceOperationId") == extra["sourceOperationId"]
                and receipt.get("from") == "worker"
                and receipt.get("to") == "manager"
                and receipt.get("state") == "SUBMITTED"
            ):
                raise UnknownEffectError("RCC_SIMPLE_RELAY_RETURN_ACK_UNVERIFIED")
        if result.get("ok") is True:
            if values["command"] == "send" and result.get("type") == "host:ack":
                if result.get("submitted") is not True or state != "SUBMITTED":
                    raise UnknownEffectError("RCC_SEND_ACK_NOT_SUBMITTED")
            create_proof = {}
            if values["command"] in {"create-chat-tab", "create-chat-window"}:
                # The immediate output is not persisted in Store. Preserve the
                # exact verified Chrome identity in the durable evidence.
                if (result.get("requestId") == request.operation_id
                        and type(result.get("tabId")) is int and result["tabId"] > 0
                        and type(result.get("windowId")) is int and result["windowId"] > 0):
                    create_proof = {
                        "created_request_id": request.operation_id,
                        "created_tab_id": result["tabId"],
                        "created_window_id": result["windowId"],
                    }
            source_proof = {}
            if values["command"] in {"send-to-tab", "send-to-created-tab"}:
                from bct.send_delayed_message import _rcc_submitted_text_sha256
                source_proof = {
                    "conversation_key": str(
                        result.get("conversationKey") or extra.get("conversationKey") or ""
                    ),
                    "source_message_sha256": _rcc_submitted_text_sha256(values["text"]),
                }
            return FeatureResult(Outcome.APPLIED, {
                "instance_id": values["instance_id"], "command": values["command"],
                "host_request_id": request.operation_id, "host_state": state or None,
                **create_proof, **source_proof,
                **(send_latency_evidence(
                    command=values["command"],
                    preflight_state_ms=request.preconditions.get("send_message_state_read_ms"),
                    host_request_ms=host_request_ms,
                    stage_timing=result.get("stageTiming"),
                ) if values["command"] in {"send-to-tab", "send-to-created-tab"} else {}),
            }, output={"result": _sanitize(result)})
        host_error = str(result.get("error") or "")
        # Persist only a bounded symbolic error code, never host paths or secrets.
        error_code = host_error if re.fullmatch(r"[A-Z0-9_:-]{1,128}", host_error) else ""
        if state in {"NOT_APPLIED", "NOT_SENT", "FAILED_CONFIRMED"} and result.get("ambiguous") is not True:
            # The content script emits only fixed stage/status tokens here.
            # Preserve that bounded diagnostic with the receipt so a UI drift
            # is distinguishable from identity or policy rejection, without
            # retaining page text or DOM contents.
            rename_diagnostic = result.get("renameDiagnostic")
            if not isinstance(rename_diagnostic, dict):
                rename_diagnostic = {}
            allowed_rename_diagnostic = {
                "version", "identity", "menuButton", "menuClick",
                "menuVisible", "renameAction", "editor",
                "customizeDialog", "customizeName",
                "world", "route", "profile", "customizer", "nameControl",
                "innerSave", "outerSave",
            }
            rename_diagnostic = {
                str(key): str(value)[:48]
                for key, value in rename_diagnostic.items()
                if key in allowed_rename_diagnostic
                and re.fullmatch(r"[A-Z0-9_:-]{1,48}", str(value))
            }
            return FeatureResult(Outcome.NOT_APPLIED, {
                "instance_id": values["instance_id"], "command": values["command"],
                "host_request_id": request.operation_id, "host_state": state,
                "error": error_code or "RCC_NOT_APPLIED",
                **({"rename_diagnostic": rename_diagnostic} if rename_diagnostic else {}),
            })
        label = state or "MISSING"
        if error_code:
            label += ":" + error_code
        raise UnknownEffectError("RCC_HOST_OUTCOME_UNVERIFIED:" + label)

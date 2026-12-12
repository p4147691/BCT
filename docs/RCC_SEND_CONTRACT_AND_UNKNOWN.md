# RCC 메시지 전송 계약과 UNKNOWN 판정

## 정본 우선순위 (실행 전 필수)
1. BCT `bct_status`의 `browser_usage`를 먼저 확인한다. 이 값은 LIVE MCP의 `bct_browser` 도구 설명과 같은 `_CAPABILITY_USAGE["browser"]`에서 생성된다.
2. 이 채팅/플러그인에 노출된 도구 설명이 위 값과 다르면 **클라이언트의 도구 메타데이터가 오래된 것**으로 분류한다. 새 명령을 추측하거나 설명을 근거로 전송하지 않는다. BCT Control 도구 새로 고침 후 실제 MCP 목록을 재대조한다.
3. 기존 탭(빈 ChatGPT 홈 포함)에 단일 메시지: `send-to-tab` + 정확한 `instance_id/session_id/tab_id/window_id/conversation_key/text`. 빈 홈은 `conversation_key=""`를 사용한다.
4. BCT가 `create-chat-window` 또는 `create-chat-tab`으로 **방금 생성한 탭**: 기존 생성 영수증의 `create_operation_id`로 `send-to-created-tab`을 사용한다. `create-and-send`는 레거시 조합 명령이며 기존 빈 탭의 기본 선택지가 아니다.
5. 매 전송은 사용자 승인된 Work와 새 유일 Operation ID로 1회 실행한다. 같은 텍스트를 다른 Operation ID로 다시 보내지 않는다.

## 오류 분류 (원인 단정 금지)
- 클라이언트 도구 호출 차단 + BCT `OPERATION_NOT_FOUND`: BCT 실행 전 중단. 이것만으로 RCC 전송 기능 전체가 불가능하다고 말하지 않는다. 우회하지 않고 현재 정본 명령 계약을 확인한다.
- BCT `NOT_APPLIED`: 전송 이전의 동일성·권한 거부가 증명된 경우. 실제 전송 실패 및 무효화를 구분한다.
- BCT `UNKNOWN`: 전송 효과가 있었는지 아직 확정되지 않은 상태이지, 실패나 성공이 아니다. **절대로 재전송 또는 강제 APPLIED로 바꾸지 않는다.**
- 빈 탭의 첫 전송 중 `CONVERSATION_IDENTITY_CHANGED`: 홈 `/`가 새 `/c/UUID`로 바뀌는 것은 정상 과정일 수 있다. UUID만으로 성공을 추정하지 않는다. 정확히 같은 대상 탭·원본 Operation·요청 해시·단일 사용자 턴이 확인된 경우에만 제출 확인 근거로 사용한다.

## UNKNOWN 예방과 회수
- BCT 전송 전 대상 식별·idle·입력창 점유 여부를 확인한다.
- RCC는 새 대화가 라우팅되는 동안 `relay:newChatStatus`의 **읽기 전용** 증거 확인을 사용한다. 이 경로의 지연 관찰 기간은 25초이며 `relay:newChatExecute`는 재호출하지 않는다.
- 대화 UUID가 먼저 생겨도 사용자 턴이 없거나 텍스트 없는 플레이스홀더만 있으면 대기한다. 다른 사용자 턴, 여러 후보, ID 불일치, 원문 불일치는 엄격하게 거부한다.
- 기간 내 정확한 제출 증거가 없으면 원본 UNKNOWN을 그대로 보존한다. 이후 같은 탭의 `read-latest-assistant`로 실제 응답을 확인할 수 있지만, 답변 원문만으로 저장된 UNKNOWN을 임의 변경하지 않는다. 별도 정식 reconciliation 증거가 없으면 결과는 '사용자 화면 전송 관측 / 원본 영수증 UNKNOWN'으로 구분 보고한다.

## 테스트 및 운영 경계
- `test_direct_tab_send.js`: 지연 14초 제출 증명은 SUBMITTED, 미증명 25초는 UNKNOWN, 두 경우 모두 Execute 정확히 1회.
- `test_issue57_bootstrap_identity.js`: 지연 사용자 턴/플레이스홀더 허용, 다른 턴·중복 후보 금지.
- `tests/test_mcp_integration.py`: MCP live 도구 설명과 `bct_status`/`bct_capabilities`의 계약 일치.
- 운영 Chrome/RCC/LIVE를 바꾸기 전 격리 회귀, PR CI, 정식 배포 및 물리 E2E를 별도로 완료한다.

## 단독 Loop를 위한 첫 제출 확인 전용 모드

생성 영수증으로 검증한 새 탭에 보내는 경우, 일반적인 최종 답변 수집과
단독 Loop의 최초 제출 확인은 서로 다른 계약이다. Loop 또는 별도의
Watch가 최종 답변을 담당한다면 공개 send-message 명령(생성 영수증 경로)이나
rcc_send_message_to_created_tab의 arguments에 submission_only=true,
timeout_s=60(최소 45초)을 명시한다. 기존 호출의 기본 동작은 바뀌지 않는다.

이 모드는 AI 답변이 끝날 때까지 기다리지 않는다. 클릭 전에 탭과 원문,
실행 의도를 고정하고, 이후 정확한 UUID와 실제 사용자 턴 키 및 원문 SHA-256이
일치할 때만 SUBMITTED 영수증을 저장한다. 이 영수증의 APPLIED는 메시지 제출에
대한 것이며 최종 응답이나 Loop 완료의 증거가 아니다. 별도 Watch가 최종
응답을 확인하고 완료 결정을 처리한다.

입력창에 기존 글이 있으면 내용을 자동으로 지우거나 덮어쓰지 않는다.
활성화 전 기록과 동일 원문 해시로 RELAY_COMPOSER_NOT_EMPTY가 증명된 경우만
NOT_APPLIED로 분류한다. 클릭을 시도했거나 증거가 누락되면 UNKNOWN을 유지한다.

전송 응답이 유실되면 같은 Operation을 재전송하지 않는다. 공개
bct_reconcile_created_chat_message_send(호환 이름 reconcile-send-to-created-tab)에
원래 relay_id, instance_id, original_submission 객체를 제공한다. 객체에는
원래의 session_id, tab_id, window_id, create_operation_id, text, timeout_s
여섯 항목이 정확히 포함되어야 한다. Core는 원본 요청 digest를 읽기 전에
검증한다. 저장된 제출/미실행 증거와 원본 대상 및 원문이 모두 일치할 때만
해당 원본 Claim을 해제하며 원본 UNKNOWN 영수증은 변경하지 않는다.
기존 legacy 영수증 복구 경로는 별도로 유지한다.

## First reply wrapper collapse

A prearmed LOOP with an empty assistant digest, generating=true, and multiple observed segments can finish with fewer rendered segments. The exact UUID wrapper and :0:user key, both source hashes, unique occurrence, original session/tab/window, terminal and input-ready flags, completed user wrapper and recomputed response digest must all agree. A nonempty prior digest, another wrapper or ambiguous source does not qualify for this compatibility path. No historical marker is fabricated. Resume an expired MEASUREMENT_UNVERIFIED observation on the same Watch; never send a new message or bypass the stored decision and UNKNOWN gates.

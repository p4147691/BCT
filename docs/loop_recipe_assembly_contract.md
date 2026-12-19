# Persistent Loop assembly contract

This contract is implemented by the official `bct_loop_recipe` public command,
shown as **LOOP** in MCP clients. It replaces the former public Loop entry while
retaining historical Loop records in storage. Chain Recipe remains unchanged.

For extension decisions and examples, see
[`loop_recipe_assembly_guide.md`](loop_recipe_assembly_guide.md).

## Three independently replaceable layers

```text
processing blocks  ->  assembly table  ->  continuation gateway
```

1. A processing block reports facts and artifacts.  It has no role name,
   endpoint choice, or delivery code.
2. The assembly table maps a fact outcome to the next processing block.  It
   never selects an endpoint or performs an effect.
3. A route table selects an endpoint from declared required capabilities. The
   Loop-only runtime adapter turns that selection into a prearmed, receipted
   delivery or local re-entry through existing BCT capabilities.

## Boundary rules

- Existing Chain Recipe code, its state transitions, and public commands are
  not imports or mutation targets of the contracts.
- A Loop continuation carries the original operation, Watch, receipt and
  revision.  A route change cannot replace those recovery identities.
- Missing, ambiguous, unavailable, or incapable endpoint bindings fail closed.
- `SELF`, `SUPERVISOR`, and other display roles belong to a Loop-local topology
  adapter.  They are deliberately absent from processing-block contracts.

## Current default assembly

```text
resume -> direction -> topology -> plan -> execute -> assess
                                           |            |
                                           | continue   | complete
                                           +---- plan   +---- complete
```

This is a processing graph, not a delivery graph.  The `assess` block reports
whether more work exists; a route table and a future generic continuation
gateway choose where that next execution occurs.

## Runtime boundary

Loop-only topology, Watch, transport, synchronization, and recovery adapters
consume the Loop records and call existing BCT capabilities through their
documented Operation/receipt contracts. They do not modify or reinterpret
existing Chain records. A new run stores the original instruction, Direction,
exact Manager and Supervisor UUIDs, and a Loop-specific network ID. The
topology action creates that new network and assigns only those exact members.
The endpoint uses the scoped advisory tag `Loop Supervisor`; the unchanged
conversation-network tag `Supervisor` remains reserved for the one unassigned
global Chain supervisor.

If the Supervisor does not exist, the separate `prepare_supervisor` action
reuses the existing create-chat, exact first-send, bootstrap Delayed Send Watch,
and Node Info capabilities. A new conversation has no UUID before its first
submitted message, so this bounded bootstrap is the only create/send-before-
Watch exception. The Watch accepts only the exact creation and send receipts
and a zero-response baseline. Repeating the same operation IDs reconciles those
receipts and never creates or sends again. `start` remains state-only and is
called only after the resulting exact Supervisor UUID is freshly observable.
Preparation registers the new endpoint without a scope; only the explicit
topology action moves it into the new Loop network.

`WAIT` and `HANDOFF` create durable Continuations before any effect. Repeating
the same continuation is read-only; changing its target, return endpoint, or
payload is a conflict. `UNKNOWN` enters reconciliation and `sync` checks the
same delayed Watch instead of issuing a new Operation. Node recovery uses the
unchanged Check, Recheck, Pause, Prepare Replace, and Commit Replace ledger
behind a Loop-specific adapter.


### Evidence-based solo planning in BCT Control

In an ordinary ChatGPT conversation, read LOOP with 'action=outline'. Use an
existing bounded Work and call 'prepare_solo' with the verbatim user message.
In the same response call 'start_solo' with the returned exact
'entry_context_id', instruction, direction, overall plan and
'plan.completion_conditions'. That map declares each original requirement by
ID, with description, exact unittest selector and full commit SHA. The action
and plan fields work with the existing connector schema. No supervisor is
created, and exact live user-turn verification still applies.

Before execution, save 'active_stage_id' and stages. Each stage keeps the
existing id, goal, work, deliverable, acceptance and depends_on fields, plus
the IDs it covers in 'requirements'. One stage is enough for a small task.
Put a material unknown in the earliest stage that can resolve it. Before
moving past a dependency, include its APPLIED Work receipts in
'stage_evidence', keyed by stage ID.

Keep one plan ID across turns. The next saved revision includes
'revision.observed' and 'revision.next_action' with owned finished
'operation_refs' or the exact prior 'response_turn_key'. A failed receipt can
explain a change. Stage completion still requires APPLIED evidence. Status
shows the preceding decision and its receipts, along with the original
'remaining_requirements'. At completion provide each original requirement's
artifact or result in 'condition_evidence' and its fresh exact test operation
in 'operation_refs'. Legacy plans remain readable.

For the cached BCT Control contract, pass the first roadmap at
`plan.initial_plan` on `start_solo`. It contains `plan_id`, `active_stage_id`
and `stages`. The Core saves revision 1 with the objective before registering
the first Watch. Confirm both the saved plan for the current turn and
`WATCHING` before executing. Clients using separate `save_plan` pass
`plan_id`, `turn`, `conversation_key` and `expected_revision` at the top
level. On `LOOP_TURN_PREPARING`, read status before retrying the tool call.
Never resubmit the original chat message to recover a tool error.

For the solo decision, call `decide_continue` with `turn_decision.result`,
`next_instruction` and any `operation_refs` from the turn. Call
`decide_complete` with `result`, `condition_evidence` and the exact passing
test operation IDs in `operation_refs`. Both calls carry the current
`loop_id`, `turn` and `conversation_key` at the top level. The action
supplies the route. Existing `decide` callers include `turn_decision.route`.
Invalid start conditions and decision fields report `input_error.field`,
`expected` and `received_type` without echoing submitted values.

New solo starts use `evidence-v2`. At intake compare the full original instruction
with the completion conditions. At each wake review the prior decision, its next
instruction, the current plan and the receipts. Each decision carries
`request_review` entries covering the original text in order. For each separate
request record its exact `source`, its `state` (verified, pending or unverified),
a concrete `finding` and the matching condition IDs in `requirements`. Use an
empty list for an unplanned gap. Later turns can cite a previous entry by
one-based `prior_index`. Keep outstanding items individually reviewable when
the plan changes. Continue with the next action, wait for a named external
result, or block when the remaining step requires intervention. Completion
requires full reviewed coverage and fresh passing receipts for the conditions.
The manager judges whether the evidence actually satisfies the request.

### Exact owner route unavailable before a solo send

During a solo turn's send preparation, a strict route failure preserves the
reason and the reserved Watch/send identifiers on the existing turn. One
automatic recheck is allowed; if the same turn still cannot resolve its exact
route it has no scheduled retry. An explicit recheck must use the exact existing
owner and turn, with an empty instruction and the existing topology/claim
checks. Receipt reconciliation still runs before a send: an unavailable route
is never evidence to resend. This does not bind an unkeyed Dot tab or authorize
intake from voice transcripts.

### Opt-in guarded projects in the solo Loop

New scoped projects can set `plan.project_contract` on `start_solo`, with
`candidate_root` (a relative subdirectory of the Work's one existing root),
`protected_requirements` and `outcome_requirements` (nonempty disjoint lists
covering the immutable approval conditions). Declare an `experiment_root`
only if reversible experiments are desired; it must be a different,
non-overlapping relative subtree. Bind expected bytes independently before
starting: every condition is a distinct `file_sha256` target. A plan revision
cannot change the boundary, even if an outer Work is later expanded.

The operation boundary admits bounded file reads, declarative writes on a
WATCHING turn, and the built-in read-only file-hash test in those subtrees.
The solo transport is limited to the bound manager, exact Watch/send operation
and existing project topology. Shell execution, Node/unittest or app tests,
delegated verification, and promotion/deployment are not authorized by this
contract. This is a BCT operation fence, not an OS sandbox or a grant for
operations from another Work. Earlier runs without the option are unchanged.

A fresh scoped read under the candidate root can prove what changed before
there is a PASS; repeat prose or unrelated checks are not progress. Completion
needs both protected and requested current candidate receipts; experiment
receipts cannot close it. Pending writes prevent completion, and after
completion is proposed the candidate cannot be written through this Work.
The Core checks the pinned candidate bytes at the decision and again when
the final Watch records completion. If they changed, the run stops without
recording success. Outputs remain isolated; any separate promotion needs its
own explicit authorization and independent app validation where required.

A finished-looking response can appear while ChatGPT waits for tool approval.
For a solo turn that requires original-request review, the Watch stays active
until the decision is saved. It records the assistant unit key, digest and unit
count for terminal responses sampled before that decision. A later RCC read
must identify different content in a new unit on the same source turn, using
a changed key or an increased count for the same key. Status reports
`turn.waiting_for` as `TURN_DECISION` or `FINAL_RESPONSE` during this wait.
The original observation deadline still applies.

For a first native submit with the BCT Control composer chip, RCC can retain
the observed first semantic user key, SHA and submit time in the same document
for up to two minutes. It checks the rendered text against the selected draft
and confirms the keyed unit on the durable conversation URL. An explicit empty
DOM read can carry this as `firstSubmitSource`. Raw counts and response linkage
keep their original meaning. Duplicate submits, competing units, a route
change or completion invalidate the proof. Solo prepare, start revalidation
and the matching first Watch consume it. The subsequent reply still needs
the actual user-to-assistant evidence from the completed conversation.
The composer can render an empty icon inside the selected app chip. RCC
checks the chip's app identity and recognizes the enabled, labelled submit
button in the same form. A second chip or a conflicting app link disqualifies the draft.
On the temporary conversation route, one or two nested provisional search
wrappers can identify the same physical bubble alongside the original optimistic
node. RCC waits for the durable first-turn key on that bubble and saved URL.
If that provisional bubble detaches, RCC keeps its verified rendered hash,
submit time and a random observation ID in the original document. Once all
user elements disappear on the saved conversation URL, a new unique bubble
can bind the first-turn key with the same hash. A second submit, competing
bubbles, a conversation change, completion or the existing two-minute expiry
invalidates the observation.

When solo preparation sees this exact empty interval, it reads the same
attachment every 1.5 seconds for up to 20 seconds. It requires the original
observation ID, timestamp, hash and a durable first-turn key, then rechecks
the fresh roster for competing matches. Each read releases the native pipe
before the next wait. A timeout or lost identity stops preparation before
the first Watch. For a recovered first Watch, an in-progress tool placeholder
can be replaced by one terminal reply at the same count. Both the response
key and hash must change, with a ready input and a unique, matching source
on the pinned attachment.

Solo intake can wait for an RCC state read already in progress. It does this
only when that overlap accounts for every unavailable instance. Each wait
releases the probe lock. Across a roster lookup it waits up to two seconds
and requests at most two new complete snapshots. It checks the instance set
and previously observed sessions, then scans every eligible chat in the fresh
snapshot. A missing instance, changed session or unresolved probe stops intake
before source selection. This recovery also runs when diagnostic capture is off.

An armed solo source receipt stores each roster observation from that MCP call
in `roster_reads`. It records the phase, observation time, freshness state,
reported, fresh and unavailable instance counts, grouped probe errors and the
decision. Missing counts stay null. A target marked `NOT_VISITED` has no
target-tab RCC envelope. The same receipt can show a failed roster observation
followed by a fresh observation and the eventual target read.

RCC counts nested semantic user wrappers with the same role-key and their bubble once. Separate DOM
turns with the same rendered text remain ambiguous. If the source matches
the request but cannot be bound, `source_observation` reports the prepare
or start phase, latest turn key, occurrence count and completion marker
when available. A no-match result reports submitted hash variants and the count of observed mismatches. Preserve the original request and do not resend it.

### Manager-only software verification (opt-in)

For ordinary software implementation and testing, call 'bct_loop_recipe'
with 'action=prepare, solo=true', then 'action=start, solo=true' using
the returned 'entry_context_id' and the same request. The prepared entry token
binds the mode and the exact originating chat turn. Explicit manager/project
overrides are not supported for solo. Existing supervised runs are unchanged.

The Manager remains the only member of the Loop project. Save each completion
condition with a description, its exact unittest selector in 'test_target',
and the full commit SHA in 'source_head'. Pass 'work_id' and 'operation_id'
to 'bct_test'. Set 'arguments.kind' to 'unittest', 'arguments.cwd' to the
clean repository root and 'arguments.targets' to a one-item list containing
the condition's 'test_target'. Check the measured commit in the receipt and supply the fresh receipts in
'operation_refs'. A completion receipt includes the executed test source paths
and the commit whose Git blobs match those files. The stored decision links every condition to the receipt
that verified it. Existing text-only conditions can still be read and used
for planning, but require a newly bound objective before automatic completion.
Terminal completion still requires the original Watch to observe the exact
response.

Automatic continuation stops after three consecutive turns without a fresh
passing test, or 20 turns from start or manual resume. A solo Watch has one
hour to observe the response. On expiry the run reports
'MEASUREMENT_UNVERIFIED'. Explicit Manager resume re-arms that same Watch
for observation, keeping its source, turn and operation IDs. Resume after an
observed policy stop can start the next turn. Outstanding UNKNOWN claims
still block resume, next-turn creation and send admission. The dispatch
journal checks the same condition before recording dispatch intent. Research and documentation can use the planning and
observation flow. Automatic completion requires a bound verification test,
and the same no-progress policy applies.

### Local receipt for a solo source investigation

Solo intake scans confirmed conversations in UUID order. If the execution
route lacks readiness, Core can inspect the uniquely identified open attachment
for exclusion only. Its RCC reply must name the exact tab, window and
conversation and contain a keyed user turn, a positive occurrence count and a
different user hash. If its hash matches, it counts as a competing source and
cannot become the Manager. A competing first-submit proof or an inconclusive
read keeps the source unverified. Core scans the other candidates before
returning `LOOP_START_SOURCE_COMPETITOR_UNVERIFIED`.

When the read contains a single keyless user element, RCC can attach a
`firstSubmitSource` of kind `BOUND_ALIAS`. The element must be the same
DOM node observed at the trusted first submission. RCC must already have
bound a durable first-user key and the same rendered hash on this saved
conversation. The receipt preserves the raw empty key, hash and count.
A visible confirmation on that element also requires RCC to attest that
the assistant followed the same node. A second submit, a new element, a
changed conversation or an expired first submission invalidates the proof.

Chrome can explicitly deny content access to an unready peer. When every other
peer is accounted for and one eligible instruction has a unique first-turn UUID
or a pending replacement bound to that UUID and its hash, public `prepare_solo`
can return `SOURCE_CONFIRMATION_REQUIRED`. It provides a temporary handle and
an unpredictable `display_line`. The assistant displays that line as ordinary
progress in the same response, then calls `start_solo` with the handle, the
original instruction and the first plan. The user submits the instruction once.
The handle expires after 120 seconds and belongs to the issuing server, Work,
principal and assignment epoch.

During start, Core reads the original RCC instance, session, window, tab and
conversation. A same-document move may preserve the submit observer. After a
detached first turn reappears, both its durable UUID and its text hash must
match. Core verifies one current user occurrence, the ongoing reply's source
and the digest of the issued visible line. A later assistant segment may already
be displaying other text. The opt-in RCC read checks the visible assistant prose
after that user turn. An unreadable proof, a known competing instruction, a change
of attachment or an expired handle stops intake. Core rescans the roster and
rechecks the exact selected source before saving the objective and its first
plan. Watch registration and message delivery use the existing execution route.
When the first Watch observes multiple in-progress assistant segments on that
unique first user turn, it records the observation time. If those segments
merge, the Watch requires a later terminal observation on the same attachment,
the same unique source, a valid reply UUID, a changed digest and a ready input.

An operator can arm capture before sending the one test message in a new tab.
In the directory containing the active state database, create
`solo-prepare-capture/target.json` with the instance_id, session_id, window_id
and tab_id from fresh RCC state, plus the integer expires_at_unix (UTC seconds,
within the next hour). Omit the selector during ordinary use. Capture records
the public `prepare_solo` and any `start_solo_source_confirmation` in separate
receipts. The source decision also works with capture disabled.
The operator also records timed, content-free UI attributes for that tab to
compare the last screen observation before the call with the RCC observation.

Read the sibling `<receipt_id>.json` identified by the tool's source_capture
result. Match the conversation UUID to the test URL. Ordered `scan_events`
identify a failed candidate or an exclusion by position and reason.
For a candidate read that fails during this scan, `candidate_read_errors` records
the one-based position, an allowlisted code and the Core observation time
(`observed_at_unix_ns`). The code distinguishes attachment mismatches, verified
page access denial and RCC transport errors. An unrecognized reply error is
recorded as `RCC_READ_ERROR_UNCLASSIFIED`. These events omit the candidate's
identity, request ID, message content and raw error text.
The read_started and read_finished timestamps bracket the Core read in Unix nanoseconds. RCC's
observedAt uses Unix milliseconds. NOT_VISITED means the resolver never reached
the selected attachment. NO_REPLY and NO_ENVELOPE have no RCC source evidence.
A returned envelope records the actual requestId and allowlisted fields.
Field absence, null, empty strings, zero and positive counts are preserved.
Unrecognized identifiers or types appear in invalid_fields. submitted_hash_matches
is present when there is a valid observed hash. The confirmation receipt can
include the reply source key, its count and hashes, and `origin_line_verified`.
Independent RCC probes use their own receipts. WRITE_FAILED reports a
local evidence failure while preserving the source decision.
The selected read requests a snapshot of the existing document observer.
`UNARMED`, `ARMED`, `PROVISIONAL`, `AWAITING_REPLACEMENT`, `KEY_OBSERVED`, `BOUND` and `RELEASED`
describe its state at read time. RELEASED can include an allowlisted
`firstSubmitReleaseReason` such as EXPIRED or UNSEEN_USER_REMOVED.
The first-submit observer ties a terminal turn state or a visible reply action
to the original first user turn. The two release reasons are
`TERMINAL_TURN_STATE` and `TERMINAL_REPLY_ACTION`. Earlier receipts use
`TERMINAL` for either condition. During a replacement, an unrelated turn's
status or toolbar can coexist with the pending first user turn.
`first_submit_proof_state` records whether the reply omitted the proof,
included a rejected proof, or supplied one that passed the Core envelope checks.
The submitted hash match is recorded separately.
On a reread the receipt retains previous selected-tab envelopes with their
own request IDs and times in `prior_reads`; the last read remains at top level.

### First response followed by a Core wake

When the user requests an acknowledgment before planning, the selected app calls
`accept_solo` with its owned Work and the original instruction. It finishes its
first response with the returned receipt line. Core checks the terminal response
digest against this receipt and verifies the original app, instruction, and
unique native turn on the same tab in two fresh observations. Core reserves one
send before contacting the browser. An uncertain reservation survives restart.
The wake carries a continuation ID for `prepare_solo`. The chat then calls
`start_solo` to store its first plan and register its Watch.

This flow requires RCC's bound `soloSubmission` evidence and app-bound send
capability. The first receipt expires after ten minutes. The service defaults
to BCT Control. A dedicated instance can configure the trusted app ID and
display name together with `BCT_SOLO_APP_ID` and `BCT_SOLO_APP_NAME`.

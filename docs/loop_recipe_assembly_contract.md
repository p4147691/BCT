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


### Manager-only software verification (opt-in)

For ordinary software implementation and testing, call 'bct_loop_recipe'
with 'action=prepare, solo=true', then 'action=start, solo=true' using
the returned 'entry_context_id' and the same request. The prepared entry token
binds the mode and the exact originating chat turn. Explicit manager/project
overrides are not supported for solo. Existing supervised runs are unchanged.

The Manager remains the only member of the Loop project. Save each completion
condition with a description, its exact unittest selector in 'test_target',
and the full commit SHA in 'source_head'. Run each selector through 'bct_test'
from the clean repository root, and supply the fresh receipts in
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

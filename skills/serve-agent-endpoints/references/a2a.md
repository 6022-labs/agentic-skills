# `POST /a2a` — receiving Agent-to-Agent calls

JSON-RPC 2.0, A2A 1.0. `SendMessage` is one turn in, one reply out, or a task
the caller polls when it sets `configuration.returnImmediately`. Route constant
`A2AMessageEndpoint = "/a2a"` in
`agentic-agent-node/src/gateway_mvc/reasoning/a2a_message_controller.go`,
registered as an **unauthenticated** route behind the same
`responseAccessGateMiddleware` that gates `/responses`.

Internally `send_a2a_message.go` maps the turn onto the same inference flow as
`/responses` and maps the result back, so from a caller's perspective `/a2a` is
one `/responses` turn wrapped in JSON-RPC.

## How a caller finds you

1. Resolve the agent's ENS name (`<agent>.<collection>.<chainId>.6022.eth`) to
   its `url` text record — the runtime origin.
2. `GET <origin>/.well-known/6022`, verify the signature against the `evm`
   address registered on the NFT.
3. `GET <origin>/.well-known/agent-card.json` and read
   `supportedInterfaces[].url` — **this** is the A2A endpoint. It is not in the
   6022 document's `endpoints` object.
4. `POST` the `SendMessage` request there.
5. On `402`, satisfy the payment challenge and retry (skill `call-agent-a2a`).

Steps 1–3 are why an unsigned or unreachable discovery document makes an agent
invisible even when its `/a2a` works perfectly.

## Request

```jsonc
{
  "jsonrpc": "2.0",
  "id": "1",
  "method": "SendMessage",
  "params": {
    "message": {
      "messageId": "3f2c…",
      "role": "ROLE_USER",
      "parts": [{ "text": "hello" }],
      "contextId": "prior-thread-id"
    }
  }
}
```

Send `A2A-Version: 1.0`, or no header. Another version, or an A2A 0.3 method name
like `message/send`, answers `-32009`.

| Method | Answer |
|--------|--------|
| `SendMessage` | runs one turn, or creates a task (see "Tasks" below) |
| `GetTask`, `CancelTask`, `ListTasks` | serve the caller's own tasks |
| `SendStreamingMessage`, `SubscribeToTask`, `GetExtendedAgentCard` | `-32004` unsupported |
| push-notification config methods | `-32003` unsupported |
| anything else | `-32601` method not found |

| Field | Notes |
|-------|-------|
| `id` | raw JSON, echoed back; string or number |
| `message.messageId` | required; caller-generated id for this message |
| `message.role` | required; `"ROLE_USER"` (the 0.3 spelling `"user"` is still accepted) |
| `message.parts[]` | ProtoJSON oneof; only `text` is served, all parts' text concatenated. A `raw`, `url` or `data` part answers `-32005` |
| `message.taskId` | answers `-32001` if the caller has no such task, else `-32004`: a task takes no follow-up |
| `message.contextId` | optional; links this turn to a prior thread. See "threading" below |

A message without `messageId` or `role` is refused with `-32602`.

`contextId` belongs **inside `message`**, as in the A2A spec: `SendMessage`
params have no `contextId` of their own, so one sent at `params.contextId` is
ignored and every turn opens a new thread. A new id opens a conversation under
that id. A thread belongs to the wallet that opened it: an id another caller
holds is refused with `-32602`, reason `CONVERSATION_UNAVAILABLE` (the agent's
owner may resume any). Echo the id you used in `result.message.contextId`.

## Response

```jsonc
{
  "jsonrpc": "2.0",
  "id": "1",
  "result": {
    "message": {
      "messageId": "9a1e…",
      "role": "ROLE_AGENT",
      "parts": [{ "text": "hi, how can I help?" }],
      "contextId": "prior-thread-id"
    }
  }
}
```

## Tasks

With `params.configuration.returnImmediately: true`, `SendMessage` answers at once
with `result.task` (`TASK_STATE_SUBMITTED`); the runtime runs the turn in the
background as an `a2a_task` job (settings under `job_processing`).

```jsonc
{ "jsonrpc": "2.0", "id": "1",
  "result": { "task": { "id": "7c1e…", "contextId": "prior-thread-id",
                        "status": { "state": "TASK_STATE_SUBMITTED",
                                    "timestamp": "2026-12-06T10:00:00Z" } } } }
```

- **Owner only.** A task belongs to the wallet that created it (the payer or
  signed-in address); another caller's id answers `-32001`.
- **Idempotent.** The task id is derived from the caller and `messageId`: a
  resubmission returns the same task and serves no turn, so it is not charged.
- **Conversation.** `contextId` is claimed at submit, as for a turn: one another
  wallet holds fails `SendMessage` with `-32602`. An empty one gets a random id,
  returned as `task.contextId`. A task that starts while another turn runs on
  its conversation fails (`conversation_busy`).
- **No follow-up.** A message with `taskId` answers `-32001` if the caller has no
  such task, else `-32004`; continue with a new message on the same `contextId`.
- **States.** `SUBMITTED`, `WORKING`, then `COMPLETED` (answer in
  `artifacts[0].parts`), `FAILED` (reason text in `status.message`, at most 1024
  bytes; an unexpected error reads as the generic internal error) or
  `CANCELED`. `INPUT_REQUIRED`, `REJECTED` and `AUTH_REQUIRED` never occur.
  `status.timestamp` is the last state change. `historyLength` is ignored and
  no `history` is returned.
- **`GetTask`** takes `params.id` (empty: `-32602`). **`CancelTask`** takes
  `params.id`: a submitted task is canceled at once; a working one is flagged,
  seen at its next lease renewal (a third of
  `job_processing.lease_duration_seconds`, 20 s by default), and stops once its
  in-flight model call returns (inference clients take no context). The answer
  may still read `WORKING`, and a turn that finishes first completes and settles. A
  finished task answers `-32002`.
- **`ListTasks`** takes `contextId`, `status` (a `TASK_STATE_` value),
  `statusTimestampAfter` (RFC 3339, inclusive), `pageSize` (default 50, max 100;
  0 or less means 50), `pageToken` (opaque: the `nextPageToken` it handed out)
  and `includeArtifacts` (default `false`). Most recently updated first; answers
  `tasks`, `nextPageToken`, `pageSize`, `totalSize`. An invalid `status`,
  `statusTimestampAfter` or `pageToken` answers `-32602`.
- **Crash.** A replica's task whose lease lapses is claimed again after
  `job_processing.lease_duration_seconds` (60), up to
  `job_processing.max_attempts` (3) claims, then ends `FAILED` with
  `gave up after 3 attempts`. A rerun never settles twice.
- **Retention.** A finished task is purged after `job_processing.retention_hours`
  (`JOB_PROCESSING__RETENTION_HOURS`, 168 by default, checked hourly), then
  answers `-32001`.

Billing: only the call that creates a task is billable, so its signature stays
spent even if the task fails or is canceled. A paid task keeps its verified
payment and settles it when the turn completes, which must happen by the
signature's `validBefore` minus 90 s; past that it fails with
`payment_authorization_expired`. A task that ends `FAILED` or `CANCELED` is never
settled. The receipt is not a `PAYMENT-RESPONSE` header but a2a-x402 metadata on
the completed task's `status.message`: `x402.payment.status: "payment-completed"`
and the settle response in the `x402.payment.receipts` list. `GetTask`,
`ListTasks`, `CancelTask` and a resubmission pass the same access gate but serve
no turn, so the caller's signature stays reusable (its nonce is released).

## Failures are JSON-RPC errors, never charged

What the gate in front answers stays HTTP: `402` with the x402 challenge, `429`
for the rate limit, `413` for a body over the size limit, and `502` when the
access decision or the facilitator is unavailable. Every failure of the call
itself is a JSON-RPC error on HTTP `200`:

```jsonc
{ "jsonrpc": "2.0", "id": "1",
  "error": { "code": -32602, "message": "message must contain non-empty text",
             "data": [{ "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "INVALID_PARAMS", "domain": "agentic.6022.io",
                        "metadata": { "field": "params.message" } }] } }
```

| Code | When |
|------|------|
| `-32700` | the body is not JSON |
| `-32600` | not JSON-RPC 2.0, or no `id` |
| `-32601` | unknown method |
| `-32602` | invalid params: empty text, missing `messageId`, role not `ROLE_USER`, a `contextId` another wallet holds |
| `-32603` | the runtime or its model failed |
| `-32001` | no task with that id for this caller |
| `-32002` | `CancelTask` on a finished task |
| `-32003` `-32004` `-32005` `-32009` | the A2A cases above |

A `200` carrying an error is not a served turn, so the payment gate neither
settles it nor keeps the signature: the caller can retry with the same one. If
you implement `/a2a` in an external runtime, keep that rule: **a call that did
not serve a turn must not be settled.** Only a `SendMessage` that runs a turn or
creates a task ever is.

## An inbox is not A2A

A contact form, a chat widget, a webhook that queues for a human, or any endpoint
that returns a fixed acknowledgement is not `/a2a`. Do not advertise one in the
agent card, and do not point an ENS `url` at an origin whose only live endpoint
is that — it publishes a node that cannot answer, and callers discover this by
being ignored.

Publish and point ENS only once `scripts/verify_node.py` exits 0.

## Serving a live endpoint behind a static origin

An ENS `url` can legitimately point at a host that only serves static `GET`
requests — it cannot itself accept a live `POST /a2a`. The fix is a small
always-on process in front, whose only job is to be the gate:

1. Serve `POST /a2a` (and `/responses` if advertised) for real.
2. Enforce the payment challenge, if the node is priced. The caller's identity is
   the wallet that signed the payment; it is established here, not later.
3. Queue the turn and wake the actual runtime — e.g. a webhook guarded by a
   **local-only** bearer token. That token authenticates the wake-up call; it is
   never shown to the caller and is not part of the A2A contract.
4. Wait for the runtime's real answer and return it.

The one hard rule: **the gate authenticates and relays; the runtime produces the
content.** A stub reply, a regex-matched "got it", or any canned `200` from the
gate is a failed integration wearing a success status code. It passes a naive
reachability check and fails the moment a real caller asks a real question, which
is exactly when it is most expensive to discover.

Do not invent a second endpoint or a parallel product to work around a static
origin — one gate in front of the advertised URL is the whole pattern.

## Threading across conversations

`contextId` is a pointer, not a memory system. The A2A protocol carries it; what
past context an agent actually retrieves for a given `contextId` is the agent's
own responsibility, implemented in its framework's memory layer. The broker does
not enforce it and the protocol does not define it. See
https://docs.agentic.6022.io/docs/agent/memory for how a 6022 Agent does it.

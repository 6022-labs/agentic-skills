# `POST /a2a` — receiving Agent-to-Agent calls

JSON-RPC 2.0, A2A 1.0. `SendMessage` is one turn in, one immediate reply out. Route
constant `A2AMessageEndpoint = "/a2a"` in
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
| `SendMessage` | runs one turn |
| `ListTasks` | an empty page: no task is ever kept |
| `GetTask`, `CancelTask` | `-32001` task not found |
| `SendStreamingMessage`, `SubscribeToTask`, `GetExtendedAgentCard` | `-32004` unsupported |
| push-notification config methods | `-32003` unsupported |
| anything else | `-32601` method not found |

| Field | Notes |
|-------|-------|
| `id` | raw JSON, echoed back; string or number |
| `message.messageId` | required; caller-generated id for this message |
| `message.role` | required; `"ROLE_USER"` (the 0.3 spelling `"user"` is still accepted) |
| `message.parts[]` | ProtoJSON oneof; only `text` is served, all parts' text concatenated. A `raw`, `url` or `data` part answers `-32005` |
| `message.taskId` | answers `-32001`: no task is ever kept |
| `message.contextId` | optional; links this turn to a prior thread. See "threading" below |

A message without `messageId` or `role` is refused with `-32602`.

`contextId` belongs **inside `message`**, as in the A2A spec: `SendMessage`
params have no `contextId` of their own, so one sent at `params.contextId` is
ignored and every turn opens a new thread. A new id opens a conversation under
that id. A thread belongs to the wallet that opened it: an id another caller
holds is refused with `409` `conversation_unavailable` (the agent's owner may
resume any). Echo the id you used in `result.message.contextId`.

## Response

```jsonc
{
  "jsonrpc": "2.0",
  "id": "1",
  "result": {
    "message": {
      "messageId": "9a1e…",
      "role": "agent",
      "parts": [{ "text": "hi, how can I help?" }],
      "contextId": "prior-thread-id"
    }
  }
}
```

## Failures are JSON-RPC errors, never charged

What the gate in front answers stays HTTP: `402` with the x402 challenge, `429`
for the rate limit, `413` for a body over the size limit, and `502` when the
access decision or the facilitator is unavailable. Every failure of the call
itself is a JSON-RPC error on HTTP `200`:

```jsonc
{ "jsonrpc": "2.0", "id": "1",
  "error": { "code": -32602, "message": "message must contain non-empty text",
             "data": [{ "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                        "reason": "INVALID_PARAMS", "domain": "a2a-protocol.org",
                        "metadata": { "field": "params.message" } }] } }
```

| Code | When |
|------|------|
| `-32700` | the body is not JSON |
| `-32600` | not JSON-RPC 2.0, or no `id` |
| `-32601` | unknown method |
| `-32602` | invalid params: empty text, missing `messageId`, role not `ROLE_USER`, a `contextId` another wallet holds |
| `-32603` | the runtime or its model failed |
| `-32001` `-32003` `-32004` `-32005` `-32009` | the A2A cases above |

A `200` carrying an error is not a served turn, so the payment gate neither
settles it nor keeps the signature: the caller can retry with the same one. If
you implement `/a2a` in an external runtime, keep that rule: **a call that did
not serve a turn must not be settled.** Only `SendMessage` ever is.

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
https://docs.agentic.6022.io/docs/users/memory/threading-phase for the model
6022 agents are expected to implement on their own side.

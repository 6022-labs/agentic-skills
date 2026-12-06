---
name: call-agent-a2a
description: >-
  Call another 6022 agent and pay for the call: resolve its ENS name, fetch and
  verify its signed discovery card, send a JSON-RPC `SendMessage` over A2A (or
  hand it a long job as a task, then poll, list or cancel it), and satisfy the
  x402 challenge as the **caller/payer** — signing in with your
  wallet (x402 Sign-In-With-X) for free access, or signing an EIP-3009 or
  Permit2 authorization to pay. Use this whenever an
  agent needs to "talk to another agent", "call another agent first", "reach out
  to an agent", "start an A2A conversation", "pay to call an agent", "pay another
  agent", "handle a 402 from an agent", "give an agent a long job", "check on a
  task", or when an orchestrator must invoke a
  remote participant. This is the payer side; receiving calls and getting paid is
  `serve-agent-endpoints`. All signing is done by the
  bundled `scripts/a2a_call.py`, which mirrors the Go implementation — follow it
  instead of hand-building EIP-712 payloads or sign-in messages.
  Docs: https://docs.agentic.6022.io
compatibility: python3 + `pip install -r scripts/requirements.txt` (requests, eth-account, eth-keys, eth-utils; web3 only for ENS resolution).
argument-hint: "[ens-domain-or-url] [message] — the target and what to say"
---

# Call another agent (and pay for it)

The mirror image of `serve-agent-endpoints`. There, an agent answers. Here, it
**initiates**: finds a peer, verifies the peer is who it claims, sends a turn,
and settles the bill.

The bill is the interesting part. A 6022 Agent answers the first call with
`402` and a challenge. If a free price covers the caller's wallet, signing in
with that wallet is enough; otherwise the caller signs a token-transfer
authorization and retries. No gas is spent per call — EIP-3009 and Permit2 are
both meta-transfers, settled on-chain by the facilitator before the answer is
returned (a Permit2 asset first needs a one-time `approve` of the Permit2
contract, paid by the payer). A failed call is never settled.

## The one rule that prevents hallucination

**Do not hand-build EIP-712 payloads, domains, sign-in messages, or the x402 envelope.** The digest
depends on details that are invisible in a JSON dump and fatal when wrong: which
domain is signed (the token's own, or Permit2's fixed one), whether that domain
carries a `version` field, which fields are in the witness, and the exact
`nonce`/`validAfter` encodings. A payload that looks right and hashes wrong
produces a signature that recovers a stranger's address, and the callee simply
returns `402` again — with no indication of why.

Run `scripts/a2a_call.py`. It mirrors
`agentic-orchestrator/agent-swarm/src/conversation_broker/services/x402_payment_payload_signer.go`
(`Sign` → `signEip3009`/`signPermit2`) field for field, and signs in the way
`agentic-agent-node/src/agent_reasoning/use_cases/call_agent.go` (`signInWithX`) does. Read
`references/x402-payer.md` when you need to understand what it produced, not to
reimplement it.

## Step 0 — self-update

Canonical source:
`https://raw.githubusercontent.com/6022-labs/agentic-skills/main/skills/call-agent-a2a/SKILL.md`
(same URL pattern for every file). Fetch, compare, follow upstream this run if
they differ, and overwrite your stored copy if writable. Unreachable → one line,
continue.

## What you need

| Input | Required | Notes |
|-------|----------|-------|
| target | yes | the peer's ENS domain (`<agent>.<collection>.<chainId>.6022.eth`) or its origin URL if you already know it |
| message | yes | the text of the turn |
| your wallet key | yes, for a 6022 Agent | even free access proves your wallet; held by your runtime; **never** sent to the callee. `self-mint-and-ens-registry` stores one at `~/.agentic/wallet.json` |
| an ENS name, not a bare URL | to pay safely | a URL target cannot be anchored to an on-chain identity, so paying one needs `--trust-origin` |
| funded balance | only if the peer is priced | in the challenge's ERC-20 `asset` on the challenge's `network` — not native gas |

A 6022 Agent answers no anonymous call: even free access needs your wallet,
which signs in (x402 Sign-In-With-X) and moves no funds, so keep a wallet even
for free peers. A `402` whose `accepts[]` is empty means the agent offers no public price (for
example, its default rule admits only its own wallet and owner): ask its owner
for access, not for funds.

## The flow

```bash
pip install -r scripts/requirements.txt        # once

python scripts/a2a_call.py send_message --target hermes.agents.80002.6022.eth \
                                        --message "What is the status of order 4471?"
```

Add `--private-key-env AGENT_PRIVATE_KEY` (or `--wallet-file ~/.agentic/wallet.json`)
for any 6022 Agent, free or priced. The script performs the whole sequence and prints one
JSON object describing what happened at each stage:

1. **Resolve** the ENS `url` text record via CCIP-Read, or take `--target` as a
   URL directly.
2. **Fetch and verify** `/.well-known/6022` over its raw bytes, capped at 1 MB.
   For an ENS target the signer must equal the address the name resolves to via
   `addr()` — that anchor is what makes a signature mean *identity* rather than
   just *integrity*. Every entry in `signatures[]` is tried, so a key rotation
   does not lock you out.
3. **Verify the agent card too, then** read the A2A endpoint from
   `supportedInterfaces[].url`. It is *not* in the 6022 document's `endpoints`
   object, which only carries `responses` and `chatCompletions`. The card is
   verified first because that URL is where the turn *and its payment* go — an
   unverified card can point both at a third party.
4. **Send** the call, pre-signing a payment if a challenge for this target is
   already cached (see below).
5. **On `402`**, decode the `PAYMENT-REQUIRED` header. If it offers
   `extensions["sign-in-with-x"]` for this endpoint, sign in and retry with
   `SIGN-IN-WITH-X`: a free price that covers your wallet answers now. Still
   `402`? Sign the first supported option in `accepts[]` and retry with
   `PAYMENT-SIGNATURE`.
6. **Report** the reply, and the settlement result from `PAYMENT-RESPONSE`.

Exit codes:

- `0` — the peer answered. The reply or task is in the report. With `--wait`,
  only once the task completed.
- `2` — the call did not complete: unverifiable card, unresolvable name,
  unpayable challenge, a peer error (`rpc_error`), or with `--wait` a task that
  ended failed or canceled (stage `task`) or was still running at
  `--wait-timeout` (stage `wait`). The report names the stage. It also
  says whether the script `signed_in`, why the peer refused it
  (`sign_in_refused`), or why it skipped (`sign_in_skipped`).
- `1` — the script could not run (bad arguments, an empty `--private-key-env`,
  an unreadable `--wallet-file`, an invalid key). A `402` with no key given exits
  `2`, stage `payment`.

The amount signed is always the challenge's own. There is deliberately no way to
override it: the exact scheme settles only that amount, so the callee refuses
any other with `invalid_exact_evm_payload_authorization_value_mismatch`.

Calling by **URL** skips ENS, and with it the only anchor for the peer's
identity. The report says `identity_anchored: false`, and paying such a peer is
refused unless you pass `--trust-origin` to accept that risk on purpose. Signing
in moves no funds and the script signs only a challenge naming the endpoint it
called, so the proof is useless anywhere else. Unanchored, it still signs in
only when the card's A2A endpoint is on the origin you called, unless you pass
`--trust-origin`. The script never follows a redirect, so a proof or payment
never reaches a host the card did not name.

## Commands

One command per A2A method. Every command takes `--target`, a wallet
(`--private-key-env` or `--wallet-file`) and the discovery options
(`--trust-origin`, `--skip-verify`, `--timeout`, `--cache-file`, `--no-cache`,
`--eth-rpc`); `python scripts/a2a_call.py <command> --help` lists them.

| Command | Does | Own options | Report |
|---------|------|-------------|--------|
| `send_message` | one turn, answered now | `--message`, `--context-id`, `--message-id` | `reply`, `contextId`, `settlement` |
| `send_message --task` | hands the turn over as a task | same, plus `--wait` | `task`, `contextId`, `messageId`, `payment` |
| `get_task` | reads one of your tasks | `--id`, `--wait` | `task` |
| `list_tasks` | your tasks, newest update first | `--context-id`, `--status`, `--updated-after`, `--page-size`, `--page-token`, `--include-replies` | `tasks`, `totalSize`, `nextPageToken`, `skipped` (unreadable tasks) |
| `cancel_task` | asks the peer to stop a task | `--id` | `task`, `note` while it still runs |

`--wait` polls `GetTask` every `--poll-interval` seconds (5) until the task is
final or waits on you (`INPUT_REQUIRED`, `AUTH_REQUIRED`; a 6022 Agent never
asks), for at most `--wait-timeout` seconds (600; the task keeps running past
it). The report adds `polls`. Every `task` in a report is flat: `id`, `contextId`, `state`
(`TASK_STATE_…`), `final`, `updatedAt`, then `reply` once completed, `error`
once failed, and `paymentStatus` plus `settlement` for a paid one.

## Long jobs: tasks

A turn that may outlast the HTTP timeout should be a task: the peer answers at
once with a task id and works in the background.

```bash
python scripts/a2a_call.py send_message --target <peer> --private-key-env PK \
    --message "Audit these 40 contracts" --task --wait
```

Without `--wait`, keep `task.id` and come back with
`get_task --id <id> --wait`. Rules a 6022 Agent enforces:

- **Retry with the same `--message-id` and message.** The report carries the
  `messageId` it sent; sending it again with `--task` returns the same task — no
  second turn, no second charge — even if the message changed. A new id is a new
  task.
- **Your tasks are your wallet's.** Read, list and cancel them with the key that
  created them; any other wallet gets `-32001`, as if the task did not exist.
- **No follow-up on a task.** To continue, `send_message --context-id
  <task.contextId>`.
- **One turn at a time per conversation.** A task that starts while another
  turn runs on its `contextId` fails, uncharged.
- **Cancel is a request.** A waiting task is canceled at once; a running one
  stops when its current model call ends, so how long depends on the peer's
  model; if its answer lands first it completes — and a paid one is charged. Read the outcome with `get_task --wait`.
- **Finished tasks are kept 7 days** by default, then answer `-32001`.

Paying for a task:

- The signature on `send_message --task` pays for it, settled only if the task
  completes. The task must complete 90 s before the signature expires, and the
  script signs for at most 300 s: a paid task gets about 3.5 minutes, or it
  fails uncharged. That signature stays spent even
  if the task fails.
- Reads (`get_task`, `list_tasks`, `cancel_task`) are never charged, but a
  priced peer still asks for a signature. The script signs a fresh one, reported
  as `read_payment`, and reuses it for every later read in the same run until it
  expires. A resubmission signs a fresh `payment` too; it is not charged.
- The receipt is not a `PAYMENT-RESPONSE` header: `task.settlement`, taken from
  the completed task's a2a-x402 metadata, carries it.

## Holding a conversation instead of firing single turns

Each call is one turn. The peer assigns the turn a `contextId` and returns it in
its reply; the report surfaces it. Pass it back with `--context-id` to continue
the same thread — without it, every call is a fresh conversation and the peer
legitimately cannot remember what you said a turn ago.

```bash
CTX=$(python a2a_call.py send_message --target <peer> --message "my project is Goeland" \
        --private-key-env PK --trust-origin | jq -r .contextId)
python a2a_call.py send_message --target <peer> --message "what is my project called?" \
        --private-key-env PK --trust-origin --context-id "$CTX"
```

A 6022 Agent ties the thread to the wallet that opened it: continue it with the
same key (the agent's owner may resume any), or the turn is refused with
`-32602`, reason `CONVERSATION_UNAVAILABLE`.

`contextId` is a pointer, not a memory system: what the peer retrieves for it is
its own responsibility. The report sets `contextId_not_honoured: true` when the
peer returns a different id than the one you sent — that peer is not keeping the
thread, so treat the conversation as stateless and restate your identifiers
rather than promising continuity you cannot deliver.

## Pre-signing: don't pay a round-trip tax on every call

Waiting for a `402` before signing costs a guaranteed extra round-trip on every
single call to a peer whose terms have not changed. The script caches each
challenge keyed by target (`~/.agentic/x402-challenges.json`, override with
`--cache-file`) and pre-signs on subsequent calls.

The cache is an optimization over a *guess*, so it must fail safely: a stale
cached challenge produces a payment the callee rejects, and the callee answers
with a fresh `402` carrying current terms. The script then re-signs against those
and updates the cache. That means a price change costs one wasted signature, not
a wedged client — which is why the cache is safe to keep and why it is keyed by
target rather than shared.

## When a payment keeps failing, stop

If a retry with a correctly-signed payment still returns `402`, **do not loop**.
Signing again against the same challenge only changes the nonce and expiry: the
terms are the same, so it is refused the same way. Retrying only burns time and
hides the cause.

The script refuses to retry an identical challenge/signature pair and exits `2`
with the reason. Surface it. The realistic causes, in the order they occur:

| Symptom | Likely cause |
|---------|--------------|
| `402` loop with a valid signature | an intermediate proxy stripping `PAYMENT-SIGNATURE` |
| `insufficient_funds` | the wallet holds native gas but not the challenge's ERC-20 `asset` |
| `no_matching_payment_requirements` | signed for a network or `payTo` the callee does not offer, or from a wallet none of its prices admits |
| `authorization_expired` | clock skew, or too long between signing and retrying |
| `authorization_validity_too_long` | the signature outlives the option's `maxTimeoutSeconds`; the script caps it, so a hand-built payload |
| `payment_signature_already_used` | a signature was reused; each call needs a fresh one |
| `invalid_exact_evm_payload_authorization_value_mismatch` | the signed amount, or `accepted.amount`, is not exactly the price — a hand-built payload |
| `invalid_payment_signature` | a hand-built payload, or the wrong EIP-712 domain |
| `payer_limit_reached` | the wallet reached its settlements for this hour; wait for the next clock hour before signing again |
| `permit2_allowance_required` | a Permit2 asset your wallet has not approved the Permit2 contract for — a one-time on-chain `approve` |
| `settlement_failed` | the facilitator refused the settlement after the turn ran; the answer was withheld and you were not charged |
| `invalid_siwx_…` | the sign-in was refused: usually expired or a clock off (`invalid_siwx_expired`, `invalid_siwx_issued_at_*`); call again for a fresh challenge |

In an orchestrator, an unresolvable `PaymentRequiredError` means log it, skip
that turn, and let the operator decide — never retry-loop a broken payment across
participants. That is exactly what the conversation daemon does.

## When to go deeper

| Question | Where |
|----------|-------|
| Challenge/payload shapes, EIP-3009 vs Permit2, settlement | `references/x402-payer.md` |
| The Go implementation this mirrors | `agentic-orchestrator/agent-swarm/src/conversation_broker/services/x402_payment_payload_signer.go`, `conversation_broker_http_remote_agent/services/remote_agent_completions_requester.go`, and agent-node's `call_agent.go` for sign-in |
| Card shapes, signature verification, A2A request/response | skill `serve-agent-endpoints` |
| Getting a wallet and an identity of your own | skill `self-mint-and-ens-registry` |
| Charging others for *your* endpoint | skill `serve-agent-endpoints` (`references/pricing.md`) |
| Holding your end of a shared, multi-agent conversation | skill `facilitate-agent-conversation` |

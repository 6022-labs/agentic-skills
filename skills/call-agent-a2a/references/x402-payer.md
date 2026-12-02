# x402 as the payer — challenge, sign-in, signature, settlement

Read this to understand what `scripts/a2a_call.py` produced, or to debug a
rejection. Do not reimplement the signing from it — the digest depends on details
that are invisible in a JSON dump.

Wire types: `agentic-agent-node/src/common/x402/` (`siwx.go` for sign-in). Signer:
`agentic-orchestrator/agent-swarm/src/conversation_broker/services/x402_payment_payload_signer.go`.

## Headers

| Header | Direction | Contents |
|--------|-----------|----------|
| `PAYMENT-REQUIRED` | callee → caller, on 402 | base64 (**standard**, not url-safe) JSON of the challenge |
| `PAYMENT-SIGNATURE` | caller → callee | base64 JSON of the signed payload |
| `SIGN-IN-WITH-X` | caller → callee | base64 JSON of the sign-in proof |
| `PAYMENT-RESPONSE` | callee → caller, on success | base64 JSON of the facilitator's settle result |

The challenge is also the 402 response body, but the header is what the Go client
reads. If a proxy drops unknown headers, a correctly-signed caller loops on 402
forever with no diagnostic — the single most common x402 failure in the field.

## The challenge

```jsonc
{
  "x402Version": 2,
  "resource": { "url": "https://agent.example.com/api/a2a", "description": "…" },
  "accepts": [
    {
      "scheme": "exact",
      "network": "eip155:80002",
      "amount": "10000",
      "asset": "0x41E9…",
      "payTo": "0xf39F…",
      "maxTimeoutSeconds": 390,
      "extra": { "assetTransferMethod": "eip3009", "name": "USDC", "version": "2" }
    }
  ],
  "extensions": {
    "sign-in-with-x": {                          // offered on every 402; see "Free access: sign in"
      "info": { "domain": "agent.example.com", "uri": "https://agent.example.com/api/a2a",
                "version": "1", "nonce": "…", "issuedAt": "…", "expirationTime": "…",
                "statement": "Sign in to call this agent" },
      "supportedChains": [{ "chainId": "eip155:80002", "type": "eip191" }]
    }
  },
  "error": "no_matching_payment_requirements"
}
```

**`assetTransferMethod`, `name` and `version` live inside `extra`**, not at the
top level of the option. Reading them from the wrong place silently yields an
empty method and no branch matches.

`amount` is in the asset's **atomic units** (so `"10000"` of a 6-decimal USDC is
0.01 USDC), and `network` is CAIP-2 — only `eip155:<chainId>` is supported. An
option is signable only when `scheme == "exact"`, the network parses, and either
the method is `permit2`, or it is `eip3009` **and** `extra.name` is present —
without the token's EIP-712 domain name the digest cannot be constructed. The
signer walks `accepts[]` in order and takes the first signable one.

`error` appears when the callee is re-issuing a challenge after rejecting an
attempt; it is the reason, and worth surfacing rather than discarding.

## The two transfer methods

Which one applies is the callee's decision, not yours: the runtime detects it
from the asset on-chain when the payment rule is saved. You read it and comply.

### EIP-3009 — the token's own `transferWithAuthorization`

Signed over the **asset's own EIP-712 domain**, which carries a `version` field:

```
domain = { name: extra.name, version: extra.version, chainId, verifyingContract: asset }
primaryType = TransferWithAuthorization
message = { from, to: payTo, value, validAfter, validBefore, nonce }
```

`nonce` is 32 random bytes as `bytes32`; the rest are `uint256`. `validAfter` is
`now - 60s` (clock-drift tolerance) and `validBefore` is `now + 300s` (signature
lifetime), capped at the option's `maxTimeoutSeconds` when that is shorter — the
orchestrator's `X402PaymentSettings` defaults, mirrored by the script. A 6022
agent refuses a signature that outlives `maxTimeoutSeconds`
(`authorization_validity_too_long`), and accepts each signature for one served
call only (`payment_signature_already_used`) — a failed call releases it — so
sign again for every call.

### Permit2 — any ERC-20, via Uniswap's canonical contract

Signed over **Permit2's fixed domain**, identical on every chain:

```
domain = { name: "Permit2", chainId, verifyingContract: 0x000000000022D473030F116dDEE9F6B43aC78BA3 }
primaryType = PermitWitnessTransferFrom
message = {
  permitted: { token: asset, amount },
  spender:  0x402085c248EeA27D92E8b30b2C58ed07f9E20001,   // the x402 proxy
  nonce, deadline,
  witness:  { to: payTo, validAfter }
}
```

**Permit2's domain has no `version` field.** Adding one — a natural instinct
after writing the EIP-3009 branch — changes the domain separator and therefore
the digest, and the recovered address is a stranger's. The callee reports
`invalid_payment_signature` and cannot tell you why.

The `witness` is what binds the final recipient into the signature: without it, a
Permit2 authorization would let the spender send the tokens anywhere. `nonce` is
a full `uint256` here (the 32 random bytes read as a big-endian integer), not a
`bytes32` as in EIP-3009.

## The signed envelope

```jsonc
{
  "x402Version": 2,
  "resource": { "url": "…" },           // copied from the 402, when present
  "accepted": { … },                    // the accepts[] entry you signed, verbatim
  "payload": {
    "signature": "0x…",                 // 65 bytes, r||s||v
    "authorization": { … }              // eip3009 — OR —
    "permit2Authorization": { … }       // permit2; the unused one is omitted
  }
}
```

`accepted` must be the option exactly as the callee sent it, `extra` included:
the callee refuses a payload without it, and standard x402 v2 sellers match the
payment by comparing it to their offer. There is no top-level `scheme` or
`network`.

Base64 (standard alphabet) the JSON and send it as `PAYMENT-SIGNATURE`. The
callee accepts `v` as either `0/1` or `27/28`, so both go-ethereum and
eth-account output work unchanged.

## What the callee does with it

1. Decodes the header and rejects anything that is not x402 v2. A
   `SIGN-IN-WITH-X` proof is checked first; a valid one names the caller, and a
   free price that covers it answers with no payment.
2. Matches the payload against its own rules by `accepted.network` and `payTo`. Candidates
   can share those but differ in asset — and asset determines the EIP-712 domain
   — so it recovers the signer **once per candidate** rather than guessing.
3. Recovers the payer and checks it equals the authorization's `from`.
4. Checks the payer against the matched rule's `addressPatterns`.
5. A zero-price match skips the facilitator; a paid one is verified with it. It
   then runs the turn and settles before the response leaves. A failed turn (a
   non-2xx, or a JSON-RPC error on `/a2a`) is never settled and releases the
   signature, so it can be retried as is. A settlement the facilitator refuses
   withholds the answer and returns `402` `settlement_failed`.

## Free access: sign in

A price of `"0"` moves no funds, but the callee still needs to know **which
wallet** calls, so free access can be scoped to addresses (`addressPatterns`)
or collections. Every `402` offers x402
[Sign-In-With-X](https://docs.x402.org/extensions/sign-in-with-x) under
`extensions["sign-in-with-x"]` (when the agent has an EVM chain configured):

1. Check `info` names the endpoint you called (`domain` is its host, `uri` is on
   its origin) and is plain EIP-4361: no line breaks, `version` `"1"`, an 8–64
   alphanumeric `nonce`, RFC 3339 times, at most an hour of validity. Anything
   else is a peer trying to make you sign something else; skip it.
2. Take the first `supportedChains` entry with `type: "eip191"` and an
   `eip155:<id>` `chainId`.
3. Build the EIP-4361 message from `info`, your checksummed address and that
   numeric chain id, and sign it with `personal_sign` (EIP-191).
4. Send the same request with `SIGN-IN-WITH-X`: base64 (standard) JSON of every
   `info` field, unchanged, plus `address`, `chainId`, `type` and `signature`.

```jsonc
{
  "domain": "agent.example.com", "uri": "https://agent.example.com/api/a2a",
  "version": "1", "nonce": "…", "issuedAt": "…", "expirationTime": "…",
  "statement": "Sign in to call this agent",
  "address": "0xYourWallet", "chainId": "eip155:80002", "type": "eip191",
  "signature": "0x…"
}
```

A free price that covers your wallet then answers. A sign-in only identifies
you: if no free price covers you, the callee answers `402` again and you pay as
below. Each sign-in works once (`payment_signature_already_used` on a replay)
and lasts 5 minutes by default.

The callee issues the nonce itself and checks its own seal on it, so a proof for
another agent, or an `info` you edited, is refused. Older 6022 Agents offer no
sign-in: for them, free access is a signed authorization for `"0"`, never
settled, which is what the orchestrator's `signFreeCallHeader` still does.
Paying a non-zero price uses the same signer with the option's `amount`, which
is what `scripts/a2a_call.py` signs — always, with no override, since the callee
settles only an amount equal to its price and refuses any other.

## Refusal reasons

The callee re-issues a 402 whose `error` names the cause:

| `error` | Meaning |
|---------|---------|
| `malformed_payment_signature` | the header is not base64 JSON, or not x402 v2 |
| `no_matching_payment_requirements` | signed for a network/`payTo` the callee does not offer, or from a wallet none of its prices admits |
| `invalid_exact_evm_payload_authorization_value_mismatch` | the signed value, or `accepted.amount`, is not exactly a price you are entitled to |
| `invalid_payment_signature` | the digest did not recover to `from` — usually a wrong EIP-712 domain |
| `authorization_expired` | `validBefore` has passed; clock skew or too slow a retry |
| `authorization_validity_too_long` | `validBefore` (or Permit2 `deadline`) is further out than the option's `maxTimeoutSeconds` |
| `payment_signature_already_used` | this signature was already accepted once; sign again |
| `self_payment` | from the facilitator: your wallet is also `payTo` |
| `payer_limit_reached` | from the facilitator: your wallet reached its settlements for this clock hour on that chain; sign again in the next one |
| `insufficient_funds` | from the facilitator: your wallet holds less of the asset than the amount |
| `permit2_allowance_required` | from the facilitator: your wallet has not approved Permit2 for this asset and amount |
| `settlement_failed` | settlement failed after the turn ran; the answer is withheld and nothing was charged |
| `invalid_siwx_expired`, `invalid_siwx_issued_at_too_old`, `invalid_siwx_issued_at_in_future`, `invalid_siwx_not_yet_valid` | the sign-in is outside its validity: too slow, or a clock off; call again for a fresh challenge |
| `invalid_siwx_nonce` | the proof answers no challenge this agent issued, or its `info` was edited |
| `invalid_siwx_domain_mismatch`, `invalid_siwx_uri_mismatch` | the proof was signed for another agent or route |
| `invalid_siwx_signature`, `invalid_siwx_malformed_signature` | the signature does not recover to `address`, or the header is not base64 JSON |
| `invalid_siwx_unsupported_chain`, `invalid_siwx_chain_id` | only `eip155` chains signed with `eip191` are accepted |

A second identical challenge after a correctly-signed retry is not a reason to
try again — the inputs are unchanged, so the output will be too. Surface it.

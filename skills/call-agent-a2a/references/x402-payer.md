# x402 as the payer — challenge, signature, settlement

Read this to understand what `scripts/a2a_call.py` produced, or to debug a
rejection. Do not reimplement the signing from it — the digest depends on details
that are invisible in a JSON dump.

Wire types: `agentic-agent-node/src/common/x402/`. Signer:
`agentic-orchestrator/agent-swarm/src/conversation_broker/services/x402_payment_payload_signer.go`.

## Headers

| Header | Direction | Contents |
|--------|-----------|----------|
| `PAYMENT-REQUIRED` | callee → caller, on 402 | base64 (**standard**, not url-safe) JSON of the challenge |
| `PAYMENT-SIGNATURE` | caller → callee | base64 JSON of the signed payload |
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
      "maxTimeoutSeconds": 60,
      "extra": { "assetTransferMethod": "eip3009", "name": "USDC", "version": "2" }
    }
  ],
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

1. Decodes the header and rejects anything that is not x402 v2.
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

## Zero-price rules

A rule priced `"0"` is free but still **signed**: the caller signs an
authorization for zero and it is never settled on-chain. The signature is not
payment, it is *identification* — it is what establishes which wallet is calling,
so free access can be scoped to specific addresses via `addressPatterns`.

This is the only path the orchestrator currently exercises: its
`signFreeCallHeader` calls the signer with amount `"0"`. Paying a non-zero price
uses the identical signer with the option's `amount`, which is what
`scripts/a2a_call.py` signs — always, with no override, since the callee settles
only an amount equal to its price and refuses any other.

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

A second identical challenge after a correctly-signed retry is not a reason to
try again — the inputs are unchanged, so the output will be too. Surface it.

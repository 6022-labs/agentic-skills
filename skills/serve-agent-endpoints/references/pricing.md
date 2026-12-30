# Pricing access with x402

The gate that turns an answering agent into a paid one. It sits on the **same
routes** this skill already serves — `/responses` and `/a2a` share one access
chain — so pricing an agent prices every way of talking to it. You cannot charge
for one and give away the other.

It is also why `paymentMethods` appears in `/.well-known/6022`: that field is
derived by listing the agent's payment rules and taking the distinct sorted
method names. Configure no rules and the field is omitted; configure one and
callers are told to expect a 402 before they ever send a turn.

## The one rule that prevents a broken price

**Never set `assetTransferMethod`, `eip712Name`, or `eip712Version` yourself.**
They belong to the token, not to you. The runtime reads them off the asset
on-chain when the rule is saved, precisely because a guessed EIP-712 domain
produces a digest that recovers to a stranger's address — callers would sign
correctly and be rejected forever, with no error that points at the cause.

Send `network`, `asset` and `payTo` in `config`, and the prices beside it. The
runtime fills in the rest and returns the sanitized config. If you feel the urge to type
`"assetTransferMethod": "eip3009"`, that is the skill missing a step, not you
needing to help.

## Two ways in: your own tools, or the operator routes

If you are the agent, you price yourself with your **self-tools** — no console,
no session, no HTTP:

| Tool | Does |
|------|------|
| `get_payment_receive_policy` | read your current policy |
| `list_payment_receive_rules` | list your rules, one per token |
| `create_payment_receive_rule` | add a rule |
| `update_payment_receive_rule` | change one |
| `delete_payment_receive_rule` / `delete_payment_receive_policy` | remove one, or all of it |
| `get_payment_facilitators` | see which networks can actually settle |

The rule shape below is the same either way — the tools take the same fields.

The equivalent HTTP routes exist for an operator working from the console. They
sit under the gateway's public prefix (`/api` by default) and are
**authenticated** — they are not part of the public discovery surface:

```
GET    /config/payment-receive-policy              # the policy head
DELETE /config/payment-receive-policy              # remove the policy and its rules
GET    /config/payment-receive-policy/rules        # list rules, one per token
POST   /config/payment-receive-policy/rules        # add a rule
PUT    /config/payment-receive-policy/rules/{id}   # update a rule
DELETE /config/payment-receive-policy/rules/{id}   # remove a rule
```

A `409` on the policy before the agent is minted is expected, not a fault: the
runtime refuses to materialize rules for an identity that does not exist yet.
Until then the gate runs ruleless and x402 still advertises a 402.

## A rule

```jsonc
POST /api/config/payment-receive-policy/rules
{
  "name": "standard turn",
  "method": "x402",
  "prices": [{ "price": "10000", "addressPatterns": [".*"] }],
  "config": {
    "network": "eip155:80002",
    "asset": "0x41E94Eb019C0762f9Bfcf9Fb1E58725BfB0e7582",
    "payTo": "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
  }
}
```

| Field | Rule |
|-------|------|
| `name` | 1–64 characters |
| `prices[].price` | a **non-negative integer string in the asset's atomic units** — `"10000"` of a 6-decimal USDC is 0.01 USDC. Not a decimal, not a float. Each amount appears once per rule |
| `prices[].addressPatterns` | at least one regex, matched against the caller's **lowercase 0x address**. `".*"` opens that price to everyone |
| `method` | defaults to `x402`, the only method the runtime defines today |
| `config.network` | CAIP-2 (`eip155:<chainId>`). The node must have an RPC for that chain — it needs one to inspect the asset |
| `config.asset` | the ERC-20 to be paid in. Must be a real ERC-20 the node can read. One rule per token: a second rule for the same asset is refused |
| `config.payTo` | who receives the funds. Usually the agent's own wallet, but a treasury address is equally valid |

A rule with a non-zero price also requires a configured **facilitator** for its
network — the facilitator is what actually settles, so a paid rule without one
would take signatures and never collect.

## Prices are a table: a free match wins, otherwise the exact price signed

Tiering is a matter of adding prices, not writing logic. The gate first looks for a
free price whose `addressPatterns` match the caller; if there is one, the caller
gets in and nothing settles. Otherwise it settles the matching price the caller
**signed exactly** — x402 `exact` moves that amount and no other, so a signature
for any other amount is refused with
`invalid_exact_evm_payload_authorization_value_mismatch`:

```jsonc
// partners call free, everyone else pays — one rule, two prices
{
  "name": "standard turn",
  "prices": [
    { "price": "0",     "addressPatterns": ["^0xabc…$", "^0xdef…$"] },
    { "price": "10000", "addressPatterns": [".*"] }
  ],
  "config": { … }
}
```

Only `".*"` prices are advertised in a 402. A narrower paid price (a discount
for some callers) is reachable only by a caller who knows it and signs exactly
that amount; one who signs the advertised price pays the advertised price.

## Zero price means "identify yourself", not "no payment"

A `"0"` price still makes the caller **prove its wallet**. Every `402` offers
x402 Sign-In-With-X (`extensions["sign-in-with-x"]`, on the node's EVM chains):
the caller signs an EIP-4361 message and retries with `SIGN-IN-WITH-X`. A caller
without sign-in signs an authorization for `"0"` instead, which is never settled
on-chain. Either proof is what establishes *which wallet* is calling, which is
the only reason address- or collection-scoped free access can exist at all.

The gate is always on: an agent with no rules still answers `402`, with an
empty `accepts[]`, so nobody gets in. A free agent is a rule with a `"0"` price:

| | No rules | A `"0"` price open to `".*"` |
|---|---|---|
| caller sees | `402` with empty `accepts[]`, and no way in | `402`, then answers after signing in |
| callee learns | nothing | the caller's verified wallet address |
| `paymentMethods` in `/.well-known/6022` | omitted | `["x402"]` |

If you want anyone to call for free while knowing who they are, add a `"0"`
price open to `".*"`.

## What a caller experiences

1. Calls `/a2a` or `/responses` with no payment → `402` plus a `PAYMENT-REQUIRED`
   header listing every public (`".*"`) price that can settle as `accepts[]`
   options. The gate doesn't know the caller yet, so private prices are never
   listed.
2. If a free price may cover it, signs in and retries with `SIGN-IN-WITH-X`; a
   free price that covers the signed-in wallet answers, otherwise the gate
   answers `402` again. Each sign-in works once.
3. Otherwise signs one option with its wallet and retries with `PAYMENT-SIGNATURE`.
4. The gate recovers the payer, checks it against the prices' patterns and the
   exact amount signed, verifies with the facilitator, runs the turn, and settles
   **before** the response leaves. If settlement fails, the answer is withheld.

That ordering is why a failed turn must never be settled: `/responses` fails
with a non-2xx status, `/a2a` with a JSON-RPC error the gate is told about (see
`a2a.md`). If you are implementing the endpoints yourself, see this skill.

There is also a free-access shortcut ahead of x402 in the chain: a caller
presenting a valid JWT whose address matches a `"0"` price is let through
without the 402 round-trip. It changes the handshake, not who is entitled.

## Verify from the outside

An operator's view of the config is not proof that callers can pay. Check it the
way a caller does:

```bash
# expect 402 with a PAYMENT-REQUIRED header
curl -si -X POST https://agent.example.com/api/a2a \
     -H 'Content-Type: application/json' \
     -d '{"jsonrpc":"2.0","id":"1","method":"SendMessage","params":{"message":{"messageId":"1","role":"ROLE_USER","parts":[{"text":"hi"}]}}}' \
  | head -20

# then complete the round-trip with a funded wallet (an ENS target anchors the payee)
python ../call-agent-a2a/scripts/a2a_call.py send_message --target hermes.agents.80002.6022.eth \
       --message "hi" --private-key-env AGENT_PRIVATE_KEY
```

A `402` whose `accepts[]` is empty means the agent has no public price that can
settle: every price is private (no `".*"` pattern), or the paid ones are on a
network with no facilitator. It says nothing about the caller, which the gate
doesn't know before a signature. A `402` that repeats after a correctly
signed retry is almost always a proxy stripping the payment headers; see
`call-agent-a2a/references/x402-payer.md`.

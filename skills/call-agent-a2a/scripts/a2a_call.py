#!/usr/bin/env python3
"""Call a 6022 agent over A2A, paying its x402 challenge as the caller.

Mirrors the Go implementation field for field:
  agentic-orchestrator/agent-swarm/src/conversation_broker/services/
      x402_payment_payload_signer.go            (Sign / signEip3009 / signPermit2)
  agentic-orchestrator/agent-swarm/src/conversation_broker_http_remote_agent/
      services/remote_agent_completions_requester.go   (requestWithFreeCallRetry)
  agentic-agent-node/src/agent_reasoning/use_cases/call_agent.go   (signInWithX)
  agentic-agent-node/src/common/x402/siwx.go       (Sign-In-With-X wire format)

One command per A2A method; each prints one JSON report. Exit codes:
    0  the peer answered (with --wait: the task completed)
    2  the call did not complete, or a waited task failed or was canceled
       (the report names the stage)
    1  the script could not run (bad arguments, unusable key)

Usage:
    python a2a_call.py send_message --target hermes.agents.80002.6022.eth --message "hello"
    python a2a_call.py send_message --target <peer> --message "long job" --task --wait
    python a2a_call.py get_task     --target <peer> --id <task-id> [--wait]
    python a2a_call.py list_tasks   --target <peer> [--context-id <id>] [--status working]
    python a2a_call.py cancel_task  --target <peer> --id <task-id>
Run `python a2a_call.py <command> --help` for every option.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

try:
    import requests
    from eth_account import Account
    from eth_account.messages import encode_defunct
    from eth_keys import KeyAPI
    from eth_utils import keccak, to_checksum_address
except ImportError:
    sys.stderr.write("missing dependency: pip install -r scripts/requirements.txt\n")
    raise SystemExit(1)

X402_VERSION = 2
SCHEME_EXACT = "exact"

# Uniswap's canonical Permit2, identical on every chain via CREATE2, and the
# x402 proxy authorized to pull the tokens. Restated from common/x402/permit2.go.
PERMIT2_CONTRACT = "0x000000000022D473030F116dDEE9F6B43aC78BA3"
PERMIT2_DOMAIN_NAME = "Permit2"
PERMIT2_SPENDER = "0x402085c248EeA27D92E8b30b2C58ed07f9E20001"

METHOD_EIP3009 = "eip3009"
METHOD_PERMIT2 = "permit2"

PAYMENT_REQUIRED_HEADER = "PAYMENT-REQUIRED"
PAYMENT_SIGNATURE_HEADER = "PAYMENT-SIGNATURE"
PAYMENT_RESPONSE_HEADER = "PAYMENT-RESPONSE"
SIGN_IN_WITH_X_HEADER = "SIGN-IN-WITH-X"
A2A_VERSION_HEADER = "A2A-Version"
A2A_VERSION = "1.0"

# A2A v1.0 task states; a task in a final one never changes again.
TASK_STATE_COMPLETED = "TASK_STATE_COMPLETED"
TASK_STATE_FAILED = "TASK_STATE_FAILED"
TASK_STATE_CANCELED = "TASK_STATE_CANCELED"
FINAL_TASK_STATES = (TASK_STATE_COMPLETED, TASK_STATE_FAILED, TASK_STATE_CANCELED, "TASK_STATE_REJECTED")
# A task in one of these waits on the caller, so polling cannot move it.
INTERRUPTED_TASK_STATES = ("TASK_STATE_INPUT_REQUIRED", "TASK_STATE_AUTH_REQUIRED")
TASK_STATES = ("submitted", "working", "completed", "failed", "canceled")

# a2a-x402 metadata a paid task reports its settlement under.
X402_PAYMENT_STATUS_KEY = "x402.payment.status"
X402_PAYMENT_RECEIPTS_KEY = "x402.payment.receipts"

MAX_DOCUMENT_BYTES = 1024 * 1024
DEFAULT_CACHE = Path.home() / ".agentic" / "x402-challenges.json"

# Sign-In-With-X, restated from common/x402/siwx.go.
SIGN_IN_WITH_X_EXTENSION = "sign-in-with-x"
SIGN_IN_WITH_X_VERSION = "1"
SIGN_IN_WITH_X_TYPE_EIP191 = "eip191"
SIGN_IN_WITH_X_NONCE = re.compile(r"^[A-Za-z0-9]{8,64}$")
SIGN_IN_WITH_X_MAX_LIFETIME_SECONDS = 3600
SIGN_IN_WITH_X_MAX_STATEMENT = 256
SIGN_IN_WITH_X_MAX_RESOURCES = 16

# Mirrors the orchestrator's X402PaymentSettings defaults.
CLOCK_DRIFT_TOLERANCE_SECONDS = 60
SIGNATURE_LIFETIME_SECONDS = 300


def fail(stage, detail, **extra):
    report = {"ok": False, "stage": stage, "error": detail}
    report.update(extra)
    print(json.dumps(report, indent=2))
    return 2


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------

def b64url_decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def b64url_encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def jcs_canonicalize(obj):
    """RFC 8785, valid for the discovery documents (no floats). See the
    serve-agent-endpoints skill for the full signing contract."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def address_from_public_key(pubkey_bytes):
    return to_checksum_address(keccak(pubkey_bytes)[-20:])


def fetch_json(url, timeout):
    try:
        response = requests.get(url, timeout=timeout, stream=True)
    except requests.RequestException as exc:
        return None, f"request failed: {exc}"
    if response.status_code != 200:
        return None, f"HTTP {response.status_code}"
    raw = response.raw.read(MAX_DOCUMENT_BYTES + 1, decode_content=True)
    if len(raw) > MAX_DOCUMENT_BYTES:
        return None, f"document larger than {MAX_DOCUMENT_BYTES} bytes"
    try:
        return json.loads(raw), None
    except json.JSONDecodeError as exc:
        return None, f"not valid JSON: {exc}"


def verify_one_signature(entry, canonical):
    """Verify a single detached ES256K JWS entry. Returns (ok, detail, signer)."""
    protected, signature = entry.get("protected"), entry.get("signature")
    if not protected or not signature:
        return False, "entry missing protected/signature", None

    try:
        header = json.loads(b64url_decode(protected))
    except (ValueError, json.JSONDecodeError) as exc:
        return False, f"protected header unreadable: {exc}", None
    if header.get("alg") != "ES256K":
        return False, f"unexpected alg {header.get('alg')!r}", None

    kid = header.get("kid")
    jwk = header.get("jwk") or {}
    try:
        pubkey_bytes = b64url_decode(jwk["x"]) + b64url_decode(jwk["y"])
    except (KeyError, ValueError) as exc:
        return False, f"jwk unusable: {exc}", kid
    if len(pubkey_bytes) != 64 or address_from_public_key(pubkey_bytes).lower() != (kid or "").lower():
        return False, "jwk does not derive the kid it claims", kid

    signing_input = protected.encode("ascii") + b"." + b64url_encode(canonical).encode("ascii")
    digest = hashlib.sha256(signing_input).digest()
    raw_signature = b64url_decode(signature)
    if len(raw_signature) != 64:
        return False, f"signature is {len(raw_signature)} bytes, expected 64", kid

    keys = KeyAPI()
    for recovery_id in (0, 1):
        try:
            recovered = keys.Signature(raw_signature + bytes([recovery_id])).recover_public_key_from_msg_hash(digest)
        except Exception:  # noqa: BLE001 - a bad recovery id is one of two tries
            continue
        if address_from_public_key(recovered.to_bytes()).lower() == kid.lower():
            return True, f"valid ES256K/JCS signature by {kid}", kid
    return False, f"signature does not recover to kid {kid}", kid


def verify_card_signature(document, expected_address=None):
    """Detached ES256K JWS over the JCS-canonicalized document, signatures excluded.

    Every entry in `signatures[]` is tried: a node may publish several during a
    key rotation, and reading only the first would reject a valid document.

    `expected_address` is the agent's registered `evm` address. Without it this
    only proves the document is internally consistent — anyone can self-sign a
    card claiming any name — which is not enough before sending a payment.
    """
    signatures = document.get("signatures")
    if not signatures or not isinstance(signatures, list):
        return False, "document carries no signatures[]", None

    payload = {k: v for k, v in document.items() if k != "signatures"}
    canonical = jcs_canonicalize(payload)

    failures = []
    for index, entry in enumerate(signatures):
        if not isinstance(entry, dict):
            failures.append(f"[{index}] not an object")
            continue
        ok, detail, signer = verify_one_signature(entry, canonical)
        if not ok:
            failures.append(f"[{index}] {detail}")
            continue
        if expected_address and signer.lower() != expected_address.lower():
            failures.append(f"[{index}] signed by {signer}, not the registered {expected_address}")
            continue
        return True, f"valid ES256K/JCS signature by {signer}", signer

    return False, "; ".join(failures), None


def as_origin(url):
    """Return (origin, error). Only a bare origin is usable.

    The well-known paths are appended to this, so a target carrying a path would
    silently become `https://host/api/a2a/.well-known/6022` and be reported as a
    discovery failure that looks like the peer's fault.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None, f"{url!r} is not an http(s) URL"
    if parsed.path.strip("/") or parsed.query or parsed.fragment:
        return None, (f"target must be an origin with no path, query or fragment — "
                      f"did you mean {parsed.scheme}://{parsed.netloc} ?")
    return f"{parsed.scheme}://{parsed.netloc}", None


def resolve_target(target, eth_rpc, timeout):
    """Return (origin, ens_domain, agent_address, error).

    An ENS target also yields the agent's registered `evm` address via addr(),
    which is the anchor every signature below is checked against. A URL target
    has no anchor: identity cannot be established, only document integrity.
    """
    if target.startswith(("http://", "https://")):
        origin, error = as_origin(target)
        return origin, None, None, error

    try:
        from web3 import Web3
    except ImportError:
        return None, None, None, "web3 is required to resolve an ENS name; pass a URL instead"
    try:
        w3 = Web3(Web3.HTTPProvider(eth_rpc, request_kwargs={"timeout": timeout}))
        url = w3.ens.get_text(target, "url")
        agent_address = w3.ens.address(target)
    except Exception as exc:  # noqa: BLE001 - any resolver failure is one outcome
        return None, None, None, f"ENS resolution failed: {exc}"
    if not url:
        return None, None, None, f"{target} has no url text record"

    origin, error = as_origin(url)
    if error:
        return None, None, None, f"{target} url record is unusable: {error}"
    return origin, target, agent_address, None


def a2a_url_from_card(card):
    """The A2A endpoint lives in the agent card, not in /.well-known/6022 —
    that document's `endpoints` object carries only responses/chatCompletions."""
    for interface in card.get("supportedInterfaces") or []:
        if str(interface.get("protocolBinding", "")).upper() == "JSONRPC":
            if interface.get("url"):
                return interface["url"]
    return None


# --------------------------------------------------------------------------
# x402 signing
# --------------------------------------------------------------------------

def parse_caip2(network):
    """`eip155:80002` -> 80002. Anything else is unsupported, not guessable."""
    if not isinstance(network, str) or not network.startswith("eip155:"):
        return None
    digits = network[len("eip155:"):]
    # int() also takes "+1", "1_0" and non-ASCII digits, which Go's ParseUint refuses.
    if not re.fullmatch(r"[0-9]+", digits):
        return None
    chain_id = int(digits)
    return chain_id if chain_id > 0 else None


def extra_string(option, key):
    """`assetTransferMethod`, `name` and `version` live inside the option's
    `extra` map, not at the top level of the option."""
    value = (option.get("extra") or {}).get(key)
    return value if isinstance(value, str) else ""


def is_supported(option):
    if option.get("scheme") != SCHEME_EXACT:
        return False
    if parse_caip2(option.get("network")) is None:
        return False
    method = extra_string(option, "assetTransferMethod")
    if method == METHOD_EIP3009:
        # Without the token's EIP-712 domain name the digest cannot be built.
        return extra_string(option, "name") != ""
    return method == METHOD_PERMIT2


def signature_lifetime(option):
    """Cap the lifetime at the callee's maxTimeoutSeconds: a 6022 agent refuses a longer one."""
    max_timeout = option.get("maxTimeoutSeconds") or 0
    if isinstance(max_timeout, int) and 0 < max_timeout < SIGNATURE_LIFETIME_SECONDS:
        return max_timeout
    return SIGNATURE_LIFETIME_SECONDS


def sign_eip3009(account, option, chain_id, amount):
    nonce = secrets.token_bytes(32)
    now = int(time.time())
    lifetime = signature_lifetime(option)
    authorization = {
        "from": account.address,
        "to": option["payTo"],
        "value": str(amount),
        "validAfter": str(now - CLOCK_DRIFT_TOLERANCE_SECONDS),
        "validBefore": str(now + lifetime),
        "nonce": "0x" + nonce.hex(),
    }
    # The token's own EIP-712 domain — name and version come from the option's extra.
    domain = {
        "name": extra_string(option, "name"),
        "version": extra_string(option, "version"),
        "chainId": chain_id,
        "verifyingContract": to_checksum_address(option["asset"]),
    }
    types = {
        "TransferWithAuthorization": [
            {"name": "from", "type": "address"},
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "validAfter", "type": "uint256"},
            {"name": "validBefore", "type": "uint256"},
            {"name": "nonce", "type": "bytes32"},
        ],
    }
    message = {
        "from": account.address,
        "to": to_checksum_address(option["payTo"]),
        "value": int(amount),
        "validAfter": now - CLOCK_DRIFT_TOLERANCE_SECONDS,
        "validBefore": now + lifetime,
        "nonce": nonce,
    }
    signed = Account.sign_typed_data(account.key, domain, types, message)
    return {"signature": "0x" + signed.signature.hex().removeprefix("0x"),
            "authorization": authorization}


def sign_permit2(account, option, chain_id, amount):
    nonce = secrets.token_bytes(32)
    nonce_int = int.from_bytes(nonce, "big")
    now = int(time.time())
    lifetime = signature_lifetime(option)
    authorization = {
        "permitted": {"token": option["asset"], "amount": str(amount)},
        "from": account.address,
        "spender": PERMIT2_SPENDER,
        "nonce": str(nonce_int),
        "deadline": str(now + lifetime),
        "witness": {"to": option["payTo"], "validAfter": str(now - CLOCK_DRIFT_TOLERANCE_SECONDS)},
    }
    # Permit2's domain has NO version field — adding one changes the digest.
    domain = {
        "name": PERMIT2_DOMAIN_NAME,
        "chainId": chain_id,
        "verifyingContract": to_checksum_address(PERMIT2_CONTRACT),
    }
    types = {
        "PermitWitnessTransferFrom": [
            {"name": "permitted", "type": "TokenPermissions"},
            {"name": "spender", "type": "address"},
            {"name": "nonce", "type": "uint256"},
            {"name": "deadline", "type": "uint256"},
            {"name": "witness", "type": "Witness"},
        ],
        "TokenPermissions": [
            {"name": "token", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "Witness": [
            {"name": "to", "type": "address"},
            {"name": "validAfter", "type": "uint256"},
        ],
    }
    message = {
        "permitted": {"token": to_checksum_address(option["asset"]), "amount": int(amount)},
        "spender": to_checksum_address(PERMIT2_SPENDER),
        "nonce": nonce_int,
        "deadline": now + lifetime,
        "witness": {"to": to_checksum_address(option["payTo"]),
                    "validAfter": now - CLOCK_DRIFT_TOLERANCE_SECONDS},
    }
    signed = Account.sign_typed_data(account.key, domain, types, message)
    return {"signature": "0x" + signed.signature.hex().removeprefix("0x"),
            "permit2Authorization": authorization}


def sign_challenge(account, challenge):
    """Sign the first supported option in accepts[]. Returns (header, option, error).

    The amount signed is always the challenge's own: the exact scheme settles
    only that amount, so a caller-supplied one would be refused.
    """
    if challenge.get("x402Version") != X402_VERSION:
        return None, None, f"unsupported x402 version {challenge.get('x402Version')}"

    for option in challenge.get("accepts") or []:
        if not is_supported(option):
            continue
        chain_id = parse_caip2(option["network"])
        amount = option.get("amount", "0")
        method = extra_string(option, "assetTransferMethod")
        if method == METHOD_EIP3009:
            evm_payload = sign_eip3009(account, option, chain_id, amount)
        else:
            evm_payload = sign_permit2(account, option, chain_id, amount)

        # accepted echoes the chosen option verbatim: v2 sellers match the payment by it.
        envelope = {
            "x402Version": X402_VERSION,
            "accepted": option,
            "payload": evm_payload,
        }
        if challenge.get("resource"):
            envelope["resource"] = challenge["resource"]
        # Headers carry JSON as standard (not url-safe) base64; see common/x402/encoding.go.
        header = base64.b64encode(json.dumps(envelope).encode()).decode("ascii")
        return header, option, None

    return None, None, "no supported payment option in accepts[]"


def decode_challenge_header(value):
    try:
        decoded = json.loads(base64.b64decode(value))
    except Exception as exc:  # noqa: BLE001 - malformed header is one outcome
        return None, f"PAYMENT-REQUIRED header is not valid base64 JSON: {exc}"
    if not isinstance(decoded, dict):
        return None, "PAYMENT-REQUIRED header is not a JSON object"
    return decoded, None


def payment_terms(challenge):
    """The challenge without its sign-in offer and refusal reason, which change on every 402."""
    return {k: v for k, v in challenge.items() if k not in ("extensions", "error")}


# --------------------------------------------------------------------------
# Sign-In-With-X
# --------------------------------------------------------------------------

SIGN_IN_WITH_X_FIELDS = ("domain", "uri", "version", "nonce", "issuedAt", "expirationTime",
                         "statement", "notBefore", "requestId", "resources")
RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
ABSOLUTE_URI = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:[^\s\x00-\x1f\x7f]+$")


def url_origin(url):
    """scheme://host:port with the default port spelled out, or None when it has credentials or no host."""
    parsed = urlparse(url)
    if parsed.username or parsed.password or not parsed.hostname:
        return None
    scheme = parsed.scheme.lower()
    port = parsed.port or {"http": 80, "https": 443}.get(scheme)
    return f"{scheme}://{parsed.hostname.lower()}:{port}"


def parse_rfc3339(value):
    """A timezone-aware datetime for a strict RFC 3339 string, as Go's time.RFC3339 reads it, else None."""
    if not isinstance(value, str) or not RFC3339.match(value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def sign_in_info_error(info, a2a_url):
    """Why info must not be signed, or None. Refuses anything but plain EIP-4361 for this endpoint."""
    try:
        return _sign_in_info_error(info, a2a_url)
    except (TypeError, ValueError, AttributeError) as exc:
        return f"malformed info ({type(exc).__name__})"


def _sign_in_info_error(info, a2a_url):
    if not isinstance(info, dict):
        return "no info"
    resources = info.get("resources") or []
    if not isinstance(resources, list):
        return "resources is not a list"
    fields = [info.get(k) or "" for k in SIGN_IN_WITH_X_FIELDS if k != "resources"] + resources
    if any(not isinstance(f, str) for f in fields):
        return "a field is not a string"
    if any("\r" in f or "\n" in f for f in fields):
        return "a field holds a line break"
    # A peer may only ask for a sign-in to itself, so no peer can relay another's challenge.
    endpoint_origin = url_origin(a2a_url)
    if endpoint_origin is None:
        return "the called endpoint has credentials or no host"
    if info.get("domain", "").lower() != urlparse(a2a_url).netloc.lower():
        return "domain is not the called endpoint's host"
    if url_origin(info.get("uri", "")) != endpoint_origin:
        return "uri is not on the called endpoint's origin"
    if info.get("version") != SIGN_IN_WITH_X_VERSION:
        return "version is not 1"
    if not SIGN_IN_WITH_X_NONCE.match(info.get("nonce", "")):
        return "nonce is not 8 to 64 alphanumerics"
    # Go caps bytes, not characters.
    if len(info.get("statement", "").encode()) > SIGN_IN_WITH_X_MAX_STATEMENT or len(resources) > SIGN_IN_WITH_X_MAX_RESOURCES:
        return "statement or resources are too long"
    issued_at, expires_at = parse_rfc3339(info.get("issuedAt")), parse_rfc3339(info.get("expirationTime"))
    if issued_at is None or expires_at is None:
        return "issuedAt or expirationTime is missing or not RFC 3339"
    lifetime = (expires_at - issued_at).total_seconds()
    if lifetime <= 0 or lifetime > SIGN_IN_WITH_X_MAX_LIFETIME_SECONDS:
        return "validity is empty or longer than an hour"
    if info.get("notBefore") and parse_rfc3339(info["notBefore"]) is None:
        return "notBefore is not RFC 3339"
    if any(not ABSOLUTE_URI.match(r) for r in resources):
        return "a resource is not an absolute URI"
    return None


def sign_in_message(info, address, chain_id):
    """The EIP-4361 text an eip191 proof signs, line for line with BuildSignInWithXMessage."""
    lines = [f"{info['domain']} wants you to sign in with your Ethereum account:", address, ""]
    if info.get("statement"):
        lines.append(info["statement"])
    lines += ["", f"URI: {info['uri']}", f"Version: {info['version']}", f"Chain ID: {chain_id}",
              f"Nonce: {info['nonce']}", f"Issued At: {info['issuedAt']}"]
    if info.get("expirationTime"):
        lines.append(f"Expiration Time: {info['expirationTime']}")
    if info.get("notBefore"):
        lines.append(f"Not Before: {info['notBefore']}")
    if info.get("requestId"):
        lines.append(f"Request ID: {info['requestId']}")
    if info.get("resources"):
        lines.append("Resources:")
        lines += [f"- {r}" for r in info["resources"]]
    return "\n".join(lines)


def sign_in(account, challenge, a2a_url):
    """Answer the 402's sign-in offer. Returns (header, chain, reason_skipped)."""
    offer = (challenge.get("extensions") or {}).get(SIGN_IN_WITH_X_EXTENSION)
    if not isinstance(offer, dict):
        return None, None, "the peer offers no sign-in"
    info = offer.get("info")
    reason = sign_in_info_error(info, a2a_url)
    if reason:
        return None, None, f"sign-in offer refused: {reason}"
    for chain in offer.get("supportedChains") or []:
        if not isinstance(chain, dict) or chain.get("type") != SIGN_IN_WITH_X_TYPE_EIP191:
            continue
        chain_id = parse_caip2(chain.get("chainId"))
        if chain_id is None:
            continue
        message = sign_in_message(info, account.address, chain_id)
        signed = Account.sign_message(encode_defunct(text=message), account.key)
        # Only the known fields are echoed: the header carries nothing the message did not bind.
        proof = {k: info[k] for k in SIGN_IN_WITH_X_FIELDS if info.get(k)}
        proof.update(address=account.address, chainId=chain["chainId"], type=chain["type"],
                     signature="0x" + signed.signature.hex().removeprefix("0x"))
        header = base64.b64encode(json.dumps(proof).encode()).decode("ascii")
        return header, chain["chainId"], None
    return None, None, "the peer offers no eip155 chain with eip191"


# --------------------------------------------------------------------------
# challenge cache
# --------------------------------------------------------------------------

def load_cache(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def store_cache(path, key, challenge):
    """Best-effort: the cache is an optimization, never a correctness dependency."""
    try:
        cache = load_cache(path)
        cache[key] = challenge
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(cache, indent=2))
    except OSError:
        pass


# --------------------------------------------------------------------------
# A2A answers
# --------------------------------------------------------------------------

def parts_text(parts):
    """The text of a parts list, or None if the shape is unusable.

    A peer can return strings where objects belong; calling .get() on those
    would raise and escape the JSON report this script promises.
    """
    if not isinstance(parts, list):
        return None
    collected = []
    for part in parts:
        if not isinstance(part, dict):
            return None
        text = part.get("text")
        if isinstance(text, str):
            collected.append(text)
    return "".join(collected)


def rpc_error(body):
    """The JSON-RPC error a peer answered with on HTTP 200, as {code, message, reason}, or None."""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return None
    reason = None
    data = error.get("data")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        reason = data[0].get("reason")
    return {"code": error.get("code"), "message": error.get("message"), "reason": reason}


def task_summary(task):
    """A flat, agent-readable view of an A2A Task, or None if the shape is unusable."""
    if not isinstance(task, dict) or not isinstance(task.get("id"), str):
        return None
    status = task.get("status")
    if not isinstance(status, dict) or not isinstance(status.get("state"), str):
        return None
    state = status["state"]
    summary = {
        "id": task["id"],
        "contextId": task.get("contextId"),
        "state": state,
        "final": state in FINAL_TASK_STATES,
        "updatedAt": status.get("timestamp"),
    }
    artifacts = task.get("artifacts")
    if isinstance(artifacts, list) and artifacts:
        # An artifact without parts carries no text; a malformed one makes the reply unreadable.
        texts = [parts_text(a.get("parts") or []) if isinstance(a, dict) else None for a in artifacts]
        if any(t is None for t in texts):
            return None
        summary["reply"] = "".join(texts)
    message = status.get("message")
    if isinstance(message, dict):
        text = parts_text(message.get("parts"))
        if text:
            summary["error" if state == TASK_STATE_FAILED else "statusMessage"] = text
        metadata = message.get("metadata")
        if isinstance(metadata, dict) and X402_PAYMENT_STATUS_KEY in metadata:
            summary["paymentStatus"] = metadata[X402_PAYMENT_STATUS_KEY]
            receipts = metadata.get(X402_PAYMENT_RECEIPTS_KEY)
            if isinstance(receipts, list) and receipts:
                summary["settlement"] = receipts[-1]
    return summary


# --------------------------------------------------------------------------
# the session: discover the peer once, then call it as often as needed
# --------------------------------------------------------------------------

class CallFailed(Exception):
    """Ends the command with exit 2: the report names the stage."""

    def __init__(self, stage, detail, **extra):
        super().__init__(detail)
        self.stage, self.detail, self.extra = stage, detail, extra


class Session:
    """One verified peer. `call` sends any A2A method through the 402 flow."""

    def __init__(self, args, account):
        self.args = args
        self.account = account
        self.report = {"command": args.command, "target": args.target}
        self.origin = self.ens_domain = self.agent_address = self.a2a_url = None
        # A proof that got an unbilled call through: the gate released its nonce, so it serves the next poll.
        self.reusable_proof = None

    def fail(self, stage, detail, **extra):
        return CallFailed(stage, detail, **{**self.report, **extra})

    def discover(self):
        args = self.args
        origin, ens_domain, agent_address, error = resolve_target(args.target, args.eth_rpc, args.timeout)
        if error:
            raise self.fail("resolve", error)
        self.origin, self.ens_domain, self.agent_address = origin, ens_domain, agent_address
        self.report["origin"] = origin
        self.report["identity_anchored"] = agent_address is not None
        if agent_address:
            self.report["agent_address"] = agent_address

        card_6022, error = fetch_json(origin + "/.well-known/6022", args.timeout)
        if error:
            raise self.fail("discovery", f"GET /.well-known/6022: {error}")
        signer = None
        if not args.skip_verify:
            ok, detail, signer = verify_card_signature(card_6022, agent_address)
            self.report["card_signer"] = signer
            if not ok:
                raise self.fail("verify", f"peer's /.well-known/6022 did not verify: {detail}")
            self.report["card_verified"] = detail
        self.report["payment_methods"] = card_6022.get("paymentMethods") or []

        # The card is verified before its URL is read: that URL is where the call and
        # its payment go, so an unverified card can redirect both to a third party.
        agent_card, error = fetch_json(origin + "/.well-known/agent-card.json", args.timeout)
        if error:
            raise self.fail("discovery", f"GET /.well-known/agent-card.json: {error}")
        if not args.skip_verify:
            ok, detail, card_signer = verify_card_signature(agent_card, agent_address)
            if not ok:
                raise self.fail("verify", f"peer's agent card did not verify: {detail}")
            if signer and card_signer and card_signer.lower() != signer.lower():
                raise self.fail("verify",
                                f"agent card is signed by {card_signer} but /.well-known/6022 by {signer}; "
                                "the two documents do not belong to the same identity")
        self.a2a_url = a2a_url_from_card(agent_card)
        if not self.a2a_url:
            raise self.fail("discovery", "agent card advertises no JSONRPC interface")
        self.report["a2a_url"] = self.a2a_url

    def post(self, body, payment_header=None, sign_in_header=None):
        # Without A2A-Version a spec server must read the request as A2A 0.3.
        headers = {"Content-Type": "application/json", A2A_VERSION_HEADER: A2A_VERSION}
        if payment_header:
            headers[PAYMENT_SIGNATURE_HEADER] = payment_header
        if sign_in_header:
            headers[SIGN_IN_WITH_X_HEADER] = sign_in_header
        try:
            # A redirect would carry PAYMENT-SIGNATURE or SIGN-IN-WITH-X to a host the card never named.
            return requests.post(self.a2a_url, json=body, headers=headers,
                                 timeout=self.args.timeout, allow_redirects=False)
        except requests.RequestException as exc:
            raise self.fail("call", f"request failed: {exc}")

    def call(self, method, params, billable):
        """Send one JSON-RPC call, signing in or paying on 402. Returns its `result`.

        `billable` is false for task reads: the peer never settles them, so their
        proof is released and reused for the next call.
        """
        args, account = self.args, self.account
        body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
        cache_key = self.ens_domain or self.origin
        cached = {} if args.no_cache else load_cache(args.cache_file).get(cache_key)

        presigned_header = None
        proof = None if billable else self.reusable_proof
        if proof:
            response = self.post(body, **proof)
        else:
            if cached and account:
                presigned_header, option, sign_error = sign_challenge(account, cached)
                self.report["presigned"] = sign_error is None
                if option:
                    self.note_payment(option, billable)
            proof = {"payment_header": presigned_header} if presigned_header else {}
            response = self.post(body, **proof)

        if response.status_code == 402 and self.reusable_proof and proof is self.reusable_proof:
            # The reused proof expired: start over from the challenge.
            self.reusable_proof = None
            proof = {}
        if response.status_code == 402:
            response, proof = self.answer_challenge(body, response, cached, presigned_header, billable)

        if response.status_code != 200:
            detail = f"peer returned HTTP {response.status_code}"
            extra = {"settled": False}
            if response.status_code == 402:
                refused, _ = decode_challenge_header(response.headers.get(PAYMENT_REQUIRED_HEADER, ""))
                reason = refused.get("error") if isinstance(refused, dict) else None
                if reason:
                    extra["payment_error"] = reason
                    detail += f": {reason}"
            raise self.fail("call", detail, body=response.text[:500], **extra)

        try:
            answer = response.json()
        except ValueError:
            raise self.fail("call", "200 with a body that is not JSON", body=response.text[:500])
        # A JSON-RPC error is never settled, so it is reported before any receipt.
        error = rpc_error(answer)
        if error:
            raise self.fail("call", f"peer answered JSON-RPC error {error['code']}: {error['message']}",
                            rpc_error=error, settled=False)
        if not billable and proof:
            self.reusable_proof = proof
        settlement = response.headers.get(PAYMENT_RESPONSE_HEADER)
        if settlement:
            decoded, _ = decode_challenge_header(settlement)
            self.report["settlement"] = decoded
        result = answer.get("result") if isinstance(answer, dict) else None
        if not isinstance(result, dict):
            raise self.fail("call", "200 with no usable A2A result", body=response.text[:500])
        return result

    def answer_challenge(self, body, response, cached, presigned_header, billable):
        """Sign in, then pay if still refused. Returns (response, proof that was sent)."""
        args, account = self.args, self.account
        if not account:
            raise self.fail("payment", "peer requires a wallet (402) but no wallet key was provided; "
                                       "pass --private-key-env or --wallet-file")
        offer, error = decode_challenge_header(response.headers.get(PAYMENT_REQUIRED_HEADER, ""))
        if error:
            raise self.fail("payment", error)

        proof = {}
        # Signing in moves no funds and binds the endpoint's origin. Unanchored, that endpoint comes
        # from a card an impostor could write, so it must at least be on the origin the caller named.
        if self.agent_address is None and not args.trust_origin and url_origin(self.a2a_url) != url_origin(self.origin):
            sign_in_header, chain = None, None
            skipped = "the unanchored card points the A2A endpoint off the called origin; pass --trust-origin"
        else:
            sign_in_header, chain, skipped = sign_in(account, offer, self.a2a_url)
        if sign_in_header:
            proof = {"sign_in_header": sign_in_header}
            response = self.post(body, **proof)
            if response.status_code == 402:
                refused, _ = decode_challenge_header(response.headers.get(PAYMENT_REQUIRED_HEADER, ""))
                self.report["sign_in_refused"] = (refused or {}).get("error") or "no free price covers this wallet"
            elif response.status_code == 200:
                self.report["signed_in"] = {"address": account.address, "chainId": chain}
                self.report.pop("sign_in_refused", None)
        else:
            self.report["sign_in_skipped"] = skipped
        if response.status_code != 402:
            return response, proof

        # Paying is the point of no return, so it is the one step that insists on
        # a chain anchor: without it the signatures prove only that the documents
        # are self-consistent, which an impostor's are too.
        if self.agent_address is None and not args.trust_origin:
            raise self.fail("payment", "refusing to pay a peer whose identity is not anchored on-chain — "
                                       "call it by its ENS name so addr() can be resolved, or pass "
                                       "--trust-origin to accept the risk deliberately")
        challenge, error = decode_challenge_header(response.headers.get(PAYMENT_REQUIRED_HEADER, ""))
        if error:
            raise self.fail("payment", error)
        # Re-signing the same challenge changes only nonce and expiry, so it is
        # refused the same way; retrying only hides the cause.
        if presigned_header and payment_terms(challenge) == payment_terms(cached):
            raise self.fail("payment", "the pre-signed payment was rejected and the peer returned the same "
                                       "challenge — retrying would fail identically. Check that a proxy is not "
                                       "stripping PAYMENT-SIGNATURE, and that the wallet holds the challenge's asset.",
                            challenge=challenge)
        if not args.no_cache:
            store_cache(args.cache_file, self.ens_domain or self.origin, payment_terms(challenge))

        payment_header, option, error = sign_challenge(account, challenge)
        if error:
            raise self.fail("payment", error, challenge=challenge)
        self.note_payment(option, billable)
        proof = {"payment_header": payment_header}
        return self.post(body, **proof), proof

    def note_payment(self, option, billable):
        # A task read only proves the wallet: the peer releases its signature unsettled.
        self.report["payment" if billable else "read_payment"] = {
            "network": option["network"],
            "asset": option["asset"],
            "payTo": option["payTo"],
            "amount": option.get("amount", "0"),
            "assetTransferMethod": extra_string(option, "assetTransferMethod"),
            "payer": self.account.address,
        }


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def read_task(session, result, expected_id=None):
    summary = task_summary(result)
    if summary is None:
        raise session.fail("call", "200 with an unreadable A2A task", result=result)
    if expected_id and summary["id"] != expected_id:
        raise session.fail("call", f"asked for task {expected_id} but the peer answered task {summary['id']}")
    return summary


def wait_for(session, task):
    """Poll GetTask until the task is final. Exit 0 only for a completed task."""
    args = session.args
    deadline = time.monotonic() + args.wait_timeout
    polls = 0
    while not task["final"] and task["state"] not in INTERRUPTED_TASK_STATES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise session.fail("wait", f"task still {task['state']} after {args.wait_timeout:g}s; "
                                       "poll again with get_task --wait", task=task, polls=polls)
        # The last poll lands on the deadline rather than one interval short of it.
        time.sleep(min(args.poll_interval, remaining))
        task = read_task(session, session.call("GetTask", {"id": task["id"]}, billable=False), task["id"])
        polls += 1
    session.report["polls"] = polls
    if task["state"] != TASK_STATE_COMPLETED:
        raise session.fail("task", f"task ended {task['state']}", task=task)
    return task


def run_send_message(session):
    args = session.args
    turn = {"messageId": args.message_id or str(uuid.uuid4()), "role": "ROLE_USER",
            "parts": [{"text": args.message}]}
    # A2A carries the thread pointer inside the message; params have no contextId.
    if args.context_id:
        turn["contextId"] = args.context_id
    params = {"message": turn}
    if args.task:
        params["configuration"] = {"returnImmediately": True}
    session.report["messageId"] = turn["messageId"]
    result = session.call("SendMessage", params, billable=True)

    if args.task:
        if "task" not in result:
            raise session.fail("call", "asked for a task but the peer answered a message; "
                                       "it may not support returnImmediately", result=result)
        task = read_task(session, result["task"])
        if "payment" in session.report:
            session.report["payment"]["settles"] = ("when the task completes, if this call created it; never if it "
                                                    "fails or is canceled, nor for a resubmission")
        if args.wait:
            task = wait_for(session, task)
        session.report["task"] = task
        returned_context = task.get("contextId")
    else:
        message = result.get("message")
        text = parts_text(message.get("parts")) if isinstance(message, dict) else None
        if text is None:
            raise session.fail("call", "200 with an unreadable A2A message", result=result)
        session.report["reply"] = text
        returned_context = message.get("contextId")

    if isinstance(returned_context, str) and returned_context:
        session.report["contextId"] = returned_context
        # A peer that ignores the id you sent is not keeping the thread.
        if args.context_id and returned_context != args.context_id:
            session.report["contextId_not_honoured"] = True


def run_get_task(session):
    task = read_task(session, session.call("GetTask", {"id": session.args.id}, billable=False), session.args.id)
    if session.args.wait:
        task = wait_for(session, task)
    session.report["task"] = task


def run_cancel_task(session):
    task = read_task(session, session.call("CancelTask", {"id": session.args.id}, billable=False), session.args.id)
    session.report["task"] = task
    if not task["final"]:
        session.report["note"] = "cancel requested; the task may still complete, check it with get_task --wait"


def run_list_tasks(session):
    args = session.args
    params = {}
    if args.context_id:
        params["contextId"] = args.context_id
    if args.status:
        params["status"] = "TASK_STATE_" + args.status.upper()
    if args.updated_after:
        params["statusTimestampAfter"] = args.updated_after
    if args.page_size:
        params["pageSize"] = args.page_size
    if args.page_token:
        params["pageToken"] = args.page_token
    if args.include_replies:
        params["includeArtifacts"] = True
    result = session.call("ListTasks", params, billable=False)
    tasks = result.get("tasks")
    if not isinstance(tasks, list):
        raise session.fail("call", "200 with an unreadable ListTasks result", result=result)
    summaries = [task_summary(t) for t in tasks]
    session.report["tasks"] = [t for t in summaries if t is not None]
    if None in summaries:
        session.report["skipped"] = summaries.count(None)
    session.report["totalSize"] = result.get("totalSize")
    if result.get("nextPageToken"):
        session.report["nextPageToken"] = result["nextPageToken"]


COMMANDS = {
    "send_message": run_send_message,
    "get_task": run_get_task,
    "list_tasks": run_list_tasks,
    "cancel_task": run_cancel_task,
}


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def load_account(args):
    """Returns (account, error). None account is fine until a 402 arrives."""
    key = None
    if args.private_key_env:
        key = os.environ.get(args.private_key_env)
        if not key:
            return None, f"environment variable {args.private_key_env} is empty"
    elif args.wallet_file:
        try:
            data = json.loads(Path(args.wallet_file).expanduser().read_text())
        except (OSError, json.JSONDecodeError) as exc:
            return None, f"could not read wallet file: {exc}"
        key = data.get("private_key") or data.get("privateKey")
        if not key:
            return None, "wallet file has no private_key"
    if not key:
        return None, None
    try:
        return Account.from_key(key), None
    except Exception as exc:  # noqa: BLE001 - malformed key is one outcome
        return None, f"invalid private key: {exc}"


class _Parser(argparse.ArgumentParser):
    """argparse exits 2 on bad arguments, which collides with 'the call did not complete'."""

    def error(self, message):
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: {message}\n")
        raise SystemExit(1)


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return number


def positive_float(value):
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return number


def build_parser():
    common = _Parser(add_help=False)
    common.add_argument("--target", required=True, help="ENS domain or origin URL of the agent to call")
    common.add_argument("--private-key-env", help="Env var holding your wallet's private key")
    common.add_argument("--wallet-file", help="Wallet JSON holding your wallet's private key")
    common.add_argument("--eth-rpc", default="https://ethereum-rpc.publicnode.com",
                        help="Ethereum RPC used for CCIP-Read ENS resolution")
    common.add_argument("--cache-file", default=str(DEFAULT_CACHE), help="Challenge cache path")
    common.add_argument("--no-cache", action="store_true", help="Do not read or write the challenge cache")
    common.add_argument("--skip-verify", action="store_true",
                        help="Do not verify the peer's card signatures (you are then trusting the origin)")
    common.add_argument("--trust-origin", action="store_true",
                        help="Allow paying a peer whose identity could not be anchored on-chain "
                             "(a URL target, or a name with no addr() record)")
    common.add_argument("--timeout", type=positive_float, default=60.0, help="Per-request timeout in seconds")

    waiting = _Parser(add_help=False)
    waiting.add_argument("--wait", action="store_true",
                         help="Poll GetTask until the task is final or waits on you; exit 0 only if it completed")
    waiting.add_argument("--poll-interval", type=positive_float, default=5.0, help="Seconds between polls")
    waiting.add_argument("--wait-timeout", type=positive_float, default=600.0,
                         help="Give up waiting after this many seconds (the task keeps running)")

    parser = _Parser(description="Call a 6022 agent over A2A, signing in or paying x402 as the caller.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command",
                                     parser_class=_Parser)

    send = commands.add_parser("send_message", parents=[common, waiting],
                               help="Send a message; answer now, or as a task with --task")
    send.add_argument("--message", required=True, help="Text to send")
    send.add_argument("--context-id", help="contextId of an earlier reply or task, to continue that conversation")
    send.add_argument("--message-id",
                      help="With --task, resend the same messageId and message to retry safely: "
                           "the same task comes back, no second charge")
    send.add_argument("--task", action="store_true",
                      help="Ask for a task (returnImmediately) instead of waiting for the answer")

    get = commands.add_parser("get_task", parents=[common, waiting], help="Read one of your tasks")
    get.add_argument("--id", required=True, help="Task id")

    listing = commands.add_parser("list_tasks", parents=[common], help="List your tasks, newest update first")
    listing.add_argument("--context-id", help="Only tasks of this conversation")
    listing.add_argument("--status", choices=TASK_STATES, help="Only tasks in this state")
    listing.add_argument("--updated-after", help="Only tasks updated at or after this time, like 2026-12-06T10:00:00Z")
    listing.add_argument("--page-size", type=positive_int, help="Tasks per page: 50 by default, at most 100")
    listing.add_argument("--page-token", help="nextPageToken of the previous page")
    listing.add_argument("--include-replies", action="store_true", help="Include each completed task's reply")

    cancel = commands.add_parser("cancel_task", parents=[common], help="Ask the agent to stop one of your tasks")
    cancel.add_argument("--id", required=True, help="Task id")
    return parser


def main():
    args = build_parser().parse_args()
    if getattr(args, "wait", False) and args.command == "send_message" and not args.task:
        sys.stderr.write("--wait needs --task: a plain message already waits for the answer\n")
        return 1

    account, key_error = load_account(args)
    if key_error:
        sys.stderr.write(key_error + "\n")
        return 1

    session = Session(args, account)
    try:
        session.discover()
        COMMANDS[args.command](session)
    except CallFailed as failed:
        return fail(failed.stage, failed.detail, **failed.extra)
    session.report["ok"] = True
    print(json.dumps(session.report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Operator CLI for a server that has no console yet.

This exists because of an ordering problem: the server boots **closed**, so nothing can be measured
until an operator arms a grant — but the admin console does not exist until Phase 5. The earlier plan
solved that with ``CD_ADMIT_ALL``, which is a bad answer for a public pod. So the CLI talks to the
local API with the break-glass admin token instead:

    kubectl exec deploy/connectiondoctor -- python -m src.cli client-create --label owner-laptop
    kubectl exec deploy/connectiondoctor -- python -m src.cli arm --ttl 900 --modes audio,control,ws
    kubectl exec deploy/connectiondoctor -- python -m src.cli kill --yes

``client-create`` prints the token once, to stdout. That is the only time it exists in plaintext.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


_NO_TOKEN_HELP = """no admin token given.

This is the PLAINTEXT token whose sha256 is stored in CD_BOOTSTRAP_ADMIN_SHA256, not the
hash itself. Supply it as --token '<token>', or via CD_CLI_TOKEN / CD_BOOTSTRAP_TOKEN.

In the pod neither variable is set: the Secret holds only the hash. If the plaintext is lost
and no admin token exists yet, rotate it and restart the pod:

  NEW=$(openssl rand -base64 32 | tr -d '\\n')
  SHA=$(printf '%s' "$NEW" | sha256sum | cut -d' ' -f1)
  kubectl -n connectiondoctor patch secret connectiondoctor-secrets \\
    --type merge -p '{"stringData":{"CD_BOOTSTRAP_ADMIN_SHA256":"'"$SHA"'"}}'
  kubectl -n connectiondoctor rollout restart deploy/connectiondoctor
  echo "NEW TOKEN: $NEW"      # store it now: it is not recoverable"""


def _load_client_env() -> None:
    """Read the local client config from `.env` in the working directory.

    Client keys only -- CD_CLIENT_URL, CD_BOOTSTRAP_TOKEN, CD_DEVICE_TOKEN. The server reads the
    same filename for its own CD_* settings (config/settings.py) and ignores unknown keys, so the
    two do not collide. `load_dotenv` never overrides an exported variable, so the environment and
    --url/--token still win.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - dotenv is a declared dependency
        return
    load_dotenv(".env")


def _base_url(args: argparse.Namespace) -> str:
    if args.url:
        return args.url.rstrip("/")
    remote = os.environ.get("CD_CLIENT_URL")
    if remote:
        return remote.rstrip("/")
    host = os.environ.get("CD_CLI_HOST", "127.0.0.1")
    # 8180, matching the server default: 8080 on the deployment node belongs to Traefik.
    port = os.environ.get("CD_API_PORT", "8180")
    return f"http://{host}:{port}"


def _token(args: argparse.Namespace, *, required: bool = True) -> str | None:
    token = getattr(args, "token", None) or os.environ.get("CD_CLI_TOKEN")
    if not token:
        # The break-glass token is *not* CD_BOOTSTRAP_ADMIN_SHA256 (that is the hash). The plaintext
        # is supplied by the operator, from wherever they stored it.
        env = os.environ.get("CD_BOOTSTRAP_TOKEN")
        if env:
            token = env
    if required and not token:
        raise SystemExit(_NO_TOKEN_HELP)
    return token


def call(
    args: argparse.Namespace,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    auth: bool = True,
) -> tuple[int, Any]:
    url = _base_url(args) + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if auth:
        token = _token(args)
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            raw = response.read().decode("utf-8")
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"error": raw}
        return exc.code, payload
    except urllib.error.URLError as exc:
        raise SystemExit(f"cannot reach the server at {url}: {exc.reason}") from None


def _print(status: int, payload: Any) -> int:
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if 200 <= status < 300 else 1


# --------------------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------------------

def cmd_status(args: argparse.Namespace) -> int:
    status, payload = call(args, "GET", "/api/status", auth=False)
    return _print(status, payload)


def cmd_admission(args: argparse.Namespace) -> int:
    status, payload = call(args, "GET", "/api/admin/status")
    return _print(status, payload)


def cmd_arm(args: argparse.Namespace) -> int:
    body: dict[str, Any] = {
        "ttl_s": args.ttl,
        "max_sessions": args.max_sessions,
        "byte_budget": args.byte_budget,
        "allowed_modes": [m.strip() for m in args.modes.split(",") if m.strip()],
    }
    if args.devices:
        body["allowed_devices"] = [d.strip() for d in args.devices.split(",") if d.strip()]
    if args.allow_soak:
        body["allow_soak"] = True
    status, payload = call(args, "POST", "/api/admin/arm", body)
    return _print(status, payload)


def cmd_disarm(args: argparse.Namespace) -> int:
    status, payload = call(args, "POST", "/api/admin/disarm", {})
    return _print(status, payload)


def cmd_kill(args: argparse.Namespace) -> int:
    if not args.yes:
        raise SystemExit("kill stops all traffic; re-run with --yes to confirm")
    status, payload = call(args, "POST", "/api/admin/kill", {"confirm": "KILL"})
    return _print(status, payload)


def cmd_client_create(args: argparse.Namespace) -> int:
    body = {
        "label": args.label,
        "scope": args.scope,
        "allowed_modes": [m.strip() for m in args.modes.split(",") if m.strip()]
        if args.modes
        else None,
        "byte_budget": args.byte_budget,
    }
    status, payload = call(args, "POST", "/api/admin/clients", body)
    if status in (200, 201) and isinstance(payload, dict) and payload.get("token"):
        print(f"client {args.label!r} created (id {payload['client_id']})", file=sys.stderr)
        print("token (shown once, store it in the device's keyring):", file=sys.stderr)
        print(payload["token"])
        return 0
    return _print(status, payload)


def cmd_client_list(args: argparse.Namespace) -> int:
    status, payload = call(args, "GET", "/api/admin/clients")
    return _print(status, payload)


def cmd_client_rotate(args: argparse.Namespace) -> int:
    status, payload = call(args, "POST", f"/api/admin/clients/{args.client_id}/rotate", {})
    if status == 200 and isinstance(payload, dict) and payload.get("token"):
        print(payload["token"])
        return 0
    return _print(status, payload)


def cmd_client_revoke(args: argparse.Namespace) -> int:
    status, payload = call(args, "POST", f"/api/admin/clients/{args.client_id}/revoke", {})
    return _print(status, payload)


def cmd_requests(args: argparse.Namespace) -> int:
    status, payload = call(args, "GET", "/api/admin/requests")
    return _print(status, payload)


def cmd_approve(args: argparse.Namespace) -> int:
    status, payload = call(
        args, "POST", f"/api/admin/requests/{args.request_id}/approve", {}
    )
    return _print(status, payload)


def cmd_deny(args: argparse.Namespace) -> int:
    status, payload = call(
        args, "POST", f"/api/admin/requests/{args.request_id}/deny",
        {"reason": args.reason} if args.reason else {},
    )
    return _print(status, payload)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.cli",
        description="ConnectionDoctor operator CLI (talks to the local API)",
    )
    parser.add_argument("--url", help="base URL (else CD_CLIENT_URL / CD_CLI_HOST+CD_API_PORT)")
    parser.add_argument("--token", help="admin token (else CD_CLI_TOKEN / CD_BOOTSTRAP_TOKEN)")
    parser.add_argument("--timeout", type=float, default=10.0)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="public /api/status").set_defaults(func=cmd_status)
    sub.add_parser("admission", help="admission state + grant").set_defaults(func=cmd_admission)

    p = sub.add_parser("arm", help="arm a grant")
    p.add_argument("--ttl", type=int, default=900)
    p.add_argument("--max-sessions", type=int, default=1)
    p.add_argument("--byte-budget", type=int, default=50_000_000)
    p.add_argument("--modes", default="audio,control,ws")
    p.add_argument("--devices", default="")
    p.add_argument("--allow-soak", action="store_true")
    p.set_defaults(func=cmd_arm)

    sub.add_parser("disarm", help="drop the grant").set_defaults(func=cmd_disarm)

    p = sub.add_parser("kill", help="stop all traffic")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_kill)

    p = sub.add_parser("client-create", help="create a device or admin token")
    p.add_argument("--label", required=True)
    p.add_argument("--scope", choices=("request", "admin"), default="request")
    p.add_argument("--modes", default="")
    p.add_argument("--byte-budget", type=int)
    p.set_defaults(func=cmd_client_create)

    sub.add_parser("client-list", help="list clients").set_defaults(func=cmd_client_list)

    p = sub.add_parser("client-rotate", help="rotate a client's token")
    p.add_argument("client_id", type=int)
    p.set_defaults(func=cmd_client_rotate)

    p = sub.add_parser("client-revoke", help="revoke a client")
    p.add_argument("client_id", type=int)
    p.set_defaults(func=cmd_client_revoke)

    sub.add_parser("requests", help="list session requests").set_defaults(func=cmd_requests)

    p = sub.add_parser("approve", help="approve a pending request")
    p.add_argument("request_id")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("deny", help="deny a pending request")
    p.add_argument("request_id")
    p.add_argument("--reason")
    p.set_defaults(func=cmd_deny)

    return parser


def main(argv: list[str] | None = None) -> int:
    _load_client_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

"""Offline ledger inspection by default. --tls checks only the fixed Bailian host."""
import argparse
import json
from pathlib import Path
import socket
import ssl
import time

from agent.llm.diagnostics import failure_category


def inspect_ledger(path):
    state = json.loads(path.read_text(encoding="utf8"))
    calls = state["calls"]
    if not isinstance(calls, list) or not all(isinstance(c, dict) for c in calls):
        raise ValueError("bad ledger")
    for key in ("known_tokens", "max_requests", "max_tokens"):
        if type(state[key]) is not int or state[key] < int(key != "known_tokens"):
            raise ValueError("bad totals")
    known = [c.get("tokens") for c in calls if c.get("status") == "known"]
    if any(type(n) is not int or n < 0 for n in known) or sum(known) != state["known_tokens"]:
        raise ValueError("inconsistent usage")
    unresolved = len(calls) - len(known)
    reasons = []
    if unresolved:
        reasons.append("usage_unresolved")
    if state.get("halt_reason"):
        reasons.append("ledger_halt")
    if len(calls) >= state["max_requests"]:
        reasons.append("request_cap")
    if sum(known) >= state["max_tokens"]:
        reasons.append("token_cap")
    return dict(calls=len(calls), unresolved=unresolved, known_tokens=sum(known),
                total_tokens=None if unresolved else sum(known), blocked_by=reasons)


def probe():
    host = "dashscope.aliyuncs.com"
    started = time.monotonic()
    phase = "dns"
    try:
        family, kind, proto, _, address = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)[0]
        phase = "tcp"
        with socket.socket(family, kind, proto) as conn:
            conn.settimeout(7)
            conn.connect(address)
            phase = "tls"
            with ssl.create_default_context().wrap_socket(conn, server_hostname=host) as tls:
                result = dict(verified=True, version=tls.version())
    except OSError as exc:
        result = dict(verified=False, phase=phase, category=failure_category(exc, phase))
    return dict(result, elapsed_ms=round((time.monotonic()-started)*1000))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path)
    parser.add_argument("--tls", action="store_true", help="One direct TLS handshake, no HTTP request")
    args = parser.parse_args()
    if not args.ledger and not args.tls:
        parser.error("provide --ledger or --tls")
    report = {}
    if args.ledger:
        try:
            report["ledger"] = inspect_ledger(args.ledger)
        except (OSError, ValueError, KeyError, TypeError):
            report["ledger"] = dict(blocked_by=["unreadable_or_invalid"])
    if args.tls:
        report["tls"] = probe()
    print(json.dumps(report, indent=2))
    return 2 if (report.get("ledger", {}).get("blocked_by") or
                 report.get("tls", {}).get("verified") is False) else 0


if __name__ == "__main__":
    raise SystemExit(main())

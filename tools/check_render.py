"""Validate the rendered chart before it reaches the cluster.

Written after a `helm upgrade` failed with:

    .spec.template.spec.containers[name="app"].envFrom[1].name: field not declared in schema

The chart had rendered `env` entries as items of `envFrom`. `helm lint` was clean and `helm
template` succeeded — the template was syntactically perfect and semantically wrong, and only the
API server's schema rejected it. Greps were the previous check; greps cannot tell a list item that
belongs in `env` from one that landed in `envFrom`.

So this parses the rendered manifests and asserts the *shapes* the API server will enforce, plus the
project-specific invariants (plan §7) that a plain schema check would happily accept.

    python tools/check_render.py /tmp/rendered.yaml
"""

from __future__ import annotations

import sys
from typing import Any

import yaml

FAILURES: list[str] = []


def check(condition: bool, message: str) -> None:
    if not condition:
        FAILURES.append(message)


def find(docs: list[dict[str, Any]], kind: str) -> dict[str, Any] | None:
    for doc in docs:
        if doc.get("kind") == kind:
            return doc
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: check_render.py <rendered.yaml>", file=sys.stderr)
        return 2

    with open(argv[1], encoding="utf-8") as handle:
        docs = [d for d in yaml.safe_load_all(handle) if d]

    deployment = find(docs, "Deployment")
    if deployment is None:
        print("FAIL: no Deployment in the rendered output", file=sys.stderr)
        return 1

    pod = deployment["spec"]["template"]["spec"]
    containers = pod.get("containers") or []
    check(bool(containers), "Deployment has no containers")
    app = containers[0] if containers else {}

    # -- the failure this file exists for -------------------------------------------------
    for entry in app.get("env", []) or []:
        check(
            set(entry) == {"name", "value"} or "valueFrom" in entry,
            f"env entry {entry.get('name')!r} has fields {sorted(entry)} — "
            "an env item must be {name, value} or {name, valueFrom}",
        )
    for entry in app.get("envFrom", []) or []:
        check(
            set(entry) <= {"secretRef", "configMapRef", "prefix"},
            f"envFrom entry has fields {sorted(entry)} — only secretRef/configMapRef/prefix are "
            "valid there, and an env list merged into envFrom looks exactly like this",
        )

    # -- measurement exposure (plan §7) ---------------------------------------------------
    check(pod.get("hostNetwork") is True, "hostNetwork is not true: UDP v6 would be lost")
    check(
        pod.get("dnsPolicy") == "ClusterFirstWithHostNet",
        "dnsPolicy must be ClusterFirstWithHostNet when hostNetwork is set",
    )
    tcp_ports = [int(p.get("containerPort", 0)) for p in app.get("ports", []) or []
                 if p.get("protocol") != "UDP"]
    check(
        8080 not in tcp_ports,
        "API port 8080 collides with Traefik's own entrypoint on a hostNetwork pod: the scheduler "
        "refuses to place it and the app cannot bind",
    )
    udp_ports = [p for p in app.get("ports", []) or [] if p.get("protocol") == "UDP"]
    check(len(udp_ports) == 1, f"expected exactly one UDP containerPort, found {len(udp_ports)}")
    if udp_ports:
        port = int(udp_ports[0].get("containerPort", 0))
        check(port >= 1024, f"UDP port {port} is privileged: it would couple the measurement to the "
                            "same sysctl Traefik needs")
        check(port != 443, "UDP port must not be 443: that is the web port in the operator's model")

    # -- advisory / policy ---------------------------------------------------------------
    rendered = yaml.safe_dump_all(docs)
    check("CD_ADMIT_ALL" not in rendered, "CD_ADMIT_ALL must never reach a deployed pod")
    check(
        "externalTrafficPolicy: Cluster" not in rendered,
        "Cluster traffic policy SNATs the measured source tuple",
    )
    ucp = (app.get("securityContext") or {}).get("readOnlyRootFilesystem")
    check(ucp is True, "container should run with readOnlyRootFilesystem")
    check(
        int(pod.get("terminationGracePeriodSeconds", 0)) >= 30,
        "terminationGracePeriodSeconds is too short to flush rings and the writer queue",
    )
    check(
        any(m.get("mountPath") == "/tmp" for m in app.get("volumeMounts", []) or []),
        "readOnlyRootFilesystem without a /tmp mount: the app cannot create temp files",
    )

    if FAILURES:
        print(f"FAIL: {len(FAILURES)} rendered-manifest assertion(s) failed:", file=sys.stderr)
        for failure in FAILURES:
            print(f"  - {failure}", file=sys.stderr)
        return 1

    print("render assertions OK (env/envFrom shapes, hostNetwork, UDP port, policy)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

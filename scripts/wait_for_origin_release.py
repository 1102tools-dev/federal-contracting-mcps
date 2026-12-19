"""Wait until a hosted service's Origin serves this release, after its Worker is deployed.

The Origin builds the release when its tag appears and switches to it once the
Worker's /health reports it (deploy/origin/update.sh, every minute); the Worker
keeps using it on the previous release meanwhile (deploy/shared/edge.ts originFirst). This polls the public Worker's /health
until the Origin answers it on --sha, so the release check that follows tests
the Origin's new code. If the Origin does not catch up within --timeout-seconds
it exits 1 with what it last saw, so a stuck Origin fails the release loudly
instead of leaving the Worker and the Origin on different releases.
Services without an "origin" in deploy/services.json pass at once.
"""
import argparse, importlib.util, json, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_hosted_health", ROOT / "scripts/check_hosted_health.py")
_health = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_health)


def describe(status, backend, body):
    origin = body.get("origin") if isinstance(body.get("origin"), dict) else {}
    if backend == "origin":
        return f"the Origin answers on {body.get('release_sha', '?')} ({body.get('origin_release', 'current')})"
    seen = f", Origin last on {origin['release_sha']}" if origin.get("release_sha") else ""
    return f"{backend or 'an unknown backend'} answers (HTTP {status}; {origin.get('reason', 'no reason given')}{seen})"


def wait(slug, sha, timeout_seconds, interval_seconds, services=None):
    services = services or json.loads((ROOT / "deploy/services.json").read_text())
    service = services[slug]
    if not service.get("origin"):
        print(f"{slug}: no Origin; nothing to wait for")
        return True
    url = service["endpoint"].removesuffix("/mcp") + "/health"
    deadline = time.monotonic() + timeout_seconds
    last = None
    while True:
        try:
            status, backend, body = _health.worker_health(url)
            seen = describe(status, backend, body)
            if backend == "origin" and body.get("release_sha") == sha:
                print(f"{slug}: {seen}")
                return True
        except Exception as e:  # noqa: BLE001 - keep waiting through blips
            seen = f"/health unreachable ({type(e).__name__})"
        if seen != last:
            print(f"{slug}: waiting for the Origin on {sha[:7]}: {seen}", flush=True)
            last = seen
        if time.monotonic() + interval_seconds > deadline:
            policy = _health.FALLBACK.get(slug, "container")
            print(f"::error::{slug}: the Origin did not serve {sha} within {timeout_seconds // 60} minutes; last: {seen}. "
                  f"While the Origin runs neither this release nor the previous one, {_health.FALLBACK_TEXT[policy]}. "
                  "On the origin server check `systemctl status mcp-origin-update` and its journal.")
            return False
        time.sleep(interval_seconds)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("slug")
    p.add_argument("--sha", required=True)
    p.add_argument("--timeout-seconds", type=int, default=35 * 60)
    p.add_argument("--interval-seconds", type=int, default=30)
    args = p.parse_args()
    return 0 if wait(args.slug, args.sha, args.timeout_seconds, args.interval_seconds) else 1


if __name__ == "__main__":
    sys.exit(main())

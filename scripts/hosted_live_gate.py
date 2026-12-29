"""Which hosted Workers a commit should deploy, read from the live Workers' /health.

Merges to main deploy the hosted Workers (hosted-fast-deploy.yml), so a
package release tag usually points at a commit the Worker already runs, or at
an older one; deploying it would put the Worker back.

  hosted_live_gate.py gate SLUG SHA [--allow-same]
      Prints same=true|false (the Worker runs SHA now) and deploy=true or
      deploy=false (also to $GITHUB_OUTPUT when set).
      true:  the live release is unknown or unreadable (deploy, as before), an
             ancestor of SHA (SHA is newer), or SHA itself with --allow-same.
      false: SHA is the live release (without --allow-same), older than it, or
             not on its line of history.
  hosted_live_gate.py plan SHA [--before SHA]
      For a push to main: prints slugs=<JSON list> of the fast-lane Workers
      whose inputs (FAST_LANE below) differ between the live release (or, if
      that is unknown, BEFORE) and SHA, and that SHA would move forward.
  hosted_live_gate.py wait SLUG SHA SECONDS
      After a deploy: exit 0 once /health reports SHA, 1 if it does not in time.
"""
import argparse, json, os, re, subprocess, sys, time, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHA = re.compile(r'[0-9a-f]{40}')
# SAM's native Worker is not in deploy/services.json and reports release_sha.
SAM = ('https://sam.1102tools.com/health', 'release_sha')
# Workers the fast lane deploys, and the files each one (and, for the
# Origin-backed ones, the Origin image built from the same commit) is made of.
# usaspending is left out: its Worker runs a Cloudflare Container image built
# per release, which only publish-pypi.yml builds and pushes.
FAST_LANE = {
    'sam-gov': ['deploy/sam-gov', 'deploy/shared'],
    'ecfr': ['deploy/ecfr', 'deploy/shared', 'servers/ecfr-mcp/server.json'],
    'acquisition-gov': ['deploy/acquisition-gov', 'deploy/shared', 'servers/acquisition-gov-mcp/server.json',
                        'servers/acquisition-gov-mcp/src/acquisition_gov_mcp/deviation_overrides.json'],
    'grants-gov': ['deploy/grants-gov', 'deploy/shared'],
}


def health_source(slug):
    if slug == 'sam-gov':
        return SAM
    endpoint = json.loads((ROOT / 'deploy/services.json').read_text())[slug]['endpoint']
    return endpoint.removesuffix('/mcp') + '/health', 'worker_release_sha'


def fetch(url):
    req = urllib.request.Request(url, headers={'User-Agent': '1102tools-release', 'Cache-Control': 'no-cache'})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def git_ok(*args):
    return subprocess.run(['git', '-C', str(ROOT), *args], capture_output=True).returncode == 0


def known(sha):
    return bool(sha) and SHA.fullmatch(sha) is not None and git_ok('cat-file', '-e', f'{sha}^{{commit}}')


def is_ancestor(a, b):
    return git_ok('merge-base', '--is-ancestor', a, b)


def live_release(slug, read=fetch):
    """(sha or None, why)."""
    url, field = health_source(slug)
    try:
        body = read(url)
    except Exception as e:  # noqa: BLE001 - unreadable /health
        return None, f'could not read {url} ({type(e).__name__})'
    live = body.get(field) if isinstance(body, dict) else None
    if not isinstance(live, str) or not SHA.fullmatch(live):
        return None, f'{url} reports no release'
    return live, f'the Worker runs {live}'


def decide(slug, sha, allow_same, read=fetch):
    live, why = live_release(slug, read)
    if live is None:
        return True, why + '; deploying'
    if live == sha:
        return allow_same, why + ('; redeploying' if allow_same else ', this commit; not deploying')
    if not known(live):
        return True, why + ', unknown to this checkout; deploying'
    if is_ancestor(live, sha):
        return True, f'{sha} is newer than the live {live}; deploying'
    if is_ancestor(sha, live):
        return False, f'the Worker runs {live}, newer than {sha}; not deploying over it'
    return False, f'{sha} is not on the line of the live {live}; not deploying over it'


def changed(base, sha, paths):
    out = subprocess.run(['git', '-C', str(ROOT), 'diff', '--name-only', base, sha, '--', *paths],
                         capture_output=True, text=True)
    return out.returncode != 0 or bool(out.stdout.strip())


def plan(sha, before=None, read=fetch):
    slugs = []
    for slug, paths in FAST_LANE.items():
        ok, why = decide(slug, sha, False, read)
        live, _ = live_release(slug, read)
        base = live if known(live) and is_ancestor(live, sha) else before
        if ok and known(base) and not changed(base, sha, paths):
            ok, why = False, f'no Worker input changed since {base}; not deploying'
        print(f'{slug}: {why}', file=sys.stderr)
        if ok:
            slugs.append(slug)
    return slugs


def wait_live(slug, sha, seconds, read=fetch, sleep=time.sleep, clock=time.monotonic):
    url, field = health_source(slug)
    deadline, seen = clock() + seconds, None
    while True:
        try:
            body = read(url)
            seen = body.get(field) if isinstance(body, dict) else None
        except Exception as e:  # noqa: BLE001 - keep trying until the deadline
            seen = f'error {type(e).__name__}'
        if seen == sha:
            print(f'{slug}: {url} reports {sha}', file=sys.stderr)
            return True
        if clock() >= deadline:
            print(f'{slug}: {url} still reports {seen} after {seconds}s, not {sha}', file=sys.stderr)
            return False
        sleep(5)


def output(line):
    print(line)
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            out.write(line + '\n')


def full_sha(value):
    if not SHA.fullmatch(value):
        raise argparse.ArgumentTypeError('expected a full git commit SHA')
    return value


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest='cmd', required=True)
    g = sub.add_parser('gate'); g.add_argument('slug'); g.add_argument('sha', type=full_sha)
    g.add_argument('--allow-same', action='store_true', help='deploy even if the Worker already runs SHA')
    pl = sub.add_parser('plan'); pl.add_argument('sha', type=full_sha)
    pl.add_argument('--before', default='', help='the commit before the push (used when a live release is unknown)')
    w = sub.add_parser('wait'); w.add_argument('slug'); w.add_argument('sha', type=full_sha); w.add_argument('seconds', type=int)
    args = p.parse_args()
    if args.cmd == 'wait':
        raise SystemExit(0 if wait_live(args.slug, args.sha, args.seconds) else 1)
    if args.cmd == 'plan':
        output('slugs=' + json.dumps(plan(args.sha, args.before or None)))
        return
    ok, why = decide(args.slug, args.sha, args.allow_same)
    print(f'{args.slug}: {why}', file=sys.stderr)
    output(f'same={"true" if live_release(args.slug)[0] == args.sha else "false"}')
    output(f'deploy={"true" if ok else "false"}')


if __name__ == '__main__':
    main()

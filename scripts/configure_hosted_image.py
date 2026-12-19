"""Use the exact image built by this release without changing service identities.

Writes deploy/<slug>/wrangler.release.json. Workers that answer /health
themselves or front the Origin also get:
  RELEASE_SHA           the release commit. The Worker uses the Origin when it
                        runs this release or
  PREVIOUS_RELEASE_SHA  the release before it for this service, so the Origin
                        keeps serving while it rebuilds after a release
                        (deploy/shared/edge.ts originFirst). It is the newest
                        other `v*` or `<slug>/v*` tag, the order
                        deploy/origin/update.sh picks the Origin's release by.
  WORKER_SHA            the commit the Worker code is built from (HEAD, with
                        "-dirty" for uncommitted changes); reported on /health,
                        never matched against.
"""
import argparse,json,re,subprocess,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
SHA=re.compile(r'[0-9a-f]{40}')

def git(*args):
    return subprocess.run(['git','-C',str(ROOT),*args],capture_output=True,text=True,check=True).stdout

def previous_release(slug,sha):
    """The newest release tag covering slug whose commit is not sha, in update.sh's order."""
    try:
        out=git('for-each-ref','--sort=-creatordate','--format=%(objectname) %(*objectname)','refs/tags/v*',f'refs/tags/{slug}/')
    except (OSError,subprocess.CalledProcessError):
        return None
    for line in out.splitlines():
        parts=line.split()
        commit=parts[-1] if parts else ''  # an annotated tag's commit, else the tag's own object
        if SHA.fullmatch(commit) and commit!=sha:return commit
    return None

def worker_sha():
    try:
        head=git('rev-parse','HEAD').strip()
        dirty=bool(git('status','--porcelain','--untracked-files=no').strip())
    except (OSError,subprocess.CalledProcessError):
        return None
    return head+('-dirty' if dirty else '') if SHA.fullmatch(head) else None

def main():
    p=argparse.ArgumentParser();p.add_argument('slug');p.add_argument('sha')
    p.add_argument('--previous',help='PREVIOUS_RELEASE_SHA (default: from release tags; "none" omits it)')
    p.add_argument('--worker-sha',help='WORKER_SHA (default: git HEAD)');args=p.parse_args()
    if not SHA.fullmatch(args.sha):raise SystemExit('Expected a full git commit SHA')
    previous=None if args.previous=='none' else args.previous or previous_release(args.slug,args.sha)
    if previous is not None and (not SHA.fullmatch(previous) or previous==args.sha):raise SystemExit(f'Bad previous release {previous!r}')
    if previous is None:print('No previous release tag found: the Worker will use the Origin only on this release',file=sys.stderr)
    built=args.worker_sha or worker_sha()
    config_path=ROOT/'deploy'/args.slug/'wrangler.jsonc';config=json.loads(config_path.read_text())
    account=config['account_id'];image=f"registry.cloudflare.com/{account}/{config['name']}:{args.sha}"
    for entry in [config,*config.get('env',{}).values()]:
        for container in entry.get('containers',[]):
            container['image']=image;container.pop('image_build_context',None)
        # Worker + D1 services answer /health themselves; env blocks don't inherit vars.
        # Origin-fronting Workers use them to skip an Origin on any other release.
        if config.get('d1_databases') or 'ORIGIN_URL' in entry.get('vars',{}):
            env_vars=entry.setdefault('vars',{});env_vars['RELEASE_SHA']=args.sha
            if previous:env_vars['PREVIOUS_RELEASE_SHA']=previous
            if built:env_vars['WORKER_SHA']=built
    output=config_path.with_name('wrangler.release.json');output.write_text(json.dumps(config,indent=2)+'\n')
    print(image)
if __name__=='__main__':main()

"""Use the exact image built by this release without changing service identities.

Writes deploy/<slug>/wrangler.release.json. Workers that answer /health
themselves or front the Origin also get:
  RELEASE_SHA           the release commit. The Worker uses the Origin when it
                        runs this release or
  PREVIOUS_RELEASE_SHA  the release of the Worker this deploy replaces: its
                        /health worker_release_sha (or, when that is this same
                        release, its worker_previous_release_sha). The Origin
                        follows the Worker (deploy/origin/update.sh switches
                        only once /health shows the new release), so until
                        then it runs exactly that release and keeps serving
                        (deploy/shared/edge.ts originFirst). Only when /health
                        cannot be read does it fall back to the newest other
                        `v*` or `<slug>/v*` tag.
  WORKER_SHA            the commit the Worker code is built from (HEAD, with
                        "-dirty" for uncommitted changes); reported on /health,
                        never matched against.
"""
import argparse,json,re,subprocess,sys,urllib.request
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

def newest_release(slug):
    """The commit of the newest release tag covering slug, the one deploy/origin/update.sh runs."""
    try:
        out=git('for-each-ref','--sort=-creatordate','--count=1','--format=%(objectname) %(*objectname)','refs/tags/v*',f'refs/tags/{slug}/')
    except (OSError,subprocess.CalledProcessError):
        return None
    parts=out.split()
    return parts[-1] if parts and SHA.fullmatch(parts[-1]) else None

def fetch_health(url):
    req=urllib.request.Request(url,headers={'User-Agent':'1102tools-release','Cache-Control':'no-cache'})
    with urllib.request.urlopen(req,timeout=20) as r:
        return json.loads(r.read().decode())

def deployed_release(slug,sha,fetch=fetch_health):
    """The release the Worker deployed now runs (its /health), as PREVIOUS_RELEASE_SHA; None if unknown."""
    try:
        endpoint=json.loads((ROOT/'deploy/services.json').read_text())[slug]['endpoint']
    except (OSError,KeyError,ValueError):
        return None
    try:
        body=fetch(endpoint.removesuffix('/mcp')+'/health')
    except Exception as e:  # noqa: BLE001 - an unreadable /health falls back to the tag order
        print(f'Could not read the deployed Worker\'s /health ({type(e).__name__})',file=sys.stderr)
        return None
    if not isinstance(body,dict):return None
    current=body.get('worker_release_sha')
    if isinstance(current,str) and current==sha:current=body.get('worker_previous_release_sha')  # a redeploy
    return current if isinstance(current,str) and SHA.fullmatch(current) and current!=sha else None

def worker_sha():
    try:
        head=git('rev-parse','HEAD').strip()
        dirty=bool(git('status','--porcelain','--untracked-files=no').strip())
    except (OSError,subprocess.CalledProcessError):
        return None
    return head+('-dirty' if dirty else '') if SHA.fullmatch(head) else None

def main():
    p=argparse.ArgumentParser();p.add_argument('slug');p.add_argument('sha')
    p.add_argument('--previous',help='PREVIOUS_RELEASE_SHA (default: the deployed Worker\'s release, else from release tags; "none" omits it)')
    p.add_argument('--allow-superseded',action='store_true',help='deploy even if a newer release tag covers this service')
    p.add_argument('--worker-sha',help='WORKER_SHA (default: git HEAD)');args=p.parse_args()
    if not SHA.fullmatch(args.sha):raise SystemExit('Expected a full git commit SHA')
    newest=newest_release(args.slug)
    if newest and newest!=args.sha and not args.allow_superseded:
        # Releases of one service queue one after another; an older one deployed
        # after a newer one would put the Worker behind the Origin's release.
        raise SystemExit(f'{args.slug}: a newer release tag ({newest}) covers this service; not deploying {args.sha} over it')
    previous=None
    if args.previous=='none':pass
    elif args.previous:previous=args.previous
    else:
        previous=deployed_release(args.slug,args.sha)
        if previous:print(f'PREVIOUS_RELEASE_SHA={previous} (the deployed Worker\'s release)',file=sys.stderr)
        else:
            previous=previous_release(args.slug,args.sha)
            print(f'PREVIOUS_RELEASE_SHA={previous} (from release tags: the deployed Worker\'s release is unknown)',file=sys.stderr)
    if previous is not None and (not SHA.fullmatch(previous) or previous==args.sha):raise SystemExit(f'Bad previous release {previous!r}')
    if previous is None:print('No previous release tag found: the Worker will use the Origin only on this release',file=sys.stderr)
    built=args.worker_sha or worker_sha()
    config_path=ROOT/'deploy'/args.slug/'wrangler.jsonc';config=json.loads(re.sub(r'^\s*//.*$','',config_path.read_text(),flags=re.M))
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

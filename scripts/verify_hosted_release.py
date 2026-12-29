"""Verify deployed commit, package version, tool contract, and an upstream call."""
import argparse,json,subprocess,time,tomllib
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
# The hosted services still running. GSA Per Diem, BLS OEWS, GSA CALC+, Regulations.gov and
# Federal Register are retired (their Workers only say so), so they have no case here.
CASES={'usaspending':('list_toptier_agencies',{}),'ecfr':('get_latest_date',{}),'acquisition-gov':('list_rfo_parts',{'part':10}),'grants-gov':('get_data_status',{})}

def request(url,payload=None,*,timeout_seconds=65):
    # Marks 1102tools' own checks so servers count their cache use apart from real users.
    cmd=['curl','-fsS','--max-time',str(timeout_seconds),'-H','X-1102tools-Monitor: 1',url]
    if payload is not None:cmd+=['-H','Content-Type: application/json','-H','Accept: application/json, text/event-stream','--data-binary',json.dumps(payload)]
    result=subprocess.run(cmd,capture_output=True,text=True)
    if result.returncode:raise RuntimeError('Endpoint unavailable: '+result.stderr[:200])
    return json.loads(result.stdout)

def main():
    p=argparse.ArgumentParser();p.add_argument('slug');p.add_argument('--sha',required=True);p.add_argument('--base');p.add_argument('--no-upstream',action='store_true');p.add_argument('--wait-seconds',type=int,default=600);args=p.parse_args()
    service=json.loads((ROOT/'deploy/services.json').read_text())[args.slug]
    base=args.base or service['endpoint'].removesuffix('/mcp')
    # A hosted-only service has no package to take the version from: the commit alone says what runs.
    version=tomllib.loads((ROOT/'servers'/service['package']/'pyproject.toml').read_text())['project']['version'] if 'package' in service else None
    def rpc(method,params,*,timeout_seconds=65):
        data=request(base+'/mcp',{'jsonrpc':'2.0','id':1,'method':method,'params':params},timeout_seconds=timeout_seconds)
        if data.get('error') or data.get('result',{}).get('isError'):raise RuntimeError('MCP returned an error for '+method)
        return data['result']
    deadline=time.monotonic()+args.wait_seconds
    while True:
        remaining=deadline-time.monotonic()
        if remaining<=0:raise SystemExit('Hosted service did not report expected release commit and package version before the deadline')
        try:
            health=request(base+'/health',timeout_seconds=min(65,remaining))
            if health.get('release_sha')==args.sha:
                remaining=deadline-time.monotonic()
                if remaining<=0:raise SystemExit('Hosted service did not report expected release commit and package version before the deadline')
                init=rpc('initialize',{'protocolVersion':'2025-11-25','capabilities':{},'clientInfo':{'name':'1102tools-release-check','version':'1'}},timeout_seconds=min(65,remaining))
                if version in (None,init['serverInfo']['version']) and time.monotonic()<=deadline:break
        except (ValueError,RuntimeError):pass
        remaining=deadline-time.monotonic()
        if remaining<=0:raise SystemExit('Hosted service did not report expected release commit and package version before the deadline')
        time.sleep(min(10,remaining))
    # Either line is accepted while the origin server moves to the 200-slot release.
    assert health.get("admission") in ({"processing":16,"waiting":200,"total":216,"deadline_seconds":55},
                                       {"processing":16,"waiting":32,"total":48,"deadline_seconds":55}), "Hosted admission configuration differs"
    assert version in (None,init['serverInfo']['version']),'Deployed package version differs'
    assert not init.get('instructions'),'Server instructions changed from the published baseline'
    actual=rpc('tools/list',{})['tools']
    expected=json.loads((ROOT/'deploy'/args.slug/'tools-contract.json').read_text())
    # tools-hosted.json: tools the hosted server serves in place of the local package's (deploy/ecfr/src/contract.ts).
    hosted_file=ROOT/'deploy'/args.slug/'tools-hosted.json'
    if hosted_file.exists():
        hosted={t['name']:t for t in json.loads(hosted_file.read_text())}
        expected=[hosted.get(t['name'],t) for t in expected]
    assert sorted(actual,key=lambda t:t['name'])==sorted(expected,key=lambda t:t['name']),'Published tool definitions differ'
    def tool_once(name, arguments):
        result=rpc('tools/call',{'name':name,'arguments':arguments})
        data=result.get('structuredContent')
        if data is None and result.get('content'):
            try:data=json.loads(result['content'][0]['text'])
            except (ValueError,KeyError):pass
        assert not (isinstance(data,dict) and data.get('error')),'Upstream error in tool result'
        return data
    def tool(name, arguments, check=None):
        # One retry after a pause: a single government-site hiccup during the
        # check should not fail a release that is otherwise healthy.
        for attempt in (1,2):
            try:
                data=tool_once(name,arguments)
                if check:check(data)
                return data
            except (AssertionError,RuntimeError,KeyError,TypeError):
                if attempt==2:raise
                time.sleep(15)
    if not args.no_upstream:
        name,arguments=CASES[args.slug]
        for _ in range(3):
            tool(name,arguments)
        if args.slug == 'acquisition-gov':
            # The lightweight index can pass while real document extraction times out.
            # Keep one actual large HTML and one bounded PDF extraction in the gate.
            part=tool('get_rfo_part',{'part':52,'max_characters':1000})
            assert part['content'] and part['total_characters']>1000000,'Large HTML extraction incomplete'
            listing=tool('list_rfo_agency_deviations',{'agency':'NSF','part':1})
            assert listing['results'],'NSF Part 1 deviation fixture unavailable upstream'
            pdf=tool('get_rfo_agency_deviation',{'source_id':listing['results'][0]['source_id'],'page_start':1,'page_end':2})
            assert pdf['text_extraction_status']=='complete' and pdf['page_numbered_text'],'Real PDF extraction incomplete'
    print(f"Verified {args.slug}: {init['serverInfo']['version']}, commit {args.sha}, {len(actual)} tools")
if __name__=='__main__':main()

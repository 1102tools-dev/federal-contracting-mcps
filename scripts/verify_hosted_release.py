"""Verify deployed commit, package version, tool contract, and an upstream call."""
import argparse,json,subprocess,time,tomllib
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
CASES={'usaspending':('get_award_types_reference',{}),'ecfr':('get_latest_date',{}),'gsa-calc':('keyword_search',{'keyword':'program manager','page_size':1}),'federal-register':('search_documents',{'term':'Federal Acquisition Regulation','per_page':1}),'acquisition-gov':('list_rfo_parts',{'part':10}),'gsa-perdiem':('lookup_zip_perdiem',{'zip_code':'22201'}),'regulations-gov':('search_dockets',{'agency_id':'FAR','page_size':5}),'bls-oews':('get_wage_data',{'occ_code':'151252'})}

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
    version=tomllib.loads((ROOT/'servers'/service['package']/'pyproject.toml').read_text())['project']['version']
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
                if init['serverInfo']['version']==version and time.monotonic()<=deadline:break
        except (ValueError,RuntimeError):pass
        remaining=deadline-time.monotonic()
        if remaining<=0:raise SystemExit('Hosted service did not report expected release commit and package version before the deadline')
        time.sleep(min(10,remaining))
    # Either line is accepted while the origin server moves to the 200-slot release.
    assert health.get("admission") in ({"processing":16,"waiting":200,"total":216,"deadline_seconds":55},
                                       {"processing":16,"waiting":32,"total":48,"deadline_seconds":55}), "Hosted admission configuration differs"
    assert init['serverInfo']['version']==version,'Deployed package version differs'
    assert not init.get('instructions'),'Server instructions changed from the published baseline'
    actual=rpc('tools/list',{})['tools']
    expected=json.loads((ROOT/'deploy'/args.slug/'tools-contract.json').read_text())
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
    # Operator-keyed services must run on the publisher key, never a DEMO_KEY
    # fallback. This check is local to the server, so it also runs pre-deploy.
    key_mode={'gsa-perdiem':('get_data_status','live_lookup_access'),'regulations-gov':('get_access_status','status')}
    if args.slug in key_mode:
        name,field=key_mode[args.slug]
        mode=tool(name,{}).get(field)
        assert mode=='hosted_publisher_key','Hosted service is not using the publisher key: '+str(mode)
    if args.slug == 'bls-oews':
        # Keyless: every answer comes from the bundled OEWS release. Local to
        # the server, so it also runs pre-deploy.
        status=tool('get_data_status',{})
        assert status.get('status')=='bundled' and status.get('api_key_required') is False,'BLS service is not answering from bundled data'
        wages=tool('get_wage_data',{'occ_code':'151252'})
        assert wages['source']['kind']=='bundled_bls_oews_files','BLS result did not come from the bundled release'
        assert wages['wages']['Annual Mean Wage']['numeric'],'Bundled BLS lookup returned no wage'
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
        if args.slug == 'gsa-perdiem':
            # Most city lookups resolve from bundled Census and county data; a
            # city whose counties sit in different rate areas still asks GSA,
            # so exercise one to prove the hosted publisher key works.
            def resolved(d):
                assert d.get('status')=='resolved','Hosted city lookup did not resolve'
            local=tool('lookup_city_perdiem',{'city':'Arlington','state':'VA'},resolved)
            def via_gsa(d):
                assert d['source']['kind']=='gsa_per_diem_api','Hosted GSA city lookup did not reach the GSA API'
            city=tool('lookup_city_perdiem',{'city':'Fort Worth','state':'TX'},via_gsa)
            assert 'DEMO_KEY' not in json.dumps(city),'Hosted result mentions DEMO_KEY'
        if args.slug == 'regulations-gov':
            docs=tool('search_documents',{'agency_id':'FAR','page_size':5})
            assert docs.get('data') and 'aggregations' not in docs.get('meta',{}),'Search results are not compacted'
            assert 'access_note' not in docs and 'DEMO_KEY' not in json.dumps(docs),'Hosted result mentions DEMO_KEY'
    print(f"Verified {args.slug}: {version}, commit {args.sha}, {len(actual)} tools")
if __name__=='__main__':main()

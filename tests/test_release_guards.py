"""Release regression cases: silent PyPI skips and unsafe deployment ordering."""
import hashlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
import zipfile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("guard", ROOT / "scripts/check_published_version.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def wheel(*, code=b"answer = 42\n", requirement="httpx>=0.27", python=">=3.11", entry="demo:main", prose="README", version="1.0.0", extra_file=False, generator="builder 1"):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        prefix = f"demo-{version}.dist-info/"
        archive.writestr("demo/__init__.py", code)
        if extra_file:
            archive.writestr("demo/data.json", '{"new": true}')
        archive.writestr(prefix + "METADATA", f"Metadata-Version: 2.4\nName: demo\nVersion: {version}\nRequires-Python: {python}\nRequires-Dist: {requirement}\n\n{prose}")
        archive.writestr(prefix + "WHEEL", f"Wheel-Version: 1.0\nGenerator: {generator}\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(prefix + "entry_points.txt", f"[console_scripts]\ndemo = {entry}\n")
        archive.writestr(prefix + "RECORD", "irrelevant generated record")
    return result.getvalue()


def published_fetcher(data, filename, *, yanked=False, digest=None):
    def fetch(url, **kwargs):
        if url.endswith("/json"):
            return json.dumps({"urls": [{"filename": filename, "packagetype": "bdist_wheel", "yanked": yanked, "url": "https://files.pythonhosted.org/demo.whl", "digests": {"sha256": digest or hashlib.sha256(data).hexdigest()}}]}).encode()
        return data
    return fetch


def local_wheel(tmp_path, **kwargs):
    version = kwargs.get("version", "1.0.0")
    path = tmp_path / f"demo-{version}-py3-none-any.whl"
    path.write_bytes(wheel(**kwargs))
    return path


def test_unchanged_rebuild_can_be_skipped(tmp_path):
    path = local_wheel(tmp_path, prose="new README", generator="new builder", requirement="httpx >= 0.27")
    assert guard.check_wheel(path, "demo", "1.0.0", fetcher=published_fetcher(wheel(), path.name)) == "published version matches"


@pytest.mark.parametrize("change", [
    {"code": b"answer = 43\n"},
    {"requirement": "httpx>=0.28"},
    {"python": ">=3.12"},
    {"entry": "demo:new_main"},
    {"extra_file": True},
])
def test_changed_existing_version_is_rejected(tmp_path, change):
    path = local_wheel(tmp_path, **change)
    with pytest.raises(guard.GuardError, match="increase its version"):
        guard.check_wheel(path, "demo", "1.0.0", fetcher=published_fetcher(wheel(), path.name))


def test_new_version_is_accepted_but_cannot_be_reported_as_published(tmp_path):
    path = local_wheel(tmp_path, version="1.0.1", code=b"changed")
    def fetch(url, **kwargs):
        return json.dumps({"info": {"version": "1.0.0"}}).encode() if url.endswith("/demo/json") else None
    assert guard.check_wheel(path, "demo", "1.0.1", fetcher=fetch) == "new version"
    with pytest.raises(guard.GuardError, match="not published"):
        guard.check_wheel(path, "demo", "1.0.1", fetcher=fetch, require_published=True)


def test_older_unpublished_version_is_rejected(tmp_path):
    path = local_wheel(tmp_path)
    def fetch(url, **kwargs):
        return json.dumps({"info": {"version": "1.0.1"}}).encode() if url.endswith("/demo/json") else None
    with pytest.raises(guard.GuardError, match="above the latest"):
        guard.check_wheel(path, "demo", "1.0.0", fetcher=fetch)


@pytest.mark.parametrize("options,match", [
    ({"yanked": True}, "non-yanked"),
    ({"digest": "0" * 64}, "SHA-256"),
    ({"filename": "other.whl"}, "matching"),
])
def test_invalid_published_artifact_fails_closed(tmp_path, options, match):
    path = local_wheel(tmp_path)
    options = {"filename": path.name, **options}
    with pytest.raises(guard.GuardError, match=match):
        guard.check_wheel(path, "demo", "1.0.0", fetcher=published_fetcher(wheel(), **options))


@pytest.mark.parametrize("error", [URLError("offline"), HTTPError("https://pypi.org", 503, "down", {}, None)])
def test_pypi_unavailable_is_not_treated_as_new_version(error):
    with patch.object(guard, "urlopen", side_effect=error), patch.object(guard.time, "sleep"):
        with pytest.raises(guard.GuardError, match="refusing to release"):
            guard.fetch("https://pypi.org/pypi/demo/1.0.0/json", missing_ok=True)


def test_404_is_distinct_from_auth_failure():
    for status in (404, 403):
        with patch.object(guard, "urlopen", side_effect=HTTPError("https://pypi.org", status, "error", {}, None)):
            if status == 404:
                assert guard.fetch("https://pypi.org", missing_ok=True) is None
            else:
                with pytest.raises(guard.GuardError):
                    guard.fetch("https://pypi.org", missing_ok=True)


def test_wheel_identity_must_match_project(tmp_path):
    path = local_wheel(tmp_path)
    with pytest.raises(guard.GuardError, match="identity"):
        guard.check_wheel(path, "other-package", "1.0.0")


def test_hosted_servers_send_no_instructions():
    # verify_hosted_release.py rejects initialize instructions in hosted-build,
    # after tagging. Catch them here from source, without importing servers.
    import ast
    services = json.loads((ROOT / "deploy/services.json").read_text())
    offenders = []
    for slug, service in services.items():
        path = ROOT / "servers" / service["package"] / "src" / service["module"] / "server.py"
        calls = [node for node in ast.walk(ast.parse(path.read_text()))
                 if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "MCPServer"]
        assert calls, f"{slug}: no MCPServer(...) call found in {path.relative_to(ROOT)}"
        if any(keyword.arg == "instructions" for call in calls for keyword in call.keywords):
            offenders.append(slug)
    assert not offenders, f"Hosted servers set instructions: {offenders}. Put guidance in tool results instead."


def test_release_dependency_gates_and_postpublication_verification():
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish-pypi.yml").read_text())
    jobs = workflow["jobs"]
    # Explicit conditions must retain fail-closed ordering when hosted jobs skip.
    for name in ("publish", "publish-registry", "release"):
        assert "!cancelled()" in jobs[name]["if"]
        assert "always()" not in jobs[name]["if"]
    assert "deploy-hosted" in jobs["publish"]["needs"]
    assert "test-and-build" in jobs["deploy-hosted"]["needs"]
    assert "publish" not in jobs["deploy-hosted"]["needs"]
    assert set(jobs["publish-registry"]["needs"]) == {"plan", "publish"}
    # Every matrix job takes its scope from the plan job, never a hard-coded list.
    for name in ("test-and-build", "publish", "hosted-build", "deploy-hosted"):
        assert "plan" in jobs[name]["needs"]
        matrix = jobs[name]["strategy"]["matrix"]
        assert "needs.plan.outputs" in str(matrix)
    steps = jobs["test-and-build"]["steps"]
    guard_step = next(i for i, step in enumerate(steps) if "check_published_version.py" in step.get("run", ""))
    upload_step = next(i for i, step in enumerate(steps) if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert guard_step < upload_step
    assert not steps[guard_step].get("continue-on-error", False)
    assert "if" not in steps[guard_step]
    steps = jobs["publish"]["steps"]
    upload_step = next(i for i, step in enumerate(steps) if step.get("uses", "").startswith("pypa/gh-action-pypi-publish@"))
    assert any("--require-published" in step.get("run", "") for step in steps[upload_step + 1:])


def _release_plan():
    spec = importlib.util.spec_from_file_location('release_plan', ROOT / 'scripts/release_plan.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_release_plan_all_covers_every_package_and_service():
    plan = _release_plan().plan('all')
    hosted = json.loads(plan['hosted'])
    packages = json.loads(plan['packages'])
    assert set(hosted) == set(json.loads((ROOT / 'deploy/services.json').read_text()))
    assert {p['dir'] for p in packages} == {p.name for p in (ROOT / 'servers').iterdir() if (p / 'pyproject.toml').exists()}
    for p in packages:
        name = tomllib_name(ROOT / 'servers' / p['dir'] / 'pyproject.toml')
        assert p['pkg'] == name
    assert 'all hosted services' in plan['release_body']


def tomllib_name(path):
    import tomllib
    return tomllib.loads(path.read_text())['project']['name']


def test_release_plan_scopes_single_service():
    plan = _release_plan().plan('gsa-perdiem')
    assert json.loads(plan['hosted']) == ['gsa-perdiem']
    assert json.loads(plan['packages']) == [{'dir': 'gsa-perdiem-mcp', 'pkg': 'gsa-perdiem-mcp'}]
    assert plan['manifests'] == 'servers/gsa-perdiem-mcp/server.json'
    assert 'all' not in plan['release_body'].split()


def test_release_plan_rejects_unknown_service():
    with pytest.raises(SystemExit):
        _release_plan().plan('gsa-perdiem,not-a-service')


def test_release_plan_scoped_tag_limits_push_release():
    import tomllib
    rp = _release_plan()
    version = tomllib.loads((ROOT / 'servers/gsa-perdiem-mcp/pyproject.toml').read_text())['project']['version']
    assert json.loads(rp.plan('all', f'refs/tags/gsa-perdiem/v{version}')['hosted']) == ['gsa-perdiem']
    assert rp.plan('all', 'refs/tags/v1.0.33')['scope'] == 'all'
    with pytest.raises(SystemExit):
        rp.plan('all', 'refs/tags/not-a-service/v1.0.0')
    with pytest.raises(SystemExit):
        rp.plan('ecfr', f'refs/tags/gsa-perdiem/v{version}')


def test_release_plan_rejects_scoped_tag_with_wrong_version():
    with pytest.raises(SystemExit, match='pyproject.toml'):
        _release_plan().plan('all', 'refs/tags/gsa-perdiem/v0.0.1')


@pytest.mark.parametrize('ref', ['refs/tags/v9nonsense', 'refs/tags/v1.0', 'refs/tags/v01.0.1',
                                 'refs/tags/v1.0.33-rc1', 'refs/heads/main', 'refs/pull/7/merge'])
def test_release_plan_rejects_refs_that_are_not_release_tags(ref):
    with pytest.raises(SystemExit, match='not a release tag'):
        _release_plan().plan('all', ref)
    with pytest.raises(SystemExit, match='not a release tag'):
        _release_plan().plan('gsa-perdiem', ref)


def test_cloudflare_guard_matches_release_plan_tag_shapes():
    import re
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish-pypi.yml").read_text())
    run = next(s["run"] for s in workflow["jobs"]["cloudflare-access"]["steps"] if "GITHUB_REF" in s.get("run", ""))
    pattern = re.search(r'=~ (\S+) \]\]', run).group(1)
    for ref in ('refs/tags/v1.0.33', 'refs/tags/gsa-perdiem/v1.1.1'):
        assert re.fullmatch(pattern, ref), ref
    for ref in ('refs/tags/v9nonsense', 'refs/tags/v1.0', 'refs/heads/main', 'refs/tags/gsa-perdiem/v1.1.1/x'):
        assert not re.fullmatch(pattern, ref), ref


def test_release_workflow_accepts_scoped_tags():
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish-pypi.yml").read_text())
    trigger = workflow.get("on") or workflow.get(True)
    assert trigger["push"]["tags"] == ["v*", "*/v*", "!sam-gov-hosted/v*"]
    assert "startsWith(github.ref, 'refs/tags/')" in workflow["jobs"]["release"]["if"]
    assert workflow["concurrency"] == {"group": "mcp-production-release", "cancel-in-progress": False}


def test_post_upload_visibility_delay_preserves_payload_verification(tmp_path, monkeypatch):
    path=local_wheel(tmp_path);clock=[0];calls=[]
    matching=published_fetcher(wheel(),path.name)
    def fetch(url,**kw):
        calls.append(url)
        if url.endswith('/json') and clock[0]<10:return None
        return matching(url,**kw)
    monkeypatch.setattr(guard.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(guard.time,'sleep',lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    assert guard.check_wheel(path,'demo','1.0.0',require_published=True,fetcher=fetch,publication_wait_seconds=20)=='published version matches'
    assert clock[0]==10 and len(calls)==4


def test_post_upload_visibility_wait_is_bounded(tmp_path, monkeypatch):
    path=local_wheel(tmp_path);clock=[0]
    monkeypatch.setattr(guard.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(guard.time,'sleep',lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    with pytest.raises(guard.GuardError,match='not published'):
        guard.check_wheel(path,'demo','1.0.0',require_published=True,fetcher=lambda *a,**kw:None,publication_wait_seconds=12)
    assert clock[0]==12


def test_visibility_wait_never_retries_a_code_mismatch(tmp_path, monkeypatch):
    path=local_wheel(tmp_path,code=b'changed')
    def sleep(_):raise AssertionError('must not wait after a mismatch')
    monkeypatch.setattr(guard.time,'sleep',sleep)
    with pytest.raises(guard.GuardError,match='increase its version'):
        guard.check_wheel(path,'demo','1.0.0',require_published=True,fetcher=published_fetcher(wheel(),path.name),publication_wait_seconds=90)


@pytest.mark.parametrize("command,valid", [
    ("args: ['ecfr-mcp']", True),
    ("args: ['ecfr-mcp==1.0.10']", True),
    ("args: ['ecfr-mcp==1.0.1']", False),
    ("args: ['ecfr-mcp==1.0.10', 'ecfr-mcp==1.0.1']", False),
    ("command: 'python', args: ['-m', 'ecfr_mcp']", True),
    ("args: ['other-ecfr-mcp==1.0.1']", True),
])
def test_smithery_checks_explicit_pins_without_rejecting_latest_or_source(command, valid):
    spec = importlib.util.spec_from_file_location("versions", ROOT / "scripts/validate_versions.py")
    versions = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(versions)
    assert versions.smithery_pins_match(command, "ecfr-mcp", "1.0.10") is valid

@pytest.mark.parametrize('failure', [None, 'html_timeout', 'pdf_metadata_only'])
def test_acquisition_release_gate_requires_real_html_and_pdf(monkeypatch, failure):
    spec = importlib.util.spec_from_file_location('hosted_verify', ROOT / 'scripts/verify_hosted_release.py')
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    calls = []
    def request(url, payload=None, *, timeout_seconds=65):
        if payload is None:
            return {'release_sha': 'a' * 40,
                    'admission': {'processing': 16, 'waiting': 200, 'total': 216, 'deadline_seconds': 55}}
        method = payload['method']
        if method == 'initialize':
            import tomllib
            version = tomllib.loads((ROOT / 'servers/acquisition-gov-mcp/pyproject.toml').read_text())['project']['version']
            return {'result': {'serverInfo': {'version': version}}}
        if method == 'tools/list':
            return {'result': {'tools': json.loads((ROOT / 'deploy/acquisition-gov/tools-contract.json').read_text())}}
        name = payload['params']['name']; calls.append(name)
        if name == 'get_rfo_part':
            if failure == 'html_timeout':
                return {'result': {'isError': True}}
            data = {'content': 'Part 52', 'total_characters': 1905514}
        elif name == 'list_rfo_agency_deviations':
            data = {'results': [{'source_id': 'test-official-nsf-document'}]}
        elif name == 'get_rfo_agency_deviation':
            data = {'text_extraction_status': 'error' if failure == 'pdf_metadata_only' else 'complete', 'page_numbered_text': 'actual PDF text'}
        else:
            data = {'count': 1}
        return {'result': {'structuredContent': data}}
    monkeypatch.setattr(verifier, 'request', request)
    monkeypatch.setattr('sys.argv', ['verify', 'acquisition-gov', '--sha', 'a' * 40])
    if failure:
        with pytest.raises((AssertionError, RuntimeError)):
            verifier.main()
    else:
        verifier.main()
        assert calls == ['list_rfo_parts'] * 3 + ['get_rfo_part', 'list_rfo_agency_deviations', 'get_rfo_agency_deviation']


@pytest.mark.parametrize('failure', [None, 'instructions', 'city_unresolved', 'demo_key'])
def test_perdiem_release_gate_requires_keyless_contract_and_live_city(monkeypatch, failure):
    spec = importlib.util.spec_from_file_location('hosted_verify', ROOT / 'scripts/verify_hosted_release.py')
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    calls = []
    def request(url, payload=None, *, timeout_seconds=65):
        if payload is None:
            return {'release_sha': 'a' * 40,
                    'admission': {'processing': 16, 'waiting': 200, 'total': 216, 'deadline_seconds': 55}}
        method = payload['method']
        if method == 'initialize':
            import tomllib
            version = tomllib.loads((ROOT / 'servers/gsa-perdiem-mcp/pyproject.toml').read_text())['project']['version']
            result = {'serverInfo': {'version': version}}
            if failure == 'instructions':
                result['instructions'] = 'Call get_access_status first.'
            return {'result': result}
        if method == 'tools/list':
            return {'result': {'tools': json.loads((ROOT / 'deploy/gsa-perdiem/tools-contract.json').read_text())}}
        name = payload['params']['name']; calls.append(name)
        if name == 'get_data_status':
            data = {'live_lookup_access': 'hosted_key_missing' if failure == 'key_missing' else 'hosted_publisher_key'}
        elif name == 'lookup_city_perdiem':
            data = {'status': 'unresolved' if failure == 'city_unresolved' else 'resolved',
                    'source': {'kind': 'gsa_per_diem_api'}}
            if failure == 'demo_key':
                data['access_note'] = 'using DEMO_KEY'
        else:
            data = {'status': 'resolved', 'source': {'kind': 'bundled_gsa_files'}}
        return {'result': {'structuredContent': data}}
    monkeypatch.setattr(verifier, 'request', request)
    monkeypatch.setattr('sys.argv', ['verify', 'gsa-perdiem', '--sha', 'a' * 40])
    if failure:
        with pytest.raises((AssertionError, RuntimeError)):
            verifier.main()
    else:
        verifier.main()
        assert calls == ['get_data_status'] + ['lookup_zip_perdiem'] * 3 + ['lookup_city_perdiem'] * 2


def test_perdiem_release_gate_rejects_missing_publisher_key(monkeypatch):
    test_perdiem_release_gate_requires_keyless_contract_and_live_city(monkeypatch, 'key_missing')


@pytest.mark.parametrize('failure', [None, 'key_missing', 'uncompacted', 'demo_key', 'pre_deploy'])
def test_regulations_release_gate_requires_publisher_key_and_compact_results(monkeypatch, failure):
    spec = importlib.util.spec_from_file_location('hosted_verify', ROOT / 'scripts/verify_hosted_release.py')
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    calls = []
    def request(url, payload=None, *, timeout_seconds=65):
        if payload is None:
            return {'release_sha': 'a' * 40,
                    'admission': {'processing': 16, 'waiting': 200, 'total': 216, 'deadline_seconds': 55}}
        method = payload['method']
        if method == 'initialize':
            import tomllib
            version = tomllib.loads((ROOT / 'servers/regulations-gov-mcp/pyproject.toml').read_text())['project']['version']
            return {'result': {'serverInfo': {'version': version}}}
        if method == 'tools/list':
            return {'result': {'tools': json.loads((ROOT / 'deploy/regulations-gov/tools-contract.json').read_text())}}
        name = payload['params']['name']; calls.append(name)
        if name == 'get_access_status':
            data = {'status': 'hosted_key_missing' if failure == 'key_missing' else 'hosted_publisher_key'}
        else:
            data = {'data': [{'id': 'FAR-2026-0001-0001'}], 'meta': {'totalElements': 1}}
            if failure == 'uncompacted':
                data['meta']['aggregations'] = {'agencyId': []}
            if failure == 'demo_key':
                data['access_note'] = 'Regulations.gov data is using the shared api.data.gov DEMO_KEY'
        return {'result': {'structuredContent': data}}
    monkeypatch.setattr(verifier, 'request', request)
    argv = ['verify', 'regulations-gov', '--sha', 'a' * 40]
    if failure == 'pre_deploy':
        argv += ['--base', 'http://localhost:8080', '--no-upstream']
    monkeypatch.setattr('sys.argv', argv)
    if failure in ('key_missing', 'uncompacted', 'demo_key'):
        with pytest.raises((AssertionError, RuntimeError)):
            verifier.main()
    else:
        verifier.main()
        expected = ['get_access_status'] if failure == 'pre_deploy' else (
            ['get_access_status'] + ['search_dockets'] * 3 + ['search_documents'])
        assert calls == expected


def _health_check():
    spec = importlib.util.spec_from_file_location('check_hosted_health', ROOT / 'scripts/check_hosted_health.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_perdiem_monitor_city_does_not_repeat_within_the_response_cache():
    hc = _health_check()
    runs_per_cache_ttl = 86400 // 1800  # scheduled every 30 minutes
    assert len(set(hc.PERDIEM_CITIES)) == len(hc.PERDIEM_CITIES) > runs_per_cache_ttl
    for start in (1, 500, 4242):
        cities = [hc.perdiem_city(run_number=n) for n in range(start, start + runs_per_cache_ttl + 1)]
        assert len(set(cities)) == len(cities)
    slots = [hc.perdiem_city(run_number='', now=1800 * n) for n in range(runs_per_cache_ttl + 1)]
    assert len(set(slots)) == len(slots)


def _mcp_stub(city_result):
    def request(url, payload=None, *, timeout_seconds=65):
        if url.endswith('/health'):
            return {'status': 'ok', 'release_sha': '001e536ae6'}
        name = payload['params'].get('name')
        if payload['method'] == 'initialize':
            return {'result': {'serverInfo': {'version': '1.1.1'}}}
        if name == 'get_data_status':
            return {'result': {'structuredContent': {'live_lookup_access': 'hosted_publisher_key'}}}
        if name == 'lookup_zip_perdiem':
            return {'result': {'structuredContent': {'status': 'resolved'}}}
        assert name == 'lookup_city_perdiem' and set(payload['params']['arguments']) == {'city', 'state'}
        return {'result': city_result}
    return request


def _error(text):
    return {'isError': True, 'content': [{'type': 'text', 'text': text}]}


def test_perdiem_monitor_requires_a_live_gsa_city_lookup(monkeypatch):
    hc = _health_check()
    service = {'endpoint': 'https://perdiem.example/mcp'}
    ok = {'structuredContent': {'status': 'resolved', 'source': {'kind': 'gsa_per_diem_api'}}}
    monkeypatch.setattr(hc._verify, 'request', _mcp_stub(ok))
    assert 'GSA API city lookup' in hc.check('gsa-perdiem', service)
    unknown = {'structuredContent': {'status': 'resolved', 'source': {'kind': 'gsa_bundled_snapshot'}}}
    monkeypatch.setattr(hc._verify, 'request', _mcp_stub(unknown))
    with pytest.raises(RuntimeError, match='expected resolved'):
        hc.check('gsa-perdiem', service)
    # Bundled answers pass for the rotating city, but the GSA-path city must still reach GSA.
    bundled = {'structuredContent': {'status': 'resolved', 'source': {'kind': 'bundled_gsa_files'}}}
    monkeypatch.setattr(hc._verify, 'request', _mcp_stub(bundled))
    with pytest.raises(RuntimeError, match='expected resolved from gsa_per_diem_api'):
        hc.check('gsa-perdiem', service)


@pytest.mark.parametrize('text, error', [
    ("HTTP 403: the GSA Per Diem API rejected this service's credential.", 'UpstreamKeyRejected'),
    ('HTTP 429: the GSA Per Diem API rate limit was reached. Retry later.', 'UpstreamRateLimited'),
    ('Network error calling GSA Per Diem API: timed out', 'UpstreamDown'),
    ('HTTP 500: GSA Per Diem API error', 'UpstreamDown'),
    ('lookup failed: unexpected field', 'RuntimeError'),
])
def test_perdiem_monitor_reports_rejected_and_rate_limited_keys_separately(monkeypatch, text, error):
    hc = _health_check()
    monkeypatch.setattr(hc._verify, 'request', _mcp_stub(_error(text)))
    with pytest.raises(RuntimeError) as caught:
        hc.check('gsa-perdiem', {'endpoint': 'https://perdiem.example/mcp'})
    assert type(caught.value).__name__ == error and text in str(caught.value)


@pytest.mark.parametrize('error, expected', [
    ('UpstreamDown', 'Regulations.gov is down on its end (search_dockets gets HTTP 500); our regulations-gov server is fine'),
    ('ServiceDown', 'Our regulations-gov hosted server is down: /health status None'),
    ('UpstreamKeyRejected', 'Regulations.gov rejected our publisher key (HTTP 403)'),
])
def test_health_headline_says_what_broke_and_whose_side(error, expected):
    hc = _health_check()
    text = {'UpstreamDown': 'search_dockets returned an error. Error executing tool search_dockets: HTTP 500: {\n "status" : 500',
            'ServiceDown': '/health status None',
            'UpstreamKeyRejected': 'search_dockets: upstream rejected the publisher key (HTTP 403).'}[error]
    assert hc.headline('regulations-gov', getattr(hc, error)(text)).startswith(expected)


def test_keyless_service_403_reports_upstream_down_not_rejected_key(monkeypatch):
    hc = _health_check()
    def stub(url, payload=None, *, timeout_seconds=65):
        if url.endswith('/health'):
            return {'status': 'ok', 'release_sha': 'aa64047'}
        if payload['method'] == 'initialize':
            return {'result': {'serverInfo': {'version': '1.0.29'}}}
        return {'result': _error('Error executing tool get_award_types_reference: HTTP 403: Access Denied')}
    monkeypatch.setattr(hc._verify, 'request', stub)
    with pytest.raises(hc.UpstreamDown) as caught:
        hc.check('usaspending', {'endpoint': 'https://usaspending.example/mcp'})
    assert hc.headline('usaspending', caught.value) == (
        'USAspending.gov is down on its end (get_award_types_reference gets HTTP 403); our usaspending server is fine')


@pytest.mark.parametrize('failure', [None, 'pre_deploy', 'instructions', 'not_bundled', 'wrong_source'])
def test_bls_release_gate_requires_bundled_source(monkeypatch, failure):
    spec = importlib.util.spec_from_file_location('hosted_verify', ROOT / 'scripts/verify_hosted_release.py')
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    calls = []
    def request(url, payload=None, *, timeout_seconds=65):
        if payload is None:
            return {'release_sha': 'a' * 40,
                    'admission': {'processing': 16, 'waiting': 200, 'total': 216, 'deadline_seconds': 55}}
        method = payload['method']
        if method == 'initialize':
            import tomllib
            version = tomllib.loads((ROOT / 'servers/bls-oews-mcp/pyproject.toml').read_text())['project']['version']
            result = {'serverInfo': {'version': version}}
            if failure == 'instructions':
                result['instructions'] = 'Call get_access_status first.'
            return {'result': result}
        if method == 'tools/list':
            return {'result': {'tools': json.loads((ROOT / 'deploy/bls-oews/tools-contract.json').read_text())}}
        name = payload['params']['name']; calls.append(name)
        if name == 'get_data_status':
            data = {'status': 'limited_fallback' if failure == 'not_bundled' else 'bundled', 'api_key_required': False}
        else:
            kind = 'bls_public_api' if failure == 'wrong_source' else 'bundled_bls_oews_files'
            data = {'wages': {'Annual Mean Wage': {'numeric': 148100}}, 'source': {'kind': kind}}
        return {'result': {'structuredContent': data}}
    monkeypatch.setattr(verifier, 'request', request)
    argv = ['verify', 'bls-oews', '--sha', 'a' * 40]
    if failure == 'pre_deploy':
        argv += ['--base', 'http://localhost:8080', '--no-upstream']
    monkeypatch.setattr('sys.argv', argv)
    if failure in ('instructions', 'not_bundled', 'wrong_source'):
        with pytest.raises((AssertionError, RuntimeError)):
            verifier.main()
    else:
        verifier.main()
        expected = ['get_data_status', 'get_wage_data']
        if failure is None:
            expected += ['get_wage_data'] * 3
        assert calls == expected


def test_bls_monitor_requires_the_bundled_source(monkeypatch):
    hc = _health_check()
    service = {'endpoint': 'https://bls.example/mcp'}
    def stub(kind):
        def request(url, payload=None, *, timeout_seconds=65):
            if url.endswith('/health'):
                return {'status': 'ok', 'release_sha': '8f87c41aaa'}
            if payload['method'] == 'initialize':
                return {'result': {'serverInfo': {'version': '1.1.0'}}}
            assert payload['params']['name'] == 'get_wage_data'
            return {'result': {'structuredContent': {'source': {'kind': kind, 'release': 'May 2025'}}}}
        return request
    monkeypatch.setattr(hc._verify, 'request', stub('bundled_bls_oews_files'))
    assert 'bundled May 2025 OEWS release' in hc.check('bls-oews', service)
    monkeypatch.setattr(hc._verify, 'request', stub('bls_public_api'))
    with pytest.raises(RuntimeError, match='expected bundled_bls_oews_files'):
        hc.check('bls-oews', service)


def test_monitor_reads_why_each_worker_is_off_its_origin(monkeypatch):
    hc = _health_check()
    services = {slug: {'endpoint': f'https://{slug}.example/mcp', 'origin': f'https://{slug}-origin.example'}
                for slug in ('bls-oews', 'ecfr', 'usaspending')}

    def forbid_direct_origin(url, payload=None):
        raise AssertionError(f'check_origins must not hit origin directly: {url}')

    monkeypatch.setattr(hc._verify, 'request', forbid_direct_origin)
    healthy = (200, 'origin', {'status': 'ok', 'release_sha': 'a' * 40, 'origin_release': 'current'})
    monkeypatch.setattr(hc, 'worker_health', lambda url: healthy)
    assert hc.check_origins(list(services), services) == {}

    answers = {
        'bls-oews': (503, 'pass-through', {'status': 'error', 'reason': 'origin_down', 'release_sha': 'n' * 40,
                                           'worker_release_sha': 'n' * 40, 'origin': {'reason': 'origin_unreachable'}}),
        'ecfr': (200, 'pass-through', {'status': 'ok', 'release_sha': 'n' * 40, 'worker_release_sha': 'n' * 40,
                                       'origin': {'reason': 'release_mismatch', 'release_sha': 'o' * 40}}),
        'usaspending': (200, 'origin', {'status': 'ok', 'release_sha': 'p' * 40, 'worker_release_sha': 'n' * 40,
                                        'origin_release': 'previous'}),
    }
    monkeypatch.setattr(hc, 'worker_health', lambda url: answers[url.split('//')[1].split('.')[0]])
    problems = hc.check_origins(list(services), services)
    assert problems['bls-oews'] == {'kind': 'unavailable', 'users': 'users get "temporarily unavailable"',
                                    'why': 'Origin unreachable'}
    assert problems['ecfr']['kind'] == 'pass-through'
    assert problems['ecfr']['why'].startswith('Origin release ooooooo vs Worker release nnnnnnn')
    assert problems['usaspending']['kind'] == 'previous'
    assert 'previous release ppppppp (Worker release nnnnnnn)' in problems['usaspending']['why']

    # A Worker from before the reason field: the backend and status still say what users get.
    monkeypatch.setattr(hc, 'worker_health', lambda url: (200, 'container', {'status': 'ok'}))
    assert hc.check_origins(['usaspending'], services)['usaspending']['why'] == \
        'answered by container (HTTP 200); the Worker gave no reason'

    def down(url):
        raise RuntimeError('Endpoint unavailable')
    monkeypatch.setattr(hc, 'worker_health', down)
    assert hc.check_origins(['ecfr'], services)['ecfr']['kind'] == 'unreachable'


def test_origin_fallback_fails_at_once_without_backup_and_after_the_grace_otherwise():
    from datetime import datetime, timedelta, timezone
    hc = _health_check()
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    problem = lambda kind: {'kind': kind, 'users': 'u', 'why': 'w'}
    problems = {'bls-oews': problem('unavailable'), 'ecfr': problem('pass-through'),
                'usaspending': problem('container'), 'gsa-calc': problem('previous')}
    state = {}
    failures, warnings = hc.judge_origins(problems, state, now=t0)
    assert set(failures) == {'bls-oews'}
    assert set(warnings) == {'ecfr', 'usaspending', 'gsa-calc'}
    failures, warnings = hc.judge_origins(problems, state, now=t0 + timedelta(minutes=30))
    assert set(failures) == {'bls-oews'}
    failures, warnings = hc.judge_origins(problems, state, now=t0 + timedelta(hours=1))
    assert set(failures) == set(problems) and not warnings
    assert 'for 1.0h' in failures['ecfr']
    # A recovered service is forgotten; a changed kind starts its own clock.
    problems = {'ecfr': problem('container')}
    failures, warnings = hc.judge_origins(problems, state, now=t0 + timedelta(hours=2))
    assert set(state) == {'ecfr'} and set(warnings) == {'ecfr'} and not failures


def test_monitor_keeps_origin_state_between_runs_and_names_the_failing_service(monkeypatch, tmp_path, capsys):
    hc = _health_check()
    monkeypatch.setattr(hc, 'RETRY_WAITS', (0,))
    monkeypatch.setattr(hc, 'check', lambda slug, service: 'ok')
    monkeypatch.setattr(hc, 'check_origins', lambda slugs, services: {
        'ecfr': {'kind': 'pass-through', 'users': 'the Worker asks the government API itself',
                 'why': 'Origin release ooooooo vs Worker release nnnnnnn'}})
    state = tmp_path / 'origin-state.json'
    status = tmp_path / 'status.json'
    argv = ['check_hosted_health.py', 'ecfr', 'usaspending', '--status', str(status), '--origin-state', str(state)]
    monkeypatch.setattr(sys, 'argv', argv)
    assert hc.main() == 0
    assert 'warning' in capsys.readouterr().out
    assert json.loads(state.read_text())['ecfr']['kind'] == 'pass-through'
    state.write_text(json.dumps({'ecfr': {'kind': 'pass-through', 'since': '2026-01-01T00:00:00+00:00'}}))
    assert hc.main() == 1
    out = json.loads(status.read_text())
    assert out['failing'] == ['ecfr-origin']
    assert out['headline'].startswith('Our ecfr hosted server is off its Origin: Origin release ooooooo vs Worker release nnnnnnn')


def test_wait_for_origin_release_waits_for_the_origin_on_this_release(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location('wait_for_origin_release', ROOT / 'scripts/wait_for_origin_release.py')
    wait = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wait)
    clock = {'t': 0.0}
    monkeypatch.setattr(wait.time, 'monotonic', lambda: clock['t'])
    monkeypatch.setattr(wait.time, 'sleep', lambda s: clock.update(t=clock['t'] + s))
    services = {'ecfr': {'endpoint': 'https://ecfr.example/mcp', 'origin': 'https://o.example'},
                'plain': {'endpoint': 'https://plain.example/mcp'}}
    answers = iter([
        (200, 'origin', {'status': 'ok', 'release_sha': 'old', 'origin_release': 'previous'}),
        (200, 'pass-through', {'status': 'ok', 'release_sha': 'new', 'origin': {'reason': 'origin_unreachable'}}),
        (200, 'origin', {'status': 'ok', 'release_sha': 'new', 'origin_release': 'current'}),
    ])
    monkeypatch.setattr(wait._health, 'worker_health', lambda url: next(answers))
    assert wait.wait('ecfr', 'new', 600, 30, services)
    assert clock['t'] == 60  # a fallback answer on the new release is not the Origin
    assert wait.wait('plain', 'new', 600, 30, services)
    monkeypatch.setattr(wait._health, 'worker_health',
                        lambda url: (200, 'origin', {'status': 'ok', 'release_sha': 'old', 'origin_release': 'previous'}))
    clock['t'] = 0.0
    assert not wait.wait('ecfr', 'new', 120, 30, services)
    assert '::error::ecfr: the Origin did not serve new' in capsys.readouterr().out


def test_release_previous_sha_follows_the_origin_tag_order(tmp_path, monkeypatch):
    import subprocess
    spec = importlib.util.spec_from_file_location('configure_hosted_image', ROOT / 'scripts/configure_hosted_image.py')
    cfg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cfg)
    repo = tmp_path / 'repo'
    repo.mkdir()
    run = lambda *a, **env: subprocess.run(['git', '-C', str(repo), *a], check=True, capture_output=True, text=True,
                                           env={**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't',
                                                'GIT_COMMITTER_EMAIL': 't@t', **env}).stdout.strip()
    run('init', '-q')
    shas = []
    for i, (tag, annotated) in enumerate([('v1.0.1', True), ('ecfr/v2.0.0', False), ('gsa-calc/v3.0.0', True), ('v1.0.2', True)]):
        date = f'2026-12-1{i} 12:00:00 +0000'
        run('commit', '-q', '--allow-empty', '-m', tag, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        shas.append(run('rev-parse', 'HEAD'))
        run('tag', *(['-a', '-m', tag] if annotated else []), tag, GIT_COMMITTER_DATE=date)
    (repo / 'deploy/ecfr').mkdir(parents=True)
    (repo / 'deploy/ecfr/wrangler.jsonc').write_text(json.dumps({
        'name': 'ecfr-mcp', 'account_id': 'acct', 'env': {'production': {'name': 'ecfr-mcp', 'vars': {'ORIGIN_URL': 'https://o'}}}}))
    monkeypatch.setattr(cfg, 'ROOT', repo)
    # ecfr's Origin runs the newest of v* and ecfr/v*; another service's scoped tag never counts.
    assert cfg.previous_release('ecfr', shas[3]) == shas[1]
    assert cfg.previous_release('gsa-calc', shas[3]) == shas[2]
    assert cfg.previous_release('ecfr', shas[1]) == shas[3]
    monkeypatch.setattr(sys, 'argv', ['configure_hosted_image.py', 'ecfr', shas[3]])
    cfg.main()
    vars_ = json.loads((repo / 'deploy/ecfr/wrangler.release.json').read_text())['env']['production']['vars']
    assert vars_['RELEASE_SHA'] == shas[3] and vars_['PREVIOUS_RELEASE_SHA'] == shas[1]
    assert vars_['WORKER_SHA'].startswith(run('rev-parse', 'HEAD'))
    monkeypatch.setattr(sys, 'argv', ['configure_hosted_image.py', 'ecfr', shas[3], '--previous', 'none', '--worker-sha', 'abc'])
    cfg.main()
    vars_ = json.loads((repo / 'deploy/ecfr/wrangler.release.json').read_text())['env']['production']['vars']
    assert 'PREVIOUS_RELEASE_SHA' not in vars_ and vars_['WORKER_SHA'] == 'abc'


def test_release_plan_refuses_some_hosted_services_on_an_all_service_tag():
    rp = _release_plan()
    with pytest.raises(SystemExit, match='Origin rebuilds them all'):
        rp.plan('gsa-perdiem', 'refs/tags/v1.0.33')
    with pytest.raises(SystemExit, match='Origin rebuilds them all'):
        rp.plan('ecfr,usaspending', 'refs/tags/v1.0.33')
    assert rp.plan('all', 'refs/tags/v1.0.33')['scope'] == 'all'
    # A package-only scope deploys no Worker, so it cannot split the Origin from its Workers.
    assert json.loads(rp.plan('sam-gov', 'refs/tags/v1.0.33')['hosted']) == []


def test_release_waits_for_the_origin_before_verifying():
    jobs = yaml.safe_load((ROOT / '.github/workflows/publish-pypi.yml').read_text())['jobs']
    steps = jobs['deploy-hosted']['steps']
    names = [step.get('name', '') for step in steps]
    deploy = names.index('Deploy verified service to Cloudflare')
    wait = next(i for i, step in enumerate(steps) if 'wait_for_origin_release.py' in step.get('run', ''))
    verify = next(i for i, step in enumerate(steps) if 'verify_hosted_release.py' in step.get('run', ''))
    assert deploy < wait < verify
    assert '--timeout-seconds 2100' in steps[wait]['run']
    checkout = next(step for step in steps if step.get('uses', '').startswith('actions/checkout@'))
    assert checkout['with']['fetch-depth'] == 0  # tags, for PREVIOUS_RELEASE_SHA


def test_hosted_health_runs_service_checks_in_parallel_preserving_row_order(monkeypatch, capsys):
    import threading
    hc = _health_check()
    monkeypatch.setattr(hc, 'RETRY_WAITS', (0,))
    monkeypatch.setattr(sys, 'argv', ['check_hosted_health.py'])

    services = json.loads((ROOT / 'deploy/services.json').read_text())
    expected_labels = ['sam-gov', *services.keys(), 'usage-data']
    barrier = threading.Barrier(len(expected_labels), timeout=5)

    def fake_sam():
        barrier.wait()
        return 'sam-ok'

    def fake_check(slug, service):
        barrier.wait()
        return f'{slug}-ok'

    def fake_usage():
        barrier.wait()
        return 'usage-ok'

    monkeypatch.setattr(hc, 'check_sam_native', fake_sam)
    monkeypatch.setattr(hc, 'check', fake_check)
    monkeypatch.setattr(hc, 'check_usage_freshness', fake_usage)
    monkeypatch.setattr(hc, 'check_origins', lambda slugs, svcs: {})

    assert hc.main() == 0
    out = capsys.readouterr().out
    table_labels = [
        line.split('|')[1].strip()
        for line in out.splitlines()
        if line.startswith('| ') and not line.startswith('| Service ')
    ]
    assert table_labels == [*expected_labels, 'Origin']


# Actual initialization must catch up with the deployed health SHA.
hosted_spec = importlib.util.spec_from_file_location("hosted_release", ROOT / "scripts/verify_hosted_release.py")
verifier = importlib.util.module_from_spec(hosted_spec)
hosted_spec.loader.exec_module(verifier)


def setup_service(tmp_path, monkeypatch, versions, *, instructions=None):
    (tmp_path / "deploy/demo").mkdir(parents=True)
    (tmp_path / "servers/demo-mcp").mkdir(parents=True)
    (tmp_path / "deploy/services.json").write_text(json.dumps({"demo": {"package": "demo-mcp", "endpoint": "https://example.test/mcp"}}))
    (tmp_path / "servers/demo-mcp/pyproject.toml").write_text('[project]\nversion="2.0.0"\n')
    (tmp_path / "deploy/demo/tools-contract.json").write_text("[]")
    state = {"clock": 0.0, "initializations": 0, "tools_lists": 0, "timeouts": []}
    def request(url, payload=None, **kwargs):
        state["timeouts"].append(kwargs.get("timeout_seconds", 65))
        if url.endswith("/health"):
            return {"release_sha": "new-sha", "admission": {"processing": 16, "waiting": 200, "total": 216, "deadline_seconds": 55}}
        if payload["method"] == "initialize":
            i = state["initializations"]
            state["initializations"] += 1
            result = {"serverInfo": {"version": versions[min(i, len(versions)-1)]}}
            if instructions: result["instructions"] = instructions
            return {"result": result}
        assert payload["method"] == "tools/list"
        state["tools_lists"] += 1
        return {"result": {"tools": []}}
    monkeypatch.setattr(verifier, "ROOT", tmp_path)
    monkeypatch.setattr(verifier, "request", request)
    monkeypatch.setattr(verifier.time, "monotonic", lambda: state["clock"])
    monkeypatch.setattr(verifier.time, "sleep", lambda seconds: state.update(clock=state["clock"]+seconds))
    monkeypatch.setattr(sys, "argv", ["verify_hosted_release.py", "demo", "--sha", "new-sha", "--wait-seconds", "25", "--no-upstream"])
    return state


def test_new_health_sha_waits_for_new_initialization_version(tmp_path, monkeypatch):
    state = setup_service(tmp_path, monkeypatch, ["1.0.0", "2.0.0"])
    verifier.main()
    assert state["initializations"] == 2
    assert state["clock"] == 10
    assert state["tools_lists"] == 1


def test_persistent_old_initialization_version_times_out_within_deadline(tmp_path, monkeypatch):
    state = setup_service(tmp_path, monkeypatch, ["1.0.0"])
    with pytest.raises(SystemExit, match="deadline"):
        verifier.main()
    assert state["clock"] == 25
    assert state["tools_lists"] == 0
    assert all(0 < timeout <= 25 for timeout in state["timeouts"])


def test_ready_version_still_rejects_unexpected_instructions(tmp_path, monkeypatch):
    state = setup_service(tmp_path, monkeypatch, ["2.0.0"], instructions="unexpected")
    with pytest.raises(AssertionError, match="instructions"):
        verifier.main()
    assert state["tools_lists"] == 0


def test_sam_package_only_scope_uses_python_version_and_only_python_manifest():
    rp = _release_plan()
    version = rp._package_version('sam-gov-mcp')
    for services in ('all', 'sam-gov'):
        plan = rp.plan(services, f'refs/tags/sam-gov/v{version}')
        assert json.loads(plan['hosted']) == []
        assert json.loads(plan['packages']) == [{'dir': 'sam-gov-mcp', 'pkg': 'sam-gov-mcp'}]
        assert plan['manifests'] == 'servers/sam-gov-mcp/server.json'
        assert plan['scope'] == 'sam-gov'
        assert 'hosted service' not in plan['release_body']
    assert json.loads(rp.plan('sam-gov')['hosted']) == []
    with pytest.raises(SystemExit, match='names version'):
        rp.plan('all', 'refs/tags/sam-gov/v0.0.1')
    with pytest.raises(SystemExit, match='conflicts'):
        rp.plan('gsa-perdiem', f'refs/tags/sam-gov/v{version}')
    with pytest.raises(SystemExit):
        rp.plan('sam-gov,not-a-service')


def _job_allowed(job, results, hosted, *, cancelled=False):
    """Evaluate the workflow's small condition subset, including default success().

    GitHub evaluates job conditions before expanding a matrix. Jobs without a
    status-check function also require every direct dependency to succeed.
    """
    import re
    condition = job.get('if', 'success()').strip()
    condition = condition.removeprefix('${{').removesuffix('}}').strip()
    dependencies_ok = all(results[name] == 'success' for name in job.get('needs', []))
    if not re.search(r'(?:always|cancelled|success|failure)\(\)', condition) and not dependencies_ok:
        return False
    condition = re.sub(r'needs\.([a-z-]+)\.result', lambda m: repr(results[m[1]]), condition)
    condition = condition.replace('needs.plan.outputs.hosted', repr(hosted))
    condition = condition.replace('github.ref', repr('refs/tags/sam-gov/v1.0.14'))
    condition = condition.replace('!cancelled()', repr(not cancelled))
    condition = condition.replace('cancelled()', repr(cancelled)).replace('success()', repr(dependencies_ok))
    condition = ' '.join(condition.split())
    condition = condition.replace('&&', ' and ').replace('||', ' or ')
    return bool(eval(condition, {'__builtins__': {}, 'startsWith': lambda s, prefix: s.startswith(prefix)}))


def test_package_only_workflow_skips_empty_matrices_and_cloudflare_credentials():
    jobs = yaml.safe_load((ROOT / '.github/workflows/publish-pypi.yml').read_text())['jobs']
    results = {name: 'success' for name in jobs}
    for name in ('hosted-build', 'deploy-hosted', 'cloudflare-access'):
        assert 'plan' in jobs[name]['needs']
        assert not _job_allowed(jobs[name], results, '[]')
        assert _job_allowed(jobs[name], results, '["gsa-perdiem"]')
    assert jobs['publish']['needs'].count('shared-safety-tests') == 1
    summary = jobs['release-summary']['steps'][0]
    assert summary['env']['EXPECTED_HOSTED'] == "${{ needs.plan.outputs.hosted == '[]' && 'skipped' || 'success' }}"
    assert 'success/$EXPECTED_HOSTED/success' in summary['run']


def test_pypi_gate_truth_table_requires_success_or_exact_package_only_skips():
    from itertools import product
    jobs = yaml.safe_load((ROOT / '.github/workflows/publish-pypi.yml').read_text())['jobs']
    job = jobs['publish']
    gates = ['plan', 'shared-safety-tests', 'test-and-build', 'hosted-build', 'cloudflare-access', 'deploy-hosted']
    assert set(job['needs']) == set(gates)
    for hosted in ('[]', '["gsa-perdiem"]'):
        for statuses in product(('success', 'failure', 'cancelled', 'skipped'), repeat=len(gates)):
            results = dict(zip(gates, statuses))
            expected = statuses[:3] == ('success',) * 3 and statuses[3:] == (
                ('skipped',) * 3 if hosted == '[]' else ('success',) * 3)
            assert _job_allowed(job, results, hosted) == expected, (hosted, results)
            assert not _job_allowed(job, results, hosted, cancelled=True)


def test_registry_and_release_resume_after_expected_skips_only_with_publication_success():
    from itertools import product
    jobs = yaml.safe_load((ROOT / '.github/workflows/publish-pypi.yml').read_text())['jobs']
    for hosted in ('[]', '["gsa-perdiem"]'):
        for plan, publish, registry, deploy in product(('success', 'failure', 'cancelled', 'skipped'), repeat=4):
            results = {'plan': plan, 'publish': publish, 'publish-registry': registry, 'deploy-hosted': deploy}
            assert _job_allowed(jobs['publish-registry'], results, hosted) == (plan == publish == 'success')
            expected = plan == publish == registry == 'success' and deploy == ('skipped' if hosted == '[]' else 'success')
            assert _job_allowed(jobs['release'], results, hosted) == expected
            for name in ('publish-registry', 'release'):
                assert not _job_allowed(jobs[name], results, hosted, cancelled=True)


def _outage_alert():
    spec = importlib.util.spec_from_file_location('outage_alert', ROOT / 'scripts/outage_alert.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_outage_alerts_back_off_restart_for_new_failures_and_clear_once():
    oa = _outage_alert()
    issue, sent = None, []
    for k in range(80):  # one run every 30 minutes for 40 hours
        now = 1_761_000_000 + k * 1800
        failing = [] if k == 79 else ['regulations-gov'] + (['sam'] if k == 30 else [])
        kind, alerts, last = oa.decide(issue, failing, now)
        if kind:
            sent.append((k * 30, kind))
        issue = None if kind == 'clear' else {
            'body': f'<!-- failing: {",".join(failing)}; alerts: {alerts}; last: {last} -->\nreport'}
    minutes = [m for m, _ in sent]
    # First failure at 0 min is silent; second consecutive failure at 30 min alerts, then 30 min, 1, 2 and 5 hours apart.
    assert minutes[:5] == [30, 60, 120, 240, 540]
    assert (900, 'new') in sent and (930, 'new') not in sent  # a newly failing service during an active outage alerts at once
    assert sent[-1] == (79 * 30, 'clear') and len(sent) < 14


def test_outage_alert_ignores_single_run_blip_and_retries_gh(monkeypatch):
    oa = _outage_alert()
    kind1, alerts1, last1 = oa.decide(None, ['usaspending'], 1_761_000_000)
    assert (kind1, alerts1) == (None, 0)
    issue = {'body': f'<!-- failing: usaspending; alerts: {alerts1}; last: {last1} -->\nreport'}
    kind2, _, _ = oa.decide(issue, [], 1_761_001_800)
    assert kind2 == 'clear'

    attempts = []
    monkeypatch.setattr(oa, 'GH_RETRY_WAITS', (0, 0, 0))
    def flaky_run(cmd, **kwargs):
        attempts.append(cmd)
        if len(attempts) < 2:
            raise oa.subprocess.CalledProcessError(1, cmd, stderr='502 Bad Gateway')
        return type('R', (), {'stdout': 'ok'})()
    monkeypatch.setattr(oa.subprocess, 'run', flaky_run)
    assert oa.gh('api', 'repos/o/r') == 'ok'
    assert len(attempts) == 2


def test_outage_alert_reads_why_a_job_failed_from_its_log(monkeypatch):
    oa = _outage_alert()
    log = ('﻿2026-10-22T07:11:50.1Z ##[group]Run python scripts/load_sam_opportunities.py --remote\n'
           '2026-10-22T07:11:55.2Z Traceback (most recent call last):\n'
           '2026-10-22T07:11:55.3Z RuntimeError: SAM.gov returned HTTP 503 for the daily file\n'
           '2026-10-22T07:11:55.35Z fetching file\n'
           '2026-10-22T07:11:55.4Z ##[error]Process completed with exit code 1.\n')
    jobs = {'jobs': [{'id': 7, 'name': 'load', 'conclusion': 'failure',
                      'steps': [{'name': 'Load the latest SAM.gov file into D1', 'conclusion': 'failure'}]},
                     {'id': 8, 'name': 'alert / track', 'conclusion': None, 'steps': []}]}
    monkeypatch.setattr(oa, 'gh', lambda *a: json.dumps(jobs))
    monkeypatch.setattr(oa, 'job_log', lambda repo, job_id: log)
    [(key, headline)] = oa.failed_jobs('o/r', '1', '1', 'SAM.gov opportunities two-hour check')
    assert key == 'job:load'
    assert headline == ('SAM.gov opportunities two-hour check failed at "Load the latest SAM.gov file into D1": '
                        'RuntimeError: SAM.gov returned HTTP 503 for the daily file; '
                        'looks like the government site is down, not our code')
    assert oa.error_line('2026-10-22T07:11:55.4Z ##[error]The job exceeded the maximum execution time of 60m0s.\n') == \
        'The job exceeded the maximum execution time of 60m0s.'


def test_outage_recovery_closes_issue_without_an_email(monkeypatch, tmp_path):
    # GitHub can only send a recovery as a red "Run failed" email, which read as a new failure.
    oa = _outage_alert()
    calls = []
    issue = [{'number': 7, 'title': 'Load failing: x', 'createdAt': '2026-11-01T00:00:00Z',
              'body': '<!-- failing: job:load; alerts: 3; last: 1 -->\nreport'}]
    monkeypatch.setattr(oa, 'gh', lambda *a: calls.append(a) or (json.dumps(issue) if a[:2] == ('issue', 'list') else ''))
    monkeypatch.setattr(oa, 'failed_jobs', lambda *a: [])
    output = tmp_path / 'out'
    for k, v in dict(GITHUB_REPOSITORY='o/r', TITLE='Load failing', GITHUB_SERVER_URL='https://github.com', RUN_ID='1',
                     WORKFLOW='w', FAILING='', HEADLINE='', GITHUB_OUTPUT=str(output)).items():
        monkeypatch.setenv(k, v)
    oa.main()
    assert ('issue', 'close', '7') in calls
    assert not output.exists() or 'alert=' not in output.read_text()


def test_sam_native_health_alerts_on_stale_or_missing_archive_loaded_at(monkeypatch):
    from datetime import datetime, timezone

    hc = _health_check()
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)

    def make_stub(hist_loaded_at):
        def request(url, payload=None):
            if url.endswith('/health'):
                return {'status': 'ok', 'release_sha': '402470b6aecfb45f'}
            if url.endswith('/mcp'):
                return {'result': {'serverInfo': {'version': '1.3.18'}}}
            if '/api/explorer/overview' in url:
                hist = {'archived_latest_versions': 1_673_021}
                if hist_loaded_at is not None:
                    hist['loaded_at'] = hist_loaded_at
                return {
                    'status': {'loaded_at': '2026-12-15T06:20:18Z', 'history': hist},
                    'totals': {'archived': 1_673_021},
                }
            if '/api/explorer/attachments-status' in url:
                return {'ok': True, 'last_run_at': '2026-12-15T10:00:00Z', 'key_days_left': 73, 'key_expires': '2027-02-28'}
            return {'results': []}
        return request

    monkeypatch.setattr(hc._verify, 'request', make_stub('2026-12-15T07:53:34Z'))
    detail = hc.check_sam_native('https://sam.example', now=now)
    assert '1,673,021 archived warm (fresh (4.1h old))' in detail

    monkeypatch.setattr(hc._verify, 'request', make_stub('2026-12-12T00:00:00Z'))
    with pytest.raises(hc.DataStale, match='SAM 6-year archive'):
        hc.check_sam_native('https://sam.example', now=now)

    monkeypatch.setattr(hc._verify, 'request', make_stub(None))
    with pytest.raises(hc.DataStale, match='SAM 6-year archive missing freshness timestamp'):
        hc.check_sam_native('https://sam.example', now=now)


@pytest.mark.parametrize('admission,ok', [
    ({'processing': 16, 'waiting': 200, 'total': 216, 'deadline_seconds': 55}, True),
    ({'processing': 16, 'waiting': 32, 'total': 48, 'deadline_seconds': 55}, True),
    ({'processing': 4, 'waiting': 0, 'total': 4, 'deadline_seconds': 55}, False),
    (None, False),
])
def test_release_gate_accepts_old_or_new_admission_line_during_rollout(monkeypatch, admission, ok):
    spec = importlib.util.spec_from_file_location('hosted_verify', ROOT / 'scripts/verify_hosted_release.py')
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    def request(url, payload=None, *, timeout_seconds=65):
        if payload is None:
            health = {'release_sha': 'a' * 40}
            if admission is not None:
                health['admission'] = admission
            return health
        method = payload['method']
        if method == 'initialize':
            import tomllib
            version = tomllib.loads((ROOT / 'servers/acquisition-gov-mcp/pyproject.toml').read_text())['project']['version']
            return {'result': {'serverInfo': {'version': version}}}
        if method == 'tools/list':
            return {'result': {'tools': json.loads((ROOT / 'deploy/acquisition-gov/tools-contract.json').read_text())}}
        name = payload['params']['name']
        if name == 'get_rfo_part':
            data = {'content': 'Part 52', 'total_characters': 1905514}
        elif name == 'list_rfo_agency_deviations':
            data = {'results': [{'source_id': 'test-official-nsf-document'}]}
        elif name == 'get_rfo_agency_deviation':
            data = {'text_extraction_status': 'complete', 'page_numbered_text': 'actual PDF text'}
        else:
            data = {'count': 1}
        return {'result': {'structuredContent': data}}
    monkeypatch.setattr(verifier, 'request', request)
    monkeypatch.setattr('sys.argv', ['verify', 'acquisition-gov', '--sha', 'a' * 40])
    if ok:
        verifier.main()
    else:
        with pytest.raises(AssertionError, match='admission'):
            verifier.main()

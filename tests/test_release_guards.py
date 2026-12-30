"""Release regression cases: silent PyPI skips and unsafe deployment ordering."""
import hashlib
import importlib.util
import io
import json
import os
import re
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
        if "package" not in service:
            continue  # hosted only: no local package to read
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
    assert "hosted-build" in jobs["deploy-hosted"]["needs"]  # not the package test matrix: PyPI publish still waits for it
    assert "test-and-build" in jobs["publish"]["needs"]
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
    services = json.loads((ROOT / 'deploy/services.json').read_text())
    assert set(hosted) == {slug for slug, service in services.items() if 'package' in service}
    assert {p['dir'] for p in packages} == {p.name for p in (ROOT / 'servers').iterdir() if (p / 'pyproject.toml').exists()}
    for p in packages:
        name = tomllib_name(ROOT / 'servers' / p['dir'] / 'pyproject.toml')
        assert p['pkg'] == name
    assert 'all hosted services' in plan['release_body']


def tomllib_name(path):
    import tomllib
    return tomllib.loads(path.read_text())['project']['name']


def test_hosted_only_service_is_in_no_release(tmp_path, monkeypatch):
    rp = _release_plan()
    services = json.loads((ROOT / 'deploy/services.json').read_text())
    services['hosted-only'] = {'worker': 'x-mcp', 'endpoint': 'https://x.example/mcp', 'tools': 4}
    (tmp_path / 'deploy').mkdir()
    (tmp_path / 'deploy/services.json').write_text(json.dumps(services))
    (tmp_path / 'servers').symlink_to(ROOT / 'servers')
    monkeypatch.setattr(rp, 'ROOT', tmp_path)
    assert 'hosted-only' not in json.loads(rp.plan('all', 'refs/tags/v1.0.33')['hosted'])
    with pytest.raises(SystemExit, match='Unknown release scope'):
        rp.plan('all', 'refs/tags/hosted-only/v1.0.0')


def test_release_plan_scopes_single_service():
    plan = _release_plan().plan('ecfr')
    assert json.loads(plan['hosted']) == ['ecfr']
    assert json.loads(plan['packages']) == [{'dir': 'ecfr-mcp', 'pkg': 'ecfr-mcp'}]
    assert plan['manifests'] == 'servers/ecfr-mcp/server.json'
    assert 'all' not in plan['release_body'].split()


@pytest.mark.parametrize('slug,pkg', [('gsa-perdiem', 'gsa-perdiem-mcp'), ('bls-oews', 'bls-oews-mcp'),
                                      ('federal-register', 'federal-register-mcp'),
                                      ('regulations-gov', 'regulationsgov-mcp'), ('gsa-calc', 'gsa-calc-mcp')])
def test_retired_hosted_servers_release_only_their_package(slug, pkg):
    plan = _release_plan().plan(slug)
    assert json.loads(plan['hosted']) == []
    assert [p['pkg'] for p in json.loads(plan['packages'])] == [pkg]
    assert slug not in json.loads(_release_plan().plan('all')['hosted'])


def test_release_plan_rejects_unknown_service():
    with pytest.raises(SystemExit):
        _release_plan().plan('gsa-perdiem,not-a-service')


def test_release_plan_scoped_tag_limits_push_release():
    import tomllib
    rp = _release_plan()
    version = tomllib.loads((ROOT / 'servers/ecfr-mcp/pyproject.toml').read_text())['project']['version']
    assert json.loads(rp.plan('all', f'refs/tags/ecfr/v{version}')['hosted']) == ['ecfr']
    assert rp.plan('all', 'refs/tags/v1.0.33')['scope'] == 'all'
    with pytest.raises(SystemExit):
        rp.plan('all', 'refs/tags/not-a-service/v1.0.0')
    with pytest.raises(SystemExit):
        rp.plan('usaspending', f'refs/tags/ecfr/v{version}')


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
    # Releases of different tags (services) never queue behind or cancel each other;
    # one service's production deploys queue and are never cancelled midway.
    assert workflow["concurrency"] == {"group": "mcp-release-${{ github.ref }}", "cancel-in-progress": False}
    assert workflow["jobs"]["deploy-hosted"]["concurrency"] == {
        "group": "mcp-production-deploy-${{ matrix.slug }}", "cancel-in-progress": False}
    for name, job in workflow["jobs"].items():
        if name != "deploy-hosted":
            assert "concurrency" not in job, name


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


def _health_check():
    spec = importlib.util.spec_from_file_location('check_hosted_health', ROOT / 'scripts/check_hosted_health.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _error(text):
    return {'isError': True, 'content': [{'type': 'text', 'text': text}]}


@pytest.mark.parametrize('error, expected', [
    ('UpstreamDown', 'eCFR.gov is down on its end (get_latest_date gets HTTP 500); our ecfr server is fine'),
    ('ServiceDown', 'Our ecfr hosted server is down: /health status None'),
    ('CopyNotAnswering', 'Our USAspending Origin copy is not answering: lookup_piid X was answered by live'),
    ('LoadsStopped', 'SAM.gov opportunity loads stopped: newest successful SAM opportunities load last updated 7.0h ago'),
])
def test_health_headline_says_what_broke_and_whose_side(error, expected):
    hc = _health_check()
    text = {'UpstreamDown': 'get_latest_date returned an error. Error executing tool get_latest_date: HTTP 500: {\n "status" : 500',
            'ServiceDown': '/health status None',
            'CopyNotAnswering': 'lookup_piid X was answered by live (X-1102tools-Answer), not the Origin copy',
            'LoadsStopped': 'newest successful SAM opportunities load last updated 7.0h ago'}[error]
    slug = {'CopyNotAnswering': 'usaspending-copy', 'LoadsStopped': 'sam-loads'}.get(error, 'ecfr')
    assert hc.headline(slug, getattr(hc, error)(text)).startswith(expected)


def test_monitor_no_longer_checks_the_five_retired_services():
    hc = _health_check()
    retired = {'gsa-perdiem', 'bls-oews', 'gsa-calc', 'regulations-gov', 'federal-register'}
    assert not retired & set(hc._verify.CASES)
    assert not retired & set(hc.FALLBACK)
    assert not retired & set(hc.UPSTREAM)
    assert not retired & set(json.loads((ROOT / 'deploy/services.json').read_text()))
    assert not hasattr(hc, 'KEY_MODE') and not hasattr(hc, 'PERDIEM_CITIES')


def test_keyless_service_403_reports_upstream_down_not_rejected_key(monkeypatch):
    hc = _health_check()
    def stub(url, payload=None, *, timeout_seconds=65):
        if url.endswith('/health'):
            return {'status': 'ok', 'release_sha': 'aa64047'}
        if payload['method'] == 'initialize':
            return {'result': {'serverInfo': {'version': '1.0.29'}}}
        return {'result': _error('Error executing tool list_toptier_agencies: HTTP 403: Access Denied')}
    monkeypatch.setattr(hc._verify, 'request', stub)
    with pytest.raises(hc.UpstreamDown) as caught:
        hc.check('usaspending', {'endpoint': 'https://usaspending.example/mcp'})
    assert hc.headline('usaspending', caught.value) == (
        'USAspending.gov is down on its end (list_toptier_agencies gets HTTP 403); our usaspending server is fine')


def test_grants_gov_health_fails_on_an_old_file(monkeypatch):
    from datetime import datetime, timedelta, timezone
    hc = _health_check()
    today = datetime.now(timezone.utc).date()

    def answer(file_date, backup):
        def stub(url, payload=None, *, timeout_seconds=65):
            if url.endswith('/health'):
                return {'status': 'ok', 'release_sha': 'aa64047', **({'backup': backup} if backup else {})}
            if payload['method'] == 'initialize':
                return {'result': {'serverInfo': {'version': '1.0.0'}}}
            assert payload['params']['name'] == 'get_data_status'
            return {'result': {'structuredContent': {'file_date': file_date}}}
        monkeypatch.setattr(hc._verify, 'request', stub)
        return hc.check('grants-gov', {'endpoint': 'https://grants-gov.example/mcp'})

    def day(back):
        return str(today - timedelta(days=back))

    def held(back):
        return {'status': 'ok', 'file_date': day(back)}

    assert answer(day(2), held(2)).endswith(f'as of {day(2)}; D1 backup {day(2)}')
    assert answer(day(0), held(1))
    for old in (day(5), None):
        with pytest.raises(hc.DataStale):
            answer(old, held(0))
    # The D1 backup must be able to take over, with a file at most a day behind.
    for backup in (held(2), {'status': 'not_loaded'}, {'status': 'unavailable'}, {'status': 'ok'}, None):
        with pytest.raises(hc.DataStale, match='D1 backup'):
            answer(day(0), backup)
    # Off its Origin, D1 answers: a warning first. With D1 not answering either, users get an outage.
    off = {'origin': {'reason': 'origin_unreachable'}}
    assert hc.origin_problem('grants-gov', 200, 'backup', off)['kind'] == 'backup'
    assert hc.origin_problem('grants-gov', 503, 'backup', off)['kind'] == 'unavailable'
    failures, warnings = hc.judge_origins({'grants-gov': hc.origin_problem('grants-gov', 200, 'backup', off)}, {})
    assert not failures and 'D1 copy' in warnings['grants-gov']


def test_grants_gov_loader_and_worker_name_the_same_d1_database():
    worker = (ROOT / 'deploy/grants-gov/wrangler.jsonc').read_text()
    ids = re.findall(r'"binding": "DB",\s*"database_name": "grants-gov",\s*"database_id": "([0-9a-f-]{36})"', worker)
    loader = re.search(r'^D1_ID = "([0-9a-f-]{36})"$', (ROOT / 'scripts/load_grants_gov.py').read_text(), re.M)
    assert len(ids) == 2 and set(ids) == {loader[1]}


def test_monitor_reads_why_each_worker_is_off_its_origin(monkeypatch):
    hc = _health_check()
    services = {slug: {'endpoint': f'https://{slug}.example/mcp', 'origin': f'https://{slug}-origin.example'}
                for slug in ('acquisition-gov', 'ecfr', 'usaspending')}

    def forbid_direct_origin(url, payload=None):
        raise AssertionError(f'check_origins must not hit origin directly: {url}')

    monkeypatch.setattr(hc._verify, 'request', forbid_direct_origin)
    healthy = (200, 'origin', {'status': 'ok', 'release_sha': 'a' * 40, 'origin_release': 'current'})
    monkeypatch.setattr(hc, 'worker_health', lambda url: healthy)
    assert hc.check_origins(list(services), services) == {}

    answers = {
        'acquisition-gov': (200, 'pass-through', {'status': 'ok', 'mode': 'pass_through', 'release_sha': 'n' * 40,
                                           'worker_release_sha': 'n' * 40, 'origin': {'reason': 'origin_unreachable'}}),
        'ecfr': (200, 'pass-through', {'status': 'ok', 'release_sha': 'n' * 40, 'worker_release_sha': 'n' * 40,
                                       'origin': {'reason': 'release_mismatch', 'release_sha': 'o' * 40}}),
        'usaspending': (200, 'origin', {'status': 'ok', 'release_sha': 'p' * 40, 'worker_release_sha': 'n' * 40,
                                        'origin_release': 'previous'}),
    }
    monkeypatch.setattr(hc, 'worker_health', lambda url: answers[url.split('//')[1].split('.')[0]])
    problems = hc.check_origins(list(services), services)
    assert problems['acquisition-gov'] == {'kind': 'pass-through', 'users': 'the Worker asks the government API itself',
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
    problems = {'no-backup': problem('unavailable'), 'ecfr': problem('pass-through'),
                'usaspending': problem('container'), 'other': problem('previous')}
    state = {}
    failures, warnings = hc.judge_origins(problems, state, now=t0)
    assert set(failures) == {'no-backup'}
    assert set(warnings) == {'ecfr', 'usaspending', 'other'}
    failures, warnings = hc.judge_origins(problems, state, now=t0 + timedelta(minutes=30))
    assert set(failures) == {'no-backup'}
    failures, warnings = hc.judge_origins(problems, state, now=t0 + timedelta(hours=1))
    assert set(failures) == set(problems) and not warnings
    assert 'for 1.0h' in failures['ecfr']
    # A recovered service is forgotten; a changed kind starts its own clock.
    problems = {'ecfr': problem('container')}
    failures, warnings = hc.judge_origins(problems, state, now=t0 + timedelta(hours=2))
    assert set(state) == {'ecfr'} and set(warnings) == {'ecfr'} and not failures


def test_grants_gov_attachments_fail_only_when_stale_past_the_next_run(monkeypatch, tmp_path, capsys):
    from datetime import datetime, timedelta, timezone
    hc = _health_check()
    services = {slug: {'endpoint': f'https://{slug}.example/mcp', 'origin': 'x'} for slug in ('grants-gov', 'ecfr')}
    told, key = {}, hc.GRANTS_GOV_ATTACHMENTS

    def problem(**answer):
        told.clear()
        told.update({'status': 'ok', 'release_sha': 'a' * 40, 'origin_release': 'current'} | answer)
        return hc.check_origins(list(services), services).get(key)

    monkeypatch.setattr(hc, 'worker_health', lambda url: (200, 'origin', dict(told)))
    fine = {'status': 'ok', 'last_read_at': '2026-12-30T11:20:00Z', 'based_on_file_date': '2026-12-30'}
    assert problem() is None and problem(attachments=None) is None  # a Worker from before the field
    assert problem(attachments=fine) is None
    stale = problem(attachments=fine | {'status': 'stale'})
    assert 'stale: last read 2026-12-30T11:20:00Z, from the 2026-12-30 file' in stale['why']
    missing = problem(attachments={'status': 'missing', 'last_read_at': None, 'based_on_file_date': None})
    assert 'missing: last read never' in missing['why']
    # Quiet until the next run has had its chance, also when stale turns into missing meanwhile.
    t0, state = datetime(2026, 12, 30, 17, 0, tzinfo=timezone.utc), {}
    for hours, found, failed in ((0, stale, False), (19, missing, False), (20, stale, True)):
        failures, warnings = hc.judge_origins({key: found}, state, now=t0 + timedelta(hours=hours))
        assert (key in failures, key in warnings) == (failed, not failed)
    # One check that could not reach the service does not start the clock again.
    hc.judge_origins({'grants-gov': {'kind': 'unreachable', 'users': 'u', 'why': 'w'}}, state, now=t0 + timedelta(hours=20))
    assert key in hc.judge_origins({key: stale}, state, now=t0 + timedelta(hours=21))[0]
    assert hc.judge_origins({}, state, now=t0 + timedelta(hours=22)) == ({}, {}) and state == {}

    # The whole monitor: its own row and headline, and since when is kept between runs.
    monkeypatch.setattr(hc, 'RETRY_WAITS', (0,))
    monkeypatch.setattr(hc, 'check', lambda slug, service: 'ok')
    monkeypatch.setattr(hc, 'check_origins', lambda slugs, services: {key: stale})
    file = tmp_path / 'origin-state.json'
    monkeypatch.setattr(sys, 'argv', ['check_hosted_health.py', 'grants-gov', '--status', str(tmp_path / 'status.json'), '--origin-state', str(file)])
    assert hc.main() == 0
    assert f'| {key} | warning |' in capsys.readouterr().out
    file.write_text(json.dumps({key: {'kind': 'attachments', 'since': (datetime.now(timezone.utc) - timedelta(hours=21)).isoformat()}}))
    assert hc.main() == 1
    out = capsys.readouterr().out
    assert f'| {key} | **FAILED** |' in out and 'attachments stale' in out
    assert json.loads(file.read_text())[key]['kind'] == 'attachments'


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
    monkeypatch.setattr(cfg, 'deployed_release', lambda slug, sha: None)  # /health unreadable: the tag order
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


def _configure_module():
    spec = importlib.util.spec_from_file_location('configure_hosted_image', ROOT / 'scripts/configure_hosted_image.py')
    cfg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cfg)
    return cfg


def test_release_previous_sha_is_the_release_of_the_worker_it_replaces(tmp_path, monkeypatch):
    cfg = _configure_module()
    (tmp_path / 'deploy').mkdir()
    (tmp_path / 'deploy/services.json').write_text(json.dumps({'ecfr': {'endpoint': 'https://ecfr.example/mcp'}}))
    monkeypatch.setattr(cfg, 'ROOT', tmp_path)
    new, old, older = 'a' * 40, 'b' * 40, 'c' * 40
    seen = []

    def health(body):
        def fetch(url):
            seen.append(url)
            if isinstance(body, Exception):
                raise body
            return body
        return fetch

    # The Worker deployed now runs `old`: that is exactly what the Origin runs until it follows.
    assert cfg.deployed_release('ecfr', new, health({'worker_release_sha': old, 'worker_previous_release_sha': older})) == old
    assert seen == ['https://ecfr.example/health']
    # A redeploy of the same release keeps the Worker's own previous release.
    assert cfg.deployed_release('ecfr', new, health({'worker_release_sha': new, 'worker_previous_release_sha': old})) == old
    # Unknown: unreadable, not JSON, no or malformed field, or no such service.
    assert cfg.deployed_release('ecfr', new, health(OSError('down'))) is None
    assert cfg.deployed_release('ecfr', new, health(['x'])) is None
    assert cfg.deployed_release('ecfr', new, health({'worker_release_sha': 'development'})) is None
    assert cfg.deployed_release('ecfr', new, health({'worker_release_sha': new})) is None
    assert cfg.deployed_release('usaspending', new, health({'worker_release_sha': old})) is None


def test_release_configure_uses_the_deployed_worker_and_refuses_a_superseded_release(tmp_path, monkeypatch):
    import subprocess
    cfg = _configure_module()
    repo = tmp_path / 'repo'
    repo.mkdir()
    env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
    run = lambda *a, **e: subprocess.run(['git', '-C', str(repo), *a], check=True, capture_output=True, text=True,
                                         env={**env, **e}).stdout.strip()
    run('init', '-q')
    shas = []
    for i, tag in enumerate(['ecfr/v1.0.0', 'ecfr/v1.0.1']):
        date = f'2026-12-1{i} 12:00:00 +0000'
        run('commit', '-q', '--allow-empty', '-m', tag, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        shas.append(run('rev-parse', 'HEAD'))
        run('tag', '-a', '-m', tag, tag, GIT_COMMITTER_DATE=date)
    (repo / 'deploy/ecfr').mkdir(parents=True)
    (repo / 'deploy/ecfr/wrangler.jsonc').write_text(json.dumps({
        'name': 'ecfr-mcp', 'account_id': 'acct', 'env': {'production': {'name': 'ecfr-mcp', 'vars': {'ORIGIN_URL': 'https://o'}}}}))
    monkeypatch.setattr(cfg, 'ROOT', repo)
    deployed = 'd' * 40  # not a tag at all: a Worker deployed by hand
    monkeypatch.setattr(cfg, 'deployed_release', lambda slug, sha: deployed)
    monkeypatch.setattr(sys, 'argv', ['configure_hosted_image.py', 'ecfr', shas[1]])
    cfg.main()
    vars_ = json.loads((repo / 'deploy/ecfr/wrangler.release.json').read_text())['env']['production']['vars']
    assert vars_['RELEASE_SHA'] == shas[1] and vars_['PREVIOUS_RELEASE_SHA'] == deployed
    # A newer tag of the service exists: the older release is never deployed over it.
    monkeypatch.setattr(sys, 'argv', ['configure_hosted_image.py', 'ecfr', shas[0]])
    with pytest.raises(SystemExit, match='newer release tag'):
        cfg.main()
    monkeypatch.setattr(sys, 'argv', ['configure_hosted_image.py', 'ecfr', shas[0], '--allow-superseded'])
    cfg.main()


def test_origin_update_follows_the_worker_hosts_in_services_json():
    """update.sh reads each Origin-backed service's Worker /health from deploy/services.json."""
    services = json.loads((ROOT / 'deploy/services.json').read_text())
    update = (ROOT / 'deploy/origin/update.sh').read_text()
    assert 'deploy/services.json' in update and 'worker_release_sha' in update
    slugs = re.search(r'^all_slugs=\((.*)\)$', update, re.M).group(1).split()
    for slug in slugs:
        assert services[slug].get('origin') and services[slug]['endpoint'].endswith('/mcp'), slug
    unit = (ROOT / 'deploy/origin/mcp-origin-update.service').read_text()
    assert 'SuccessExitStatus=3' in unit and 'TimeoutStartSec=30min' in unit


def test_release_plan_refuses_some_hosted_services_on_an_all_service_tag():
    rp = _release_plan()
    with pytest.raises(SystemExit, match='Origin rebuilds them all'):
        rp.plan('ecfr', 'refs/tags/v1.0.33')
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
    expected_labels = ['sam-gov', *services.keys(), 'usaspending-copy', 'sam-loads', 'usage-data']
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

    def fake_copy(svcs):
        barrier.wait()
        return 'copy-ok'

    def fake_loads():
        barrier.wait()
        return 'loads-ok'

    monkeypatch.setattr(hc, 'check_usaspending_copy', fake_copy)
    monkeypatch.setattr(hc, 'check_sam_loads', fake_loads)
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


def test_hosted_only_service_is_verified_by_its_commit(tmp_path, monkeypatch, capsys):
    state = setup_service(tmp_path, monkeypatch, ["1.4.0"])
    (tmp_path / "deploy/services.json").write_text(json.dumps({"demo": {"endpoint": "https://example.test/mcp"}}))
    verifier.main()
    assert state["initializations"] == 1 and state["tools_lists"] == 1
    assert "Verified demo: 1.4.0, commit new-sha" in capsys.readouterr().out


def test_ready_version_still_rejects_unexpected_instructions(tmp_path, monkeypatch):
    state = setup_service(tmp_path, monkeypatch, ["2.0.0"], instructions="unexpected")
    with pytest.raises(AssertionError, match="instructions"):
        verifier.main()
    assert state["tools_lists"] == 0


def test_hosted_tools_replace_local_definitions_in_the_published_list(tmp_path, monkeypatch):
    setup_service(tmp_path, monkeypatch, ["2.0.0"])
    local = {"name": "lookup", "description": "local"}
    (tmp_path / "deploy/demo/tools-contract.json").write_text(json.dumps([local]))
    (tmp_path / "deploy/demo/tools-hosted.json").write_text(json.dumps([{"name": "lookup", "description": "hosted"}]))
    served = {"tools": [{"name": "lookup", "description": "hosted"}]}
    original = verifier.request
    monkeypatch.setattr(verifier, "request", lambda url, payload=None, **kw: {"result": served} if payload and payload["method"] == "tools/list" else original(url, payload, **kw))
    verifier.main()
    served["tools"] = [local]
    with pytest.raises(AssertionError, match="Published tool definitions differ"):
        verifier.main()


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


def _sam_native_stub(hist_loaded_at='2026-12-15T07:53:34Z', *, latest_posted='2026-12-14', att=None,
                     exclusions='2026-12-14', entities='2026-12-06', loaded_at='2026-12-15T06:20:18Z'):
    def request(url, payload=None):
        if url.endswith('/health'):
            return {'status': 'ok', 'release_sha': '402470b6aecfb45f'}
        if url.endswith('/mcp'):
            if payload['method'] == 'tools/call':
                assert payload['params']['name'] == 'get_data_status'
                return {'result': {'structuredContent': {'exclusions': {'file_date': exclusions},
                                                         'entities': {'file_date': entities}}}}
            return {'result': {'serverInfo': {'version': '1.3.18'}}}
        if '/api/explorer/overview' in url:
            hist = {'archived_latest_versions': 1_673_021, 'latest_posted_date': latest_posted}
            if hist_loaded_at is not None:
                hist['loaded_at'] = hist_loaded_at
            return {
                'status': {'loaded_at': loaded_at, 'history': hist},
                'totals': {'archived': 1_673_021},
            }
        if '/api/explorer/attachments-status' in url:
            return att or {'ok': True, 'last_run_at': '2026-12-15T10:00:00Z', 'newest_posted_date': '2026-12-14',
                           'key_days_left': 73, 'key_expires': '2027-02-28'}
        return {'results': []}
    return request


def test_sam_native_health_alerts_on_stale_or_missing_archive_loaded_at(monkeypatch):
    from datetime import datetime, timezone

    hc = _health_check()
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(hc._verify, 'request', _sam_native_stub('2026-12-15T07:53:34Z'))
    detail = hc.check_sam_native('https://sam.example', now=now)
    assert '1,673,021 archived warm (fresh (4.1h old), newest as of 2026-12-14)' in detail
    assert 'exclusions file 2026-12-14; entities as of 2026-12-06' in detail

    monkeypatch.setattr(hc._verify, 'request', _sam_native_stub('2026-12-12T00:00:00Z'))
    with pytest.raises(hc.DataStale, match='SAM 6-year archive'):
        hc.check_sam_native('https://sam.example', now=now)

    monkeypatch.setattr(hc._verify, 'request', _sam_native_stub(None))
    with pytest.raises(hc.DataStale, match='SAM 6-year archive missing freshness timestamp'):
        hc.check_sam_native('https://sam.example', now=now)

    # Loaded on time, but no newly posted notice reached the archive.
    monkeypatch.setattr(hc._verify, 'request', _sam_native_stub(latest_posted='2026-12-09'))
    with pytest.raises(hc.DataStale, match='SAM 6-year archive newest posted notice up to date as of 2026-12-09'):
        hc.check_sam_native('https://sam.example', now=now)


def test_sam_native_posted_dates_count_working_days(monkeypatch):
    import ast
    from datetime import date, datetime, timedelta, timezone
    hc = _health_check()

    def check(newest, now):
        ran = now.strftime('%Y-%m-%dT%H:%M:%SZ')
        today = now.date().isoformat()
        monkeypatch.setattr(hc._verify, 'request', _sam_native_stub(
            ran, latest_posted=today, exclusions=(now.date() - timedelta(days=1)).isoformat(), entities=today, loaded_at=ran,
            att={'ok': True, 'last_run_at': ran, 'newest_posted_date': newest, 'key_days_left': 60}))
        return hc.check_sam_native('https://sam.example', now=now)

    # Christmas Day (a Friday) and the weekend do not count: December 24 is 2 days old on Tuesday the 29th.
    assert 'attachments newest extracted as of 2026-12-24' in check('2026-12-24', datetime(2026, 12, 29, 7, tzinfo=timezone.utc))
    with pytest.raises(hc.DataStale, match='as of 2026-12-24 .3d old, limit 2d'):
        check('2026-12-24', datetime(2026, 12, 30, 7, tzinfo=timezone.utc))
    # Across New Year.
    assert check('2026-12-31', datetime(2027, 1, 3, 7, tzinfo=timezone.utc))
    # Other dated checks still count every day.
    with pytest.raises(hc.DataStale, match='3d old'):
        hc._check_date_age_days('x', '2026-12-24', 2, now=datetime(2026, 12, 27, 7, tzinfo=timezone.utc))

    # The attachments job keeps its own copy of the holiday list; the two must agree.
    tree = ast.parse((ROOT / 'deploy/origin/sam-attachments/sync.py').read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'federal_holidays')
    job = {'date': date, 'timedelta': timedelta}
    exec(compile(ast.Module([fn], []), 'sync.py', 'exec'), job)
    for year in range(2026, 2040):
        assert job['federal_holidays'](year) == hc.federal_holidays(year)


def test_sam_native_attachments_fresh_by_newest_extracted_posted_date_not_run_time(monkeypatch):
    from datetime import datetime, timezone
    hc = _health_check()
    now = datetime(2026, 12, 19, 7, 0, tzinfo=timezone.utc)
    stub = lambda att: _sam_native_stub('2026-12-19T06:21:20Z', latest_posted='2026-12-18', att=att,
                                        exclusions='2026-12-18', loaded_at='2026-12-19T06:16:26Z')
    # December 2026: the job ran every 4 hours and said ok, but extracted nothing new.
    silent = {'ok': True, 'last_run_at': '2026-12-19T04:30:38Z', 'newest_posted_date': '2026-12-15', 'key_days_left': 71}
    monkeypatch.setattr(hc._verify, 'request', stub(silent))
    with pytest.raises(hc.DataStale, match='SAM attachments newest extracted notice up to date as of 2026-12-15'):
        hc.check_sam_native('https://sam.example', now=now)
    # A status from before the job reported newest_posted_date also fails, naming the field.
    monkeypatch.setattr(hc._verify, 'request', stub({**silent, 'newest_posted_date': None}))
    with pytest.raises(hc.DataStale, match='SAM attachments newest extracted notice missing freshness date'):
        hc.check_sam_native('https://sam.example', now=now)
    monkeypatch.setattr(hc._verify, 'request', stub({**silent, 'newest_posted_date': '2026-12-18'}))
    assert 'attachments newest extracted as of 2026-12-18' in hc.check_sam_native('https://sam.example', now=now)
    # A job that stopped running is still caught by its run time.
    monkeypatch.setattr(hc._verify, 'request', stub({**silent, 'newest_posted_date': '2026-12-18',
                                                     'last_run_at': '2026-12-18T16:00:00Z'}))
    with pytest.raises(hc.DataStale, match='SAM attachments run last updated 15.0h ago'):
        hc.check_sam_native('https://sam.example', now=now)
    monkeypatch.setattr(hc._verify, 'request', stub({**silent, 'ok': False, 'last_error': 'processed 9 changed notices but uploaded 0'}))
    # The Origin's own alarm emails a job that reports a problem; a second email from here would repeat it.
    assert 'uploaded 0' in hc.check_sam_native('https://sam.example', now=now)


@pytest.mark.parametrize('now, exclusions, entities, error', [
    # The 18th's exclusions file posts ~12:15-16:15 UTC on the 18th: still fine at 12:00 on the 19th,
    # when the Worker's own midnight-based stale flag has already flipped.
    ('2026-12-19T12:00:00', '2026-12-18', '2026-12-06', None),
    ('2026-12-20T04:59:00', '2026-12-18', '2026-12-06', None),
    ('2026-12-20T05:01:00', '2026-12-18', '2026-12-06', 'SAM exclusions file 2026-12-18 is 36.0h past its usual 17:00 UTC'),
    ('2026-12-19T12:00:00', None, '2026-12-06', 'SAM exclusions missing file date'),
    ('2027-01-15T12:00:00', '2027-01-15', '2026-12-06', 'SAM entities up to date as of 2026-12-06 \\(40d old'),
    ('2027-01-16T12:00:00', '2027-01-15', '2026-12-06', 'SAM entities up to date as of 2026-12-06 \\(41d old'),
])
def test_sam_exclusions_and_entities_freshness(monkeypatch, now, exclusions, entities, error):
    from datetime import datetime, timezone
    hc = _health_check()
    when = datetime.fromisoformat(now).replace(tzinfo=timezone.utc)
    monkeypatch.setattr(hc._verify, 'request', _sam_native_stub(exclusions=exclusions, entities=entities))
    if error is None or '40d old' in error:
        assert 'exclusions file' in hc.sam_public_freshness('https://sam.example', now=when)
    else:
        with pytest.raises(hc.DataStale, match=error):
            hc.sam_public_freshness('https://sam.example', now=when)


def _copy_answer(headers, results=({'Award ID': 'X'},), is_error=False, status=200):
    def request(url, payload):
        assert url == 'https://usaspending.example/mcp'
        assert payload['params']['name'] == 'lookup_piid' and set(payload['params']['arguments']) == {'piid', 'limit'}
        result = {'isError': True, 'content': [{'type': 'text', 'text': 'HTTP 503: down'}]} if is_error else \
            {'structuredContent': {'match': 'exact', 'results': list(results)}}
        return status, headers, {'jsonrpc': '2.0', 'id': 1, 'result': result}
    return request


def test_usaspending_copy_check_requires_the_origin_copy_to_answer():
    hc = _health_check()
    services = {'usaspending': {'endpoint': 'https://usaspending.example/mcp'}}
    copy = {'x-1102tools-backend': 'origin', 'x-1102tools-answer': 'copy', 'x-1102tools-cache': 'miss',
            'x-1102tools-copy-ms': '24'}
    assert 'answered by the Origin copy in 24 ms' in hc.check_usaspending_copy(services, 0, _copy_answer(copy), set())
    with pytest.raises(hc.CopyNotAnswering, match='answered by live'):
        hc.check_usaspending_copy(services, 0, _copy_answer({**copy, 'x-1102tools-answer': 'live'}), set())
    with pytest.raises(hc.CopyNotAnswering, match='found nothing'):
        hc.check_usaspending_copy(services, 0, _copy_answer(copy, results=()), set())
    with pytest.raises(hc.UpstreamDown):
        hc.check_usaspending_copy(services, 0, _copy_answer(copy, is_error=True), set())
    with pytest.raises(hc.ServiceDown, match='HTTP 502'):
        hc.check_usaspending_copy(services, 0, _copy_answer(copy, status=502), set())
    # A fallback backend proves nothing about the copy; the Origin rows report it.
    assert 'not the Origin' in hc.check_usaspending_copy(services, 0, _copy_answer({**copy, 'x-1102tools-backend': 'container'}), set())


def test_usaspending_copy_check_never_passes_on_a_cached_answer():
    """Owner-requested fix (2026-12-21): a retry in the same 30-minute slot asked the same question, got the
    edge-cached answer, and passed ("copy not exercised this run" marked ok)."""
    hc = _health_check()
    services = {'usaspending': {'endpoint': 'https://usaspending.example/mcp'}}
    copy = {'x-1102tools-backend': 'origin', 'x-1102tools-answer': 'copy', 'x-1102tools-cache': 'miss',
            'x-1102tools-copy-ms': '24'}
    edge_hit = {'x-1102tools-backend': 'edge-cache', 'x-1102tools-answer': 'copy', 'x-1102tools-cache': 'hit'}
    origin_hit = {**copy, 'x-1102tools-origin-cache': 'hit'}
    for hit in (edge_hit, {**copy, 'x-1102tools-cache': 'hit'}, origin_hit):
        with pytest.raises(hc.CopyNotAnswering, match='came from an answer cache'):
            hc.check_usaspending_copy(services, 0, _copy_answer(hit), set())
    # A cached first question: another, different question is asked, and the copy's answer passes.
    seen = []
    def first_cached(url, payload):
        seen.append((payload['params']['arguments']['piid'], payload['params']['arguments']['limit']))
        return _copy_answer(edge_hit if len(seen) == 1 else copy)(url, payload)
    detail = hc.check_usaspending_copy(services, 0, first_cached, set())
    assert 'answered by the Origin copy' in detail and 'after 1 cached' in detail
    assert len(set(seen)) == 2
    # The retry in the same run never repeats a question already asked (it would be cached).
    asked = set()
    hc.check_usaspending_copy(services, 0, _copy_answer(copy), asked)
    again = []
    def record(url, payload):
        again.append((payload['params']['arguments']['piid'], payload['params']['arguments']['limit']))
        return _copy_answer(copy)(url, payload)
    hc.check_usaspending_copy(services, 0, record, asked)
    assert again and again[0] not in {hc.copy_question(0)}
    assert len({hc.copy_question(0, k) for k in range(250)}) == 250


def test_usaspending_copy_question_rotates_past_the_answer_caches():
    hc = _health_check()
    slots_per_day = 48
    questions = [hc.copy_question(1800 * n) for n in range(5 * slots_per_day)]
    assert len(set(questions)) == len(questions)  # no repeat within 5 days of 30-minute slots
    assert len(set(hc.COPY_PIIDS)) == len(hc.COPY_PIIDS) == 50


def test_sam_loads_dead_man_reads_the_load_job_not_the_run(monkeypatch):
    from datetime import datetime, timezone
    hc = _health_check()
    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    runs = {'workflow_runs': [{'id': 3, 'created_at': '2026-12-19T10:15:00Z'},
                              {'id': 2, 'created_at': '2026-12-19T08:15:00Z'},
                              {'id': 1, 'created_at': '2026-12-19T06:15:00Z'}]}
    jobs = {3: 'failure', 2: 'success', 1: 'success'}

    def github(path, token):
        assert token == 't'
        if path.startswith('repos/o/r/actions/workflows/sam-opportunities-load.yml/runs'):
            return runs
        run_id = int(path.split('/')[5])
        return {'jobs': [{'name': 'load', 'conclusion': jobs[run_id], 'completed_at': f'2026-12-19T{6 + 2 * (run_id - 1):02d}:20:00Z'},
                         {'name': 'alert / track', 'conclusion': 'success'}]}
    # The newest run's load failed (its run still says success); the one before loaded 3.7h ago.
    assert hc.check_sam_loads('o/r', 't', now, github) == 'fresh (3.7h old)'
    jobs[2] = 'failure'
    with pytest.raises(hc.LoadsStopped, match='scheduler Worker'):
        hc.check_sam_loads('o/r', 't', now, github)  # newest success 5.7h ago
    jobs[1] = 'failure'
    with pytest.raises(hc.LoadsStopped, match='no successful load in the last 3'):
        hc.check_sam_loads('o/r', 't', now, github)
    monkeypatch.delenv('GH_TOKEN', raising=False)
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    monkeypatch.delenv('GITHUB_REPOSITORY', raising=False)
    assert hc.check_sam_loads().startswith('not checked')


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


def _gate():
    import importlib.util
    spec = importlib.util.spec_from_file_location('hosted_live_gate', ROOT / 'scripts/hosted_live_gate.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hosted_gate_never_puts_a_worker_back(monkeypatch):
    gate = _gate()
    old, live, new, other = 'a' * 40, 'b' * 40, 'c' * 40, 'd' * 40
    order = [old, live, new]  # one line of history; other is off it
    monkeypatch.setattr(gate, 'known', lambda sha: sha in (old, live, new, other))
    monkeypatch.setattr(gate, 'is_ancestor', lambda a, b: a in order and b in order and order.index(a) <= order.index(b))
    read = lambda url: {'worker_release_sha': live, 'release_sha': live}
    assert gate.decide('ecfr', new, False, read)[0] is True
    assert gate.decide('ecfr', old, False, read)[0] is False  # a package tag behind the fast lane
    assert gate.decide('ecfr', other, False, read)[0] is False
    assert gate.decide('ecfr', live, False, read)[0] is False  # tag on the live commit: nothing to deploy
    assert gate.decide('ecfr', live, True, read)[0] is True  # a fast-lane dispatch redeploys
    assert gate.decide('sam-gov', old, False, read)[0] is False

    def unreadable(url):
        raise OSError('down')
    assert gate.decide('ecfr', old, False, unreadable)[0] is True  # unknown: deploy, as before


def test_hosted_fast_lane_plans_only_workers_whose_inputs_changed(monkeypatch):
    gate = _gate()
    live, new = 'b' * 40, 'c' * 40
    monkeypatch.setattr(gate, 'known', lambda sha: sha in (live, new))
    monkeypatch.setattr(gate, 'is_ancestor', lambda a, b: (a, b) in {(live, new), (live, live), (new, new)})
    monkeypatch.setattr(gate, 'changed', lambda base, sha, paths: 'deploy/ecfr' in paths and base == live)
    read = lambda url: {'worker_release_sha': live, 'release_sha': live}
    assert gate.plan(new, None, read) == ['ecfr']
    monkeypatch.setattr(gate, 'changed', lambda base, sha, paths: 'deploy/grants-gov' in paths and base == live)
    assert gate.plan(new, None, read) == ['grants-gov']
    assert 'usaspending' not in gate.FAST_LANE  # its container image ships only from publish-pypi.yml


def test_hosted_fast_deploy_workflow_shape():
    workflow = yaml.safe_load((ROOT / '.github/workflows/hosted-fast-deploy.yml').read_text())
    on = workflow[True] if True in workflow else workflow['on']
    assert on['push'] == {'branches': ['main']}
    deploy = workflow['jobs']['deploy']
    assert deploy['environment'] == 'cloudflare-production'
    assert deploy['concurrency']['cancel-in-progress'] is False
    assert 'mcp-production-deploy-' in deploy['concurrency']['group'] and 'mcp-production-release' in deploy['concurrency']['group']
    token_steps = [s['name'] for s in deploy['steps'] if 'CLOUDFLARE_API_TOKEN' in str(s.get('env', {}))]
    assert token_steps == ['Deploy to Cloudflare production', 'Roll back to the previous Worker version']
    text = (ROOT / '.github/workflows/hosted-fast-deploy.yml').read_text()
    assert '--allow-superseded' in text and 'wrangler rollback' in text
    commands = ' '.join(str(s.get('run', '')) + str(s.get('uses', ''))
                        for job in workflow['jobs'].values() for s in job['steps']).lower()
    for absent in ('pypa/', 'mcp-publisher', 'wait_for_origin_release', 'pytest', 'npm test', 'containers push'):
        assert absent not in commands
    publish = yaml.safe_load((ROOT / '.github/workflows/publish-pypi.yml').read_text())
    steps = publish['jobs']['deploy-hosted']['steps']
    deploy_step = next(s for s in steps if s.get('name') == 'Deploy verified service to Cloudflare')
    assert deploy_step['if'] == "steps.gate.outputs.deploy == 'true'"

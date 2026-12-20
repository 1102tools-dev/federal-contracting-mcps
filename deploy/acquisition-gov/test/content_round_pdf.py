"""Small saved PDF loader recording and Python expectations for Worker regressions."""
import importlib.util
import json
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('loader', ROOT / 'scripts/load_acquisition_gov.py')
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)
sys.path.insert(0, str(ROOT / 'servers/acquisition-gov-mcp/src'))
from acquisition_gov_mcp._errors import plain_warnings  # noqa: E402  (tools show warnings in plain words)
body = (ROOT / 'servers/acquisition-gov-mcp/tests/fixtures/content-round' / f'{sys.argv[1]}.pdf').read_bytes()
parsed = loader.parse_pdf(body)


def shown(expected):
    """read_pdf's (text, status, warnings, ...) with the warnings as the tool shows them."""
    expected = list(expected)
    expected[2] = plain_warnings(expected[2])
    return expected


print(json.dumps({'sql': '\n'.join(loader.doc_statements('content-round-sample', parsed)),
                 'ranges': [{'start': start, 'end': end, 'expected': shown(loader.read_pdf(body, start, end))}
                            for start, end in ((1, 3), (1, 1), (2, 2), (3, 3))]}))

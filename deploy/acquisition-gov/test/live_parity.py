"""The copy's parse of saved pages, for the pass-through parity test (test/live.test.ts).

Reads a JSON list of {name, kind: index|html, file, url?, part?, resource?} and
prints {name: parsed} as scripts/load_acquisition_gov.py stores each page:
parse_index (with its agency table) or parse_html. Files may be gzipped.

    python deploy/acquisition-gov/test/live_parity.py SPECS.json
"""
from __future__ import annotations

import gzip, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "scripts"))
import load_acquisition_gov as loader  # noqa: E402


def parse(spec: dict) -> dict:
    body = Path(spec["file"]).read_bytes()
    if spec["file"].endswith(".gz"):
        body = gzip.decompress(body)
    if spec["kind"] == "index":
        parsed = loader.parse_index(body, spec["url"])
        if "parts" in parsed:
            parsed["info"]["agencies"] = loader.agency_table(parsed["parts"])
        return parsed
    return loader.parse_html(body, spec.get("part"), resource=spec.get("resource"))


if __name__ == "__main__":
    specs = json.loads(Path(sys.argv[1]).read_text())
    print(json.dumps({spec["name"]: parse(spec) for spec in specs}, ensure_ascii=False))

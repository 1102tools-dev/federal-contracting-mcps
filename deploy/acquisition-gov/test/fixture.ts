// The fixture copy the tests read: the small recording test/fixture_recording.py
// writes, and the SQLite database scripts/load_acquisition_gov.py --replay
// builds from it. ACQ_TEST_REC and ACQ_TEST_DB name ones already built (the
// hosted tests workflow builds both); otherwise they are built here with
// ACQ_PYTHON, the package's .venv, or `uv run` in the package's project.
import {execFileSync} from "node:child_process";
import {existsSync, mkdtempSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";

export const ROOT = fileURLToPath(new URL("../../../", import.meta.url));
const PROJECT = join(ROOT, "servers/acquisition-gov-mcp");

/** The package's Python, as a command and its leading arguments. */
export function python(): string[] {
  const venv = join(PROJECT, ".venv/bin/python");
  return process.env.ACQ_PYTHON ? [process.env.ACQ_PYTHON]
    : existsSync(venv) ? [venv] : ["uv", "run", "--frozen", "--python", "3.12", "--project", PROJECT, "python"];
}

/** Runs a Python script with the package importable and OCR off, as CI loads the fixture copy. */
export function runPython(args: string[], output = false): string {
  const [command, ...prefix] = python();
  return execFileSync(command, [...prefix, ...args], {
    stdio: ["ignore", output ? "pipe" : "ignore", "inherit"], maxBuffer: 1 << 30,
    env: {...process.env, PYTHONPATH: join(PROJECT, "src"), ACQUISITION_GOV_PDF_OCR: "0"},
  })?.toString() ?? "";
}

let recording: string | undefined;
/** The recording's directory (manifest.json and bodies/). */
export function fixtureRecording(): string {
  if (recording) return recording;
  if (process.env.ACQ_TEST_REC) return recording = process.env.ACQ_TEST_REC;
  const dir = join(mkdtempSync(join(tmpdir(), "acquisition-gov-rec-")), "rec");
  runPython([join(ROOT, "deploy/acquisition-gov/test/fixture_recording.py"), dir]);
  return recording = dir;
}

let database: string | undefined;
/** The fixture copy's SQLite file. */
export function fixtureDatabase(): string {
  if (database) return database;
  if (process.env.ACQ_TEST_DB) return database = process.env.ACQ_TEST_DB;
  const path = join(mkdtempSync(join(tmpdir(), "acquisition-gov-")), "d1.sqlite");
  // Loaded without OCR, as CI loads it: scripts/parity.py compares with the Python server, which never OCRs.
  runPython([join(ROOT, "scripts/load_acquisition_gov.py"), "--local", path, "--replay", fixtureRecording()]);
  return database = path;
}

// find_recent_changes and get_corrections: the saved lists (src/lists.ts)
// against eCFR live. Each case in test/lists-cases.json is answered twice: from
// the saved lists file and the copy's titles table, exactly as the origin
// server answers it, and by the live code calling ecfr.gov. Prints one line per
// case: identical, different (with a diff), or passed (the lists would send
// it to eCFR live; a case marked "expect": "pass" must pass, and any other
// pass is reported too). Exits 1 on any difference or unexpected verdict.
//
//   node scripts/compare-lists.ts <ecfr-lists.json> <ecfr.sqlite> [--cases FILE] [--only TEXT] [--gap SECONDS] [--json FILE]
//
// A case's since_days_ago becomes since_date that many days before today
// (UTC), so the cases stay inside the saved window. Run it right after a lists
// run (`ecfr-copy-sync.sh lists`): eCFR may publish a correction during the
// day, and a version eCFR issued after the copy's last hourly refresh is
// passed to live only once the copy sees it. eCFR gets one request every
// --gap seconds (default 1).
import {readFileSync, writeFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {answerFromLists, type SavedLists} from "../src/lists.ts";
import {callLiveTool, type FetchFn} from "../src/live.ts";
import {parseJson} from "../src/pyjson.ts";
import {d1} from "../test/d1.ts";

const argv = process.argv.slice(2);
const option = (name: string) => {
  const i = argv.indexOf(name);
  if (i < 0) return undefined;
  const value = argv[i + 1];
  argv.splice(i, 2);
  return value;
};
const casesFile = option("--cases") ?? new URL("../test/lists-cases.json", import.meta.url).pathname;
const only = option("--only");
const gap = Number(option("--gap") ?? "1") * 1000;
const report = option("--json");
const [listsFile, copyFile] = argv;
if (!listsFile || !copyFile) {
  console.error("usage: node scripts/compare-lists.ts <ecfr-lists.json> <ecfr.sqlite> [--cases FILE] [--only TEXT] [--gap SECONDS] [--json FILE]");
  process.exit(2);
}

const lists = parseJson(readFileSync(listsFile, "utf8")) as SavedLists;
const db = d1(new DatabaseSync(copyFile, {readOnly: true}));
let last = 0;
const paced: FetchFn = async (input, init) => {
  const wait = last + gap - Date.now();
  if (wait > 0) await new Promise(resolve => setTimeout(resolve, wait));
  last = Date.now();
  return await fetch(input, init);
};

type Case = {name: string; tool: string; arguments: Record<string, unknown> & {since_days_ago?: number}; expect?: "pass"};
const cases = (JSON.parse(readFileSync(casesFile, "utf8")) as Case[]).filter(c => !only || c.name.includes(only));
const today = Date.now();
const counts = {identical: 0, different: 0, passed: 0, unexpected: 0};
const results: {name: string; verdict: string; reason?: string}[] = [];
for (const c of cases) {
  const args: Record<string, unknown> = {...c.arguments};
  if (typeof args.since_days_ago === "number") {
    args.since_date = new Date(today - args.since_days_ago * 86_400_000).toISOString().slice(0, 10);
    delete args.since_days_ago;
  }
  const local = await answerFromLists(c.tool, args, {LISTS: () => lists, DB: db as any});
  let verdict: string;
  let reason: string | undefined;
  let diff: string[] = [];
  if ("reason" in local) {
    reason = local.reason;
    verdict = c.expect === "pass" ? "passed" : "unexpected";
    counts[verdict === "passed" ? "passed" : "unexpected"]++;
  } else if (c.expect === "pass") {
    verdict = "unexpected";
    reason = "answered from the lists, expected to pass to live";
    counts.unexpected++;
  } else {
    const live = await callLiveTool(c.tool, args, paced);
    const a = String((local.result.content as any[])[0].text);
    const b = String((live.content as any[])[0].text);
    verdict = a === b && local.result.isError === live.isError ? "identical" : "different";
    counts[verdict as "identical" | "different"]++;
    if (verdict === "different") {
      const la = a.split("\n"), lb = b.split("\n");
      for (let i = 0; i < Math.max(la.length, lb.length) && diff.length < 40; i++) {
        if (la[i] !== lb[i]) diff.push(`  line ${i + 1}\n    lists: ${la[i] ?? "<none>"}\n    live:  ${lb[i] ?? "<none>"}`);
      }
    }
  }
  results.push({name: c.name, verdict, ...(reason ? {reason} : {})});
  console.log(`${verdict.padEnd(10)} ${c.name}${reason ? ` (${reason})` : ""}`);
  for (const line of diff) console.log(line);
}
if (report) writeFileSync(report, JSON.stringify(results, null, 1) + "\n");
console.log(`${cases.length} cases: ${counts.identical} identical, ${counts.passed} passed to live as expected, `
  + `${counts.different} different, ${counts.unexpected} unexpected.`);
process.exit(counts.different || counts.unexpected ? 1 : 0);

// Run by tests/test_sam_across_notices_origin.py with the address of the origin's query server and the searches to make: each goes
// through the Worker, with no database of its own to fall back on, and one line of JSON says what came of it.
import {handleMessage} from "../src/index.ts";

const [, , address, searches] = process.argv;
const asked: string[] = [];
const none = () => {asked.push("backup"); throw new Error("asked the backup");};
const real = globalThis.fetch;
globalThis.fetch = async (input, init) => {
  const answer = await real(input, init);
  if (!answer.ok) asked.push(`${answer.status} ${await answer.clone().text()}`);
  return answer;
};
const db = {prepare: () => ({bind: () => ({all: async () => none()})}), batch: async () => none()};
const out = [];
for (const args of JSON.parse(searches)) {
  asked.length = 0;
  const trace: any = {};
  const env: any = {DB: db, ENTITY_DB: db, NOTICES_ORIGIN: "on", HISTORY_ORIGIN_URL: address, ORIGIN_SECRET: "x"};
  const answer: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_attachments", arguments: args}}, env, trace);
  const said = answer.result.structuredContent;
  out.push({args, backend: trace.backend ?? null, refused: [...asked], error: said.error ?? null, total: said.total_matches ?? null,
    words: said.results?.[0]?.attachments[0].matches_by_word ?? null, snippets: (said.results ?? []).map(({attachments: [{snippet, passages}]}: any) => snippet ?? passages[0].snippet), notes: said.notes ?? [], ids: (said.results ?? []).map(({notice_id}: any) => notice_id),
    found: (said.results ?? []).map(({notice_id, archived}: any) => [notice_id[0], Boolean(archived)])});
}
process.stdout.write(`\n@@${JSON.stringify(out)}`);

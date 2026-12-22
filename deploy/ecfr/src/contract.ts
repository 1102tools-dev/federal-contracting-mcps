// The tool definitions this server publishes: tools-contract.json (the local
// Python server's definitions, checked by scripts/check_hosted_contract.py)
// with each tool in tools-hosted.json put in place of the one of the same name.
// tools-hosted.json holds what only the hosted server offers: lookup_far_clause
// takes section_ids (up to 10 clauses in one call).
import BASE from "../tools-contract.json" with {type: "json"};
import HOSTED from "../tools-hosted.json" with {type: "json"};

type Tool = (typeof BASE)[number];

const hosted = new Map((HOSTED as unknown as Tool[]).map(t => [t.name, t]));
for (const name of hosted.keys()) {
  if (!BASE.some(t => t.name === name)) throw new Error(`tools-hosted.json names ${name}, which tools-contract.json lacks`);
}

export const CONTRACT: Tool[] = BASE.map(t => hosted.get(t.name) ?? t);

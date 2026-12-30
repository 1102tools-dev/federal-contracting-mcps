// Tool argument checks against tools-contract.json: types, choices, ranges and
// unknown settings, each refused in a plain sentence that says what to send.
// The sentences follow the other hosted servers' wording, which the shared
// tool-call log reads to count the kind of mistake (deploy/shared/edge.ts).
import CONTRACT from "../tools-contract.json" with {type: "json"};
import {PyFloat, parseJson, repr} from "./pyjson.ts";

/** Deliberate tool errors: "Error executing tool <name>: <message>". */
export class ToolError extends Error {}

/** The database holds no finished load: retrying the same read won't help. */
export class DataMissing extends Error {}

export interface Schema {
  type: "string" | "integer" | "boolean" | "array";
  enum?: string[];
  items?: Schema;
  default?: unknown;
  minimum?: number;
  maximum?: number;
  maxLength?: number;
  maxItems?: number;
}

const INT_TEXT = /^[+-]?\d+$/;
/** A line break, a tab, a NUL and the like say nothing in any setting: each is read as a space. */
export const spaced = (text: string): string => text.replace(/\p{Cc}/gu, " ");

/** Funding instruments as the search setting names them, and the code Grants.gov has for each, which summarize_grants gives. */
export const INSTRUMENTS: Record<string, string> = {grant: "G", cooperative_agreement: "CA", procurement_contract: "PC", other: "O"};

/** A value quoted back, cut when long. */
export function quoted(value: unknown): string {
  const text = [...repr(value)];
  return text.length <= 60 ? text.join("") : `${text.slice(0, 40).join("")}...${text.slice(-15).join("")}`;
}

const wrong = (loc: string, kind: string, value: unknown) => new ToolError(`'${loc}' must be ${kind} (got ${quoted(value)}).`);

/** "Closed", "Cooperative Agreement" and "closing-soonest" as the choice's own spelling. */
const choiceKey = (text: string) => text.trim().toLowerCase().replace(/[\s-]+/g, "_");

/** What to send in place of an empty list: leaving a setting out is no filter only when it has no default. */
function emptyList(loc: string, schema: Schema): string {
  const [usual, all] = [schema.default as string[] | undefined, schema.items?.enum ?? []];
  if (!usual) return "Leave it out for no filter.";
  return `Leave it out to search ${usual.join(" and ")} opportunities${all.length > usual.length ? `, or list every one to search all ${loc}: ${JSON.stringify(all).replaceAll(",", ", ")}` : ", which are all it takes"}.`;
}

function check(given: unknown, schema: Schema, loc: string): unknown {
  const value = typeof given === "string" && schema.type !== "array" ? spaced(given) : given;
  switch (schema.type) {
    case "string": {
      // Applicant type codes are numbers with two digits: 7 is "07".
      if (loc === "eligibility" && typeof value === "number" && Number.isSafeInteger(value) && value >= 0) return String(value);
      if (typeof value !== "string") throw wrong(loc, "text", value);
      if (schema.enum) {
        // Kept as the code, so the answer can say how it was read.
        const code = value.trim().toUpperCase();
        if (loc === "funding_instruments" && Object.values(INSTRUMENTS).includes(code)) return code;
        const match = schema.enum.find(choice => choice === choiceKey(value));
        if (!match) throw wrong(loc, `one of: ${schema.enum.join(", ")}`, value);
        return match;
      }
      if (schema.maxLength !== undefined && value.length > schema.maxLength) {
        throw new ToolError(`'${loc}' is longer than ${schema.maxLength} characters. Shorten it.`);
      }
      return value;
    }
    case "integer": {
      const number = (typeof value === "string" && INT_TEXT.test(value.trim())) || typeof value === "bigint" ? Number(value) : value instanceof PyFloat ? value.value : value;
      if (typeof number !== "number" || !(Number.isInteger(number) || Math.abs(number) === Infinity)) throw wrong(loc, "a whole number", value);
      const {minimum, maximum} = schema;
      if (minimum !== undefined && maximum !== undefined && (number < minimum || number > maximum)) throw wrong(loc, `between ${minimum} and ${maximum}`, value);
      if (minimum !== undefined && number < minimum) throw wrong(loc, `at least ${minimum}`, value);
      if (!Number.isSafeInteger(number)) throw new ToolError(`'${loc}' is out of range: the number is too ${number > 0 ? "large" : "small"} (got ${quoted(value)}).`);
      return number;
    }
    case "boolean": {
      const flag = typeof value === "string" ? ({true: true, false: false} as Record<string, boolean>)[value.trim().toLowerCase()] : value;
      if (typeof flag !== "boolean") throw wrong(loc, "true or false", value);
      return flag;
    }
    case "array": {
      let list = value;
      if (typeof value === "string") {
        // A list sent as JSON text, or one bare value.
        list = [value];
        try {
          const parsed = parseJson(value);
          if (Array.isArray(parsed)) list = parsed;
        } catch {}
      }
      if (!Array.isArray(list)) throw wrong(loc, "a list", value);
      if (!list.length) throw new ToolError(`'${loc}' was passed as an empty list. ${emptyList(loc, schema)}`);
      if (schema.maxItems !== undefined && list.length > schema.maxItems) throw new ToolError(`'${loc}' accepts at most ${schema.maxItems} values.`);
      return [...new Set(list.map(item => check(item, schema.items!, loc)))];
    }
  }
}

export function unknownToolMessage(name: string): string {
  return `There's no tool named ${quoted(name)} on this server. Check the tool list for the right name.`;
}

/** Checked arguments with defaults filled in, or a ToolError naming what is wrong.
 * null counts as left out, as clients that send every setting expect. */
export function validateArgs(name: string, args: Record<string, unknown>): Record<string, any> {
  const schema = CONTRACT.find(tool => tool.name === name)!.inputSchema as unknown as {properties: Record<string, Schema>; required?: string[]};
  const accepted = Object.keys(schema.properties);
  const extras = Object.keys(args).filter(key => !Object.hasOwn(schema.properties, key)).sort();
  const problems: string[] = [];
  const out: Record<string, any> = {};
  for (const [key, property] of Object.entries(schema.properties)) {
    const value = args[key];
    if (value === undefined || value === null) {
      if (schema.required?.includes(key)) problems.push(`'${key}' is required${property.enum ? `: one of ${property.enum.join(", ")}` : ""}.`);
      else out[key] = property.default ?? null;
      continue;
    }
    try {
      out[key] = check(value, property, key);
    } catch (error) {
      if (!(error instanceof ToolError)) throw error;
      problems.push(error.message);
    }
  }
  if (extras.length) {
    problems.push(`${name} doesn't take ${extras.length === 1 ? "a setting" : "settings"} called ${extras.slice(0, 10).map(quoted).join(", ")}. `
      + (accepted.length ? `It accepts: ${[...accepted].sort().join(", ")}.` : "It takes no settings."));
  }
  if (problems.length) throw new ToolError(problems.join(" "));
  return out;
}

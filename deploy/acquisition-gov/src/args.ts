// Tool argument validation as the Python server does it: the MCP SDK's
// pre_parse_json, then the pydantic argument model built from each tool's
// signature (lax mode, extra="forbid"). Failures carry the same plain words
// the Python server shows (shared/tool_errors.py).
import CONTRACT from "../tools-contract.json" with {type: "json"};
import {PyFloat, parseJson, repr} from "./pyjson.ts";

/** Deliberate tool errors (Python exceptions): "Error executing tool <name>: <message>". */
export class ToolError extends Error {}

/** The current snapshot lacks a stored row (never loaded, or cleared): retrying the same read won't help. */
export class DataMissing extends Error {}

type Schema = {type?: string; anyOf?: Schema[]; enum?: string[]; default?: unknown};
type Issue = {loc: string; type: string; msg: string; input: unknown};
type Result = {ok: true; value: unknown} | {ok: false; issue: Issue};

/** A Python int after validation: a number, or a bigint beyond 2**53. */
export type PyInt = number | bigint;

const I64 = 2 ** 63;
// Rust's char::is_whitespace, which pydantic_core strips before parsing an int.
const RUST_EDGES = /^[\t\n\v\f\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\t\n\v\f\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g;
const INT_TEXT = /^([+-]?)(\d(?:_?\d)*)(?:\.0+)?$/;
const utf8 = new TextEncoder();

const ok = (value: unknown): Result => ({ok: true, value});
const fail = (loc: string, type: string, msg: string, input: unknown): Result => ({ok: false, issue: {loc, type, msg, input}});
const exact = (value: bigint): PyInt => (value >= BigInt(Number.MIN_SAFE_INTEGER) && value <= BigInt(Number.MAX_SAFE_INTEGER) ? Number(value) : value);

/** pydantic's lax int: bools, whole floats and integer strings convert. */
function laxInt(value: unknown, loc: string): Result {
  if (typeof value === "boolean") return ok(value ? 1 : 0);
  if (typeof value === "bigint" || (typeof value === "number" && Number.isInteger(value))) return ok(value);
  if (value instanceof PyFloat || typeof value === "number") {
    const f = value instanceof PyFloat ? value.value : value;
    if (!Number.isFinite(f)) return fail(loc, "finite_number", "Input should be a finite number", value);
    if (!Number.isInteger(f)) return fail(loc, "int_from_float", "Input should be a valid integer, got a number with a fractional part", value);
    if (Math.abs(f) >= I64) return fail(loc, "int_parsing_size", "Unable to parse input string as an integer, exceeded maximum size", value);
    return ok(f === 0 ? 0 : Number.isSafeInteger(f) ? f : BigInt(f));
  }
  if (typeof value === "string") {
    const text = value.replace(RUST_EDGES, "");
    if (utf8.encode(text).length > 4300) return fail(loc, "int_parsing_size", "Unable to parse input string as an integer, exceeded maximum size", value);
    const match = INT_TEXT.exec(text);
    if (!match) return fail(loc, "int_parsing", "Input should be a valid integer, unable to parse string as an integer", value);
    const parsed = BigInt(match[2].replaceAll("_", ""));
    return ok(exact(match[1] === "-" ? -parsed : parsed));
  }
  return fail(loc, "int_type", "Input should be a valid integer", value);
}

function validate(value: unknown, schema: Schema, loc: string): Result {
  if (schema.anyOf) {
    // Optional[X]: X that also takes None, reported under the field's own name.
    if (value === null) return ok(null);
    return validate(value, schema.anyOf.find(s => s.type !== "null")!, loc);
  }
  if (schema.enum) {
    if (typeof value === "string" && schema.enum.includes(value)) return ok(value);
    const quoted = schema.enum.map(e => `'${e}'`);
    return fail(loc, "literal_error", `Input should be ${quoted.slice(0, -1).join(", ")} or ${quoted.at(-1)}`, value);
  }
  if (schema.type === "string") return typeof value === "string" ? ok(value) : fail(loc, "string_type", "Input should be a valid string", value);
  if (schema.type === "integer") return laxInt(value, loc);
  throw new Error(`unsupported schema at ${loc}`);
}

/** pydantic's input_value: the repr, cut to 25 + 24 UTF-8 bytes when over 50. */
function inputValue(value: unknown): string {
  const text = repr(value);
  const bytes = utf8.encode(text);
  if (bytes.length <= 50) return text;
  const isStart = (i: number) => i >= bytes.length || (bytes[i] & 0xc0) !== 0x80;
  let head = 25;
  while (!isStart(head)) head--;
  let tail = bytes.length - 24;
  while (!isStart(tail)) tail++;
  const decode = (part: Uint8Array) => new TextDecoder().decode(part);
  return `${decode(bytes.slice(0, head))}...${decode(bytes.slice(tail))}`;
}

// Plain words for argument problems, as the Python server words them
// (shared/tool_errors.py validation_message; parity compares them byte for byte).

/** What a value must be, in plain words, for one pydantic error type. */
function kindOf(type: string, msg: string): string | null {
  if (type.startsWith("int_") || type === "finite_number") return "a whole number";
  if (type.startsWith("bool_")) return "true or false";
  if (type === "string_type") return "text";
  if (type === "list_type") return "a list";
  if (msg.startsWith("Input should be ")) return msg.slice("Input should be ".length);
  return null;
}

/** Python's sorted() order for strings (by code point). */
const byCodePoint = (a: string, b: string): number => {
  const x = [...a].map(c => c.codePointAt(0)!), y = [...b].map(c => c.codePointAt(0)!);
  for (let i = 0; i < Math.min(x.length, y.length); i++) if (x[i] !== y[i]) return x[i] - y[i];
  return x.length - y.length;
};

/** Plain sentences for a tool's argument problems: "'part' is required.",
 * "'part' must be a whole number (got 'fifteen').", "<tool> doesn't take a setting called 'bogus'. It accepts: ...". */
export function validationMessage(tool: string, issues: Issue[], accepted: string[]): string {
  const extras: string[] = [];
  const order: string[] = [];
  const problems = new Map<string, {missing?: true; subject: string; kinds: string[]; input?: unknown; msgs: string[]}>();
  for (const issue of issues) {
    if (issue.type === "extra_forbidden") {
      extras.push(issue.loc);
      continue;
    }
    const [field, ...rest] = issue.loc.split(".");
    let subject = `'${field}'`;
    for (const part of rest) if (/^\d+$/.test(part)) subject += ` entry ${Number(part) + 1}`;
    if (issue.type === "missing") {
      const key = `missing:${subject}`;
      if (!problems.has(key)) {
        order.push(key);
        problems.set(key, {missing: true, subject, kinds: [], msgs: []});
      }
      continue;
    }
    const key = `value:${subject}`;
    if (!problems.has(key)) {
      order.push(key);
      problems.set(key, {subject, kinds: [], input: issue.input, msgs: []});
    }
    const problem = problems.get(key)!;
    const kind = kindOf(issue.type, issue.msg);
    if (kind === null) problem.msgs.push(issue.msg);
    else if (!problem.kinds.includes(kind)) problem.kinds.push(kind);
  }
  const sentences: string[] = [];
  for (const key of order) {
    const problem = problems.get(key)!;
    if (problem.missing) {
      sentences.push(`${problem.subject} is required.`);
      continue;
    }
    const got = inputValue(problem.input);
    sentences.push(problem.kinds.length
      ? `${problem.subject} must be ${problem.kinds.join(" or ")} (got ${got}).`
      : `${problem.subject} isn't valid (got ${got}): ${problem.msgs.join("; ")}.`);
  }
  if (extras.length) {
    const names = [...extras].sort(byCodePoint).map(inputValue).join(", ");
    sentences.push(`${tool} doesn't take ${extras.length === 1 ? "a setting" : "settings"} called ${names}. `
      + `It accepts: ${[...accepted].sort(byCodePoint).join(", ")}.`);
  }
  return sentences.join(" ");
}

/** An unknown tool name, as the Python server words it (shared/tool_errors.py unknown_tool_message). */
export function unknownToolMessage(name: string): string {
  return `There's no tool named ${inputValue(name)} on this server. Check the tool list for the right name.`;
}

/** Validated keyword arguments, or ToolError with plain words for what is wrong. Fields
 * are checked in the Python signature's order, which tools-contract.json keeps. */
export function validateArgs(name: string, args: Record<string, unknown>): Record<string, any> {
  const tool = CONTRACT.find(t => t.name === name)!;
  const properties = tool.inputSchema.properties as unknown as Record<string, Schema>;
  const required: string[] = (tool.inputSchema as {required?: string[]}).required ?? [];
  // pre_parse_json: for fields not annotated exactly `str` (a Literal is
  // not), a string that parses as JSON to a list, object or null replaces it.
  const input: Record<string, unknown> = {...args};
  for (const key of Object.keys(input)) {
    const value = input[key];
    const plainStr = properties[key]?.type === "string" && !properties[key].enum;
    if (!Object.hasOwn(properties, key) || plainStr || typeof value !== "string") continue;
    try {
      const parsed = parseJson(value);
      if (parsed === null || (typeof parsed === "object" && !(parsed instanceof PyFloat))) input[key] = parsed;
    } catch {
      // Not JSON; validate the string itself.
    }
  }
  const issues: Issue[] = [];
  const out: Record<string, any> = {};
  for (const key of Object.keys(properties)) {
    const schema = properties[key];
    if (!Object.hasOwn(input, key)) {
      if (required.includes(key)) issues.push({loc: key, type: "missing", msg: "Field required", input});
      else out[key] = schema.default;
      continue;
    }
    const result = validate(input[key], schema, key);
    if (result.ok) out[key] = result.value;
    else issues.push(result.issue);
  }
  for (const key of Object.keys(input)) {
    if (!Object.hasOwn(properties, key)) issues.push({loc: key, type: "extra_forbidden", msg: "Extra inputs are not permitted", input: input[key]});
  }
  if (issues.length) throw new ToolError(validationMessage(name, issues, Object.keys(properties)));
  return out;
}

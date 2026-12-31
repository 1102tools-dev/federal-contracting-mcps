// Nightly email alerts against a D1-shaped adapter over node:sqlite, using the
// real alerts-schema.sql and schema.sql. SES is never called: the sender is
// injected, and the one ses.ts test stubs fetch.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {budgetKey, confirmationDescription, easternDay, handleAlertsApi, ipDayKey, normalizeAlertFilters, parseFileDate, runNightlyAlerts, signToken} from "../src/alerts.ts";
import {clearSnsCertCache, snsStringToSign, type SnsMessage} from "../src/sns.ts";
import {RateCounter} from "../../shared/rate-counter.ts";
import {createHash, createSign, generateKeyPairSync} from "node:crypto";
import worker from "../src/index.ts";
import {sendSesEmail, SesError, sesMaybeSent, sesRetryable, type SesEmailParams} from "../src/ses.ts";

const oppSchema = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");
const alertsSchema = readFileSync(new URL("../alerts-schema.sql", import.meta.url), "utf8");
const migration = readFileSync(new URL("../alerts-migration-001.sql", import.meta.url), "utf8");
const migration2 = readFileSync(new URL("../alerts-migration-002.sql", import.meta.url), "utf8");
const migration3 = readFileSync(new URL("../alerts-migration-003.sql", import.meta.url), "utf8");
// The schema production was created from, before migration 001.
const FIRST_SCHEMA = `
CREATE TABLE IF NOT EXISTS alert_subscriptions (
  id TEXT PRIMARY KEY, email TEXT NOT NULL, filter_hash TEXT NOT NULL, filters_json TEXT NOT NULL, summary TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, confirmed_at TEXT, unsubscribed_at TEXT,
  last_sent_file_date TEXT, last_sent_at TEXT, UNIQUE(email, filter_hash)
);
CREATE INDEX IF NOT EXISTS idx_alerts_email_status ON alert_subscriptions(email, status);
CREATE INDEX IF NOT EXISTS idx_alerts_status ON alert_subscriptions(status);
CREATE TABLE IF NOT EXISTS alert_sent_notices (email TEXT NOT NULL, notice_id TEXT NOT NULL, sent_at TEXT NOT NULL, PRIMARY KEY (email, notice_id));
CREATE INDEX IF NOT EXISTS idx_sent_notices_sent_at ON alert_sent_notices(sent_at);
CREATE TABLE IF NOT EXISTS alert_runs (
  file_date TEXT PRIMARY KEY, started_at TEXT NOT NULL, completed_at TEXT,
  users_emailed INTEGER NOT NULL DEFAULT 0, alerts_matched INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0
);`;
const BASE = "https://sam.1102tools.com/api/explorer/alerts";
const SECRET = "test-signing-secret";

type Hooks = {
  /** Return true to make this statement throw. */
  failQuery?: (sql: string, values: unknown[]) => boolean;
  /** Return true to make this batch throw before anything is written. */
  failBatch?: (sqls: string[]) => boolean;
};

function d1(sqlite: DatabaseSync, hooks: Hooks = {}) {
  const api = {
    raw: sqlite,
    hooks,
    queries: 0,
    tail: Promise.resolve() as Promise<unknown>,
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        sql,
        all: async () => {
          api.queries++;
          if (api.hooks.failQuery?.(sql, values)) throw new Error("D1_ERROR: statement failed");
          const statement = sqlite.prepare(sql);
          if (/^\s*(SELECT|WITH)\b/i.test(sql)) return {results: statement.all(...(values as any[])) as any[]};
          const done = statement.run(...(values as any[]));
          return {results: [] as any[], meta: {changes: Number(done.changes)}};
        },
      }),
    }),
    // Like D1, a batch is one transaction: all of it lands or none of it, and
    // nothing else runs in the middle of it.
    batch(statements: {sql?: string; all(): Promise<{results: any[]}>}[]) {
      const run = async () => {
        if (api.hooks.failBatch?.(statements.map(s => s.sql ?? ""))) throw new Error("D1_ERROR: batch failed");
        sqlite.exec("BEGIN");
        try {
          const out = [];
          for (const statement of statements) out.push(await statement.all());
          sqlite.exec("COMMIT");
          return out;
        } catch (err) {
          sqlite.exec("ROLLBACK");
          throw err;
        }
      };
      const result = api.tail.then(run, run);
      api.tail = result.catch(() => undefined);
      return result;
    },
  };
  return api;
}

const nid = (n: number) => n.toString(16).padStart(32, "0");

function notice(n: number, fields: Record<string, unknown> = {}) {
  return {
    notice_id: nid(n), title: `Notice ${n}`, solicitation_number: `SOL-${n}`, department: "DEPT OF DEFENSE",
    sub_tier: "DEPT OF THE ARMY", office: "W6QK ACC-APG", posted_at: "2026-12-10 10:00:00", posted_date: "2026-12-10",
    notice_type: "Solicitation", archive_date: "2027-03-31", set_aside_code: null, set_aside: null,
    response_deadline: "2099-01-15T14:00:00-05:00", response_deadline_utc: "2099-01-15T19:00:00Z",
    naics_code: "541512", psc_code: "D302", pop_state: null, office_state: "MD", description: "Routine services.", row_hash: `h${n}`,
    ...fields,
  };
}

function world(rows: Record<string, unknown>[] = [], hooks: {opp?: Hooks; alerts?: Hooks} = {}, alertsSql: string = alertsSchema) {
  const oppSqlite = new DatabaseSync(":memory:");
  oppSqlite.exec(oppSchema);
  const addNotice = (row: Record<string, unknown>) => {
    const columns = Object.keys(row);
    oppSqlite.prepare(`INSERT INTO opportunities (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
  };
  rows.forEach(addNotice);
  // The loader stores every load_status value as JSON, quote marks included.
  const setFileDate = (date: string) => oppSqlite.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('file_date', ?)").run(JSON.stringify(date));
  setFileDate("2026-12-11");

  const alertsSqlite = new DatabaseSync(":memory:");
  alertsSqlite.exec(alertsSql);
  const DB = d1(oppSqlite, hooks.opp);
  const ALERTS_DB = d1(alertsSqlite, hooks.alerts);
  const sent: SesEmailParams[] = [];
  const send = async (_creds: unknown, params: SesEmailParams) => { sent.push(params); return {messageId: `m${sent.length}`}; };
  const env = {DB, ALERTS_DB, AWS_SES_ACCESS_KEY_ID: "AKIATEST", AWS_SES_SECRET_ACCESS_KEY: "s", ALERTS_SIGNING_SECRET: SECRET} as any;
  const deps = {send, sleep: async () => {}};
  const rowsOf = (sql: string, ...values: unknown[]) => alertsSqlite.prepare(sql).all(...(values as any[])) as any[];
  /** Today's alert_stats as {metric: n}. */
  const stats = () => Object.fromEntries(rowsOf("SELECT metric, n FROM alert_stats WHERE day = ? ORDER BY metric", easternDay()).map(r => [r.metric, r.n]));
  let seq = 0;
  /** An already-confirmed alert, as if the subscriber signed up on an earlier night. */
  const addActive = (email: string, filters: Record<string, unknown>, fields: Record<string, unknown> = {}) => {
    const id = `sub-${++seq}`;
    const {filters: clean, summary} = normalizeAlertFilters(filters);
    const row = {
      id, email, filter_hash: `hash-${JSON.stringify(clean)}`, filters_json: JSON.stringify(clean), summary, status: "active",
      created_at: "2026-12-01T00:00:00.000Z", confirmed_at: "2026-12-01T00:05:00.000Z", last_sent_file_date: "2026-12-10", ...fields,
    };
    const columns = Object.keys(row);
    alertsSqlite.prepare(`INSERT INTO alert_subscriptions (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
    return id;
  };
  return {env, deps, sent, DB, ALERTS_DB, oppSqlite, alertsSqlite, rowsOf, stats, addNotice, addActive, setFileDate};
}

type World = ReturnType<typeof world>;

function post(path: string, body: unknown, headers: Record<string, string> = {}) {
  return new Request(`${BASE}/${path}`, {
    method: "POST",
    headers: {"Content-Type": "application/json", "Origin": "https://1102tools.com", ...headers},
    body: typeof body === "string" ? body : JSON.stringify(body),
  });
}

const call = (w: World, request: Request) => handleAlertsApi(request, new URL(request.url), w.env, w.deps);
const subscribe = (w: World, email: string, filters: unknown, headers?: Record<string, string>) => call(w, post("subscribe", {email, filters}, headers));
const confirmUrlIn = (mail: SesEmailParams) => /https:\/\/sam\.1102tools\.com\/api\/explorer\/alerts\/confirm\?token=[^\s"]+/.exec(mail.text)![0];
const formPost = (url: string, fields: Record<string, string>, headers: Record<string, string> = {}) =>
  new Request(url, {method: "POST", headers: {"Content-Type": "application/x-www-form-urlencoded", ...headers}, body: new URLSearchParams(fields).toString()});
const unsubToken = (email: string) => signToken({act: "unsub", email}, SECRET);

test("the file date is read from its JSON-quoted form and used as a real date window", async () => {
  assert.equal(parseFileDate('"2026-12-11"'), "2026-12-11");
  assert.equal(parseFileDate("2026-12-11"), "2026-12-11");
  for (const bad of [null, "", '""', '"soon"', "20261211", "42", '{"a":1}', '"2026-12-11T00:00:00Z"']) assert.equal(parseFileDate(bad), null, String(bad));

  const w = world([
    notice(1, {title: "Old notice", posted_date: "2026-11-01", posted_at: "2026-11-01 09:00:00"}),
    notice(2, {title: "Fresh notice"}),
  ]);
  // A watermark saved with the quote marks by the first version still works.
  const id = w.addActive("a@example.com", {naics: "541512"}, {last_sent_file_date: '"2026-12-10"'});
  const result = await runNightlyAlerts(w.env, w.deps);
  assert.deepEqual({...result}, {fileDate: "2026-12-11", usersEmailed: 1, alertsMatched: 1, errors: 0, complete: true});
  assert.equal(w.sent.length, 1);
  assert.match(w.sent[0].html, /Fresh notice/);
  assert.doesNotMatch(w.sent[0].html, /Old notice/);
  assert.doesNotMatch(w.sent[0].html, /&quot;2026-12-11/);
  assert.match(w.sent[0].subject, /^1 new or updated SAM\.gov notice: NAICS 541512 \(Dec \d{1,2}\)$/);
  assert.deepEqual(w.rowsOf("SELECT file_date FROM alert_runs").map(r => r.file_date), ["2026-12-11"]);
  assert.equal(w.rowsOf("SELECT last_sent_file_date AS d FROM alert_subscriptions WHERE id = ?", id)[0].d, "2026-12-11");

  // A file date that is not a date skips the run and sends nothing.
  w.oppSqlite.prepare("UPDATE load_status SET value = ? WHERE key = 'file_date'").run('"garbage"');
  assert.equal((await runNightlyAlerts(w.env, w.deps)).skipped, "no_file_date");
  assert.equal(w.sent.length, 1);
});

test("GET confirm changes nothing, POST activates, and a replay after removal fails", async () => {
  const w = world();
  const res = await subscribe(w, "User@Example.com ", {naics: "541512"});
  assert.equal(res.status, 200);
  assert.equal(w.sent.length, 1);
  assert.equal(w.sent[0].to, "user@example.com");
  const url = confirmUrlIn(w.sent[0]);

  // What a mail link scanner does: fetch the link.
  const page = await call(w, new Request(url));
  assert.equal(page.status, 200);
  const html = await page.text();
  assert.match(html, /<form method="POST" action="\/api\/explorer\/alerts\/confirm"/);
  assert.match(html, />Confirm alert<\/button>/);
  assert.equal(w.rowsOf("SELECT status FROM alert_subscriptions")[0].status, "pending");
  assert.equal(page.headers.get("Referrer-Policy"), "no-referrer");
  assert.equal(page.headers.get("X-Robots-Tag"), "noindex");
  assert.equal(page.headers.get("Content-Security-Policy"), "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'");

  const token = new URL(url).searchParams.get("token")!;
  const done = await call(w, formPost(`${BASE}/confirm`, {token}));
  assert.equal(done.status, 200);
  const doneHtml = await done.text();
  assert.match(doneHtml, /SAM\.gov alert is active/);
  assert.match(doneHtml, /Manage alerts/);
  const row = w.rowsOf("SELECT status, confirmed_at, last_sent_file_date FROM alert_subscriptions")[0];
  assert.equal(row.status, "active");
  assert.ok(row.confirmed_at);
  assert.equal(row.last_sent_file_date, "2026-12-11"); // bare date, no quote marks

  // Pressing the button twice shows the active page and changes nothing.
  const again = await call(w, formPost(`${BASE}/confirm`, {token}));
  assert.match(await again.text(), /SAM\.gov alert is active/);
  assert.equal(w.rowsOf("SELECT confirmed_at FROM alert_subscriptions")[0].confirmed_at, row.confirmed_at);

  // Unsubscribe, then replay the old confirmation link both ways.
  const gone = await call(w, formPost(`${BASE}/unsubscribe?token=${encodeURIComponent(await unsubToken("user@example.com"))}`, {"List-Unsubscribe": "One-Click"}));
  assert.equal(gone.status, 200);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 0);
  for (const replay of [new Request(url), formPost(`${BASE}/confirm`, {token})]) {
    const out = await call(w, replay);
    assert.equal(out.status, 400);
    assert.match(await out.text(), /Confirmation link expired or invalid/);
  }
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 0);
});

test("confirm and manage links need an unexpired exp; unsubscribe links never expire", async () => {
  const w = world();
  w.addActive("a@example.com", {naics: "541512"});
  const noExp = await signToken({act: "confirm", id: "sub-1"}, SECRET);
  const expired = await signToken({act: "manage", email: "a@example.com", exp: Date.now() - 1000}, SECRET);
  assert.equal((await call(w, new Request(`${BASE}/confirm?token=${noExp}`))).status, 400);
  assert.equal((await call(w, new Request(`${BASE}/manage?token=${expired}`))).status, 400);
  // An unsubscribe link from an old digest, signed with an exp long past.
  const oldUnsub = await signToken({act: "unsub", email: "a@example.com", exp: Date.now() - 400 * 86400_000}, SECRET);
  assert.equal((await call(w, new Request(`${BASE}/unsubscribe?token=${oldUnsub}`))).status, 200);
  // A token for one action is refused by another.
  assert.equal((await call(w, new Request(`${BASE}/manage?token=${oldUnsub}`))).status, 400);
});

test("GET unsubscribe changes nothing; the one-click POST deletes the address's rows", async () => {
  const w = world();
  w.addActive("a@example.com", {naics: "541512"});
  w.addActive("a@example.com", {setAside: "SBA"});
  w.addActive("b@example.com", {naics: "541512"});
  for (const email of ["a@example.com", "b@example.com"]) {
    w.alertsSqlite.prepare("INSERT INTO alert_sent_notices (email, notice_id, sent_at) VALUES (?, ?, ?)").run(email, nid(1), "2026-12-10T07:00:00.000Z");
    w.alertsSqlite.prepare("INSERT INTO alert_confirm_sends (email, filter_hash, sent_at) VALUES (?, 'h', ?)").run(email, new Date().toISOString());
  }
  const token = encodeURIComponent(await unsubToken("a@example.com"));

  const page = await call(w, new Request(`${BASE}/unsubscribe?token=${token}`));
  assert.equal(page.status, 200);
  const html = await page.text();
  assert.match(html, /<form method="POST" action="\/api\/explorer\/alerts\/unsubscribe"/);
  assert.match(html, />Unsubscribe<\/button>/);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE email = 'a@example.com'")[0].n, 2);

  // RFC 8058: POST, token in the query string, urlencoded body, no Origin.
  const oneClick = await call(w, formPost(`${BASE}/unsubscribe?token=${token}`, {"List-Unsubscribe": "One-Click"}));
  assert.equal(oneClick.status, 200);
  assert.equal(await oneClick.text(), "Unsubscribed");
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE email = 'a@example.com'")[0].n, 0);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_sent_notices WHERE email = 'a@example.com'")[0].n, 0);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_confirm_sends WHERE email = 'a@example.com'")[0].n, 0);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE status = 'unsubscribed'")[0].n, 0);
  // Nobody else's rows are touched.
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE email = 'b@example.com'")[0].n, 1);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_sent_notices WHERE email = 'b@example.com'")[0].n, 1);

  // The multipart form of the same one-click POST.
  const form = new FormData();
  form.set("List-Unsubscribe", "One-Click");
  const multipart = await call(w, new Request(`${BASE}/unsubscribe?token=${encodeURIComponent(await unsubToken("b@example.com"))}`, {method: "POST", body: form}));
  assert.equal(await multipart.text(), "Unsubscribed");
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 0);
});

test("removing one alert from the manage page deletes that row and keeps the rest", async () => {
  const w = world();
  const first = w.addActive("a@example.com", {naics: "541512"});
  w.addActive("a@example.com", {setAside: "SBA"});
  w.alertsSqlite.prepare("INSERT INTO alert_sent_notices (email, notice_id, sent_at) VALUES ('a@example.com', ?, ?)").run(nid(1), "2026-12-10T07:00:00.000Z");
  const token = await signToken({act: "manage", email: "a@example.com", exp: Date.now() + 60_000}, SECRET);
  const res = await call(w, formPost(`${BASE}/delete`, {token, id: first}));
  assert.equal(res.status, 303);
  assert.deepEqual(w.rowsOf("SELECT summary FROM alert_subscriptions").map(r => r.summary), ["SBA"]);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_sent_notices")[0].n, 1); // alerts remain, so history stays
});

test("the 10-alert cap holds under parallel requests and duplicates never error", async () => {
  const w = world();
  for (let i = 0; i < 9; i++) w.addActive("a@example.com", {naics: String(541510 + i)});
  const codes = ["236220", "237310", "238210", "541330", "541611"];
  const answers = await Promise.all(codes.map(code => subscribe(w, "a@example.com", {naics: code})));
  const bodies = await Promise.all(answers.map(r => r.json() as Promise<any>));
  assert.deepEqual(answers.map(r => r.status), [200, 200, 200, 200, 200]);
  assert.equal(new Set(bodies.map(b => b.message)).size, 1); // over-cap answers read like the accepted one
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE email = 'a@example.com'")[0].n, 10);
  assert.equal(w.sent.length, 1);

  // Six identical requests at once: one row, one email, no 500.
  const same = await Promise.all(Array.from({length: 6}, () => subscribe(w, "b@example.com", {setAside: "SBA"})));
  assert.deepEqual([...new Set(same.map(r => r.status))], [200]);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE email = 'b@example.com'")[0].n, 1);
  assert.equal(w.sent.filter(m => m.to === "b@example.com").length, 1);

  // Pending rows past 7 days no longer count toward the cap.
  const w2 = world();
  for (let i = 0; i < 10; i++) w2.addActive("c@example.com", {naics: String(541510 + i)}, {status: "pending", confirmed_at: null, created_at: "2026-01-01T00:00:00.000Z"});
  await subscribe(w2, "c@example.com", {naics: "236220"});
  assert.equal(w2.sent.length, 1);
});

test("confirmation emails stay inside the per-filter, per-address and global budgets", async () => {
  const w = world();
  const first = await (await subscribe(w, "a@example.com", {naics: "541512"})).json() as any;
  assert.equal(first.message, "Check a@example.com for a confirmation link. If nothing arrives, an alert with these filters may already be active, or this address has reached its daily limit.");
  assert.deepEqual([first.ok, first.status, first.summary], [true, "pending", "NAICS 541512"]);
  // Same filter again inside 24 hours: same answer, no second email.
  const repeat = await (await subscribe(w, "a@example.com", {naics: "541512"})).json() as any;
  assert.deepEqual(repeat, first);
  assert.equal(w.sent.length, 1);
  // Three per address per day across filters; the fourth is silent.
  await subscribe(w, "a@example.com", {naics: "541519"});
  await subscribe(w, "a@example.com", {setAside: "SBA"});
  const fourth = await subscribe(w, "a@example.com", {officeState: "VA"});
  assert.equal(fourth.status, 200);
  assert.equal((await fourth.json() as any).message, first.message);
  assert.equal(w.sent.length, 3);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 3); // no row without an email
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_confirm_sends")[0].n, 3);
  // Three at once for a fresh address cannot beat the same budget.
  await Promise.all(["236220", "237310", "238210", "541330", "541611"].map(code => subscribe(w, "d@example.com", {naics: code})));
  assert.equal(w.sent.filter(m => m.to === "d@example.com").length, 3);

  // An already-active alert answers the same way and sends nothing.
  const w2 = world();
  w2.addActive("a@example.com", {naics: "541512"}, {filter_hash: await hashOf({naics_codes: ["541512"]})});
  const active = await (await subscribe(w2, "a@example.com", {naics: "541512"})).json() as any;
  assert.deepEqual(active, first);
  assert.equal(w2.sent.length, 0);

  // Global cap: 4,500 sends in 24 hours stops new addresses, and says so.
  const w3 = world();
  const insert = w3.alertsSqlite.prepare("INSERT INTO alert_confirm_sends (email, filter_hash, sent_at) VALUES (?, 'h', ?)");
  for (let i = 0; i < 4500; i++) insert.run(`u${i}@example.com`, new Date().toISOString());
  const capped = await subscribe(w3, "new@example.com", {naics: "541512"});
  assert.equal(capped.status, 429);
  assert.equal(w3.sent.length, 0);
  assert.equal(w3.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 0);
  // A budget that cannot be read sends nothing either.
  const w4 = world([], {alerts: {failQuery: sql => /FROM alert_confirm_sends/.test(sql)}});
  assert.equal((await subscribe(w4, "new@example.com", {naics: "541512"})).status, 503);
  assert.equal(w4.sent.length, 0);
});

async function hashOf(filters: unknown): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(filters)));
  return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
}

test("a failed confirmation send leaves no row, spends no budget and names no vendor", async () => {
  const w = world();
  const logged: string[] = [];
  const realLog = console.log;
  console.log = (line: unknown) => { logged.push(String(line)); };
  try {
    w.deps.send = async () => { throw new SesError("Email address is not verified. The following identities failed the check in region US-EAST-2: victim@example.com", 400, "MessageRejected"); };
    const res = await subscribe(w, "victim@example.com", {naics: "541512"});
    assert.equal(res.status, 503);
    assert.equal((await res.json() as any).error, "Email alerts aren't switched on yet. Try again soon.");
    w.deps.send = async () => { throw new SesError("boom", 500, "InternalFailure"); };
    const other = await subscribe(w, "victim@example.com", {naics: "541512"});
    assert.equal((await other.json() as any).error, "Could not send confirmation email right now. Please try again in a minute.");
  } finally {
    console.log = realLog;
  }
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 0);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_confirm_sends")[0].n, 0);
  assert.ok(logged.length >= 2);
  assert.ok(logged.every(line => !line.includes("victim@example.com")), "the address must never reach the logs");
  assert.match(logged[0], /"status":400,"code":"MessageRejected"/);
});

test("subscribe rejects bad requests with 4xx, never 500", async () => {
  const w = world();
  const ok = {naics: "541512"};
  const status = async (res: Promise<Response>) => { const r = await res; return [r.status, (await r.json() as any).error as string] as const; };

  assert.equal((await status(subscribe(w, "a@example.com", {naics: "541512", psc_codes: ["D302"]})))[0], 400);
  assert.match((await status(subscribe(w, "a@example.com", {closed_only: true, naics: "541512"})))[1], /^Unknown filter: closed_only\.$/);
  for (const keywords of ["cyber\r\nBcc: x@example.com", "tab\there", "nul\u0000", "line\u2028sep"]) {
    const [code, error] = await status(subscribe(w, "a@example.com", {keywords}));
    assert.equal(code, 400, JSON.stringify(keywords));
    assert.match(error, /Keywords can't contain line breaks, control characters or invisible formatting characters\./);
  }
  assert.equal((await status(subscribe(w, "a@example.com", {agency: "Army\nNavy"})))[0], 400);
  const [idCode, idError] = await status(subscribe(w, "a@example.com", {keywords: "0123456789abcdef0123456789abcdef"}));
  assert.equal(idCode, 400);
  assert.match(idError, /Use the solicitation number instead\./);
  assert.equal((await status(subscribe(w, "a@example.com", {open_only: true})))[0], 400); // open only is not a filter alone
  assert.equal((await status(subscribe(w, "a@example.com", {naics: "541512", open_only: "yes"})))[0], 400);
  assert.equal((await status(subscribe(w, "a@example.com", {keywords: 7})))[0], 400);

  // Bodies and filters that are not objects.
  for (const body of ["null", "[]", "7", '"x"', "{not json", JSON.stringify({email: "a@example.com", filters: null && 0}), JSON.stringify({email: "a@example.com", filters: []}), JSON.stringify({email: "a@example.com", filters: "naics"})]) {
    const res = await call(w, post("subscribe", body));
    assert.equal(res.status, 400, body);
  }
  // Addresses that could be one mailbox under many spellings, or not an address.
  for (const email of ["<v@x.com>", '"a"<v@x.com>', "v@x", "v x@x.com", "v@x.com,w@x.com", "é@x.com", ".v@x.com", "v@-x.com", `${"a".repeat(250)}@x.com`, 7, null]) {
    const res = await call(w, post("subscribe", {email, filters: ok}));
    assert.equal(res.status, 400, String(email));
  }
  // Wrong content type (a cross-site form post) and a foreign Origin.
  assert.equal((await call(w, post("subscribe", {email: "a@example.com", filters: ok}, {"Content-Type": "text/plain"}))).status, 415);
  assert.equal((await subscribe(w, "a@example.com", ok, {Origin: "https://evil.example"})).status, 403);
  assert.equal(w.sent.length, 0);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 0);

  // No Origin at all (curl, server to server) is allowed; allowed origins get CORS.
  const noOrigin = new Request(`${BASE}/subscribe`, {method: "POST", headers: {"Content-Type": "application/json; charset=utf-8"}, body: JSON.stringify({email: "a@example.com", filters: ok})});
  assert.equal((await call(w, noOrigin)).status, 200);
  const allowed = await subscribe(w, "b@example.com", ok);
  assert.equal(allowed.headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
});

test("the per-address limiter and Turnstile gate subscribe when configured", async () => {
  const w = world();
  const keys: string[] = [];
  w.env.ALERT_SUBSCRIBE_LIMITER = {limit: async ({key}: {key: string}) => { keys.push(key); return {success: keys.length <= 1}; }};
  const ip = {"CF-Connecting-IP": "203.0.113.9"};
  assert.equal((await subscribe(w, "a@example.com", {naics: "541512"}, ip)).status, 200);
  const limited = await subscribe(w, "a@example.com", {naics: "541519"}, ip);
  assert.equal(limited.status, 429);
  assert.equal(limited.headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
  assert.deepEqual(keys, ["alert-subscribe:203.0.113.9", "alert-subscribe:203.0.113.9"]);
  assert.equal(JSON.stringify(w.rowsOf("SELECT * FROM alert_subscriptions")).includes("203.0.113.9"), false);

  const t = world();
  t.env.TURNSTILE_SECRET_KEY = "ts-secret";
  const realFetch = globalThis.fetch;
  const seen: {url: string; body: string}[] = [];
  globalThis.fetch = (async (input: any, init: any) => {
    const body = String(init?.body ?? "");
    seen.push({url: String(input), body});
    return new Response(JSON.stringify({success: new URLSearchParams(body).get("response") === "good"}), {headers: {"Content-Type": "application/json"}});
  }) as typeof fetch;
  try {
    const missing = await subscribe(t, "a@example.com", {naics: "541512"});
    assert.equal(missing.status, 403);
    assert.equal((await missing.json() as any).error, "The verification check did not pass. Reload the page and try again.");
    assert.equal((await call(t, post("subscribe", {email: "a@example.com", filters: {naics: "541512"}, turnstile_token: "bad"}, ip))).status, 403);
    assert.equal(t.sent.length, 0);
    assert.equal((await call(t, post("subscribe", {email: "a@example.com", filters: {naics: "541512"}, turnstile_token: "good"}, ip))).status, 200);
    assert.equal(t.sent.length, 1);
  } finally {
    globalThis.fetch = realFetch;
  }
  assert.equal(seen.length, 2); // a missing token is refused without a call
  assert.equal(seen[0].url, "https://challenges.cloudflare.com/turnstile/v0/siteverify");
  assert.deepEqual(Object.fromEntries(new URLSearchParams(seen[1].body)), {secret: "ts-secret", response: "good", remoteip: "203.0.113.9"});
});

test("the confirmation subject is fixed and filters are cleaned, with open only kept", async () => {
  const w = world();
  await subscribe(w, "a@example.com", {keywords: "  URGENT:   wire   transfer  ", agency: "Dept <b>of</b> X", openOnly: true, noticeType: "Solicitation,Combined Synopsis/Solicitation"});
  assert.match(w.sent[0].subject, /^Confirm your SAM\.gov Explorer alert · [A-Z][a-z]{2} \d{1,2}, \d{1,2}:\d{2} [AP]M ET$/);
  assert.equal(w.sent[0].from, '"SAM.gov Explorer by 1102tools" <noreply@1102tools.com>');
  assert.equal(w.sent[0].listUnsubscribeUrl, undefined);
  // Nothing a stranger typed reaches the confirmation email; the codes do.
  for (const part of [w.sent[0].html, w.sent[0].text]) {
    assert.doesNotMatch(part, /Dept|URGENT|wire/);
    assert.match(part, /Combined Synopsis\/Solicitation, Solicitation · 3 keywords · agency filter · open only/);
  }
  const row = w.rowsOf("SELECT filters_json, summary FROM alert_subscriptions")[0];
  assert.deepEqual(JSON.parse(row.filters_json), {keywords: "URGENT: wire transfer", agency: "Dept <b>of</b> X", notice_types: ["Combined Synopsis/Solicitation", "Solicitation"], open_only: true});
  assert.equal(row.summary, 'Solicitations · Dept <b>of</b> X · "URGENT: wire transfer" · open only');
  assert.match(w.sent[0].html, /open=1/);

  // Saved filters hash the same with or without a false open_only.
  assert.deepEqual(normalizeAlertFilters({naics: "541512", open_only: false}).filters, {naics_codes: ["541512"]});
  // Rows saved by the first version are repaired on read, never refused.
  const legacy = normalizeAlertFilters({keywords: "0123456789abcdef0123456789abcdef", agency: "A\nB", mystery: 1}, {lenient: true});
  assert.deepEqual(legacy.filters, {keywords: "0123456789abcdef0123456789abcdef", agency: "A B"});
});

test("a digest shows 15, says how many more, and records every notice as sent", async () => {
  const rows = Array.from({length: 20}, (_, i) => notice(i + 1, {posted_at: `2026-12-10 ${String(i).padStart(2, "0")}:00:00`}));
  const w = world(rows);
  w.addActive("a@example.com", {naics: "541512"});
  const result = await runNightlyAlerts(w.env, w.deps);
  assert.equal(result.complete, true);
  assert.equal(w.sent.length, 1);
  const mail = w.sent[0];
  assert.match(mail.subject, /^20\ new\ or\ updated\ SAM\.gov\ notices:\ NAICS\ 541512 \(Dec \d{1,2}\)$/);
  assert.match(mail.html, /20 new or updated matching notices in the latest SAM\.gov refresh\./);
  assert.match(mail.html, /NAICS 541512 \(20\)/);
  assert.equal((mail.html.match(/sam\.gov\/opp\//g) ?? []).length, 15);
  assert.match(mail.html, /Notice 20</); // the newest are the ones shown
  assert.doesNotMatch(mail.html, /Notice 5</);
  const more = /<a href="([^"]+)"[^>]*>plus 5 more →<\/a>/.exec(mail.html);
  assert.ok(more, "the HTML part links the rest");
  const link = new URL(more![1].replace(/&amp;/g, "&"));
  assert.equal(link.origin + link.pathname, "https://1102tools.com/sam-explorer");
  // The link opens exactly tonight's window: same filters, posted since its first day.
  const since = link.searchParams.get("since") ?? "";
  assert.match(since, /^\d{4}-\d{2}-\d{2}$/);
  assert.deepEqual(Object.fromEntries(link.searchParams), {scope: "active", naics: "541512", since, sort: "newest"});
  assert.ok(mail.text.split("\n").includes(`plus 5 more: https://1102tools.com/sam-explorer?scope=active&naics=541512&since=${since}&sort=newest`));
  assert.match(mail.text, /=== NAICS 541512 \(20\) ===/);
  assert.match(mail.html, /Open filter →/);
  assert.ok(mail.listUnsubscribeUrl?.startsWith(`${BASE}/unsubscribe?token=`));
  // All 20 are recorded, so the 5 not listed are not sent as new tomorrow.
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_sent_notices WHERE email = 'a@example.com'")[0].n, 20);

  w.setFileDate("2026-12-12");
  w.addNotice(notice(21, {posted_date: "2026-12-11", posted_at: "2026-12-11 09:00:00"}));
  await runNightlyAlerts(w.env, w.deps);
  assert.equal(w.sent.length, 2);
  assert.match(w.sent[1].subject, /^1\ new\ or\ updated\ SAM\.gov\ notice:\ NAICS\ 541512 \(Dec \d{1,2}\)$/);
  assert.doesNotMatch(w.sent[1].html, /Notice 5</);
  // The unsubscribe link in a digest carries no expiry.
  const token = new URL(w.sent[1].listUnsubscribeUrl!).searchParams.get("token")!;
  assert.deepEqual(JSON.parse(Buffer.from(token.split(".")[0], "base64url").toString()), {act: "unsub", email: "a@example.com"});
});

test("open-only alerts use the Explorer's rule, and one user's overlapping alerts never repeat a notice", async () => {
  const w = world([
    notice(1, {title: "Open one"}),
    notice(2, {title: "Deadline passed", response_deadline: "2026-01-05T14:00:00-05:00", response_deadline_utc: "2026-01-05T19:00:00Z"}),
    notice(3, {title: "Award made", notice_type: "Award Notice", response_deadline: null, response_deadline_utc: null}),
    notice(4, {title: "No deadline given", response_deadline: null, response_deadline_utc: null}),
  ]);
  w.addActive("a@example.com", {naics: "541512", open_only: true});
  w.addActive("a@example.com", {officeState: "MD"}, {created_at: "2026-12-02T00:00:00.000Z"});
  await runNightlyAlerts(w.env, w.deps);
  assert.equal(w.sent.length, 1);
  const [openPart, statePart] = w.sent[0].text.split("=== Office MD");
  assert.match(openPart, /=== NAICS 541512 · open only \(2\) ===/);
  assert.match(openPart, /Open one/);
  assert.match(openPart, /No deadline given/);
  assert.doesNotMatch(openPart, /Deadline passed|Award made/);
  // The second alert lists only what the first did not.
  assert.match(statePart, /^ \(2\) ===/);
  assert.match(statePart, /Deadline passed/);
  assert.match(statePart, /Award made/);
  assert.doesNotMatch(statePart, /Open one/);
  assert.equal(w.sent[0].subject, "4 new or updated SAM.gov notices across 2 alerts (Dec 11)");
});

test("alerts leave out notices on their archive date (US Eastern), as Live only and open only do", async () => {
  const w = world([
    notice(1, {title: "Still live"}),
    notice(2, {title: "Archived on SAM today", archive_date: easternDay()}),
  ]);
  w.addActive("a@example.com", {naics: "541512", open_only: true});
  w.addActive("b@example.com", {officeState: "MD"});
  await runNightlyAlerts(w.env, w.deps);
  assert.equal(w.sent.length, 2);
  for (const mail of w.sent) {
    assert.match(mail.text, /Still live/);
    assert.doesNotMatch(mail.text, /Archived on SAM today/);
  }
});

test("an alert whose query throws does not stop the next subscriber, and is retried", async () => {
  const hooks: Hooks = {failQuery: (_sql, values) => values.includes("TX")};
  const w = world([notice(1), notice(2, {office_state: "TX"})], {opp: hooks});
  const broken = w.addActive("a@example.com", {officeState: "TX"});
  const fine = w.addActive("b@example.com", {naics: "541512"});
  const sameBroken = w.addActive("c@example.com", {officeState: "TX"}, {filter_hash: "hash-tx-shared"});
  w.alertsSqlite.prepare("UPDATE alert_subscriptions SET filter_hash = 'hash-tx-shared' WHERE id = ?").run(broken);

  const realLog = console.log;
  console.log = () => {};
  let first;
  try { first = await runNightlyAlerts(w.env, w.deps); } finally { console.log = realLog; }
  assert.deepEqual(w.sent.map(m => m.to), ["b@example.com"]);
  assert.equal(first.usersEmailed, 1);
  assert.equal(first.errors, 2);
  assert.equal(first.complete, false);
  const marks = Object.fromEntries(w.rowsOf("SELECT id, last_sent_file_date AS d FROM alert_subscriptions").map(r => [r.id, r.d]));
  assert.deepEqual(marks, {[broken]: "2026-12-10", [fine]: "2026-12-11", [sameBroken]: "2026-12-10"});
  assert.equal(w.rowsOf("SELECT completed_at FROM alert_runs")[0].completed_at, null);

  // Next tick, the query works again: only the two held back get mail.
  hooks.failQuery = undefined;
  const before = w.DB.queries;
  const second = await runNightlyAlerts(w.env, w.deps);
  assert.deepEqual(w.sent.map(m => m.to), ["b@example.com", "a@example.com", "c@example.com"]);
  assert.equal(second.complete, true);
  assert.equal(w.DB.queries - before, 2); // status read, plus one shared query for the two identical filters
  assert.deepEqual(w.rowsOf("SELECT users_emailed, alerts_matched, errors, attempts FROM alert_runs").map(r => ({...r})), [{users_emailed: 3, alerts_matched: 3, errors: 2, attempts: 1}]);
});

test("a file date is closed after three passes that keep failing, and unreadable filters are skipped", async () => {
  const w = world([notice(1), notice(2, {office_state: "TX"})], {opp: {failQuery: (_sql, values) => values.includes("TX")}});
  w.addActive("a@example.com", {officeState: "TX"});
  const bad = w.addActive("b@example.com", {naics: "541512"});
  w.alertsSqlite.prepare("UPDATE alert_subscriptions SET filters_json = '{not json' WHERE id = ?").run(bad);
  w.addActive("b@example.com", {setAside: "SBA"}, {created_at: "2026-12-02T00:00:00.000Z"});
  const realLog = console.log;
  console.log = () => {};
  try {
    assert.equal((await runNightlyAlerts(w.env, w.deps)).complete, false);
    assert.equal((await runNightlyAlerts(w.env, w.deps)).complete, false);
    assert.equal((await runNightlyAlerts(w.env, w.deps)).complete, true);
    assert.equal((await runNightlyAlerts(w.env, w.deps)).skipped, "already_processed");
  } finally { console.log = realLog; }
  assert.equal(w.sent.length, 0);
  // The failing alert keeps its watermark and catches up on the next file date.
  assert.equal(w.rowsOf("SELECT last_sent_file_date AS d FROM alert_subscriptions WHERE email = 'a@example.com'")[0].d, "2026-12-10");
  assert.equal(w.rowsOf("SELECT attempts FROM alert_runs")[0].attempts, 3);
});

const quiet = async <T>(fn: () => Promise<T>): Promise<T> => {
  const realLog = console.log;
  console.log = () => {};
  try { return await fn(); } finally { console.log = realLog; }
};

test("the record is written before the send, so a database failure can never cause a second digest", async () => {
  // The record batch fails on every try, for every tick of the file date.
  const down: Hooks = {failBatch: sqls => sqls.some(sql => /INSERT OR IGNORE INTO alert_sent_notices/.test(sql))};
  const w = world([notice(1), notice(2)], {alerts: down});
  w.addActive("a@example.com", {naics: "541512"});
  await quiet(async () => {
    for (let tick = 0; tick < 3; tick++) {
      const out = await runNightlyAlerts(w.env, w.deps);
      assert.deepEqual([out.usersEmailed, out.errors], [0, 1], `tick ${tick}`);
    }
    assert.equal((await runNightlyAlerts(w.env, w.deps)).skipped, "already_processed");
  });
  assert.equal(w.sent.length, 0); // nothing recorded, so nothing sent, on all three ticks
  assert.equal(w.rowsOf("SELECT last_sent_file_date AS d FROM alert_subscriptions")[0].d, "2026-12-10");
  // The database is back the next night: one digest, with both nights' notices.
  down.failBatch = undefined;
  w.setFileDate("2026-12-12");
  await runNightlyAlerts(w.env, w.deps);
  assert.equal(w.sent.length, 1);
  assert.match(w.sent[0].subject, /^2\ new\ or\ updated\ SAM\.gov\ notices:\ NAICS\ 541512 \(Dec \d{1,2}\)$/);

  // One failed record, then recovery on the next tick of the same file date.
  let failures = 1;
  const w2 = world([notice(1), notice(2)], {alerts: {failBatch: sqls => sqls.some(sql => /INSERT OR IGNORE INTO alert_sent_notices/.test(sql)) && failures-- > 0}});
  w2.addActive("a@example.com", {naics: "541512"});
  await quiet(async () => {
    assert.equal((await runNightlyAlerts(w2.env, w2.deps)).complete, false);
    assert.equal(w2.sent.length, 0);
    assert.equal((await runNightlyAlerts(w2.env, w2.deps)).complete, true);
  });
  assert.equal(w2.sent.length, 1);

  // Every write after the send fails (counts, close-out): still exactly one digest,
  // on this tick, the next tick, and the next file date.
  let sentYet = false;
  const w3 = world([notice(1), notice(2)], {alerts: {failBatch: () => sentYet}});
  w3.addActive("a@example.com", {naics: "541512"});
  const good = w3.deps.send;
  w3.deps.send = async (creds: any, params: SesEmailParams) => { sentYet = true; return good(creds, params); };
  await quiet(async () => {
    assert.equal((await runNightlyAlerts(w3.env, w3.deps)).complete, false);
    w3.alertsSqlite.prepare("UPDATE alert_runs SET lease_until = NULL").run(); // as if the lease ran out
    // With the database still down a tick cannot even claim the run; it fails and sends nothing.
    await assert.rejects(runNightlyAlerts(w3.env, w3.deps));
    // Database back: same file date, then the next one.
    sentYet = false;
    w3.deps.send = good;
    assert.equal((await runNightlyAlerts(w3.env, w3.deps)).complete, true);
    w3.setFileDate("2026-12-12");
    assert.equal((await runNightlyAlerts(w3.env, w3.deps)).complete, true);
  });
  assert.equal(w3.sent.length, 1);
  assert.equal(w3.rowsOf("SELECT COUNT(*) AS n FROM alert_sent_notices")[0].n, 2);
});

test("a send SES refuses is undone; a send that timed out counts as sent and is never repeated", async () => {
  // Refused with a 5xx: the record is taken back and the next tick sends it.
  const w = world([notice(1), notice(2)]);
  w.addActive("a@example.com", {naics: "541512"}, {last_sent_at: "2026-12-10T07:00:00.000Z"});
  w.alertsSqlite.prepare("INSERT INTO alert_sent_notices (email, notice_id, sent_at) VALUES ('a@example.com', ?, ?)").run(nid(900), "2026-12-10T07:00:00.000Z");
  const good = w.deps.send;
  w.deps.send = async () => { throw new SesError("Service unavailable", 503, "ServiceUnavailable"); };
  await quiet(async () => {
    const out = await runNightlyAlerts(w.env, w.deps);
    assert.deepEqual([out.usersEmailed, out.complete], [0, false]);
  });
  assert.deepEqual(w.rowsOf("SELECT notice_id FROM alert_sent_notices").map(r => r.notice_id), [nid(900)]); // older history untouched
  assert.deepEqual({...w.rowsOf("SELECT last_sent_file_date AS d, last_sent_at AS t FROM alert_subscriptions")[0]}, {d: "2026-12-10", t: "2026-12-10T07:00:00.000Z"});
  assert.deepEqual(w.stats(), {send_errors: 1});
  w.deps.send = good;
  assert.equal((await quiet(() => runNightlyAlerts(w.env, w.deps))).complete, true);
  assert.equal(w.sent.length, 1);

  // Timed out: SES may have it. Recorded as sent, not retried this tick or later.
  const t = world([notice(1), notice(2)]);
  t.addActive("a@example.com", {naics: "541512"});
  let tries = 0;
  t.deps.send = async () => { tries++; throw new SesError("SES request timed out.", 0, "Timeout"); };
  await quiet(async () => {
    const out = await runNightlyAlerts(t.env, t.deps);
    assert.deepEqual([out.usersEmailed, out.errors, out.complete], [1, 0, true]);
    assert.equal((await runNightlyAlerts(t.env, t.deps)).skipped, "already_processed");
    t.setFileDate("2026-12-12");
    await runNightlyAlerts(t.env, t.deps);
  });
  assert.equal(tries, 1);
  assert.equal(t.rowsOf("SELECT COUNT(*) AS n FROM alert_sent_notices")[0].n, 2);
  assert.equal(t.rowsOf("SELECT send_failures AS f FROM alert_subscriptions")[0].f, 0);

  // Subscribe with a timeout: the row stays, the budget is spent, the answer
  // is the usual one, and the link in the email that may have arrived works.
  const s = world();
  let confirmUrl = "";
  s.deps.send = async (_creds: any, params: SesEmailParams) => { confirmUrl = confirmUrlIn(params); throw new SesError("SES request timed out.", 0, "Timeout"); };
  const res = await quiet(() => subscribe(s, "a@example.com", {naics: "541512"}));
  assert.equal(res.status, 200);
  assert.match((await res.json() as any).message, /^Check a@example\.com for a confirmation link\./);
  assert.equal(s.rowsOf("SELECT status FROM alert_subscriptions")[0].status, "pending");
  assert.equal(s.rowsOf("SELECT COUNT(*) AS n FROM alert_confirm_sends")[0].n, 1);
  const token = new URL(confirmUrl).searchParams.get("token")!;
  assert.match(await (await call(s, formPost(`${BASE}/confirm`, {token}))).text(), /SAM\.gov alert is active/);
  // Asking again does not send a second one.
  let again = 0;
  s.deps.send = async () => { again++; return {messageId: "x"}; };
  const s2 = world();
  s2.deps.send = async () => { throw new SesError("SES request timed out.", 0, "Timeout"); };
  await quiet(() => subscribe(s2, "b@example.com", {naics: "541512"}));
  s2.deps.send = async () => { again++; return {messageId: "x"}; };
  assert.equal((await subscribe(s2, "b@example.com", {naics: "541512"})).status, 200);
  assert.equal(again, 0);
});

test("a subscriber with one failing alert gets one digest, not two", async () => {
  const hooks: Hooks = {failQuery: (_sql, values) => values.includes("TX")};
  const w = world([notice(1), notice(2, {office_state: "TX", naics_code: "236220"})], {opp: hooks});
  const good = w.addActive("a@example.com", {naics: "541512"});
  const broken = w.addActive("a@example.com", {officeState: "TX"}, {created_at: "2026-12-02T00:00:00.000Z"});
  // Tick 1: the TX query fails, so nothing goes out and nothing moves.
  const first = await quiet(() => runNightlyAlerts(w.env, w.deps));
  assert.deepEqual([first.usersEmailed, first.complete], [0, false]);
  assert.equal(w.sent.length, 0);
  assert.deepEqual(w.rowsOf("SELECT DISTINCT last_sent_file_date AS d FROM alert_subscriptions").map(r => r.d), ["2026-12-10"]);
  // Tick 2: the query works. One digest carrying both alerts.
  hooks.failQuery = undefined;
  assert.equal((await quiet(() => runNightlyAlerts(w.env, w.deps))).complete, true);
  assert.equal(w.sent.length, 1);
  assert.equal(w.sent[0].subject, "2 new or updated SAM.gov notices across 2 alerts (Dec 11)");

  // An alert that never recovers: held for two passes, then on the last pass
  // the digest goes without it. Still one email for the file date.
  const p = world([notice(1), notice(2, {office_state: "TX", naics_code: "236220"})], {opp: {failQuery: (_sql, values) => values.includes("TX")}});
  const ok = p.addActive("a@example.com", {naics: "541512"});
  const bad = p.addActive("a@example.com", {officeState: "TX"}, {created_at: "2026-12-02T00:00:00.000Z"});
  await quiet(async () => {
    assert.equal((await runNightlyAlerts(p.env, p.deps)).complete, false);
    assert.equal((await runNightlyAlerts(p.env, p.deps)).complete, false);
    assert.equal(p.sent.length, 0);
    assert.equal((await runNightlyAlerts(p.env, p.deps)).complete, true);
    assert.equal((await runNightlyAlerts(p.env, p.deps)).skipped, "already_processed");
  });
  assert.equal(p.sent.length, 1);
  assert.match(p.sent[0].subject, /^1\ new\ or\ updated\ SAM\.gov\ notice:\ NAICS\ 541512 \(Dec \d{1,2}\)$/);
  const marks = Object.fromEntries(p.rowsOf("SELECT id, last_sent_file_date AS d FROM alert_subscriptions").map(r => [r.id, r.d]));
  assert.deepEqual(marks, {[ok]: "2026-12-11", [bad]: "2026-12-10"}); // the failed alert catches up the next night
  void good; void broken;
});

test("refusals: dead addresses never hold up healthy ones, and a systemic refusal never counts against anyone", async () => {
  const refuse = (dead: (to: string) => boolean, w: World) => {
    const good = w.deps.send;
    w.deps.send = async (creds: any, params: SesEmailParams) => {
      if (dead(params.to)) throw new SesError(`Invalid recipient ${params.to}`, 400, "BadRequestException");
      return good(creds, params);
    };
  };
  const list = (names: string[], w: World, fields: Record<string, unknown> = {}) =>
    names.forEach((name, i) => w.addActive(`${name}@example.com`, {naics: String(541511 + i)}, fields));
  const notices = (n: number) => Array.from({length: n}, (_, i) => notice(i + 1, {naics_code: String(541511 + i)}));

  // Three dead addresses that sort together, then five healthy ones.
  const names = ["a1", "a2", "a3", "b1", "b2", "b3", "b4", "b5"];
  const w = world(notices(8));
  list(names, w);
  refuse(to => to.startsWith("a"), w);
  const out = await quiet(() => runNightlyAlerts(w.env, w.deps));
  assert.deepEqual([out.usersEmailed, out.complete], [5, true]);
  assert.deepEqual(w.sent.map(m => m.to), ["b1", "b2", "b3", "b4", "b5"].map(n => `${n}@example.com`));
  assert.deepEqual(w.rowsOf("SELECT email, send_failures AS f FROM alert_subscriptions ORDER BY email").map(r => `${r.email.slice(0, 2)} ${r.f}`),
    ["a1 1", "a2 1", "a3 1", "b1 0", "b2 0", "b3 0", "b4 0", "b5 0"]);
  // Two more nights: the dead three are removed on the third, the healthy five get every digest.
  await quiet(async () => {
    for (const [night, date] of ["2026-12-12", "2026-12-13"].entries()) {
      w.setFileDate(date);
      for (let i = 0; i < 8; i++) w.addNotice(notice(100 * (night + 1) + i, {naics_code: String(541511 + i), posted_date: minusOne(date), posted_at: `${minusOne(date)} 12:00:00`}));
      assert.equal((await runNightlyAlerts(w.env, w.deps)).complete, true, date);
    }
  });
  assert.equal(w.sent.length, 15);
  assert.deepEqual(w.rowsOf("SELECT email FROM alert_subscriptions ORDER BY email").map(r => r.email.slice(0, 2)), ["b1", "b2", "b3", "b4", "b5"]);
  assert.equal(w.stats().removed, 3);

  // Every send refused with a 400 that is not a known account problem:
  // after four nights nobody is removed and nobody is counted against.
  const five = ["u1", "u2", "u3", "u4", "u5"];
  const sys = world(notices(5));
  list(five, sys, {send_failures: 2}); // each one refusal away from removal
  let tries = 0;
  sys.deps.send = async () => { tries++; throw new SesError("Something new and systemic", 400, "BadRequestException"); };
  await quiet(async () => {
    for (const date of ["2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14"]) {
      sys.setFileDate(date);
      for (let tick = 0; tick < 4; tick++) await runNightlyAlerts(sys.env, sys.deps);
    }
  });
  assert.equal(tries, 4 * 3 * 5); // retried up to RUN_MAX_ATTEMPTS (3) per night when end-of-pass breaker trips
  assert.deepEqual(sys.rowsOf("SELECT send_failures AS f, last_sent_file_date AS d FROM alert_subscriptions").map(r => `${r.f} ${r.d}`), Array(5).fill("2 2026-12-10"));
  assert.equal(sys.rowsOf("SELECT COUNT(*) AS n FROM alert_sent_notices")[0].n, 0);
  assert.equal(sys.stats().removed, undefined);

  // A longer list where nothing gets through: the pass stops after six.
  const many = ["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8", "c9"];
  const stop = world(notices(9));
  list(many, stop, {send_failures: 2});
  let stopTries = 0;
  stop.deps.send = async () => { stopTries++; throw new SesError("Something new and systemic", 400, "BadRequestException"); };
  const stopped = await quiet(() => runNightlyAlerts(stop.env, stop.deps));
  assert.equal(stopTries, 6);
  assert.equal(stopped.complete, false);
  assert.equal(stop.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE send_failures = 2")[0].n, 9);

  // More than half refused, mixed in with good sends: the pass runs to the
  // end, the healthy ones get mail, and no refusal is counted.
  const mixed = ["d1", "d2", "d3", "d4", "d5", "d6", "d7"];
  const r = world(notices(7));
  list(mixed, r, {send_failures: 2});
  refuse(to => ["d1", "d3", "d4", "d6"].some(n => to.startsWith(n)), r);
  const half = await quiet(() => runNightlyAlerts(r.env, r.deps));
  assert.equal(half.complete, false); // end-of-pass breaker trips -> leave incomplete for 5-minute retry
  assert.deepEqual(r.sent.map(m => m.to), ["d2@example.com", "d5@example.com", "d7@example.com"]);
  assert.equal(r.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 7);
  assert.deepEqual(r.rowsOf("SELECT email FROM alert_subscriptions WHERE last_sent_file_date = '2026-12-11' ORDER BY email").map(x => x.email.slice(0, 2)), ["d2", "d5", "d7"]);
  assert.equal(r.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE send_failures = 2 AND last_sent_file_date = '2026-12-10'")[0].n, 4);
});

test("a run that lost its lease does not complete the file date or clear the new holder's lease", async () => {
  const w = world([notice(1)]);
  w.addActive("a@example.com", {naics: "541512"});
  const good = w.deps.send;
  const theirs = new Date(Date.now() + 10 * 60_000).toISOString();
  w.deps.send = async (creds: any, params: SesEmailParams) => {
    // While this run is sending, its lease runs out and another run claims the file date.
    w.alertsSqlite.prepare("UPDATE alert_runs SET lease_until = ?").run(theirs);
    return good(creds, params);
  };
  const out = await quiet(() => runNightlyAlerts(w.env, w.deps));
  assert.equal(out.complete, false);
  assert.deepEqual({...w.rowsOf("SELECT completed_at, lease_until, users_emailed FROM alert_runs")[0]}, {completed_at: null, lease_until: theirs, users_emailed: 0});
  assert.equal(w.sent.length, 1);
});

test("an address with a confirmed alert can set more than three alerts a day, and re-add one it removed", async () => {
  const w = world();
  const codes = ["541511", "541512", "541513", "541519", "541611", "541612"];
  for (const code of codes) {
    const before = w.sent.length;
    assert.equal((await subscribe(w, "a@example.com", {naics: code})).status, 200);
    assert.equal(w.sent.length, before + 1, `confirmation for ${code}`);
    const token = new URL(confirmUrlIn(w.sent[w.sent.length - 1])).searchParams.get("token")!;
    assert.equal((await call(w, formPost(`${BASE}/confirm`, {token}))).status, 200);
  }
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE status = 'active'")[0].n, 6);

  // Remove one on the manage page, then set it again the same day.
  const manage = await signToken({act: "manage", email: "a@example.com", exp: Date.now() + 60_000}, SECRET);
  const removedId = w.rowsOf("SELECT id FROM alert_subscriptions WHERE summary = 'NAICS 541512'")[0].id;
  assert.equal((await call(w, formPost(`${BASE}/delete`, {token: manage, id: removedId}))).status, 303);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 5);
  await subscribe(w, "a@example.com", {naics: "541512"});
  assert.equal(w.sent.length, 7);
  assert.equal(w.rowsOf("SELECT status FROM alert_subscriptions WHERE summary = 'NAICS 541512'")[0].status, "pending");
  // While that one is pending, asking again inside 24 hours sends nothing more.
  await subscribe(w, "a@example.com", {naics: "541512"});
  assert.equal(w.sent.length, 7);
  // The day's ceiling for a confirmed address is ten confirmation emails.
  for (const code of ["236220", "237310", "238210", "541330", "541620"]) await subscribe(w, "a@example.com", {naics: code});
  // Six sends are on record (the removed alert's was cleared, its re-add added one),
  // so four of these five go out and the fifth is silent.
  assert.equal(w.sent.length, 11);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_confirm_sends WHERE email = 'a@example.com'")[0].n, 10);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE email = 'a@example.com'")[0].n, 10);

  // An address that has confirmed nothing stays at three.
  for (const code of codes) await subscribe(w, "stranger@example.com", {naics: code});
  assert.equal(w.sent.filter(m => m.to === "stranger@example.com").length, 3);
});

test("alert_stats counts each event once under the Eastern date, with no address or filter in it", async () => {
  assert.equal(easternDay(new Date("2026-12-12T03:30:00Z")), "2026-12-11"); // 10:30 p.m. Eastern the day before
  assert.equal(easternDay(new Date("2026-07-01T03:59:00Z")), "2026-06-30"); // daylight time
  assert.equal(easternDay(new Date("2026-07-01T04:00:00Z")), "2026-07-01");

  const rows = Array.from({length: 18}, (_, i) => notice(i + 1, {posted_at: `2026-12-10 ${String(i).padStart(2, "0")}:00:00`}));
  const w = world(rows);
  // Two sign-ups, one confirmed.
  await subscribe(w, "a@example.com", {naics: "541512"});
  await subscribe(w, "a@example.com", {setAside: "SBA"});
  await subscribe(w, "a@example.com", {naics: "541512"}); // repeat: no email, no count
  const token = new URL(confirmUrlIn(w.sent[0])).searchParams.get("token")!;
  await call(w, formPost(`${BASE}/confirm`, {token}));
  await call(w, formPost(`${BASE}/confirm`, {token})); // pressed twice: counted once
  assert.deepEqual(w.stats(), {confirmed: 1, signups: 2});

  // A digest of 18 notices shows 15.
  w.alertsSqlite.prepare("UPDATE alert_subscriptions SET last_sent_file_date = '2026-12-10' WHERE status = 'active'").run();
  w.addActive("dead@example.com", {officeState: "MD"}, {send_failures: 2});
  const good = w.deps.send;
  w.deps.send = async (creds: any, params: SesEmailParams) => {
    if (params.to === "dead@example.com") throw new SesError("Address is on the suppression list", 400, "MessageRejected");
    return good(creds, params);
  };
  await quiet(() => runNightlyAlerts(w.env, w.deps));
  // dead@ was refused for the third night: removed and counted as one row removed.
  assert.deepEqual(w.stats(), {confirmed: 1, digests: 1, notices: 15, removed: 1, send_errors: 1, signups: 2});

  // Unsubscribe-all removes the active alert and the pending one; only the
  // confirmed one is a removal.
  await call(w, formPost(`${BASE}/unsubscribe?token=${encodeURIComponent(await unsubToken("a@example.com"))}`, {}));
  await call(w, formPost(`${BASE}/unsubscribe?token=${encodeURIComponent(await unsubToken("a@example.com"))}`, {})); // nothing left: no count
  assert.deepEqual(w.stats(), {confirmed: 1, digests: 1, notices: 15, removed: 2, send_errors: 1, signups: 2});
  const dump = JSON.stringify(w.rowsOf("SELECT * FROM alert_stats"));
  assert.doesNotMatch(dump, /@|541512|SBA/);
  assert.deepEqual(Object.keys(w.rowsOf("SELECT * FROM alert_stats")[0]).sort(), ["day", "metric", "n"]);
});

test("a missing or failing alert_stats table never blocks sign-up, confirm, digests or unsubscribe", async () => {
  const w = world([notice(1)]);
  w.alertsSqlite.exec("DROP TABLE alert_stats");
  await quiet(async () => {
    assert.equal((await subscribe(w, "a@example.com", {naics: "541512"})).status, 200);
    assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_confirm_sends")[0].n, 1); // the budget row still lands
    const token = new URL(confirmUrlIn(w.sent[0])).searchParams.get("token")!;
    assert.match(await (await call(w, formPost(`${BASE}/confirm`, {token}))).text(), /SAM\.gov alert is active/);
    w.alertsSqlite.prepare("UPDATE alert_subscriptions SET last_sent_file_date = '2026-12-10'").run();
    const out = await runNightlyAlerts(w.env, w.deps);
    assert.deepEqual([out.usersEmailed, out.complete], [1, true]);
    const gone = await call(w, formPost(`${BASE}/unsubscribe?token=${encodeURIComponent(await unsubToken("a@example.com"))}`, {}));
    assert.equal(await gone.text(), "Unsubscribed");
  });
  assert.equal(w.sent.length, 2);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 0);
});

test("the first production schema plus migration 001 runs the whole flow", async () => {
  const w = world([notice(1), notice(2)], {}, FIRST_SCHEMA);
  // Rows as the first version left them: a quoted watermark and a soft-unsubscribed row.
  w.alertsSqlite.prepare("INSERT INTO alert_subscriptions (id, email, filter_hash, filters_json, summary, status, created_at, confirmed_at, last_sent_file_date) VALUES ('old-1', 'old@example.com', 'h1', ?, 'NAICS 541512', 'active', '2026-12-09T00:00:00.000Z', '2026-12-09T00:01:00.000Z', ?)").run(JSON.stringify({naics_codes: ["541512"]}), '"2026-12-10"');
  w.alertsSqlite.prepare("INSERT INTO alert_subscriptions (id, email, filter_hash, filters_json, summary, status, created_at, unsubscribed_at) VALUES ('old-2', 'left@example.com', 'h2', '{}', 'SBA', 'unsubscribed', '2026-12-09T00:00:00.000Z', '2026-12-10T00:00:00.000Z')").run();
  w.alertsSqlite.prepare("INSERT INTO alert_runs (file_date, started_at, completed_at) VALUES (?, '2026-12-10T07:00:00.000Z', '2026-12-10T07:01:00.000Z')").run('"2026-12-10"');
  w.alertsSqlite.exec(migration);
  w.alertsSqlite.exec(migration2);
  w.alertsSqlite.exec(migration3);
  assert.equal(w.rowsOf("SELECT last_sent_file_date AS d FROM alert_subscriptions WHERE id = 'old-1'")[0].d, "2026-12-10");
  assert.equal(w.rowsOf("SELECT budget_key FROM alert_subscriptions WHERE id = 'old-1'")[0].budget_key, "old@example.com");
  // Migrated and fresh databases have the same tables, columns and indexes.
  const shape = (db: DatabaseSync) => (db.prepare("SELECT name FROM sqlite_master WHERE type IN ('table', 'index') AND name NOT LIKE 'sqlite_%' ORDER BY name").all() as any[])
    .map(o => `${o.name}(${(db.prepare(`PRAGMA table_info(${o.name})`).all() as any[]).map(c => c.name).sort().join(",")})`);
  const fresh = new DatabaseSync(":memory:");
  fresh.exec(alertsSchema);
  assert.deepEqual(shape(w.alertsSqlite), shape(fresh));

  // subscribe -> confirm -> nightly run -> unsubscribe
  assert.equal((await subscribe(w, "new@example.com", {setAside: "SBA", open_only: true})).status, 200);
  const token = new URL(confirmUrlIn(w.sent[0])).searchParams.get("token")!;
  assert.match(await (await call(w, formPost(`${BASE}/confirm`, {token}))).text(), /SAM\.gov alert is active/);
  w.addNotice(notice(3, {set_aside_code: "SBA"}));
  w.alertsSqlite.prepare("UPDATE alert_subscriptions SET last_sent_file_date = '2026-12-10' WHERE email = 'new@example.com'").run();
  const out = await quiet(() => runNightlyAlerts(w.env, w.deps));
  assert.deepEqual({...out}, {fileDate: "2026-12-11", usersEmailed: 2, alertsMatched: 2, errors: 0, complete: true});
  assert.deepEqual(w.sent.slice(1).map(m => `${m.to}: ${m.subject}`), [
    "new@example.com: 1 new or updated SAM.gov notice: SBA · open only (Dec 11)",
    "old@example.com: 3 new or updated SAM.gov notices: NAICS 541512 (Dec 11)",
  ]);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE status = 'unsubscribed'")[0].n, 0); // pruned at close-out
  const digest = w.sent[1];
  const gone = await call(w, formPost(digest.listUnsubscribeUrl!, {"List-Unsubscribe": "One-Click"}));
  assert.equal(await gone.text(), "Unsubscribed");
  assert.deepEqual(w.rowsOf("SELECT email FROM alert_subscriptions").map(r => r.email), ["old@example.com"]);
  assert.deepEqual(w.stats(), {confirmed: 1, digests: 2, notices: 4, removed: 1, signups: 1});
  // The migration's repeatable block can run again; it stops at the first ALTER.
  assert.throws(() => w.alertsSqlite.exec(migration), /duplicate column name/);
  assert.throws(() => w.alertsSqlite.exec(migration3), /duplicate column name/);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 1);
});

test("a run that hits its query budget pauses and the next tick resumes where it stopped", async () => {
  const states = ["AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA"];
  const w = world(states.map((state, i) => notice(i + 1, {office_state: state})));
  states.forEach((state, i) => w.addActive(`user${i}@example.com`, {officeState: state}));

  const first = await runNightlyAlerts(w.env, {...w.deps, maxQueries: 30});
  assert.equal(first.complete, false);
  assert.ok(first.usersEmailed > 0 && first.usersEmailed < 10, `sent ${first.usersEmailed} of 10 before the budget`);
  assert.equal(w.rowsOf("SELECT completed_at FROM alert_runs")[0].completed_at, null);
  assert.equal(w.rowsOf("SELECT attempts FROM alert_runs")[0].attempts, 0); // a budget pause is not a failed attempt

  let ticks = 1;
  let last = first;
  while (!last.complete && ticks < 10) {
    const before = w.ALERTS_DB.queries + w.DB.queries;
    last = await runNightlyAlerts(w.env, {...w.deps, maxQueries: 30});
    assert.ok(w.ALERTS_DB.queries + w.DB.queries - before <= 30, "one tick stays inside its budget");
    ticks++;
  }
  assert.equal(last.complete, true);
  assert.ok(ticks > 1);
  // Everyone got exactly one digest.
  assert.deepEqual(w.sent.map(m => m.to).sort(), states.map((_, i) => `user${i}@example.com`).sort());
  const run = w.rowsOf("SELECT users_emailed, alerts_matched, errors, completed_at FROM alert_runs")[0];
  assert.deepEqual([run.users_emailed, run.alerts_matched, run.errors], [10, 10, 0]); // counters add up across ticks
  assert.ok(run.completed_at);

  // Once the file date is done, a tick is two reads and nothing else.
  const before = w.ALERTS_DB.queries + w.DB.queries;
  assert.equal((await runNightlyAlerts(w.env, w.deps)).skipped, "already_processed");
  assert.equal(w.ALERTS_DB.queries + w.DB.queries - before, 2);
});

test("the lease lets only one of two overlapping runs send", async () => {
  const w = world([notice(1)]);
  w.addActive("a@example.com", {naics: "541512"});
  const [one, two] = await Promise.all([runNightlyAlerts(w.env, w.deps), runNightlyAlerts(w.env, w.deps)]);
  assert.deepEqual([one.skipped, two.skipped].sort(), ["locked", undefined].sort());
  assert.equal(w.sent.length, 1);

  // A lease still held by a run that is working blocks; an expired one does not.
  const held = world([notice(1)]);
  held.addActive("a@example.com", {naics: "541512"});
  held.alertsSqlite.prepare("INSERT INTO alert_runs (file_date, started_at, lease_until) VALUES ('2026-12-11', ?, ?)").run(new Date().toISOString(), new Date(Date.now() + 60_000).toISOString());
  assert.equal((await runNightlyAlerts(held.env, held.deps)).skipped, "locked");
  assert.equal(held.sent.length, 0);
  held.alertsSqlite.prepare("UPDATE alert_runs SET lease_until = ?").run(new Date(Date.now() - 60_000).toISOString());
  assert.equal((await runNightlyAlerts(held.env, held.deps)).complete, true);
  assert.equal(held.sent.length, 1);
  assert.equal(held.rowsOf("SELECT lease_until FROM alert_runs")[0].lease_until, null);
});

test("throttled sends pause the run; a refused address is dropped after three nights", async () => {
  const realLog = console.log;
  const logged: string[] = [];
  console.log = (line: unknown) => { logged.push(String(line)); };
  try {
    // Throttling: three subscribers in a row fail, the run stops and stays open.
    const states = ["AL", "AK", "AZ", "AR", "CA"];
    const t = world(states.map((state, i) => notice(i + 1, {office_state: state})));
    states.forEach((state, i) => t.addActive(`user${i}@example.com`, {officeState: state}));
    let tries = 0;
    t.deps.send = async () => { tries++; throw new SesError("Maximum sending rate exceeded for user0@example.com", 429, "TooManyRequestsException"); };
    const paused = await runNightlyAlerts(t.env, t.deps);
    assert.equal(tries, 3);
    assert.deepEqual([paused.usersEmailed, paused.complete], [0, false]);
    assert.equal(t.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE last_sent_file_date = '2026-12-10'")[0].n, 5);
    assert.equal(t.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE send_failures > 0")[0].n, 0);

    // A rejected address: counted once a night, removed on the third night.
    const w = world([notice(1)]);
    w.addActive("dead@example.com", {naics: "541512"});
    w.addActive("live@example.com", {naics: "541512"}, {filter_hash: "other"});
    const good = w.deps.send;
    w.deps.send = async (creds: any, params: SesEmailParams) => {
      if (params.to === "dead@example.com") throw new SesError("Address dead@example.com is on the suppression list", 400, "MessageRejected");
      return good(creds, params);
    };
    for (const [night, date] of ["2026-12-11", "2026-12-12", "2026-12-13"].entries()) {
      w.setFileDate(date);
      w.addNotice(notice(100 + night, {posted_date: minusOne(date), posted_at: `${minusOne(date)} 12:00:00`}));
      const out = await runNightlyAlerts(w.env, w.deps);
      assert.equal(out.complete, true, date);
      const left = w.rowsOf("SELECT send_failures AS f FROM alert_subscriptions WHERE email = 'dead@example.com'");
      if (night < 2) assert.deepEqual(left.map(r => r.f), [night + 1]);
      else assert.deepEqual(left, []);
    }
    assert.equal(w.sent.filter(m => m.to === "live@example.com").length, 3);
    assert.equal(w.rowsOf("SELECT send_failures AS f FROM alert_subscriptions WHERE email = 'live@example.com'")[0].f, 0);

    // The SES sandbox refuses everyone; that must never count against an address.
    const s = world([notice(1)]);
    s.addActive("a@example.com", {naics: "541512"});
    s.deps.send = async () => { throw new SesError("Email address is not verified: a@example.com", 400, "MessageRejected"); };
    for (let i = 0; i < 4; i++) await runNightlyAlerts(s.env, s.deps);
    assert.deepEqual(s.rowsOf("SELECT send_failures AS f, last_sent_file_date AS d FROM alert_subscriptions").map(r => ({...r})), [{f: 0, d: "2026-12-10"}]);
  } finally {
    console.log = realLog;
  }
  assert.ok(logged.some(line => /"event":"nightly_alert_send_failed","status":429,"code":"TooManyRequestsException"/.test(line)));
  assert.ok(logged.every(line => !/@example\.com/.test(line)), "no address in any log line");
});

const minusOne = (date: string) => new Date(Date.parse(`${date}T00:00:00Z`) - 86400_000).toISOString().slice(0, 10);

test("the nightly close-out prunes old history, stale pending rows and legacy unsubscribed rows", async () => {
  const w = world();
  w.addActive("keep@example.com", {naics: "541512"});
  w.addActive("stale@example.com", {naics: "541512"}, {status: "pending", confirmed_at: null, created_at: new Date(Date.now() - 8 * 86400_000).toISOString(), filter_hash: "p1"});
  w.addActive("new@example.com", {naics: "541512"}, {status: "pending", confirmed_at: null, created_at: new Date(Date.now() - 86400_000).toISOString(), filter_hash: "p2"});
  w.addActive("left@example.com", {naics: "541512"}, {status: "unsubscribed", filter_hash: "p3"});
  const day = (n: number) => new Date(Date.now() - n * 86400_000).toISOString();
  const sentIns = w.alertsSqlite.prepare("INSERT INTO alert_sent_notices (email, notice_id, sent_at) VALUES ('keep@example.com', ?, ?)");
  sentIns.run(nid(1), day(46));
  sentIns.run(nid(2), day(44));
  const confIns = w.alertsSqlite.prepare("INSERT INTO alert_confirm_sends (email, filter_hash, sent_at) VALUES ('x@example.com', 'h', ?)");
  confIns.run(day(3));
  confIns.run(day(1));
  assert.equal((await runNightlyAlerts(w.env, w.deps)).complete, true);
  assert.deepEqual(w.rowsOf("SELECT email FROM alert_subscriptions ORDER BY email").map(r => r.email), ["keep@example.com", "new@example.com"]);
  assert.deepEqual(w.rowsOf("SELECT notice_id FROM alert_sent_notices").map(r => r.notice_id), [nid(2)]);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_confirm_sends")[0].n, 1);
});

test("ses.ts retries throttling with a fresh signature, reads the error header, and never fails an accepted send", async () => {
  const realFetch = globalThis.fetch;
  const creds = {accessKeyId: "AKIATEST", secretAccessKey: "secret", region: "us-east-2"};
  const mail = {from: "noreply@1102tools.com", to: "a@example.com", subject: "s", html: "<p>h</p>", text: "t", listUnsubscribeUrl: "https://sam.1102tools.com/u"};
  const calls: {auth: string; hasSignal: boolean; body: any}[] = [];
  let answers: (() => Response)[] = [];
  globalThis.fetch = (async (_input: any, init: any) => {
    calls.push({auth: init.headers.Authorization, hasSignal: init.signal instanceof AbortSignal, body: JSON.parse(init.body)});
    const next = answers.shift();
    if (!next) throw new TypeError("network down");
    return next();
  }) as typeof fetch;
  const throttled = () => new Response(JSON.stringify({message: "Maximum sending rate exceeded."}), {status: 429, headers: {"x-amzn-errortype": "TooManyRequestsException:http://internal.amazon.com/coral/com.amazon.coral.availability/"}});
  try {
    answers = [throttled, () => new Response("upstream hiccup", {status: 503}), () => new Response("accepted, but not JSON", {status: 200})];
    assert.deepEqual(await sendSesEmail(creds, mail, {backoffMs: 1}), {messageId: ""});
    assert.equal(calls.length, 3);
    assert.ok(calls.every(c => c.hasSignal), "every try carries a timeout");
    assert.ok(calls.every(c => /^AWS4-HMAC-SHA256 Credential=AKIATEST\/\d{8}\/us-east-2\/ses\/aws4_request, SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date, Signature=[0-9a-f]{64}$/.test(c.auth)));
    assert.deepEqual(calls[0].body.Content.Simple.Headers, [{Name: "List-Unsubscribe", Value: "<https://sam.1102tools.com/u>"}, {Name: "List-Unsubscribe-Post", Value: "List-Unsubscribe=One-Click"}]);

    calls.length = 0;
    answers = [throttled, throttled, throttled, throttled];
    await assert.rejects(sendSesEmail(creds, mail, {backoffMs: 1}), (err: any) => err instanceof SesError && err.status === 429 && err.code === "TooManyRequestsException");
    assert.equal(calls.length, 3); // three tries, then give up

    calls.length = 0;
    answers = [() => new Response(JSON.stringify({message: "Email address is not verified.", __type: "com.amazon#MessageRejected"}), {status: 400})];
    await assert.rejects(sendSesEmail(creds, mail, {backoffMs: 1}), (err: any) => err.status === 400 && err.code === "MessageRejected");
    assert.equal(calls.length, 1); // a rejection is not retried

    calls.length = 0;
    answers = [];
    await assert.rejects(sendSesEmail(creds, mail, {backoffMs: 1}), (err: any) => err instanceof SesError && err.status === 0 && err.code === "NetworkError");
    assert.equal(calls.length, 3);

    // A timeout is different: the request went out, so SES may have taken the
    // message. One try only, and the caller is told it may have been sent.
    calls.length = 0;
    globalThis.fetch = (async (_input: any, init: any) => {
      calls.push({auth: init.headers.Authorization, hasSignal: init.signal instanceof AbortSignal, body: JSON.parse(init.body)});
      return new Promise<Response>((_resolve, reject) => init.signal.addEventListener("abort", () => reject(init.signal.reason)));
    }) as typeof fetch;
    await assert.rejects(sendSesEmail(creds, mail, {backoffMs: 1, timeoutMs: 20}), (err: any) => err instanceof SesError && err.code === "Timeout" && sesMaybeSent(err) && !sesRetryable(err));
    assert.equal(calls.length, 1);
    assert.equal(sesMaybeSent(new SesError("x", 0, "NetworkError")), false);
    assert.equal(sesRetryable(new SesError("x", 0, "NetworkError")), true);
    globalThis.fetch = (async (_input: any, init: any) => {
      calls.push({auth: init.headers.Authorization, hasSignal: init.signal instanceof AbortSignal, body: JSON.parse(init.body)});
      return answers.shift()!();
    }) as typeof fetch;

    calls.length = 0;
    answers = [() => new Response(JSON.stringify({MessageId: "abc"}), {status: 200})];
    assert.deepEqual(await sendSesEmail(creds, {...mail, listUnsubscribeUrl: undefined}), {messageId: "abc"});
    assert.equal(calls[0].body.Content.Simple.Headers, undefined);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("the first digest after confirming has no backlog day; later nights keep the overlap", async () => {
  const w = world([
    notice(1, {posted_date: "2026-12-10", posted_at: "2026-12-10 09:00:00"}), // in the file live at signup
    notice(2, {posted_date: "2026-12-11", posted_at: "2026-12-11 09:00:00"}), // in the next file
  ]);
  w.setFileDate("2026-12-12");
  w.addActive("a@example.com", {naics: "541512"}, {last_sent_file_date: "2026-12-11"});
  await runNightlyAlerts(w.env, w.deps);
  assert.equal(w.sent.length, 1);
  assert.match(w.sent[0].subject, /^1\ new\ or\ updated\ SAM\.gov\ notice:\ NAICS\ 541512 \(Dec \d{1,2}\)$/);
  assert.match(w.sent[0].html, /Notice 2</);
  assert.equal(w.rowsOf("SELECT first_run_done AS f FROM alert_subscriptions")[0].f, 1);

  // Next night: a late post dated the 11th that missed the previous file still arrives.
  w.setFileDate("2026-12-13");
  w.addNotice(notice(3, {posted_date: "2026-12-11", posted_at: "2026-12-11 23:50:00"}));
  await runNightlyAlerts(w.env, w.deps);
  assert.equal(w.sent.length, 2);
  assert.match(w.sent[1].html, /Notice 3</);
});

test("digest rows show set-aside names, one agency name, closed deadlines and award details", async () => {
  const w = world([
    notice(1, {set_aside_code: "SDVOSBC", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "NETWORK CONTRACT OFFICE 17"}),
    notice(2, {response_deadline: "2026-12-09T12:00:00-05:00", response_deadline_utc: "2026-12-09T17:00:00Z", posted_at: "2026-12-10 11:00:00"}),
    notice(3, {notice_type: "Award Notice", response_deadline: null, response_deadline_utc: null, awardee: "ACME LLC", award_amount: 1234567.4, posted_at: "2026-12-10 12:00:00"}),
  ]);
  w.addActive("a@example.com", {naics: "541512"});
  await runNightlyAlerts(w.env, w.deps);
  const {html, text} = w.sent[0];
  assert.match(html, /SDVOSB Set-Aside/);
  assert.doesNotMatch(html, /· SDVOSBC ·/);
  assert.match(html, /Department of Veterans Affairs · Network Contract Office 17/);
  assert.doesNotMatch(html, /Veterans Affairs · Department of Veterans Affairs/);
  assert.match(html, /Closed Dec 9, 2026/);
  assert.match(html, /Due Jan 15, 2099/);
  assert.match(html, /Department of Defense · Department of the Army/);
  assert.match(html, /\(no-reply address\)\.<br>\s*Always confirm deadlines and attachments on SAM\.gov\.<br>/);
  assert.match(html, /Award: ACME LLC · \$1,234,567/);
  assert.match(text, /^  Award: ACME LLC · \$1,234,567$/m);
});

test("digest titles grey the product code; agency names keep codes and acronyms", async () => {
  const w = world([
    notice(1, {title: "53--RIVET,BLIND", department: "DEPT OF DEFENSE", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "DLA AVIATION AT OGDEN, UT"}),
    notice(2, {title: "Plain title", posted_at: "2026-12-10 11:00:00", department: "HEALTH AND HUMAN SERVICES, DEPARTMENT OF", sub_tier: "NATIONAL INSTITUTES OF HEALTH NICHD", office: "OFFICE"}),
    notice(3, {title: "R--VA-ADBM SERVICES", posted_at: "2026-12-10 12:00:00", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W7NU USPFO ACTIVITY OHANG 179"}),
  ]);
  w.addActive("a@example.com", {naics: "541512"});
  await runNightlyAlerts(w.env, w.deps);
  const {html, text} = w.sent[0];
  assert.match(html, />53--<\/span>RIVET,BLIND</);
  assert.match(html, />R--<\/span>VA-ADBM SERVICES</);
  assert.match(html, />Plain title</);
  assert.match(text, /^- 53--RIVET,BLIND$/m); // the plain-text part keeps the exact title
  assert.match(html, /Department of Health and Human Services · National Institutes of Health NICHD/);
  assert.match(html, /Department of Defense · Department of the Army/);
});

test("award lines drop the winner's mailing address so mail apps don't turn it into a map link", async () => {
  const w = world([
    notice(1, {notice_type: "Award Notice", response_deadline: null, response_deadline_utc: null, awardee: "GENCO SYSTEMS INC 13800 COPPERMINE RD Herndon VA 20171-6165 USA", award_amount: 487210}),
    notice(2, {notice_type: "Award Notice", response_deadline: null, response_deadline_utc: null, awardee: "GENERAL DYNAMICS MISSION SYSTEMS, INC. Pittsfield MA 01201 USA", award_amount: 140755319, posted_at: "2026-12-10 11:00:00"}),
  ]);
  w.addActive("a@example.com", {naics: "541512"});
  await runNightlyAlerts(w.env, w.deps);
  const {html, text} = w.sent[0];
  assert.match(html, /Award: GENCO SYSTEMS INC · \$487,210/);
  assert.match(html, /Award: GENERAL DYNAMICS MISSION SYSTEMS, INC\. · \$140,755,319/);
  assert.doesNotMatch(html + text, /COPPERMINE|20171|Pittsfield|01201/);
});

// ---------- hardening round (2026-12-12) ----------

/** A RATE_COUNTER binding backed by the real RateCounter class, in memory. */
function fakeCounter() {
  const objects = new Map<string, RateCounter>();
  const keys: string[] = [];
  return {
    keys,
    down: false,
    idFromName(name: string) { return name; },
    get(id: unknown) {
      const name = String(id);
      if (!objects.has(name)) objects.set(name, new RateCounter());
      const counter = this;
      return {
        fetch: async (url: string, init?: RequestInit) => {
          if (counter.down) throw new Error("Durable Object unreachable");
          keys.push(JSON.parse(String(init?.body)).key);
          return objects.get(name)!.fetch(new Request(url, init));
        },
      };
    },
  };
}

const IP = "198.51.100.7";
const fromIp = (ip = IP) => ({"CF-Connecting-IP": ip});

test("1: subscribe POSTs are counted exactly per IP (5 a minute), keyed on a hash, with CORS on the 429", async () => {
  const w = world();
  const counter = fakeCounter();
  w.env.RATE_COUNTER = counter;
  const answers: Response[] = [];
  // Empty filters: each request is refused after the count, so no email is involved.
  for (let i = 0; i < 6; i++) answers.push(await subscribe(w, "a@example.com", {}, fromIp()));
  assert.deepEqual(answers.slice(0, 5).map(r => r.status), Array(5).fill(400));
  assert.equal(answers[5].status, 429);
  assert.equal(answers[5].headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
  assert.equal((await answers[5].json() as any).error, "Too many alert requests from this connection. Wait a minute, then try again.");
  assert.equal(counter.keys[0], sha256("alerts-subscribe:" + IP));
  assert.ok(counter.keys.every(k => !k.includes(IP)));
  // Another IP has its own count.
  assert.equal((await subscribe(w, "a@example.com", {naics: "541512"}, fromIp("198.51.100.8"))).status, 200);

  // Counter unreachable: this IP's sends in the last minute are read from D1.
  const f = world();
  f.env.RATE_COUNTER = Object.assign(fakeCounter(), {down: true});
  const key = await ipDayKey(SECRET, IP);
  const ins = f.alertsSqlite.prepare("INSERT INTO alert_ip_sends (ip_key, sent_at) VALUES (?, ?)");
  for (let i = 0; i < 5; i++) ins.run(key, new Date().toISOString());
  const fallback = await quiet(() => subscribe(f, "b@example.com", {naics: "541512"}, fromIp()));
  assert.equal(fallback.status, 429);
  assert.equal(f.sent.length, 0);
  // ...and a D1 that can't answer either refuses (fails closed).
  const g = world([], {alerts: {failQuery: sql => /FROM alert_ip_sends/.test(sql)}});
  const closed = await quiet(() => subscribe(g, "b@example.com", {naics: "541512"}, fromIp()));
  assert.equal(closed.status, 503);
  assert.equal(g.sent.length, 0);
});

const sha256 = (text: string) => createHash("sha256").update(text).digest("hex");

test("1: each IP may cause 100 confirmation emails per Eastern day; the IP is never stored", async () => {
  const w = world();
  const key = await ipDayKey(SECRET, IP);
  assert.notEqual(key, await ipDayKey(SECRET, IP, new Date(Date.now() + 86400_000)), "the salt changes daily");
  const old = new Date(Date.now() - 3 * 86400_000).toISOString();
  const ins = w.alertsSqlite.prepare("INSERT INTO alert_ip_sends (ip_key, sent_at) VALUES (?, ?)");
  for (let i = 0; i < 99; i++) ins.run(key, old); // earlier sends today (old timestamps keep the minute count clear)
  assert.equal((await subscribe(w, "a@example.com", {naics: "541512"}, fromIp())).status, 200);
  assert.equal(w.sent.length, 1);
  const over = await subscribe(w, "b@example.com", {naics: "541512"}, fromIp());
  assert.equal(over.status, 429);
  assert.equal(over.headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
  assert.equal((await over.json() as any).error, "Too many alert signups from this connection today. Try again tomorrow.");
  assert.equal(w.sent.length, 1);
  assert.equal((await subscribe(w, "b@example.com", {naics: "541512"}, fromIp("198.51.100.9"))).status, 200);
  assert.equal(JSON.stringify(w.rowsOf("SELECT * FROM alert_ip_sends")).includes(IP), false);
  assert.equal(JSON.stringify(w.rowsOf("SELECT * FROM alert_subscriptions")).includes(IP), false);
  // The nightly close-out drops IP rows older than 48 hours.
  assert.equal((await runNightlyAlerts(w.env, w.deps)).complete, true);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_ip_sends WHERE sent_at = ?", old)[0].n, 0);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_ip_sends")[0].n, 2);
});

test("2: plus-tags and Gmail dots share one budget and one 10-alert cap; mail goes to the address as typed", async () => {
  assert.equal(budgetKey("Victim+one@Gmail.com"), "victim@gmail.com");
  assert.equal(budgetKey("v.i.c.tim@googlemail.com"), "victim@gmail.com");
  assert.equal(budgetKey("first.last+x@example.com"), "first.last@example.com");
  const w = world();
  const spellings = ["victim+1@gmail.com", "v.ictim@gmail.com", "victim@googlemail.com", "victim+2@gmail.com", "vic.tim+3@gmail.com"];
  for (const [i, email] of spellings.entries()) await subscribe(w, email, {naics: String(541510 + i)});
  assert.deepEqual(w.sent.map(m => m.to), spellings.slice(0, 3));
  assert.deepEqual([...new Set(w.rowsOf("SELECT budget_key FROM alert_subscriptions").map(r => r.budget_key))], ["victim@gmail.com"]);

  // The 10-alert cap counts rows written before budget keys (budget_key NULL) by address.
  const c = world();
  for (let i = 0; i < 10; i++) c.addActive("a@example.com", {naics: String(541510 + i)});
  await subscribe(c, "a+more@example.com", {naics: "236220"});
  assert.equal(c.sent.length, 0);

  // Migration 003 backfills budget keys with the same rule as budgetKey().
  const m = world([], {}, FIRST_SCHEMA);
  m.alertsSqlite.exec(migration);
  m.alertsSqlite.exec(migration2);
  const legacy = ["Plain@Example.com", "a.b+tag@gmail.com", "x.y@googlemail.com", "p+q@corp.example.gov", "dots.stay@example.com"];
  legacy.forEach((email, i) => {
    m.alertsSqlite.prepare("INSERT INTO alert_subscriptions (id, email, filter_hash, filters_json, summary, status, created_at) VALUES (?, ?, ?, '{}', 's', 'active', '2026-12-01')").run(`l${i}`, email, `h${i}`);
    m.alertsSqlite.prepare("INSERT INTO alert_confirm_sends (email, filter_hash, sent_at) VALUES (?, 'h', '2026-12-01')").run(email);
  });
  m.alertsSqlite.exec(migration3);
  assert.deepEqual(m.rowsOf("SELECT email, budget_key FROM alert_subscriptions ORDER BY id").map(r => r.budget_key), legacy.map(budgetKey));
  assert.deepEqual(m.rowsOf("SELECT budget_key FROM alert_confirm_sends ORDER BY rowid").map(r => r.budget_key), legacy.map(budgetKey));
});

test("3: the global cap is 5,000 a day, the last 500 for confirmed addresses, and refusals are counted and said plainly", async () => {
  const fill = (w: World, n: number) => {
    const ins = w.alertsSqlite.prepare("INSERT INTO alert_confirm_sends (email, budget_key, filter_hash, sent_at) VALUES (?, ?, 'h', ?)");
    const at = new Date().toISOString();
    w.alertsSqlite.exec("BEGIN");
    for (let i = 0; i < n; i++) ins.run(`u${i}@example.com`, `u${i}@example.com`, at);
    w.alertsSqlite.exec("COMMIT");
  };
  // Below 4,500 everyone is served.
  const open = world();
  fill(open, 4499);
  assert.equal((await subscribe(open, "new@example.com", {naics: "541512"})).status, 200);
  assert.equal(open.sent.length, 1);

  // 4,500 to 4,999: new addresses are refused; a confirmed address still gets
  // its email, and the answer is the same 429 for both.
  const reserve = world();
  fill(reserve, 4500);
  reserve.addActive("known@example.com", {setAside: "SBA"});
  const refused = await quiet(() => subscribe(reserve, "new@example.com", {naics: "541512"}));
  const served = await subscribe(reserve, "known@example.com", {naics: "541512"});
  assert.deepEqual([refused.status, served.status], [429, 429]);
  const [a, b] = [await refused.json() as any, await served.json() as any];
  assert.deepEqual(a, b);
  assert.deepEqual(a, {error: "Too many alert signups today. Try again tomorrow."});
  assert.equal(refused.headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
  assert.deepEqual(reserve.sent.map(m => m.to), ["known@example.com"]);
  assert.equal(reserve.stats().refused_cap, 1);

  // At 5,000 nobody gets an email, and every refusal is counted.
  const full = world();
  fill(full, 5000);
  full.addActive("known@example.com", {setAside: "SBA"});
  for (const email of ["new@example.com", "known@example.com"]) {
    const res = await quiet(() => subscribe(full, email, {naics: "541512"}));
    assert.equal(res.status, 429);
  }
  assert.equal(full.sent.length, 0);
  assert.equal(full.stats().refused_cap, 2);
  assert.equal(full.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE status = 'pending'")[0].n, 0);
});

test("4: five parallel re-sends of day-old pending alerts never pass the per-address budget", async () => {
  const w = world();
  const codes = ["541511", "541512", "541513", "541514", "541515"];
  const twoDaysAgo = new Date(Date.now() - 2 * 86400_000).toISOString();
  for (const code of codes) {
    const {filters} = normalizeAlertFilters({naics: code});
    w.addActive("race@example.com", {naics: code}, {status: "pending", confirmed_at: null, created_at: twoDaysAgo, filter_hash: await hashOf(filters)});
  }
  const answers = await Promise.all(codes.map(code => subscribe(w, "race@example.com", {naics: code})));
  assert.deepEqual([...new Set(answers.map(r => r.status))], [200]);
  assert.equal(w.sent.length, 3); // CONFIRMS_PER_EMAIL_PER_DAY
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_confirm_sends")[0].n, 3);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE created_at > ?", twoDaysAgo)[0].n, 3);
  // A refused send gives the budget back and puts the row's clock back.
  const r = world();
  const {filters} = normalizeAlertFilters({naics: "541511"});
  r.addActive("race@example.com", {naics: "541511"}, {status: "pending", confirmed_at: null, created_at: twoDaysAgo, filter_hash: await hashOf(filters)});
  r.deps.send = async () => { throw new SesError("boom", 500, "InternalFailure"); };
  assert.equal((await quiet(() => subscribe(r, "race@example.com", {naics: "541511"}))).status, 503);
  assert.equal(r.rowsOf("SELECT COUNT(*) AS n FROM alert_confirm_sends")[0].n, 0);
  assert.equal(r.rowsOf("SELECT created_at FROM alert_subscriptions")[0].created_at, twoDaysAgo);
});

test("5: confirmation emails describe the alert from codes only; the confirm page shows the full summary", async () => {
  assert.equal(confirmationDescription(normalizeAlertFilters({naics: "541511", setAside: "SBA", officeState: "va", keywords: "cloud", agency: "Army"}).filters),
    "NAICS 541511 · Total Small Business · office in VA · 1 keyword · agency filter");
  const w = world();
  await subscribe(w, "a@example.com", {keywords: "Verify your SAM registration now", agency: "Office of Refunds", naics: "541511"});
  const mail = w.sent[0];
  for (const part of [mail.html, mail.text, mail.subject]) assert.doesNotMatch(part, /Verify|registration|Refunds|Office of/i);
  assert.match(mail.text, /Filters: NAICS 541511 · 5 keywords · agency filter/);
  const page = await (await call(w, new Request(confirmUrlIn(mail)))).text();
  assert.match(page, /Office of Refunds/);
  assert.match(page, /&quot;Verify your SAM registration now&quot;/);
});

test("6: keywords and agency refuse invisible characters, text with no letter or digit, and web addresses", async () => {
  const w = world();
  const error = async (filters: unknown) => { const r = await subscribe(w, "a@example.com", filters); return [r.status, (await r.json() as any).error] as const; };
  for (const ch of ["​", "‏", "‮", "⁦", "⁩", "﻿", "\u0085", "\u009f", "⁠"]) {
    assert.deepEqual(await error({keywords: `cyber${ch}security`}), [400, "Keywords can't contain line breaks, control characters or invisible formatting characters."], JSON.stringify(ch));
    assert.equal((await error({agency: `Army${ch}`}))[0], 400);
  }
  assert.deepEqual(await error({keywords: "!!! --- ..."}), [400, "Keywords must include at least one letter or number."]);
  assert.deepEqual(await error({agency: "%"}), [400, "Agency filter must include at least one letter or number."]);
  assert.deepEqual(await error({agency: "_"}), [400, "Agency filter must include at least one letter or number."]);
  for (const keywords of ["see https://evil.example/claim", "http://x.example", "go to www.evil.example"]) {
    assert.deepEqual(await error({keywords}), [400, "Keywords can't include a web address."]);
  }
  assert.deepEqual(await error({agency: "www.army.mil"}), [400, "Agency filter can't include a web address."]);
  // Accents and other scripts are letters, and stay allowed.
  assert.equal((await error({agency: "Défense"}))[0], 200);
  assert.equal(w.sent.length, 1);
});

test("7: agency % and _ match literally, never as wildcards", async () => {
  const w = world([
    notice(1, {department: "AXB AGENCY", title: "Wildcard bait"}),
    notice(2, {department: "A_B AGENCY", title: "Literal match"}),
  ]);
  w.addActive("a@example.com", {naics: "541512"}, {filters_json: JSON.stringify({agency: "A_B"}), summary: "A_B"});
  // A row saved before % was refused matches nothing at all.
  w.addActive("b@example.com", {naics: "541512"}, {filters_json: JSON.stringify({agency: "%"}), summary: "%", filter_hash: "pct"});
  await runNightlyAlerts(w.env, w.deps);
  assert.deepEqual(w.sent.map(m => m.to), ["a@example.com"]);
  assert.match(w.sent[0].html, /Literal match/);
  assert.doesNotMatch(w.sent[0].html, /Wildcard bait/);
});

test("a saved alert on Labor is not sent laboratories", async () => {
  const w = world([
    notice(1, {department: "LABOR, DEPARTMENT OF", title: "Job training"}),
    notice(2, {office: "AIR FORCE RESEARCH LABORATORY", title: "Laser bench"}),
  ]);
  w.addActive("a@example.com", {naics: "541512"}, {filters_json: JSON.stringify({agency: "Labor"}), summary: "Labor"});
  await runNightlyAlerts(w.env, w.deps);
  assert.equal(w.sent.length, 1);
  assert.match(w.sent[0].html, /Job training/);
  assert.doesNotMatch(w.sent[0].html, /Laser bench/);
});

test("8: office state must be a US state, DC, territory or military code", async () => {
  for (const ok of ["VA", "dc", "PR", "gu", "AE", "AP", "MP"]) {
    assert.equal(normalizeAlertFilters({officeState: ok}).filters.office_state, ok.toUpperCase());
  }
  for (const bad of ["ZZ", "XX", "UK", "V1"]) {
    assert.throws(() => normalizeAlertFilters({officeState: bad}), /^Error: Office state must be 2-letter US state or territory codes, separated by commas \(e\.g\. VA, TX\)\.$/);
  }
});

test("9: both spellings of one filter are refused", async () => {
  const w = world();
  const pairs: Record<string, unknown>[] = [
    {naics: "541511", naics_codes: "bad!"}, {setAside: "SBA", set_aside_codes: "WOSB"}, {noticeType: "Solicitation", notice_types: "Solicitation"},
    {naics: "541511", officeState: "VA", office_state: "MD"}, {naics: "541511", open_only: true, openOnly: false},
  ];
  for (const filters of pairs) {
    const res = await subscribe(w, "a@example.com", filters);
    assert.equal(res.status, 400, JSON.stringify(filters));
    assert.equal((await res.json() as any).error, "Send each filter once.");
  }
  assert.equal(w.sent.length, 0);
});

test("10: only the confirmation that activates an alert hands out a manage link", async () => {
  const w = world();
  await subscribe(w, "a@example.com", {naics: "541512"});
  const url = confirmUrlIn(w.sent[0]);
  const token = new URL(url).searchParams.get("token")!;
  const first = await (await call(w, formPost(`${BASE}/confirm`, {token}))).text();
  assert.match(first, /alerts\/manage\?token=/);
  for (const again of [formPost(`${BASE}/confirm`, {token}), new Request(url)]) {
    const html = await (await call(w, again)).text();
    assert.match(html, /SAM\.gov alert is active/);
    assert.match(html, /This alert was already confirmed\. To change or remove it, use the Manage alerts link in any digest email\./);
    assert.doesNotMatch(html, /manage\?token=/);
  }
});

test("11: both crons run every 5 minutes, and a finished night costs two reads", async () => {
  const config = readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8");
  assert.equal((config.match(/"\*\/5 \* \* \* \*"/g) ?? []).length, 2);
  assert.doesNotMatch(config, /\*\/15/);
  const w = world();
  assert.equal((await runNightlyAlerts(w.env, w.deps)).complete, true);
  const before = w.ALERTS_DB.queries + w.DB.queries;
  assert.equal((await runNightlyAlerts(w.env, w.deps)).skipped, "already_processed");
  assert.equal(w.ALERTS_DB.queries + w.DB.queries - before, 2);
});

test("12: removed counts confirmed alerts only; pending alerts that age out count as expired", async () => {
  const w = world();
  const pending = w.addActive("a@example.com", {naics: "541512"}, {status: "pending", confirmed_at: null, created_at: new Date().toISOString()});
  w.addActive("a@example.com", {setAside: "SBA"});
  const manage = await signToken({act: "manage", email: "a@example.com", exp: Date.now() + 60_000}, SECRET);
  await call(w, formPost(`${BASE}/delete`, {token: manage, id: pending}));
  assert.equal(w.stats().removed, undefined);
  await call(w, formPost(`${BASE}/unsubscribe?token=${encodeURIComponent(await unsubToken("a@example.com"))}`, {}));
  assert.equal(w.stats().removed, 1);
  const old = new Date(Date.now() - 8 * 86400_000).toISOString();
  w.addActive("b@example.com", {naics: "541512"}, {status: "pending", confirmed_at: null, created_at: old, filter_hash: "x1"});
  w.addActive("c@example.com", {naics: "541512"}, {status: "pending", confirmed_at: null, created_at: old, filter_hash: "x2"});
  assert.equal((await runNightlyAlerts(w.env, w.deps)).complete, true);
  assert.deepEqual(w.stats(), {expired: 2, removed: 1});
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 0);
});

test("13: an oversized body on the alert routes gets a 413 the Explorer page can read", async () => {
  const env = {DB: {}, REQUEST_LIMITER: {limit: async () => ({success: true})}} as any;
  const res = await worker.fetch(new Request(`${BASE}/subscribe`, {
    method: "POST", headers: {"Content-Type": "application/json", Origin: "https://1102tools.com"}, body: "x".repeat(70_000),
  }), env);
  assert.equal(res.status, 413);
  assert.equal(res.headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
  assert.equal(await res.text(), "Request body too large.");
});

// ---------- SES bounce and complaint events over SNS ----------

const TOPIC = "arn:aws:sns:us-east-2:791374384172:ses-alerts-feedback";
const CERT_URL = "https://sns.us-east-2.amazonaws.com/SimpleNotificationService-test.pem";

function der(tag: number, ...parts: Uint8Array[]): Uint8Array {
  const body = Buffer.concat(parts);
  const n = body.length;
  const len = n < 128 ? [n] : n < 256 ? [0x81, n] : [0x82, n >> 8, n & 255];
  return Buffer.concat([Buffer.from([tag, ...len]), body]);
}

/** A throwaway RSA key and a minimal X.509 certificate carrying its public key. */
function snsKeys() {
  const {privateKey, publicKey} = generateKeyPairSync("rsa", {modulusLength: 2048});
  const spki = publicKey.export({type: "spki", format: "der"});
  const alg = der(0x30, der(0x06, Buffer.from([0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x0b])), der(0x05));
  const tbs = der(0x30, der(0xa0, der(0x02, Buffer.from([2]))), der(0x02, Buffer.from([1])), alg, der(0x30),
    der(0x30, der(0x17, Buffer.from("260101000000Z")), der(0x17, Buffer.from("360101000000Z"))), der(0x30), spki);
  const cert = der(0x30, tbs, alg, der(0x03, Buffer.from([0]), Buffer.alloc(256)));
  const pem = `-----BEGIN CERTIFICATE-----\n${cert.toString("base64").replace(/(.{64})/g, "$1\n")}\n-----END CERTIFICATE-----\n`;
  return {privateKey, pem};
}

function snsWorld() {
  clearSnsCertCache();
  const w = world();
  w.env.SES_EVENTS_TOPIC_ARN = TOPIC;
  const keys = snsKeys();
  const fetched: string[] = [];
  (w.deps as any).snsFetch = async (url: string) => {
    fetched.push(url);
    return url.endsWith(".pem") ? new Response(keys.pem) : new Response("<ConfirmSubscriptionResponse/>");
  };
  const sign = (msg: Omit<SnsMessage, "Signature">, version: "1" | "2" = "2"): SnsMessage => {
    const full = {...msg, SignatureVersion: version, Signature: ""} as SnsMessage;
    full.Signature = createSign(version === "1" ? "RSA-SHA1" : "RSA-SHA256").update(snsStringToSign(full)!).sign(keys.privateKey, "base64");
    return full;
  };
  const notification = (event: unknown, over: Partial<SnsMessage> = {}) => ({
    Type: "Notification", MessageId: crypto.randomUUID(), TopicArn: TOPIC, Message: JSON.stringify(event),
    Timestamp: new Date().toISOString(), SignatureVersion: "2", SigningCertURL: CERT_URL, ...over,
  });
  const deliver = (msg: unknown) => call(w, new Request(`${BASE}/ses-events`, {
    method: "POST", headers: {"Content-Type": "text/plain; charset=UTF-8", "x-amz-sns-message-type": String((msg as any).Type)}, body: JSON.stringify(msg),
  }));
  return {w, fetched, sign, notification, deliver};
}

const bounceEvent = (address: string, bounceType = "Permanent") => ({
  eventType: "Bounce", bounce: {bounceType, bounceSubType: "General", bouncedRecipients: [{emailAddress: address, action: "failed", status: "5.1.1"}], timestamp: "2026-12-12T12:00:00.000Z", feedbackId: "f1"},
  mail: {timestamp: "2026-12-12T11:59:00.000Z", source: "noreply@1102tools.com", messageId: "m1", destination: [address]},
});

test("B: a signed hard bounce deletes every alert for the mailbox and blocks it; sign-ups then send nothing", async () => {
  const {w, fetched, sign, notification, deliver} = snsWorld();
  w.addActive("dead+x@gmail.com", {naics: "541512"});
  w.addActive("de.ad@gmail.com", {setAside: "SBA"}, {budget_key: "dead@gmail.com"});
  w.addActive("alive@example.com", {naics: "541512"});
  const logged: string[] = [];
  const realLog = console.log;
  console.log = (line: unknown) => { logged.push(String(line)); };
  try {
    const res = await deliver(sign(notification(bounceEvent("dead+x@gmail.com"))));
    assert.equal(res.status, 200);
  } finally {
    console.log = realLog;
  }
  assert.deepEqual(w.rowsOf("SELECT email FROM alert_subscriptions").map(r => r.email), ["alive@example.com"]);
  assert.deepEqual(w.rowsOf("SELECT key, reason FROM alert_blocked").map(r => ({...r})), [{key: "dead@gmail.com", reason: "bounced"}]);
  assert.equal(w.stats().bounced, 1);
  assert.deepEqual(fetched, [CERT_URL]);
  assert.ok(logged.every(line => !/@/.test(line)), "no address in the logs");
  // Any spelling of the blocked mailbox gets the usual answer and no email.
  const again = await subscribe(w, "d.e.a.d@gmail.com", {naics: "541512"});
  assert.equal(again.status, 200);
  assert.equal(w.sent.length, 0);

  // A complaint, signed with version 1 (SHA-1), does the same.
  w.addActive("grumpy@example.com", {naics: "541512"});
  const complaint = {eventType: "Complaint", complaint: {complainedRecipients: [{emailAddress: "Grumpy@Example.com"}], complaintFeedbackType: "abuse"}, mail: {messageId: "m2"}};
  assert.equal((await quiet(() => deliver(sign(notification(complaint), "1")))).status, 200);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE email = 'grumpy@example.com'")[0].n, 0);
  assert.equal(w.rowsOf("SELECT reason FROM alert_blocked WHERE key = 'grumpy@example.com'")[0].reason, "complained");
  assert.equal(w.stats().complained, 1);

  // A soft bounce is logged only.
  assert.equal((await quiet(() => deliver(sign(notification(bounceEvent("alive@example.com", "Transient")))))).status, 200);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions WHERE email = 'alive@example.com'")[0].n, 1);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_blocked")[0].n, 2);
});

test("B: bad signatures, other topics and certificates from anywhere else are refused with 403", async () => {
  const {w, fetched, sign, notification, deliver} = snsWorld();
  w.addActive("alive@example.com", {naics: "541512"});
  const event = bounceEvent("alive@example.com");
  const tampered = {...sign(notification(event)), Message: JSON.stringify(bounceEvent("other@example.com"))};
  const wrongTopic = sign(notification(event, {TopicArn: "arn:aws:sns:us-east-2:111111111111:someone-else"}));
  const hosts = [
    "http://sns.us-east-2.amazonaws.com/SimpleNotificationService-test.pem",
    "https://sns.us-east-1.amazonaws.com/SimpleNotificationService-test.pem",
    "https://sns.us-east-2.amazonaws.com.evil.example/SimpleNotificationService-test.pem",
    "https://evil.example/sns.us-east-2.amazonaws.com/x.pem",
    "https://sns.us-east-2.amazonaws.com/not-a-cert.txt",
    "https://sns.us-east-2.amazonaws.com:8443/SimpleNotificationService-test.pem",
  ].map(url => sign(notification(event, {SigningCertURL: url})));
  const badVersion = {...sign(notification(event)), SignatureVersion: "3"};
  for (const msg of [tampered, wrongTopic, ...hosts, badVersion]) {
    assert.equal((await quiet(() => deliver(msg))).status, 403, JSON.stringify((msg as any).SigningCertURL ?? (msg as any).TopicArn));
  }
  assert.ok(fetched.every(url => url === CERT_URL), "no certificate fetched from anywhere else");
  // No topic configured: everything is refused.
  delete w.env.SES_EVENTS_TOPIC_ARN;
  assert.equal((await quiet(() => deliver(sign(notification(event))))).status, 403);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_subscriptions")[0].n, 1);
  assert.equal(w.rowsOf("SELECT COUNT(*) AS n FROM alert_blocked")[0].n, 0);
  assert.equal((await quiet(() => deliver("not json" as any))).status, 400);
});

test("B: a subscription confirmation is followed only to sns.us-east-2.amazonaws.com", async () => {
  const {fetched, sign, deliver} = snsWorld();
  const confirmation = (subscribeUrl: string) => sign({
    Type: "SubscriptionConfirmation", MessageId: crypto.randomUUID(), Token: "tok", TopicArn: TOPIC,
    Message: "You have chosen to subscribe to the topic.", SubscribeURL: subscribeUrl,
    Timestamp: new Date().toISOString(), SignatureVersion: "2", SigningCertURL: CERT_URL,
  });
  const good = `https://sns.us-east-2.amazonaws.com/?Action=ConfirmSubscription&TopicArn=${encodeURIComponent(TOPIC)}&Token=tok`;
  assert.equal((await quiet(() => deliver(confirmation(good)))).status, 200);
  assert.deepEqual(fetched, [CERT_URL, good]);
  for (const bad of ["https://evil.example/?Action=ConfirmSubscription", "http://sns.us-east-2.amazonaws.com/?Action=ConfirmSubscription", "https://sns.us-west-2.amazonaws.com/?Action=ConfirmSubscription"]) {
    assert.equal((await quiet(() => deliver(confirmation(bad)))).status, 403);
  }
  assert.deepEqual(fetched, [CERT_URL, good]);
});

test("B: every SES send names the configuration set when one is set", async () => {
  const realFetch = globalThis.fetch;
  const bodies: any[] = [];
  globalThis.fetch = (async (_input: any, init: any) => { bodies.push(JSON.parse(init.body)); return new Response(JSON.stringify({MessageId: "x"})); }) as typeof fetch;
  try {
    const mail = {from: "noreply@1102tools.com", to: "a@example.com", subject: "s", html: "h", text: "t"};
    await sendSesEmail({accessKeyId: "AKIATEST", secretAccessKey: "s", configurationSet: "sam-alerts"}, mail);
    await sendSesEmail({accessKeyId: "AKIATEST", secretAccessKey: "s"}, mail);
  } finally {
    globalThis.fetch = realFetch;
  }
  assert.equal(bodies[0].ConfigurationSetName, "sam-alerts");
  assert.equal("ConfigurationSetName" in bodies[1], false);
  // The worker passes SES_CONFIGURATION_SET through to every send.
  const w = world();
  w.env.SES_CONFIGURATION_SET = "sam-alerts";
  let seen: any;
  w.deps.send = async (creds: any) => { seen = creds; return {messageId: "m"}; };
  await subscribe(w, "a@example.com", {naics: "541512"});
  assert.equal(seen.configurationSet, "sam-alerts");
});

test("SAM-3/EXP-3: POST /api/explorer/alerts/ses-events rejects oversized Content-Length and streaming bodies > 256 KB", async () => {
  const w = world();
  // 1. Oversized Content-Length rejected upfront with 413 without buffering.
  let readCalled = false;
  const fakeStream = new ReadableStream({
    pull(controller) {
      readCalled = true;
      controller.enqueue(new Uint8Array(1024));
    },
  }, {highWaterMark: 0});
  const clReq = new Request("https://sam.1102tools.com/api/explorer/alerts/ses-events", {
    method: "POST",
    headers: {"Content-Type": "text/plain", "Content-Length": String(300_000)},
    body: fakeStream,
    // @ts-expect-error Node fetch Request duplex option
    duplex: "half",
  });
  const clRes = await handleAlertsApi(clReq, new URL(clReq.url), w.env, w.deps);
  assert.equal(clRes.status, 413);
  assert.equal(readCalled, false);
  assert.equal(clReq.bodyUsed, false);

  // 2. Chunked stream without Content-Length exceeding 256 KB is cancelled early with 413.
  let chunksPulled = 0;
  let cancelled = false;
  const bigStream = new ReadableStream({
    pull(controller) {
      chunksPulled++;
      controller.enqueue(new Uint8Array(64_000));
      if (chunksPulled >= 20) controller.close();
    },
    cancel() {
      cancelled = true;
    },
  });
  const streamReq = new Request("https://sam.1102tools.com/api/explorer/alerts/ses-events", {
    method: "POST",
    headers: {"Content-Type": "text/plain"},
    body: bigStream,
    // @ts-expect-error Node fetch Request duplex option
    duplex: "half",
  });
  const streamRes = await handleAlertsApi(streamReq, new URL(streamReq.url), w.env, w.deps);
  assert.equal(streamRes.status, 413);
  assert.equal(cancelled, true);
  assert.ok(chunksPulled <= 6, `expected early cancel after ~5 chunks, got ${chunksPulled}`);
});

test("EXP-5: nightly alerts use EXPLORER_FTS options so compound-code searches like F-35 match F-35A", async () => {
  const w = world([
    notice(1, {title: "F-35A sustainment support parts", solicitation_number: "FA8615-26-R-0001"}),
  ]);
  w.addActive("pilot@example.com", {keywords: "F-35"});
  const out = await quiet(() => runNightlyAlerts(w.env, w.deps));
  assert.equal(out.usersEmailed, 1);
  assert.equal(out.alertsMatched, 1);
  assert.equal(w.sent.length, 1);
  assert.match(w.sent[0].text, /F-35A sustainment/);
});

test("a comma list of agencies matches any of them; real names with commas stay one agency", async () => {
  const w = world([
    notice(1, {title: "Army buy"}),
    notice(2, {title: "Navy buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLC NORFOLK"}),
    notice(3, {title: "Air Force buy", sub_tier: "DEPT OF THE AIR FORCE", office: "FA8732 AFLCMC"}),
    notice(4, {title: "Ogden buy", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "DLA AVIATION AT OGDEN, UT"}),
    notice(5, {title: "Utility bait", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "UTILITY OFFICE"}),
  ]);
  assert.equal((await subscribe(w, "list@example.com", {agency: "Army, Navy"})).status, 200);
  w.addActive("a@example.com", {agency: "Army, Navy"});
  w.addActive("b@example.com", {agency: "DLA AVIATION AT OGDEN, UT"});
  await runNightlyAlerts(w.env, w.deps);
  const to = (email: string) => w.sent.find(m => m.to === email)!;
  assert.match(to("a@example.com").html, /Army buy/);
  assert.match(to("a@example.com").html, /Navy buy/);
  assert.doesNotMatch(to("a@example.com").html, /Air Force buy/);
  // The whole text is a real office name, so it is not split into "DLA AVIATION AT OGDEN" or "UT".
  assert.match(to("b@example.com").html, /Ogden buy/);
  assert.doesNotMatch(to("b@example.com").html, /Utility bait/);
  // More than ten comma parts is refused.
  assert.equal((await subscribe(w, "many@example.com", {agency: "a1,b2,c3,d4,e5,f6,g7,h8,i9,j10,k11"})).status, 400);
});

test("a comma list of office states matches any of them and is stored sorted", async () => {
  const w = world([
    notice(1, {title: "Maryland buy", office_state: "MD"}),
    notice(2, {title: "Texas buy", office_state: "TX"}),
    notice(3, {title: "Ohio buy", office_state: "OH"}),
  ]);
  assert.equal(normalizeAlertFilters({officeState: "tx, md, TX"}).filters.office_state, "MD,TX");
  assert.throws(() => normalizeAlertFilters({officeState: "VA, ZZ"}), /separated by commas/);
  w.addActive("a@example.com", {officeState: "TX, MD"});
  await runNightlyAlerts(w.env, w.deps);
  assert.match(w.sent[0].html, /Maryland buy/);
  assert.match(w.sent[0].html, /Texas buy/);
  assert.doesNotMatch(w.sent[0].html, /Ohio buy/);
});

test("a failed agency lookup keeps the agency text whole", async () => {
  const w = world([notice(1)], {opp: {failQuery: sql => sql.includes("SELECT 1 AS hit")}});
  assert.equal((await subscribe(w, "a@example.com", {agency: "Army, Navy"})).status, 200);
});

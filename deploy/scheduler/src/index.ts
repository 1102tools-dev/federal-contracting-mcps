const REPOSITORY = "https://api.github.com/repos/1102tools-dev/federal-contracting-mcps";
const ACTIVE_STATUSES = ["queued", "in_progress", "requested", "waiting", "pending"];

type DispatchSpec = {
  workflow: string;
  inputs?: Record<string, string>;
};

export const WORKFLOWS: Record<string, DispatchSpec> = {
  "15 */2 * * *": {workflow: "sam-opportunities-load.yml"},
  "15 */4 * * *": {workflow: "sam-public-load.yml"},
  // SAM.gov posts each day's exclusions file between about 12:15 and 16:15 UTC on its own date
  // (December 2026: only the 16:15 UTC run ever found it; the old 05:10 Central check never did).
  // Hourly checks across that window load it within the hour, so the daily "stale" stretch that
  // starts at 12:00 UTC (36 h after the file date) ends as soon as SAM posts.
  "45 12-17 * * *": {workflow: "sam-public-load.yml"},
  "7,37 * * * *": {workflow: "hosted-health.yml"},
  // Acquisition.gov and eCFR copies, the SAM archive and the SAM attachments job run on the
  // Origin server itself (deploy/origin timers), not dispatched here.
};

export function dispatchesForCron(cron: string, _now: Date = new Date()): DispatchSpec[] {
  const spec = WORKFLOWS[cron];
  return spec ? [spec] : [];
}

export function workflowsForCron(cron: string, now: Date = new Date()): string[] {
  return dispatchesForCron(cron, now).map(spec => spec.workflow);
}

type LogEntry = {workflow: string; status: number};

// Only workflow names and HTTP status codes enter logs or thrown errors. A zero
// status means there was no HTTP response (missing credential, transport or
// parse failure). Fatal auth/dispatch/transport errors throw so Cloudflare
// Workers records a failed scheduled invocation instead of silently succeeding.
export async function dispatchLoads(
  cron: string,
  token: string | undefined,
  request: typeof fetch = fetch,
  log: (entry: LogEntry) => void = entry => console.log(JSON.stringify(entry)),
  now: Date = new Date(),
): Promise<void> {
  const errors: string[] = [];
  for (const spec of dispatchesForCron(cron, now)) {
    const {workflow, inputs} = spec;
    if (!token) {
      log({workflow, status: 0});
      errors.push(`${workflow}: missing GITHUB_DISPATCH_TOKEN`);
      continue;
    }
    const headers = {
      Authorization: `Bearer ${token}`,
      "User-Agent": "1102tools-scheduler",
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
    };
    try {
      let active = false;
      for (const status of ACTIVE_STATUSES) {
        const response = await request(`${REPOSITORY}/actions/workflows/${workflow}/runs?status=${status}&per_page=1`,
          {headers, signal: AbortSignal.timeout(10_000)});
        log({workflow, status: response.status});
        if (!response.ok) {
          errors.push(`${workflow}: runs check HTTP ${response.status}`);
          active = true;
          break;
        }
        const result = await response.json() as {total_count?: unknown};
        if (!Number.isSafeInteger(result.total_count) || (result.total_count as number) < 0) {
          log({workflow, status: 0});
          errors.push(`${workflow}: malformed runs response`);
          active = true;
          break;
        }
        if ((result.total_count as number) > 0) { active = true; break; }
      }
      // Fail closed when an active run exists or its status cannot be checked.
      if (active) continue;
      const body = inputs ? {ref: "main", inputs} : {ref: "main"};
      const response = await request(`${REPOSITORY}/actions/workflows/${workflow}/dispatches`, {
        method: "POST", headers: {...headers, "Content-Type": "application/json"},
        body: JSON.stringify(body), signal: AbortSignal.timeout(10_000),
      });
      log({workflow, status: response.status});
      if (!response.ok) {
        errors.push(`${workflow}: dispatch HTTP ${response.status}`);
      }
    } catch {
      log({workflow, status: 0});
      errors.push(`${workflow}: transport or parse failure`);
    }
  }
  if (errors.length > 0) {
    throw new Error(errors.join("; "));
  }
}

export default {
  scheduled(controller: ScheduledController, env: {GITHUB_DISPATCH_TOKEN?: string}, ctx: ExecutionContext): void {
    const now = typeof controller.scheduledTime === "number" ? new Date(controller.scheduledTime) : new Date();
    ctx.waitUntil(dispatchLoads(controller.cron, env.GITHUB_DISPATCH_TOKEN, fetch, entry => console.log(JSON.stringify(entry)), now));
  },
} satisfies ExportedHandler<{GITHUB_DISPATCH_TOKEN?: string}>;

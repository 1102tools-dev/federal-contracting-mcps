// Zero-dependency Amazon SES v2 outbound email client for Cloudflare Workers
// using Web Crypto AWS Signature Version 4 (AWS4-HMAC-SHA256).

const enc = new TextEncoder();

function toHex(buf: ArrayBuffer | Uint8Array): string {
  const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
  let out = "";
  for (let i = 0; i < bytes.length; i++) out += bytes[i].toString(16).padStart(2, "0");
  return out;
}

async function sha256Hex(data: string): Promise<string> {
  return toHex(await crypto.subtle.digest("SHA-256", enc.encode(data)));
}

async function hmacRaw(key: BufferSource, data: string): Promise<ArrayBuffer> {
  const cryptoKey = await crypto.subtle.importKey(
    "raw",
    key,
    {name: "HMAC", hash: "SHA-256"},
    false,
    ["sign"],
  );
  return crypto.subtle.sign("HMAC", cryptoKey, enc.encode(data));
}

export interface SesCredentials {
  accessKeyId: string;
  secretAccessKey: string;
  region?: string;
  /** SES configuration set named on every send (ConfigurationSetName), so
   *  bounce and complaint events reach the SNS topic it publishes to. */
  configurationSet?: string;
}

export interface SesEmailParams {
  from: string;
  to: string;
  subject: string;
  html: string;
  text: string;
  listUnsubscribeUrl?: string;
}

export interface SesSendOptions {
  /** Total tries for one message, counting the first. Default 3. A timeout is never tried again. */
  attempts?: number;
  /** First wait between tries in ms; it triples each time. Default 500. */
  backoffMs?: number;
  /** Per-try timeout in ms. Default 10,000. */
  timeoutMs?: number;
}

export type SesSender = (creds: SesCredentials, params: SesEmailParams, options?: SesSendOptions) => Promise<{messageId: string}>;

/** status 0 means the request never got an HTTP answer (network error or timeout). */
export class SesError extends Error {
  status: number;
  code: string;
  constructor(message: string, status: number, code = "SesError") {
    super(message);
    this.name = "SesError";
    this.status = status;
    this.code = code;
  }
}

/** Throttled sends: retry later, and slow down. */
export function sesThrottled(err: unknown): boolean {
  return err instanceof SesError && (err.status === 429 || /TooManyRequests|Throttl|LimitExceeded/i.test(err.code));
}

/** The request went out and no answer came back in time. SES may have
 *  accepted the message, so it is never sent again: callers treat it as sent. */
export function sesMaybeSent(err: unknown): boolean {
  return err instanceof SesError && err.status === 0 && err.code === "Timeout";
}

/** Throttling, a 5xx, or a connection that failed before the request was
 *  sent: SES did not take the message, and the same message may succeed later.
 *  A timeout is not in this list (see sesMaybeSent). */
export function sesRetryable(err: unknown): boolean {
  if (sesMaybeSent(err)) return false;
  if (!(err instanceof SesError)) return true;
  return sesThrottled(err) || err.status === 0 || err.status >= 500;
}

const sleep = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));

async function sendOnce(creds: SesCredentials, body: string, timeoutMs: number): Promise<{messageId: string}> {
  const region = creds.region ?? "us-east-2";
  const service = "ses";
  const host = `email.${region}.amazonaws.com`;
  const path = "/v2/email/outbound-emails";
  const endpoint = `https://${host}${path}`;

  // Signed fresh on every try: X-Amz-Date is part of the signature.
  const now = new Date();
  const amzDate = now.toISOString().replace(/[:-]|\.\d{3}/g, ""); // YYYYMMDDTHHMMSSZ
  const dateStamp = amzDate.slice(0, 8);
  const payloadHash = await sha256Hex(body);

  const canonicalHeaders =
    `content-type:application/json\n` +
    `host:${host}\n` +
    `x-amz-content-sha256:${payloadHash}\n` +
    `x-amz-date:${amzDate}\n`;
  const signedHeaders = "content-type;host;x-amz-content-sha256;x-amz-date";

  const canonicalRequest = [
    "POST",
    path,
    "",
    canonicalHeaders,
    signedHeaders,
    payloadHash,
  ].join("\n");

  const credentialScope = `${dateStamp}/${region}/${service}/aws4_request`;
  const stringToSign = [
    "AWS4-HMAC-SHA256",
    amzDate,
    credentialScope,
    await sha256Hex(canonicalRequest),
  ].join("\n");

  const kDate = await hmacRaw(enc.encode(`AWS4${creds.secretAccessKey}`), dateStamp);
  const kRegion = await hmacRaw(kDate, region);
  const kService = await hmacRaw(kRegion, service);
  const kSigning = await hmacRaw(kService, "aws4_request");
  const signature = toHex(await hmacRaw(kSigning, stringToSign));

  const authorization =
    `AWS4-HMAC-SHA256 Credential=${creds.accessKeyId}/${credentialScope}, ` +
    `SignedHeaders=${signedHeaders}, Signature=${signature}`;

  let resp: Response;
  let respText: string;
  try {
    resp = await fetch(endpoint, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Amz-Date": amzDate,
        "X-Amz-Content-Sha256": payloadHash,
        "Authorization": authorization,
      },
      body,
      signal: AbortSignal.timeout(timeoutMs),
    });
    respText = await resp.text();
  } catch (err) {
    const timedOut = err instanceof Error && (err.name === "TimeoutError" || err.name === "AbortError");
    throw new SesError(timedOut ? "SES request timed out." : "SES request failed before an answer arrived.", 0, timedOut ? "Timeout" : "NetworkError");
  }

  if (!resp.ok) {
    let msg = respText;
    // SES v2 is REST-JSON: the error type arrives in a header, e.g.
    // "TooManyRequestsException:http://internal.amazon.com/coral/...".
    let code = (resp.headers.get("x-amzn-errortype") ?? "").split(":")[0].trim();
    try {
      const parsed = JSON.parse(respText) as {message?: string; Message?: string; __type?: string};
      msg = parsed.message ?? parsed.Message ?? respText;
      if (!code && parsed.__type) code = String(parsed.__type).split("#").pop() ?? "";
    } catch { /* keep raw text */ }
    throw new SesError(msg, resp.status, code || "SesError");
  }
  // SES accepted the message. A body that does not parse must never turn an
  // accepted send into a failure, or the caller would send it again.
  try {
    const parsed = JSON.parse(respText) as {MessageId?: string};
    return {messageId: typeof parsed?.MessageId === "string" ? parsed.MessageId : ""};
  } catch {
    return {messageId: ""};
  }
}

export const sendSesEmail: SesSender = async (creds, params, options = {}) => {
  const headersList: {Name: string; Value: string}[] = [];
  if (params.listUnsubscribeUrl) {
    headersList.push(
      {Name: "List-Unsubscribe", Value: `<${params.listUnsubscribeUrl}>`},
      {Name: "List-Unsubscribe-Post", Value: "List-Unsubscribe=One-Click"},
    );
  }

  const payloadObj: Record<string, unknown> = {
    FromEmailAddress: params.from,
    Destination: {ToAddresses: [params.to]},
    Content: {
      Simple: {
        Subject: {Data: params.subject, Charset: "UTF-8"},
        Body: {
          Html: {Data: params.html, Charset: "UTF-8"},
          Text: {Data: params.text, Charset: "UTF-8"},
        },
        ...(headersList.length ? {Headers: headersList} : {}),
      },
    },
  };
  if (creds.configurationSet) payloadObj.ConfigurationSetName = creds.configurationSet;
  const body = JSON.stringify(payloadObj);

  const attempts = Math.max(1, options.attempts ?? 3);
  const timeoutMs = options.timeoutMs ?? 10_000;
  let wait = options.backoffMs ?? 500;
  for (let attempt = 1; ; attempt++) {
    try {
      return await sendOnce(creds, body, timeoutMs);
    } catch (err) {
      if (attempt >= attempts || !sesRetryable(err)) throw err;
      await sleep(wait);
      wait *= 3;
    }
  }
};

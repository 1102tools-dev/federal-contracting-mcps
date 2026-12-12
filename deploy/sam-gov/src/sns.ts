// Amazon SNS HTTPS message verification for the SES bounce and complaint feed.
// Zero dependencies: Web Crypto plus a minimal DER walk to the certificate's
// public key. https://docs.aws.amazon.com/sns/latest/dg/sns-verify-signature-of-message.html

/** The only host SNS signing certificates and SubscribeURLs may come from. */
export const SNS_HOST = "sns.us-east-2.amazonaws.com";

export interface SnsMessage {
  Type: string;
  MessageId: string;
  TopicArn: string;
  Message: string;
  Timestamp: string;
  SignatureVersion: string;
  Signature: string;
  SigningCertURL: string;
  Subject?: string;
  Token?: string;
  SubscribeURL?: string;
}

export type SnsFetch = (url: string) => Promise<Response>;

/** True for https://sns.us-east-2.amazonaws.com/... with no port or credentials. */
export function isSnsUrl(raw: unknown, pem = false): raw is string {
  if (typeof raw !== "string") return false;
  let url: URL;
  try { url = new URL(raw); } catch { return false; }
  if (url.protocol !== "https:" || url.hostname !== SNS_HOST || url.port || url.username || url.password) return false;
  return !pem || url.pathname.endsWith(".pem");
}

/** The string SNS signs: listed fields as "Name\nValue\n", in this order. */
export function snsStringToSign(msg: SnsMessage): string | null {
  const fields = msg.Type === "Notification"
    ? ["Message", "MessageId", ...(msg.Subject !== undefined && msg.Subject !== null ? ["Subject"] : []), "Timestamp", "TopicArn", "Type"]
    : msg.Type === "SubscriptionConfirmation" || msg.Type === "UnsubscribeConfirmation"
      ? ["Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"]
      : null;
  if (!fields) return null;
  let out = "";
  for (const name of fields) {
    const value = (msg as unknown as Record<string, unknown>)[name];
    if (typeof value !== "string") return null;
    out += `${name}\n${value}\n`;
  }
  return out;
}

function b64Decode(text: string): Uint8Array | null {
  try {
    const bin = atob(text.replace(/\s+/g, ""));
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  } catch {
    return null;
  }
}

/** One DER element: its tag, where its value starts, and where it ends. */
function derAt(bytes: Uint8Array, offset: number): {tag: number; start: number; end: number} {
  if (offset + 2 > bytes.length) throw new Error("DER: truncated");
  const tag = bytes[offset];
  let len = bytes[offset + 1];
  let start = offset + 2;
  if (len & 0x80) {
    const n = len & 0x7f;
    if (n < 1 || n > 4 || start + n > bytes.length) throw new Error("DER: bad length");
    len = 0;
    for (let i = 0; i < n; i++) len = len * 256 + bytes[start + i];
    start += n;
  }
  const end = start + len;
  if (end > bytes.length) throw new Error("DER: truncated");
  return {tag, start, end};
}

/** The SubjectPublicKeyInfo of an X.509 certificate (DER), for importKey("spki"). */
export function certificateSpki(der: Uint8Array): Uint8Array {
  const cert = derAt(der, 0);
  if (cert.tag !== 0x30) throw new Error("DER: not a certificate");
  const tbs = derAt(der, cert.start);
  if (tbs.tag !== 0x30) throw new Error("DER: no tbsCertificate");
  let at = tbs.start;
  let el = derAt(der, at);
  if (el.tag === 0xa0) { at = el.end; el = derAt(der, at); } // explicit version
  // serialNumber, signature, issuer, validity, subject, then the key.
  for (let i = 0; i < 5; i++) { at = el.end; el = derAt(der, at); }
  if (el.tag !== 0x30) throw new Error("DER: no public key");
  return der.slice(at, el.end);
}

export function pemToDer(pem: string): Uint8Array | null {
  const m = /-----BEGIN CERTIFICATE-----([\s\S]+?)-----END CERTIFICATE-----/.exec(pem);
  return m ? b64Decode(m[1]) : null;
}

// Signing certificates change rarely; each is fetched once per isolate.
const certCache = new Map<string, Promise<Uint8Array | null>>();

export function clearSnsCertCache(): void {
  certCache.clear();
}

async function certSpki(url: string, fetcher: SnsFetch): Promise<Uint8Array | null> {
  let entry = certCache.get(url);
  if (!entry) {
    entry = (async () => {
      const res = await fetcher(url);
      if (!res.ok) return null;
      const der = pemToDer(await res.text());
      return der ? certificateSpki(der) : null;
    })().catch(() => null);
    if (certCache.size >= 8) certCache.clear();
    certCache.set(url, entry);
    // A failed fetch is not kept, so the next message tries again.
    entry.then(v => { if (!v) certCache.delete(url); });
  }
  return entry;
}

/** Checks the signature, the certificate host and the topic. */
export async function verifySnsMessage(msg: SnsMessage, topicArn: string, fetcher: SnsFetch): Promise<boolean> {
  if (!topicArn || msg.TopicArn !== topicArn) return false;
  if (msg.SignatureVersion !== "1" && msg.SignatureVersion !== "2") return false;
  if (!isSnsUrl(msg.SigningCertURL, true)) return false;
  const text = snsStringToSign(msg);
  const signature = typeof msg.Signature === "string" ? b64Decode(msg.Signature) : null;
  if (!text || !signature) return false;
  const spki = await certSpki(msg.SigningCertURL, fetcher);
  if (!spki) return false;
  try {
    const key = await crypto.subtle.importKey(
      "spki", spki as BufferSource,
      {name: "RSASSA-PKCS1-v1_5", hash: msg.SignatureVersion === "1" ? "SHA-1" : "SHA-256"},
      false, ["verify"],
    );
    return await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, signature as BufferSource, new TextEncoder().encode(text));
  } catch {
    return false;
  }
}

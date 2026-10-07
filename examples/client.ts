// Example client for the Pils Service receipt scanner.
// Works in Node 18+ and Vercel functions (uses the built-in fetch, FormData and Blob).

const PILS_SERVICE_URL = process.env.PILS_SERVICE_URL ?? "https://pils-service.mwisam.dev";
const PILS_SERVICE_API_KEY = process.env.PILS_SERVICE_API_KEY ?? "";
// A scan measured 3.8 s on the 1-core server (3.4 s of it OCR), so a 10 s budget
// is too tight under load. 30 s matches proxy_read_timeout in the nginx site.
const TIMEOUT_MS = 30_000;

export interface ReceiptData {
  amount: string | null; // "140.00": always a string with two decimals
  currency: string | null; // "MVR" | "USD"
  transaction_date: string | null; // "2026-09-27"
  transaction_time: string | null; // "09:49:00"
  reference_number: string | null;
  sender_name: string | null;
  recipient_name: string | null;
  recipient_account: string | null;
  recipient_bank: string | null;
  status: string | null; // "successful" | "failed" | "pending"
  remarks: string | null;
}

export interface ScanSuccess {
  success: true;
  scan_id: string;
  format: string; // "bml" | "mib"
  needs_review: boolean;
  data: ReceiptData;
  field_confidence: Record<string, number>;
  warnings: string[];
  timing_ms: Record<string, number>;
  raw_text?: string;
}

export type ScanErrorCode =
  | "invalid_request"
  | "url_not_allowed"
  | "unauthorized"
  | "image_too_large"
  | "unsupported_image_type"
  | "unknown_format"
  | "unreadable_image"
  | "rate_limited"
  | "fetch_failed"
  | "internal_error"
  | "timeout" // set by this client
  | "network_error"; // set by this client

export class ScanError extends Error {
  constructor(
    public code: ScanErrorCode,
    message: string,
    public scanId?: string,
  ) {
    super(message);
  }

  /** The receipt itself is the problem: ask the user for a better image. */
  get isReceiptProblem(): boolean {
    return ["unknown_format", "unreadable_image", "unsupported_image_type", "image_too_large"].includes(this.code);
  }

  /** Worth trying again shortly. */
  get isRetryable(): boolean {
    return ["timeout", "network_error", "rate_limited", "fetch_failed", "internal_error"].includes(this.code);
  }
}

export interface ScanOptions {
  formatHint?: "bml" | "mib";
  includeRawText?: boolean;
}

async function send(init: RequestInit): Promise<ScanSuccess> {
  let response: Response;
  try {
    response = await fetch(`${PILS_SERVICE_URL}/scan`, {
      ...init,
      headers: { ...init.headers, Authorization: `Bearer ${PILS_SERVICE_API_KEY}` },
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch (error) {
    const timedOut = error instanceof Error && error.name === "TimeoutError";
    throw new ScanError(timedOut ? "timeout" : "network_error", String(error));
  }

  const body = await response.json().catch(() => null);
  if (body?.success === true) return body as ScanSuccess;
  if (body?.error) throw new ScanError(body.error.code, body.error.message, body.scan_id);
  throw new ScanError("internal_error", `Unexpected response (HTTP ${response.status}).`);
}

/** Scan an image you already hold in memory. */
export function scanFile(image: Blob | ArrayBuffer | Uint8Array, options: ScanOptions = {}): Promise<ScanSuccess> {
  const form = new FormData();
  form.append("file", image instanceof Blob ? image : new Blob([image]), "receipt");
  if (options.formatHint) form.append("format_hint", options.formatHint);
  if (options.includeRawText) form.append("include_raw_text", "true");
  return send({ method: "POST", body: form });
}

/** Scan an image by URL. The host must be in PILS_SERVICE_URL_ALLOWLIST on the server. */
export function scanUrl(imageUrl: string, options: ScanOptions = {}): Promise<ScanSuccess> {
  return send({
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      image_url: imageUrl,
      format_hint: options.formatHint,
      include_raw_text: options.includeRawText ?? false,
    }),
  });
}

// Usage:
//
//   try {
//     const scan = await scanUrl("https://storage.example.com/receipts/abc.jpg");
//     if (scan.needs_review) {
//       // A required field is missing or uncertain: send to a person, see scan.warnings.
//     } else {
//       // scan.data.amount, scan.data.reference_number, scan.data.transaction_date are safe to use.
//     }
//   } catch (error) {
//     if (error instanceof ScanError && error.isReceiptProblem) {
//       // Ask the user to upload a clearer screenshot.
//     } else {
//       throw error;
//     }
//   }

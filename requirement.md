# Receipt Scanner Service: Requirements

This document is the brief for building a self-hosted OCR service that reads bank transfer receipts and returns the extracted data as JSON. Read all of it before writing code. Section 2 lists inputs the owner must supply; if any are missing when you start, ask for them before building the parsers.

---

## 1. Background and goal

The owner has a JavaScript package that uses tesseract.js to scan bank transfer receipts and return structured data. It runs inside Vercel functions and is too slow: the engine runs as WebAssembly and is reloaded on almost every invocation.

The goal is to replace it with a standalone service on the owner's own Ubuntu server. The main application (still on Vercel) will send an HTTPS request with a receipt image, and this service will return the extracted fields quickly.

**What matters most, in order:**

1. Correct extraction. A wrong amount or reference number is worse than a failed scan.
2. Speed. See the targets in section 10.
3. Easy operation from the terminal. There is no web UI.

**Out of scope:**

- Any web UI or dashboard.
- General-purpose receipt or invoice OCR. Only the known bank formats are supported.
- Storing the receipt images long-term.
- User accounts. A single shared API key is enough.

---

## 2. Inputs the owner must provide

Fill these in before development starts.

| # | Input | Status |
|---|-------|--------|
| 1 | Sample receipts for each format, at least 5 per format, sensitive details may be blurred as long as the layout and field positions are intact | **TODO** |
| 2 | Names of the 2–3 bank formats to support | **TODO** |
| 3 | Whether receipts are app screenshots, photos, or both | **TODO** |
| 4 | The exact JSON shape the current JavaScript package returns, so the new service can match it | **TODO** |
| 5 | Language(s) on the receipts (for example English, Malay) | **TODO** |
| 6 | Subdomain for the service (for example `ocr.example.com`) | **TODO** |
| 7 | Hostnames that image URLs may come from (for the URL allowlist) | **TODO** |
| 8 | Server specs: CPU cores and RAM | **TODO** |

If the existing JavaScript parsing code is available, use it as the reference for field rules and regex patterns.

---

## 3. Technology stack

| Part | Choice | Reason |
|------|--------|--------|
| Language | Python 3.11+ | Best OCR and image tooling |
| Web framework | FastAPI + uvicorn | Fast, simple, typed request and response models |
| OCR engine | Native Tesseract 5 through `tesserocr` | Engine stays loaded in memory. Do not use `pytesseract`, which starts a new process per call |
| OCR models | `tessdata_fast` | Faster than the default models with little accuracy loss on clean text |
| Image processing | OpenCV (`opencv-python-headless`) + NumPy | Preprocessing and cropping |
| Scan log | SQLite in WAL mode | No extra server to run; safe with several worker processes |
| CLI | Typer + Rich | Readable terminal output |
| Process manager | systemd | Start on boot, restart on crash, logs through journald |
| Reverse proxy | Caddy | Automatic HTTPS certificate |
| Tests | pytest | |

If the samples turn out to be mostly photos rather than screenshots and Tesseract accuracy is poor, propose RapidOCR (ONNX) as a replacement engine before switching. Keep the OCR engine behind a small interface so it can be swapped.

---

## 4. Architecture

```
Main app (Vercel)
      |  HTTPS + API key
      v
Caddy (443, TLS)  -->  uvicorn workers on 127.0.0.1:8000
                              |
                              +-- preprocess (OpenCV)
                              +-- OCR (tesserocr, engine kept loaded)
                              +-- format detection
                              +-- per-format parser
                              +-- validation
                              +-- write row to SQLite scan log

scanner CLI  -->  reads SQLite, calls /health, wraps systemctl and journalctl
```

Rules:

- uvicorn binds to `127.0.0.1` only. Caddy is the only thing exposed publicly.
- Each worker process loads its Tesseract engine(s) once at startup.
- A `tesserocr` engine instance is not thread-safe. Give each worker a small pool of engine instances (or one instance per thread) and never share one instance between concurrent requests.
- Set `OMP_THREAD_LIMIT=1` so Tesseract does not compete with the worker processes for cores.
- Default worker count equals the number of CPU cores, configurable.

---

## 5. HTTP API

All endpoints except `/health` require the header `X-API-Key`. Compare keys in constant time. Return `401` when the key is missing or wrong.

### 5.1 `POST /scan`

Accepts either form of input:

**A. File upload** (`multipart/form-data`)

- Field `file`: the image.

**B. Image URL** (`application/json`)

```json
{ "image_url": "https://storage.example.com/receipts/abc.jpg" }
```

Optional parameters for both forms:

| Name | Type | Default | Meaning |
|------|------|---------|---------|
| `format_hint` | string | none | Skip detection and use this bank format |
| `include_raw_text` | boolean | `false` | Include the full OCR text in the response, for debugging |

Input limits:

- Accepted types: JPEG, PNG, WebP. Check the real file content, not just the extension or header.
- Maximum size: 10 MB (configurable).
- PDF input is not required in version 1.

URL fetching rules (form B):

- HTTPS only.
- The hostname must be in the configured allowlist.
- Reject hosts that resolve to private, loopback, or link-local addresses.
- Do not follow redirects to a host outside the allowlist.
- Timeout of 5 seconds and the same 10 MB size cap, enforced while downloading.

### 5.2 Success response (`200`)

The `data` object must match the JSON shape of the existing JavaScript package (section 2, input 4). Until that is supplied, use this default:

```json
{
  "success": true,
  "scan_id": "01J9ZK3T8Q4M7X2B",
  "format": "bank_a",
  "needs_review": false,
  "data": {
    "amount": "150.00",
    "currency": "MYR",
    "transaction_date": "2026-10-01",
    "transaction_time": "14:32:10",
    "reference_number": "202610011432001",
    "sender_name": "JOHN DOE",
    "recipient_name": "ACME SDN BHD",
    "recipient_account": "1234567890",
    "recipient_bank": "BANK B",
    "status": "successful"
  },
  "field_confidence": {
    "amount": 0.97,
    "reference_number": 0.94
  },
  "warnings": [],
  "timing_ms": { "fetch": 0, "preprocess": 18, "ocr": 240, "parse": 2, "total": 263 }
}
```

Field rules:

- `amount` is a string with exactly two decimal places and no thousands separators. Never return a float.
- `transaction_date` is ISO format `YYYY-MM-DD`. `transaction_time` is 24-hour `HH:MM:SS`, or `null` if the receipt has no time.
- A field that cannot be read is `null`, never a guess.
- `needs_review` is `true` when any required field is `null`, fails validation, or has confidence below the configured threshold. Required fields by default: `amount`, `transaction_date`, `reference_number`.
- `warnings` lists the reasons in plain words, for example `"amount confidence below threshold"`.

### 5.3 Error responses

All errors use one shape:

```json
{ "success": false, "scan_id": "01J9ZK3T8Q4M7X2C", "error": { "code": "unknown_format", "message": "Receipt did not match any supported bank format." } }
```

| HTTP | `code` | When |
|------|--------|------|
| 400 | `invalid_request` | No image supplied, both forms supplied, bad JSON |
| 400 | `url_not_allowed` | URL host not in allowlist, not HTTPS, or resolves to a private address |
| 401 | `unauthorized` | Missing or wrong API key |
| 413 | `image_too_large` | Over the size limit |
| 415 | `unsupported_image_type` | Not JPEG, PNG, or WebP |
| 422 | `unknown_format` | No supported bank format detected |
| 422 | `unreadable_image` | Image could not be decoded, or OCR returned almost no text |
| 502 | `fetch_failed` | The image URL could not be downloaded |
| 500 | `internal_error` | Anything unexpected. Log the full traceback; never return it to the caller |

### 5.4 `GET /health`

No API key required. Returns no sensitive information.

```json
{ "status": "ok", "version": "1.0.0", "uptime_seconds": 86400, "engine_loaded": true, "db_writable": true }
```

Return `503` with `"status": "degraded"` if the OCR engine is not loaded or the database is not writable.

---

## 6. OCR pipeline

Steps for every scan:

1. **Decode** the image with OpenCV. Fail with `unreadable_image` if decoding fails.
2. **Preprocess:**
   - Convert to grayscale.
   - Resize so the width falls between 1000 and 1500 px (downscale large images, upscale very small ones).
   - Apply thresholding only if it improves results on the samples. Clean app screenshots often read better without it; photos usually need it. Decide from measurements on the sample set, and handle dark-mode screenshots by inverting when the background is dark.
3. **Detect the format.** Run one OCR pass (page segmentation mode 6 or 4, whichever tests better) and match bank-specific keywords such as the bank name or a fixed header. Use fuzzy matching so one misread character does not break detection. If `format_hint` is given, skip this step.
4. **Extract fields** with that format's parser. Two approaches are allowed:
   - Regex and anchor labels over the full-page text (simple, do this first).
   - Region cropping: OCR only the area where a field sits, in single-line mode with a character whitelist (digits, dot, and comma for amounts). Use this for fields that the first approach reads unreliably.
5. **Validate** each field (section 7.2).
6. **Log** the result (section 8) and return the response.

Measure and record the duration of each stage.

---

## 7. Format parsers

### 7.1 Structure

- One parser module per bank format, all implementing the same interface: `detect(text) -> score` and `parse(text, image) -> fields`.
- Parsers register themselves in a registry. Adding a new bank must mean adding one file and its test fixtures, with no changes to the pipeline.
- Format identifiers are lowercase with underscores (for example `bank_a`).

### 7.2 Validation rules

- **Amount:** matches a money pattern, is greater than zero, normalised to two decimals. Handle thousands separators and a currency prefix.
- **Date:** a real calendar date, not in the future, not older than a configurable limit. Handle every date layout that appears in the samples.
- **Reference number:** matches that bank's known length and character pattern.
- **Account number:** digits only, length valid for that bank.
- **Common OCR confusions:** in numeric fields, correct `O`→`0`, `l`/`I`→`1`, `S`→`5`, `B`→`8`. Apply this only to fields that must be numeric, never to names.

A field that fails validation is returned as `null` with a warning, and `needs_review` is set.

---

## 8. Scan log

Every request to `/scan` writes one row to SQLite, including failures.

Table `scans`:

| Column | Type | Notes |
|--------|------|-------|
| `id` | TEXT primary key | The `scan_id`; use a sortable ID such as ULID |
| `created_at` | TEXT | UTC, ISO 8601 |
| `source` | TEXT | `upload` or `url` |
| `format` | TEXT | Detected format, or null |
| `success` | INTEGER | 0 or 1 |
| `needs_review` | INTEGER | 0 or 1 |
| `error_code` | TEXT | Null on success |
| `duration_ms` | INTEGER | Total |
| `timing_json` | TEXT | Per-stage timings |
| `image_bytes` | INTEGER | Input size |
| `image_sha256` | TEXT | To spot repeated submissions |
| `result_json` | TEXT | Extracted fields, masked (see below) |
| `warnings_json` | TEXT | |

Privacy rules:

- Do not store receipt images. An optional setting `SAVE_FAILED_IMAGES` (default off) may keep images of failed scans in a local folder for debugging, deleted automatically after a configurable number of days.
- Mask account numbers in `result_json`, keeping only the last 4 digits.
- A setting `LOG_RESULT_FIELDS` (default on) controls whether extracted fields are stored at all.
- Delete rows older than `LOG_RETENTION_DAYS` (default 30). Run this cleanup once a day inside the service or through `scanner prune`.
- Never write the API key or full account numbers to any log.

Also write one structured line per request to stdout (JSON, picked up by journald): scan ID, format, success, duration, error code.

---

## 9. Terminal CLI

Install a command named `scanner`. It is the only operator interface. Output must be readable tables and coloured status by default, with a `--json` flag on every read command for scripting.

| Command | What it does |
|---------|--------------|
| `scanner status` | Service state from systemd, `/health` result, version, uptime, worker count, memory use, scans today, success rate today, average and p95 duration |
| `scanner logs` | Most recent scans as a table: time, ID, format, result, duration, error. Options: `--last N` (default 20), `--failed`, `--review`, `--format NAME`, `--since "2026-10-01"` |
| `scanner logs -f` | Live feed of scans as they arrive |
| `scanner show <scan_id>` | Full detail of one scan: fields, warnings, per-stage timings |
| `scanner stats` | Totals for a period (`--today`, `--days 7`): count, success rate, review rate, average, p50, and p95 duration, broken down by format, plus the most common error codes |
| `scanner test <image>` | Runs a local image through the pipeline without the HTTP layer and prints the JSON. Options: `--raw-text` to print the OCR text, `--save-debug DIR` to write the preprocessed image and crops |
| `scanner bench <folder>` | Runs every image in a folder, prints timing per image and overall p50 and p95 |
| `scanner service start\|stop\|restart` | Wraps `systemctl` |
| `scanner service logs [-f]` | Wraps `journalctl -u scanner` for application logs and errors |
| `scanner key generate` | Creates a new random API key, writes it to the config file, and prints it once |
| `scanner prune` | Deletes log rows and saved debug images older than the retention period |
| `scanner version` | Prints the version |

`scanner status` must work and report clearly when the service is down.

---

## 10. Performance targets

Measured on the owner's server with file upload (no URL fetch), on the sample set:

| Metric | Target |
|--------|--------|
| p50 total time | under 500 ms |
| p95 total time | under 1000 ms |
| Service start to ready | under 5 s |
| Memory per worker | under 300 MB |

Requirements that follow from this:

- No engine or model loading inside a request.
- Reuse one HTTP client for URL downloads (connection pooling).
- Report the measured numbers from `scanner bench` in the final handover. If a target cannot be met, say so and explain which stage is the bottleneck.

---

## 11. Configuration

All settings come from environment variables, loaded from `/etc/scanner/scanner.env` (file mode `600`, owned by the service user). Provide a commented `scanner.env.example`.

| Variable | Default | Meaning |
|----------|---------|---------|
| `SCANNER_API_KEY` | none, required | Shared secret for `X-API-Key` |
| `SCANNER_HOST` | `127.0.0.1` | Bind address |
| `SCANNER_PORT` | `8000` | Bind port |
| `SCANNER_WORKERS` | CPU count | uvicorn worker processes |
| `SCANNER_DB_PATH` | `/var/lib/scanner/scans.db` | SQLite file |
| `SCANNER_TESSDATA_PATH` | system default | Location of `tessdata_fast` |
| `SCANNER_OCR_LANGS` | `eng` | Tesseract languages, for example `eng+msa` |
| `SCANNER_MAX_IMAGE_MB` | `10` | Upload and download size cap |
| `SCANNER_URL_ALLOWLIST` | empty | Comma-separated hostnames allowed for `image_url`. Empty disables URL input |
| `SCANNER_CONFIDENCE_THRESHOLD` | `0.80` | Below this, a field triggers `needs_review` |
| `SCANNER_LOG_RESULT_FIELDS` | `true` | Store extracted fields in the scan log |
| `SCANNER_LOG_RETENTION_DAYS` | `30` | Scan log retention |
| `SCANNER_SAVE_FAILED_IMAGES` | `false` | Keep images of failed scans for debugging |

The service must refuse to start, with a clear message, if `SCANNER_API_KEY` is missing.

---

## 12. Security

- HTTPS only from the outside, terminated by Caddy. uvicorn is never exposed directly.
- API key on every `/scan` request, compared in constant time.
- URL input follows the fetching rules in section 5.1.
- Run the service as a dedicated non-login user `scanner` with no sudo rights.
- systemd hardening: `NoNewPrivileges=true`, `ProtectSystem=strict`, `ProtectHome=true`, `PrivateTmp=true`, write access only to the data directory.
- Rate limit in Caddy or the app (default 60 requests per minute per IP, configurable).
- Firewall guidance in the README: allow ports 22, 80, and 443 only.
- Error responses never include stack traces, file paths, or OCR text unless `include_raw_text` was requested by an authenticated caller.

---

## 13. Deployment

Target: Ubuntu 22.04 or 24.04.

Provide:

1. **`install.sh`**: an idempotent script that installs system packages (Tesseract 5, language data, build dependencies for `tesserocr`), creates the `scanner` user and directories, creates a virtual environment under `/opt/scanner`, installs the app and the `scanner` command, and installs and enables the systemd unit. Running it a second time must be safe.
2. **`scanner.service`**: systemd unit with `Restart=on-failure`, the environment file, and the hardening options from section 12.
3. **`Caddyfile`**: reverse proxy from the subdomain to `127.0.0.1:8000`, with a request body limit matching `SCANNER_MAX_IMAGE_MB`.
4. **`README.md`**: installation, DNS setup (A record for the subdomain), configuration, every CLI command with an example, how to update to a new version, how to add a new bank format, and troubleshooting for the most likely problems.
5. **A client example** for the main app: a short TypeScript function that calls `/scan` with a file and with a URL, handles the error codes, and has a request timeout.

---

## 14. Project layout

```
receipt-scanner/
├── pyproject.toml
├── README.md
├── install.sh
├── scanner.env.example
├── deploy/
│   ├── scanner.service
│   └── Caddyfile
├── scanner/
│   ├── main.py            # FastAPI app, startup, routes
│   ├── config.py          # settings from environment
│   ├── auth.py
│   ├── fetch.py           # safe URL download
│   ├── pipeline.py        # decode, preprocess, detect, parse, validate
│   ├── preprocess.py
│   ├── ocr.py             # engine pool behind a small interface
│   ├── validate.py
│   ├── store.py           # SQLite scan log
│   ├── models.py          # request and response schemas
│   ├── cli.py             # the `scanner` command
│   └── parsers/
│       ├── base.py        # parser interface and registry
│       ├── bank_a.py
│       ├── bank_b.py
│       └── bank_c.py
├── tests/
│   ├── fixtures/
│   │   ├── bank_a/        # image + expected .json per sample
│   │   ├── bank_b/
│   │   └── bank_c/
│   ├── test_parsers.py
│   ├── test_api.py
│   ├── test_fetch.py
│   └── test_cli.py
└── examples/
    └── client.ts
```

---

## 15. Testing

- **Fixture tests:** every sample receipt has an expected JSON file beside it. The test runs the full pipeline on the image and compares every field. This is the main accuracy check.
- **Parser unit tests:** feed OCR text with realistic misreads (swapped characters, missing lines) and confirm the parser returns `null` plus a warning rather than a wrong value.
- **API tests:** authentication, each error code, both input forms, size and type limits.
- **URL safety tests:** non-HTTPS, host outside the allowlist, private addresses, redirect to a disallowed host, oversized download.
- **CLI tests:** each command runs and produces valid `--json` output.

Sample receipts contain personal financial data. Keep `tests/fixtures/` out of any public repository (add it to `.gitignore` by default) and say so in the README.

---

## 16. Acceptance criteria

The work is complete when all of the following are true:

1. On the supplied sample set, every required field is either correct or returned as `null` with `needs_review: true`. There are no wrong values in required fields.
2. At least 95% of sample receipts return all required fields correctly without `needs_review`.
3. The performance targets in section 10 are met, or the gap is reported with its cause.
4. `install.sh` brings a fresh Ubuntu server to a running service, and the service comes back after a reboot.
5. A request through `https://<subdomain>/scan` with the API key returns the expected JSON, for both file upload and URL input.
6. Every CLI command in section 9 works, including `scanner status` while the service is stopped.
7. All tests pass.
8. The README lets someone who has not seen this document install, operate, and extend the service.

---

## 17. Suggested build order

1. Project skeleton, configuration, and `scanner test <image>` printing raw OCR text. Use this to look at real OCR output for every sample before writing parsers.
2. Preprocessing tuned against the samples.
3. Format detection and the first parser, with fixture tests.
4. Remaining parsers.
5. HTTP API, authentication, URL fetching.
6. Scan log and the CLI.
7. Deployment files and README.
8. Benchmark, tune, and report results against sections 10 and 16.

After step 1, share the raw OCR output and any accuracy concerns with the owner before continuing.

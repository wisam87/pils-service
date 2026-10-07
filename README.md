# Pils Service

Pils Service is a self-hosted service that reads bank transfer receipts and returns the extracted fields as JSON. You send it a receipt image (or a URL to one) with an API key and it answers with the fields.
A scan takes **about 450 ms** on the 1-vCPU deployment below, almost all of it OCR, and roughly a
tenth of a second on an Apple-silicon Mac. OCR is single-threaded and CPU-bound, so latency tracks
whatever else is competing for the core: the same scan took 3.8-6.8 s while an unrelated runaway
process was holding 84% of the CPU. If scans get slow, look at server load before looking here.

Supported formats:

| Format | Bank | State |
|---|---|---|
| `bml` | Bank of Maldives transfer receipt | Supported |
| `mib` | Maldives Islamic Bank | Not yet: needs sample receipts (see [Adding a bank format](#adding-a-bank-format)) |

Pils Service is built for app screenshots and receipt images shared from the banking apps, not camera photos of screens or paper.

## This deployment

| | |
|---|---|
| URL | `https://pils-service.mwisam.dev` |
| Host | DigitalOcean droplet, 1 vCPU / 1.9 GB, shared with six nginx sites, PHP-FPM 8.2, two Meilisearch instances and three queue workers |
| Listens on | `127.0.0.1:8765`, reachable only through nginx |
| Checkout | `/var/www/pils-service` (deploy with `git pull && ./install.sh`) |
| Certificate | Let's Encrypt via `certbot certonly --webroot`, renewed by the existing `certbot.timer` |
| Resource limits | systemd drop-in at `/etc/systemd/system/pils-service.service.d/limits.conf`: `MemoryMax=600M`, `CPUWeight=20`, `OOMScoreAdjust=500`, so it can never starve the other apps |
| Workers | 1 worker, 1 engine (single core); steady-state ~100 MB |

## How it answers

```bash
curl -H "Authorization: Bearer $PILS_SERVICE_API_KEY" -F file=@receipt.jpg https://pils-service.mwisam.dev/scan
```

```json
{
  "success": true,
  "scan_id": "01M3XSCPFKS1E92PPBDVPXHA9J",
  "format": "bml",
  "needs_review": false,
  "data": {
    "amount": "140.00",
    "currency": "MVR",
    "transaction_date": "2026-09-27",
    "transaction_time": "09:49:00",
    "reference_number": "BLAZ833864555033",
    "sender_name": "MOHD.W.IBRAHIM",
    "recipient_name": "RIYASA AHMED",
    "recipient_account": "7730000351257",
    "recipient_bank": null,
    "status": "successful",
    "remarks": "Rihaakuru"
  },
  "field_confidence": { "amount": 0.95, "reference_number": 0.92, "transaction_date": 0.95 },
  "warnings": [],
  "timing_ms": { "fetch": 0, "preprocess": 4, "ocr": 112, "parse": 1, "total": 118 }
}
```

The rule Pils Service follows: **a field it cannot read with certainty is `null`, never a guess.** When a required field (`amount`, `transaction_date`, `reference_number`) is `null`, fails validation, or was read with low confidence, `needs_review` is `true` and `warnings` says why. Treat `needs_review: true` as "a person should look at this".

Things worth knowing about the fields:

- `amount` is always a string with two decimals and no separators. It is cross-checked between the large amount at the top of the receipt and the Amount row; if they disagree it is `null`.
- `transaction_time` has `:00` seconds because BML receipts show only hours and minutes.
- `recipient_bank` is always `null` for BML: the receipt does not print it.
- `status` other than `successful` sets `needs_review`.

## API

Every `/scan` request needs an API key, as either `Authorization: Bearer <key>` or `X-API-Key: <key>`. See [API keys](#api-keys).

### `POST /scan`

Send one of:

- **File upload**, `multipart/form-data` with the image in field `file`.
- **Image URL**, `application/json`: `{ "image_url": "https://storage.example.com/receipts/abc.jpg" }`. The host must match `PILS_SERVICE_URL_ALLOWLIST`, which takes exact hostnames or dot-prefixed suffixes.

Optional, as form fields or JSON keys:

| Name | Meaning |
|---|---|
| `format_hint` | Skip detection and use this format (`bml`) |
| `include_raw_text` | `true` adds the full OCR text as `raw_text`, for debugging |

Images must be JPEG, PNG or WebP (checked from the file content) and at most `PILS_SERVICE_MAX_IMAGE_MB`.

Errors all look like this:

```json
{ "success": false, "scan_id": "01M3…", "error": { "code": "unknown_format", "message": "Receipt did not match any supported bank format." } }
```

| HTTP | `code` | When |
|---|---|---|
| 400 | `invalid_request` | No image, both forms at once, bad JSON, unknown `format_hint` |
| 400 | `url_not_allowed` | URL is not HTTPS, host not in the allowlist, or resolves to a private address |
| 401 | `unauthorized` | Missing, wrong, disabled or deleted API key |
| 413 | `image_too_large` | Over the size limit |
| 415 | `unsupported_image_type` | Not JPEG, PNG or WebP |
| 422 | `unknown_format` | No supported bank format detected |
| 422 | `unreadable_image` | Image could not be decoded, or almost no text was found |
| 429 | `rate_limited` | Too many requests from one IP |
| 502 | `fetch_failed` | The image URL could not be downloaded |
| 500 | `internal_error` | Anything unexpected; details are in `pils-service service logs`, never in the response |

### `GET /health`

No key needed. Returns `200` with `"status": "ok"`, or `503` with `"status": "degraded"` when the OCR engine is not loaded or the scan log is not writable.

A TypeScript client for the calling app is in [examples/client.ts](examples/client.ts).

## Installation

Target: Ubuntu 20.04, 22.04 or 24.04. [SETUP.md](SETUP.md) is the full step-by-step guide (server preparation, git deploy, domain); this is the short version.

1. **DNS.** Create an A record for your subdomain (for example `ocr.example.com`) pointing at the server's IP.

2. **Install Pils Service.** Copy this folder to the server, then:

   ```bash
   sudo ./install.sh            # or: sudo ./install.sh --port 8765
   ```

   The script installs Tesseract 5 and its English model, creates the `pils-service` user, installs the app under `/opt/pils-service`, writes `/etc/pils-service/pils-service.env`, creates a first API key named `default` (printed once: save it), and starts the `pils-service` systemd service. Running it again is safe and is also how you update.

3. **Put a web server in front** for HTTPS. On a server that already runs nginx, use [deploy/nginx.conf](deploy/nginx.conf) with certbot (see [SETUP.md](SETUP.md)); do not install Caddy there, since both need ports 80 and 443. On a server with no web server, Caddy with [deploy/Caddyfile](deploy/Caddyfile) is the simplest.

4. **Firewall.** Allow only SSH, HTTP and HTTPS:

   ```bash
   sudo ufw allow 22 && sudo ufw allow 80 && sudo ufw allow 443 && sudo ufw enable
   ```

5. **Check it.**

   ```bash
   pils-service status
   curl https://pils-service.mwisam.dev/health
   curl -H "Authorization: Bearer <key>" -F file=@receipt.jpg https://pils-service.mwisam.dev/scan
   sudo reboot      # then: pils-service status — the service comes back by itself
   ```

Pils Service itself listens only on `127.0.0.1` (port 8000 unless changed); the web server in front is the only thing reachable from outside.

## Configuration

Settings live in `/etc/pils-service/pils-service.env` (mode 640, owned by `pils-service`). [pils-service.env.example](pils-service.env.example) documents every one. After editing, run `sudo pils-service service restart`.

| Variable | Default | Meaning |
|---|---|---|
| `PILS_SERVICE_API_KEY` | none | Optional extra key, listed as `env`. Normally leave it empty and use `pils-service key create` |
| `PILS_SERVICE_HOST` / `PILS_SERVICE_PORT` | `127.0.0.1` / `8000` | Bind address |
| `PILS_SERVICE_WORKERS` | CPU count | Worker processes |
| `PILS_SERVICE_ENGINES_PER_WORKER` | `2` | OCR engines kept loaded per worker |
| `PILS_SERVICE_DB_PATH` | `/var/lib/pils-service/scans.db` | Scan log |
| `PILS_SERVICE_TESSDATA_PATH` | auto-detected | Folder with `eng.traineddata` |
| `PILS_SERVICE_MAX_IMAGE_MB` | `10` | Size cap. Keep `max_size` in the Caddyfile slightly above it |
| `PILS_SERVICE_URL_ALLOWLIST` | empty | Hosts allowed for `image_url`: exact hostnames, or suffixes when they start with a dot (`.amazonaws.com`). Empty disables URL input |
| `PILS_SERVICE_CONFIDENCE_THRESHOLD` | `0.80` | Below this a required field sets `needs_review` |
| `PILS_SERVICE_MAX_RECEIPT_AGE_DAYS` | `365` | Older receipt dates are rejected |
| `PILS_SERVICE_RATE_LIMIT_PER_MIN` | `60` | Requests per minute per IP, counted per worker. `0` disables |
| `PILS_SERVICE_LOG_RESULT_FIELDS` | `true` | Store extracted fields in the scan log |
| `PILS_SERVICE_LOG_RETENTION_DAYS` | `30` | Scan log retention |
| `PILS_SERVICE_SAVE_FAILED_IMAGES` | `false` | Keep images of failed scans in `/var/lib/pils-service/failed` |

If your callers share outgoing IP addresses (Vercel functions do), raise `PILS_SERVICE_RATE_LIMIT_PER_MIN` or set it to `0`.

## API keys

Pils Service can have any number of API keys at once, typically one per calling service, so you can see who sends what and cut one off without touching the others.

```bash
sudo pils-service key create web        # prints the key once; give it to that service
sudo pils-service key list
sudo pils-service key disable web       # 401 for that key from now on; history kept
sudo pils-service key enable web
sudo pils-service key delete web        # gone for good
```

- Changes take effect immediately. No restart is needed.
- Only a hash of each key is stored, so a lost key cannot be recovered: create a new one and delete the old.
- Every authenticated request is counted against its key, whether the scan succeeded or not. `pils-service key list` shows the total and today's count; `pils-service logs --key web` and `pils-service stats` break scans down by key.
- Keys have no request limit. The only throttle is the per-IP `PILS_SERVICE_RATE_LIMIT_PER_MIN`.
- The total on `pils-service key list` is kept forever. Per-scan detail follows `PILS_SERVICE_LOG_RETENTION_DAYS`.
- A key set as `PILS_SERVICE_API_KEY` in the config file also works and appears as `env`. It is there for simple setups; it can only be changed by editing the file and restarting.

## The `pils-service` command

The scan log and config are readable by root and the `pils-service` group. Either use `sudo`, or add yourself to the group once: `sudo usermod -aG pils-service $USER` (then log in again). Every read command takes `--json`.

| Command | What it does |
|---|---|
| `pils-service status` | Whether the service is up, health, uptime, memory, today's scan count, success rate, average and p95 time. Works when the service is down |
| `pils-service logs` | Recent scans, with the key that made each one. `--last 50`, `--failed`, `--review`, `--format bml`, `--key web`, `--since 2026-10-01` |
| `pils-service logs -f` | Live feed of scans |
| `pils-service show <scan_id>` | One scan in full: fields, warnings, per-stage timings |
| `pils-service stats` | Totals for today, or `--days 7`: count, success and review rate, average, p50, p95, by format and by API key, most common errors |
| `pils-service test receipt.jpg` | Run a local image through the pipeline and print the JSON. `--raw-text` adds the OCR text, `--save-debug DIR` writes the preprocessed image, `--format bml` skips detection |
| `pils-service bench folder/` | Time every image in a folder: per-image and overall p50/p95. `--repeat 20` |
| `pils-service service start\|stop\|restart` | Control the systemd service (needs sudo) |
| `pils-service service logs` | Application logs and errors. `-f` to follow, `-n 500` for more lines |
| `pils-service key create <name>` | Create an API key and print it once |
| `pils-service key list` | All keys: state, total requests, requests today, last used |
| `pils-service key disable\|enable <name>` | Switch a key off or back on |
| `pils-service key delete <name>` | Remove a key for good |
| `pils-service prune` | Delete log rows and saved images older than the retention period (also runs daily inside the service) |
| `pils-service version` | Print the version |

Times in `pils-service logs` and the "today" boundary are Maldives time.

### What is logged

Each authenticated `/scan` request writes one row: time, API key name, format, result, timings, image size and SHA-256, warnings, and the extracted fields with **account numbers masked to the last 4 digits**. Receipt images are not stored unless `PILS_SERVICE_SAVE_FAILED_IMAGES` is on. Requests with a missing or wrong key are not written to the log.

## Updating

Copy the new version of this folder to the server and run `sudo ./install.sh` again. It keeps your config and scan log and restarts the service.

## Adding a bank format

A format is one file in `pils-service/parsers/` plus its test receipts. Nothing else changes.

1. Put at least five sample receipts in `tests/fixtures/<format>/`.
2. Look at what the OCR sees: `pils-service test tests/fixtures/mib/receipt-001.jpeg --raw-text --save-debug debug/`.
3. Create `pils-service/parsers/<format>.py` with a class decorated with `@register` that has a `name`, a `detect(ocr)` method returning a score from 0 to 1, and a `parse(ctx)` method returning a `ParseResult`. [pils-service/parsers/bml.py](pils-service/parsers/bml.py) is the model to follow. Use `result.set(...)` for a validated value and `result.reject(...)` for one that fails validation; use the helpers in [pils-service/validate.py](pils-service/validate.py) for amounts, dates and account numbers.
4. Beside each sample image, add a `.json` with the expected output (see `tests/fixtures/bml/receipt-001.json`).
5. Run `uv run pytest`. The fixture test compares every field, and a second test confirms that rescaled and recompressed copies never produce a wrong value.

## Development

```bash
brew install tesseract          # macOS; on Ubuntu: apt install tesseract-ocr
uv sync
uv run pytest
uv run pils-service test sample/sample-receipt-bml.jpeg
PILS_SERVICE_DB_PATH=./scans.db uv run pils-service key create dev   # prints the key
PILS_SERVICE_DB_PATH=./scans.db uv run pils-service serve
```

**Receipts are personal financial data.** `sample/` and `tests/fixtures/` are in `.gitignore`; keep them out of any shared repository. Without fixtures the fixture tests are skipped and the rest still run.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `pils-service status` says down | `pils-service service logs` shows why. Most often `No API key exists` (run `sudo pils-service key create <name>`, then `sudo pils-service service start`) or a typo in `/etc/pils-service/pils-service.env` |
| `No tessdata directory … found` | Set `PILS_SERVICE_TESSDATA_PATH` to the folder holding `eng.traineddata`, or re-run `install.sh` |
| `Cannot open scan log` / `No scan log yet` from the CLI | Use `sudo`, or join the `pils-service` group |
| Everything returns `401` | The caller's key is wrong, disabled or deleted. `pils-service key list` shows each key's first characters and state |
| `429 rate_limited` from your own app | Callers share an IP. Raise `PILS_SERVICE_RATE_LIMIT_PER_MIN` |
| `400 url_not_allowed` | Add the image host to `PILS_SERVICE_URL_ALLOWLIST`. Only `https://` on port 443 is accepted |
| `413` from Caddy before reaching Pils Service | Raise `max_size` in the Caddyfile along with `PILS_SERVICE_MAX_IMAGE_MB` |
| `422 unknown_format` on a real receipt | Run `pils-service test image --raw-text` to see what was read. The receipt may be cropped (bank name missing) or a format Pils Service does not support yet |
| Many `needs_review` results | `pils-service logs --review`, then `pils-service show <id>` to read the warnings. A new receipt layout from the bank needs a parser update |
| Slow scans | `pils-service stats` and `pils-service show <id>` give per-stage times. If `fetch` dominates, the image host is slow; if `ocr` does, check that `PILS_SERVICE_WORKERS` matches the CPU count |
| No HTTPS certificate | The DNS A record must point at the server and ports 80 and 443 must be open. `journalctl -u caddy` has the details |

# Setting up Pils Service on an Ubuntu 20.04 server

This guide takes an Ubuntu 20.04 server that already runs nginx and other web apps to a running Pils Service at `https://your-subdomain/scan`. It has three parts:

1. [Prepare the server](#part-1-prepare-the-server)
2. [Get the code onto the server with git and install it](#part-2-get-the-code-with-git-and-install)
3. [Set up the domain and HTTPS](#part-3-domain-and-https)

Throughout, replace `ocr.example.com` with your subdomain and `203.0.113.10` with your server's public IP.

> **Not yet proven on a real server.** `install.sh` has only been syntax-checked on a Mac; it has never run on Ubuntu. Expect that the first install may need a fix. The section [If install.sh fails](#if-installsh-fails) covers the likely spots.
>
> **About 20.04.** Ubuntu 20.04 left standard support in 2025, so it gets security updates only with Ubuntu Pro. Pils Service itself does not depend on the system Python (it brings its own 3.12), so the age of 20.04 does not block the install.

---

## Part 1: Prepare the server

Log in over SSH as a user with `sudo`.

### 1.1 Update the system and install git

```bash
sudo apt update && sudo apt upgrade -y
```

```bash
sudo apt install -y git curl ufw
```

### 1.2 Firewall

Your server already serves web apps through nginx, so ports 80 and 443 are open and nothing needs to change. Pils Service's own port must **not** be opened: only nginx talks to it, over `127.0.0.1`.

### 1.3 Pick a free port for Pils Service

Pils Service defaults to port 8000, which another app may already use. List what is listening:

```bash
sudo ss -tlnp
```

The `Local Address:Port` column shows every port in use. Also check which ports nginx already proxies to, since an app that is stopped right now would not show above:

```bash
sudo grep -rhoE "proxy_pass +http://[^;]+" /etc/nginx/sites-enabled/ | sort -u
```

Choose a port that appears in neither list. This guide uses **8765**; confirm it is free (no output means free):

```bash
sudo ss -tlnp | grep ":8765 "
```

Use your chosen port wherever the guide says `8765`.

### 1.4 Check the server's size

```bash
nproc && free -h
```

Pils Service starts one worker per CPU core, and each worker used about 150–170 MB in testing. A 1-core, 1 GB server is enough to run it; 2 cores and 2 GB is comfortable.

---

## Part 2: Get the code with git and install

The project is a git repository on your Mac with nothing committed and no remote yet. You push it to a private GitHub repository once, then the server pulls from there.

The receipts in `sample/` and `tests/fixtures/` are in `.gitignore`, so they are **not** pushed. Keep the repository private anyway.

### 2.1 On your Mac: commit and push (once)

Create an empty **private** repository on GitHub (no README, no .gitignore), for example `pils-service`. Then, in the project folder:

```bash
git add -A && git commit -m "Pils Service receipt scanner"
```

```bash
git remote add origin git@github.com:YOUR_USERNAME/pils-service.git
```

```bash
git push -u origin main
```

Before the commit, `git status` should not list anything under `sample/` or `tests/fixtures/`.

### 2.2 On the server: give it read access to the repository

A deploy key lets this one server read this one repository and nothing else.

Create a key on the server (press Enter at the passphrase prompts):

```bash
ssh-keygen -t ed25519 -f ~/.ssh/pils_deploy -C "pils-service-server"
```

Print the public half:

```bash
cat ~/.ssh/pils_deploy.pub
```

On GitHub, open the repository, then **Settings → Deploy keys → Add deploy key**. Paste the line, give it a title, and leave "Allow write access" unticked.

Tell SSH to use that key for GitHub:

```bash
printf 'Host github.com\n  IdentityFile ~/.ssh/pils_deploy\n  IdentitiesOnly yes\n' >> ~/.ssh/config && chmod 600 ~/.ssh/config
```

Check it (answer `yes` to the fingerprint question; a greeting that mentions the repository means it works):

```bash
ssh -T git@github.com
```

### 2.3 On the server: clone and install

```bash
git clone git@github.com:YOUR_USERNAME/pils-service.git ~/pils-service
```

```bash
cd ~/pils-service && sudo ./install.sh --port 8765
```

`--port` writes `PILS_SERVICE_PORT` into the config; later runs remember it, so you only pass it once.

The script:

- installs Tesseract 5 (from the `alex-p/tesseract-ocr5` PPA on 20.04) and the English OCR model,
- creates the `pils-service` system user and the folders `/opt/pils-service`, `/var/lib/pils-service`, `/etc/pils-service`,
- installs the app with its own Python 3.12 under `/opt/pils-service` and the `pils-service` command in `/usr/local/bin`,
- writes `/etc/pils-service/pils-service.env`,
- creates the first API key, named `default`, and **prints it once: copy it now**,
- installs, enables and starts the `pils-service` systemd service.

It takes a few minutes the first time.

### 2.4 Let your user run the CLI without sudo

```bash
sudo usermod -aG pils-service $USER
```

Log out and back in for this to take effect. Until then, put `sudo` in front of `pils-service` commands.

### 2.5 Check that it runs

```bash
pils-service status
```

```bash
curl http://127.0.0.1:8765/health
```

`pils-service status` should say "Pils Service is running" and the health check should return `"status":"ok"`.

To scan a real receipt on the server, copy one over from your Mac (run this on the Mac):

```bash
scp sample/sample-receipt-bml.jpeg YOUR_USER@203.0.113.10:~/receipt.jpeg
```

Then on the server, using the key printed by the installer:

```bash
curl -H "Authorization: Bearer YOUR_KEY" -F file=@$HOME/receipt.jpeg http://127.0.0.1:8765/scan
```

Measure the speed on this server and note the result, since all numbers so far are from a Mac:

```bash
mkdir -p ~/bench && cp ~/receipt.jpeg ~/bench/ && pils-service bench ~/bench --repeat 20
```

Delete the receipt afterwards (`rm -r ~/receipt.jpeg ~/bench`); it is personal data.

### 2.6 Create a key for each calling service

```bash
sudo pils-service key create web
```

```bash
pils-service key list
```

Keys work immediately; no restart. See the "API keys" section of [README.md](README.md).

### 2.7 Settings you will probably change

Edit the config:

```bash
sudo nano /etc/pils-service/pils-service.env
```

- `PILS_SERVICE_URL_ALLOWLIST=` — hosts your services send as `image_url`, comma-separated. Either an exact hostname, or a dot-prefixed suffix that matches its subdomains (`.amazonaws.com`, `.digitaloceanspaces.com`, `.r2.dev`), which is what per-bucket storage hostnames need. While empty, only file upload works.
- `PILS_SERVICE_RATE_LIMIT_PER_MIN=` — default 60 per IP. Vercel functions share outgoing IPs, so raise it or set `0` if your own services get `429`.
- `PILS_SERVICE_WORKERS=` — defaults to the CPU count.

Apply changes:

```bash
sudo pils-service service restart
```

### 2.8 Updating later

On your Mac, commit and push as usual. On the server:

```bash
cd ~/pils-service && git pull && sudo ./install.sh
```

The script is safe to re-run: it keeps the config, the API keys and the scan log, reinstalls the app, and restarts the service. Check with `pils-service status` afterwards.

### If install.sh fails

The script stops at the first error and prints which step it was in (`==> ...`). After fixing the cause, run it again.

| Step that failed | Likely cause and fix |
|---|---|
| Service starts then stops, log says `address already in use` | The port is taken. Pick another (1.3) and run `sudo ./install.sh --port NEW_PORT` |
| `System packages`, at `add-apt-repository` | The PPA could not be added. Pils Service's OCR library normally ships with its own Tesseract, so you can skip the PPA: open `install.sh`, delete the `if … fi` block that mentions `alex-p/tesseract-ocr5`, and re-run. The distro's Tesseract 4 packages then get installed instead |
| `uv` | The server cannot reach `astral.sh`. Check outbound HTTPS: `curl -I https://astral.sh` |
| `OCR model` | The server cannot reach `github.com` for the model download. Same check with that host |
| `Application`, while building `tesserocr` | No ready-made package for this machine, so it compiled from source and failed. Confirm the build tools are there: `sudo apt install -y build-essential pkg-config libtesseract-dev libleptonica-dev`, then re-run |
| `API key` | Run it by hand to see the message: `sudo runuser -u pils-service -- pils-service key create default` |
| Service installed but `pils-service status` says down | `sudo pils-service service logs` shows the reason |

If you get stuck, the output of `sudo pils-service service logs` and the last 30 lines of the installer output are what is needed to diagnose it.

---

## Part 3: Domain and HTTPS

You do **not** need Caddy. nginx already owns ports 80 and 443 on this server, and a second web server cannot share them. Pils Service becomes one more site in your existing nginx, with a certificate from certbot like your other apps.

```
internet → nginx (443, ocr.example.com) → Pils Service on 127.0.0.1:8765
```

### 3.1 Point the subdomain at the server

At your DNS provider, add:

| Type | Name | Value | TTL |
|---|---|---|---|
| A | `ocr` | `203.0.113.10` | default / 300 |

`ocr` gives `ocr.example.com`; use whatever subdomain you want.

**If the domain is on Cloudflare**, set the record to **DNS only** (grey cloud) until the certificate is issued. You can switch the proxy on afterwards, with SSL mode "Full (strict)".

Wait until the name resolves to your server. From your Mac:

```bash
dig +short ocr.example.com
```

It must print your server's IP before you continue.

### 3.2 Add the nginx site

```bash
sudo cp ~/pils-service/deploy/nginx.conf /etc/nginx/sites-available/pils-service
```

```bash
sudo nano /etc/nginx/sites-available/pils-service
```

Change two things and save:

- `server_name ocr.example.com;` → your subdomain
- `proxy_pass http://127.0.0.1:8000;` → your port, `http://127.0.0.1:8765;`

Enable it, test the config, and reload. `nginx -t` checks every site, so your other apps are not touched if there is a typo: nothing changes until the reload.

```bash
sudo ln -s /etc/nginx/sites-available/pils-service /etc/nginx/sites-enabled/pils-service
```

```bash
sudo nginx -t
```

```bash
sudo systemctl reload nginx
```

If your nginx keeps sites in `/etc/nginx/conf.d/` instead of `sites-available`, copy the file there as `pils_service.conf` and skip the `ln` step.

### 3.3 Get the HTTPS certificate

If your other apps use certbot, it is already installed:

```bash
sudo certbot --nginx -d ocr.example.com
```

If the command is not found:

```bash
sudo apt install -y certbot python3-certbot-nginx
```

certbot edits `/etc/nginx/sites-available/pils-service` to add the certificate and the redirect from HTTP to HTTPS, and reloads nginx. Renewal is automatic. If your other apps get certificates another way (Cloudflare origin certificates, a wildcard certificate), use that same way here instead.

### 3.4 Check from outside

From your Mac:

```bash
curl https://ocr.example.com/health
```

```bash
curl -H "Authorization: Bearer YOUR_KEY" -F file=@sample/sample-receipt-bml.jpeg https://ocr.example.com/scan
```

The first should return `"status":"ok"`, the second the receipt's JSON.

Pils Service's port must **not** be reachable from outside. This should time out or be refused:

```bash
curl -m 5 http://203.0.113.10:8765/health
```

### 3.5 Confirm it survives a reboot

Pils Service is enabled to start on boot. To check without rebooting a server that runs other apps:

```bash
systemctl is-enabled pils-service
```

It should print `enabled`. At the next reboot you do for other reasons, run `pils-service status` afterwards.

### 3.6 Point your services at it

In each calling service (for example in Vercel's environment variables):

- `PILS_SERVICE_URL` = `https://ocr.example.com`
- `PILS_SERVICE_API_KEY` = that service's own key from `pils-service key create`

[examples/client.ts](examples/client.ts) reads exactly those two variables.

### If it does not come up

| Symptom | Cause and fix |
|---|---|
| `nginx -t` fails | It names the file and line. Fix it before reloading; your other sites keep running meanwhile |
| The subdomain shows one of your other apps | The Pils Service site is not enabled or `server_name` does not match. Check the symlink in `sites-enabled` and reload |
| certbot fails the challenge | DNS does not point here yet, or Cloudflare's proxy is on. Re-check 3.1 |
| `502 Bad Gateway` | Pils Service is not running, or the port in `proxy_pass` differs from `PILS_SERVICE_PORT`. `pils-service status`, then `sudo grep PILS_SERVICE_PORT /etc/pils-service/pils-service.env` |
| `413 Request Entity Too Large` | Raise `client_max_body_size` in the nginx site together with `PILS_SERVICE_MAX_IMAGE_MB`, reload nginx and restart Pils Service |
| Your own services get `429` | All requests look like one IP, or callers share IPs. Raise `PILS_SERVICE_RATE_LIMIT_PER_MIN` or set it to `0` |

---

## Day-to-day commands

| To do this | Run |
|---|---|
| See if it is healthy | `pils-service status` |
| Watch scans arrive | `pils-service logs -f` |
| See today's numbers per key | `pils-service stats` |
| Read errors | `sudo pils-service service logs -f` |
| Restart after a config change | `sudo pils-service service restart` |
| Deploy a new version | `cd ~/pils-service && git pull && sudo ./install.sh` |
| Add / cut off a caller | `sudo pils-service key create NAME` / `sudo pils-service key disable NAME` |

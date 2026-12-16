# OCI Grab

**Recover access to an existing Oracle Cloud Ampere A1 boot volume when compute capacity is unavailable.**

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)
![OCI SDK](https://img.shields.io/badge/OCI-SDK-F80000)
![Supabase](https://img.shields.io/badge/Supabase-state-3FCF8E?logo=supabase&logoColor=white)
[![Stars](https://img.shields.io/github/stars/Itz-Subhu-Jaat/Oci-grab-public?style=flat)](https://github.com/Itz-Subhu-Jaat/Oci-grab-public/stargazers)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https%3A%2F%2Fgithub.com%2FItz-Subhu-Jaat%2FOci-grab-public)
[![Open Railway](https://img.shields.io/badge/Open_Railway-New_Project-0B0D0E?style=for-the-badge&logo=railway&logoColor=white)](https://railway.com/new)

[Quick start](#quick-start) · [Environment variables](#environment-variables) · [Deployment](#deployment) · [Troubleshooting](#troubleshooting)

> Capacity is not guaranteed. This is an independent community project, not affiliated with Oracle. Use only resources you own or administer. Comply with OCI and hosting-provider usage limits, and stop retrying if instructed by the provider. Compute or hosting charges may apply depending on your account, shape and plan.

## Features

- Direct OCI Python SDK; no CLI subprocess.
- Reuses an existing detached Ampere-compatible boot volume, rather than creating a new disk.
- One OCPU / 6 GB on most attempts; two OCPUs / 12 GB on every twelfth new attempt. Verify your tenancy's current allowance before launching.
- Bounded retry delays, jitter and throttling handling.
- Durable retry tokens and state through Supabase, with a versioned worker lease to reduce duplicate launch risk.
- Checks existing instances and attachments before retrying ambiguous requests.
- Optional Discord notifications, including success when the instance reaches RUNNING.
- Lightweight HTTP status endpoint, Docker image build and build-time unit tests.
- Stops launching after success. No automatic volume or backup deletion.
- OCI capacity reports check both A1 configurations in one API call, default interval 90 seconds (minimum 90), with counts in logs/status and Discord on changes or every 15 minutes. Reports do not guarantee allocation. HTTP 429 triggers shared cooldown, honoring Retry-After. Existing launch cadence remains separate; no aggressive rate-limit probing.

```mermaid
flowchart LR
  A[Python worker] --> B[OCI Compute API]
  B --> C{Capacity available?}
  C -->|No| D[Backoff and retry]
  D --> A
  C -->|Yes| E[Existing boot volume instance]
  A <--> F[Supabase state and lease]
  E --> G[Discord notification]
  A --> H[HTTP status]
```

## Quick start

You need an OCI account with a compatible detached boot volume, an existing VCN subnet, an OCI API signing key, and a Supabase project. Discord is optional. Stop any previous copies of the worker before deploying.

### 1. Collect your OCI configuration

Sign in to the [OCI Console](https://cloud.oracle.com/).

1. Open your profile menu → **My profile / User settings** → **API keys** → **Add API key**. Generate or upload your public signing key. Save your private PEM securely.
2. Copy the configuration preview: tenancy OCID, user OCID, fingerprint and region. This app uses the private signing key to authenticate; an SSH key is not interchangeable.
3. Go to **Storage → Block Storage → Boot Volumes**. Open your existing detached boot volume, copy its OCID and exact availability domain. Keep an independent backup. The code never creates or deletes backups.
4. Go to **Networking → Virtual Cloud Networks → your VCN → Subnets**. Copy the subnet OCID. It should be compatible with the boot volume's availability domain and support the desired networking. The worker requests a public IP; choose an appropriate subnet and confirm any applicable charges.
5. Use a boot volume built for Arm/Ampere A1, in the same region and availability domain as the requested instance. This version targets resources in the tenancy/root compartment.

Encode the PEM as one line to simplify environment setup (run locally in a trusted terminal):

```bash
python -c "import base64,pathlib; print(base64.b64encode(pathlib.Path('oci_api_key.pem').read_bytes()).decode())"
```

Save the output as `OCI_PRIVATE_KEY_B64`. Base64 is encoding, not encryption; protect it exactly like the original private key. Raw PEM is also supported with `OCI_PRIVATE_KEY` instead.

Official guide: [OCI API signing keys and configuration](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm).

### 2. Create durable state storage (Supabase)

1. Create or select a project at [Supabase](https://supabase.com/dashboard).
2. Open the project's **Connect / API Keys** settings. Copy the project URL and publishable API key. Do not use the service-role secret.
3. Clone this repo or download its files. Generate a random, unique worker token on your own device:

   ```bash
   python scripts/generate_db_token.py
   ```

4. Save the printed `OPHELIA_DB_TOKEN` securely for the deployment. Copy only the printed SHA256 digest into [supabase/setup.sql](supabase/setup.sql), replacing **every** `REPLACE_WITH_SHA256` placeholder in your local copy.
5. Open the Supabase SQL Editor, paste the modified SQL, and run it once. Make sure the Data API is enabled. The SQL creates an isolated state table with row-level security and token-gated select/update access. It stores the token hash, not the raw token.
6. Never commit your modified SQL, token, PEM or populated environment file. If you already configured this table for an existing deployment, reuse the original token and state; do not rerun the setup script blindly.

One state table is intended for one recovery campaign per project. Do not reuse it for unrelated boot volumes or run simultaneous independent grabbers.

### 3. Optional Discord notifications

In a server you administer, open **Server Settings → Integrations → Webhooks → New Webhook**. Select a channel and copy the webhook URL into `DISCORD_WEBHOOK`. Leave it blank if you do not want notifications. Keep the URL private.

### 4. Prepare your environment

Copy [.env.example](.env.example) to a private `.env` file. Replace its empty values with your own configuration. For hosted deployment import the contents into the provider's environment-variable settings, not Git.

## Environment variables

| Variable | Required | Where to get it |
| --- | --- | --- |
| `OCI_REGION` | Yes | OCI configuration preview, e.g. `ap-mumbai-1` |
| `OCI_AVAILABILITY_DOMAIN` | Yes | Exact AD on the existing boot volume |
| `OCI_TENANCY` | Yes | Tenancy OCID from OCI API config preview |
| `OCI_USER` | Yes | User OCID from API config preview |
| `OCI_FINGERPRINT` | Yes | API signing key fingerprint |
| `OCI_BOOT_VOLUME` | Yes | Existing boot volume OCID |
| `OCI_SUBNET` | Yes | VCN subnet OCID |
| `OCI_NAME` | No | Instance display name; default `oci-recovery` |
| `OCI_PRIVATE_KEY_B64` | Yes* | Base64-encoded complete signing-key PEM |
| `OCI_PRIVATE_KEY` | Alternative* | Raw signing-key PEM; use one key format |
| `OCI_KEY_PASSPHRASE` | If needed | Passphrase for encrypted signing key |
| `SUPABASE_URL` | Yes | Supabase project URL |
| `SUPABASE_PUBLISHABLE_KEY` | Yes | Supabase publishable API key |
| `OPHELIA_DB_TOKEN` | Yes | Your generated token from step 2 |
| `DISCORD_WEBHOOK` | No | Discord webhook URL |
| `INITIAL_ATTEMPTS` | No | Initial counter for a new state, default 0 |
| `INITIAL_DELAY` | No | Initial base retry seconds, default 90 (clamped 65–90) |
| `CAPACITY_REPORT_ENABLED` | No | 1 (default) enables reports, 0 disables |
| `CAPACITY_REPORT_INTERVAL` | No | Minimum interval in seconds, default 90 |
| `PORT` | No | Set by hosting platform; local default 10000 |

\* One private-key format is required. All secret values must stay in environment variables or a secret manager.

## Deployment

### Render

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https%3A%2F%2Fgithub.com%2FItz-Subhu-Jaat%2FOci-grab-public)

The button opens Render's Blueprint deployment flow using [render.yaml](render.yaml). Complete the environment configuration first. You can also open [Render Dashboard](https://dashboard.render.com/), choose **New Web Service → Public Git Repository**, paste the repo URL, choose the `main` branch and Docker runtime, then add your environment variables. Use `/health` for the health check.

Free instances can sleep and are subject to platform quotas. Continuous retries are not guaranteed. No artificial keepalive is included. Choose a plan suited to your workload.

[Render deployment docs](https://render.com/docs/deploy-to-render)

### Railway

[![Open Railway](https://img.shields.io/badge/Open_Railway-New_Project-0B0D0E?style=for-the-badge&logo=railway&logoColor=white)](https://railway.com/new)

1. Create a project, then choose a GitHub repo service. Select this repo (fork into your own account if necessary).
2. Railway reads the Dockerfile and [railway.json](railway.json). Set your variables before deployment; keep one replica.
3. Deploy and inspect logs. An external public domain is optional; you do not need a Railway persistent volume for the default Supabase-backed worker.

Alternatively, with the official [Railway CLI](https://docs.railway.com/guides/cli), run `railway login`, `railway init`, configure the service variables and run `railway up` from the cloned repo. The badge opens the new-project flow, not a published one-click Railway template. Railway pricing, trial eligibility and quotas apply.

### Docker / VPS / Coolify

```bash
git clone https://github.com/Itz-Subhu-Jaat/Oci-grab-public.git
cd Oci-grab-public
cp .env.example .env
# Edit .env privately before continuing.
docker compose up -d --build
docker compose logs -f
```

The local dashboard API is available at `http://localhost:10000/status`. For Coolify, select Dockerfile deployment, add your env variables, set the container port to 10000 if needed and keep one replica. For a native Python process, install `requirements.txt`, export the same environment and run `python render_web.py`.

## Status and testing

- `GET /health`: HTTP liveness, not a guarantee of successful OCI authentication.
- `GET /status`: phase, attempt count and next retry countdown. No credentials or raw OCI IDs returned.
- Container builds run `python -m unittest -v test_grabber` and Python compilation checks. Run them locally after installing dependencies.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Out of host capacity | No allocatable host for the requested shape. Wait, check capacity, or use a supported alternative; retries cannot guarantee success. |
| 429 / rate limited | Allow backoff; do not run several workers. Respect provider limits and any instructions to stop. |
| Quota exceeded | Check OCI Compute and Block Volume limits. Existing volumes still count toward storage quota. |
| Worker cannot load configuration | Check all required environment variables, key fingerprint, PEM and passphrase. |
| State unavailable | Verify Supabase URL, publishable key, generated token, SQL setup and Data API exposure. |
| Waiting for lease | Another worker may own the campaign, or its old lease has not expired. Stop the previous worker and allow the lease to expire. |
| Volume busy | Check existing attachments and instances; never detach a live disk just to bypass this check. |
| Service sleeps | Hosting plan limitation; use a suitable plan or stop the service. |
| Instance running | Retrieve the public IP from OCI, SSH in using your original SSH credentials, and back up important data externally. |

## Security and responsible usage

Never publish a populated `.env`, signing key, webhook or database token. Use least-privilege OCI permissions where possible. Review costs and cloud policies before running automated requests. Report security concerns without posting credentials or OCIDs in public issues. This code is intended for recovery, not guaranteed free VM allocation.

## Support the project

If this helped you recover your data, consider starring the repository. Bug reports and suggestions are welcome; include redacted logs, platform and version details.

### Optional capacity diagnostic
Set `CAPACITY_DIAGNOSTIC=1` to run a one-time sample of up to six sequential report requests, separated by ten seconds during an existing launch cooldown. Stops on the first API error, honors HTTP 429 cooldown, and persists completion so restarts do not repeat the sample. The result is observed throughput, not a guaranteed rate limit. No parallel calls or automatic escalation. Normal report cadence remains unchanged.

### Optional staged capacity diagnostic
Set `CAPACITY_STAGED_DIAGNOSTIC=1` to opt into a single bounded sequential sample: up to 50 successful reports at each of 5, 4, 3, 2 and 1 second post-response gaps (maximum 250 requests total). Progress persists across launch cooldown windows and restarts. Normal launch cooldown remains in effect; regular capacity reports are suppressed during the sample. Requests are not parallel; database persistence, network latency and launch windows increase actual spacing. A 429 or other API error ends the sample; 429 honors Retry-After and applies a shared OCI cooldown. A successful stage is not proof of a sustained quota. Disable the variable to stop further sampling. Keep this diagnostic off unless your provider permits the test.

### Live capacity-first worker (v10)
Default `CAPACITY_MODE=live` supersedes old diagnostic variables. Both A1 shapes are checked in a single sequential call. `CAPACITY_LIVE_DELAY` defaults to 0.5 seconds after the response, as requested; set a longer interval if required by the provider. A one-time state migration resets the prior default, preserves active shared cooldowns, and retains later adaptive increases across restarts. A short diagnostic does not establish such permission or quota. On 429, increase the stored gap by 0.5 seconds and apply exponential backoff and Retry-After across all OCI calls. Send Discord heartbeats every 600 seconds and notifications on availability, throttling and launch acceptance; mention everyone only after RUNNING. Launch only on an AVAILABLE matching shape, and never before the existing 90-second launch cooldown. The row stores cumulative counters, latest capacity and essential launch state, not a history of every report. Checkpoints are coalesced in a background thread every 60 seconds; a synchronous durable token write before launch remains necessary for crash safety. A restart can lose uncheckpointed read counts. Set `CAPACITY_MODE=legacy` only to return to previous behavior. No additional secret settings required.

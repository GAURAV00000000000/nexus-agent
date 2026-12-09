# NexusAgent

NexusAgent is a task-execution agent for **PromptWars Challenge 1: Autonomous Systems**. Give it a goal; it plans steps, calls registered tools, checks results, and can revise its plan when an action fails. It is an agent runtime, not a newly trained foundation model: reasoning is provided by a configured Gemini, OpenAI-compatible, Anthropic, or Ollama model.

## What it can do

- Plan and execute multi-step goals, with recovery and replanning after tool failures.
- Use sandboxed workspace tools, web/API tools, SQLite memory, schedules, and optional external connectors.
- Stream run events to the Mission Control web UI and expose a REST API.
- Pause for human approval according to the selected safety policy.
- Run with a provider API or the built-in offline demo planner.

## Run locally

Requires Python 3.10 or later.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python run.py doctor
python -m unittest discover -s tests -v
python run.py serve
```

Open <http://127.0.0.1:8765>. To run a task from the terminal:

```powershell
python run.py run "Inspect the workspace and write a summary to report.md"
```

On macOS or Linux, activate the environment with `source .venv/bin/activate`; the remaining commands are the same.

## Configure a model

NexusAgent calls model-provider APIs; it does not train or reproduce a frontier model. Set `NEXUS_PROVIDER=auto` and configure one API key in `.env`, or enter credentials in **Providers & Safety**. The model name can be overridden with `NEXUS_MODEL`. Use a model ID currently available to your provider account; catalogs, access, and pricing change over time.

The current defaults are **Gemini 3.8 Flash**, **GPT-6.2 Sol**, and **Claude Sonnet 5.5**, selected from the providers' published model catalogs for tool-using workloads. Gemini 3.8 Flash is the default; Gemini 4 Neon is a higher-capability alternative but is paid-only according to the current Gemini pricing page. This is a practical starting point, not a claim that one model is best for every task; benchmark your own goals and costs. The provider adapters use different API features, so confirm a replacement model supports function/tool calling and check its price before switching.

- [Gemini models and function calling](https://ai.google.dev/gemini-api/docs/models)
- [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing)
- [OpenAI models](https://developers.openai.com/api/docs/models)
- [Claude models](https://platform.claude.com/docs/en/models/overview)

Never commit `.env`, provider credentials, or the runtime database. For a live Gemini test, replace any key that has been exposed and verify the replacement through the UI before describing Gemini as a working provider.

`doctor` distinguishes credentials that are **configured** from local services that are **reachable**; a configured key is not proof that the provider accepted it. Run a small task with a fresh key to verify account access. Check provider pricing and billing before running multi-step tasks.

## Public deployment

The app requires an access token when it binds to a non-local interface. Generate a strong token and store it, together with any provider key, in Google Cloud Secret Manager. Do not put secret values in Git or in deployment command history.

### Netlify UI with a Cloud Run API

The Python/Tornado API stays on Cloud Run; Netlify serves the static Mission Control UI and proxies `/api/*` to that service. The Netlify build requires `NEXUS_BACKEND_URL` to be set to the HTTPS origin of the deployed Cloud Run service. The build script validates that value and creates the proxy rule. Because Netlify proxy rewrites have a 26-second timeout, the Netlify UI polls for updates every three seconds instead of opening the local SSE stream; local runs retain SSE.

Import this repository into Netlify after the Cloud Run service is deployed, set `NEXUS_BACKEND_URL` in the site’s build environment, and deploy. The `netlify.toml` file supplies the build command and publish directory. Keep `NEXUS_ACCESS_TOKEN` and provider credentials only in Cloud Run Secret Manager.

Create secrets in Secret Manager, then deploy from this directory:

```powershell
gcloud run deploy nexus-agent `
  --source . `
  --region YOUR_REGION `
  --allow-unauthenticated `
  --set-secrets NEXUS_ACCESS_TOKEN=nexus-access-token:latest,GEMINI_API_KEY=gemini-api-key:latest `
  --max-instances 1
```

Cloud Run's `PORT` is used automatically. The image build excludes `.env`, Git metadata, databases, workspace contents, caches, and tests via `.dockerignore`. The public page will request the access token before loading the agent controls. Confirm the deployment works from a private browser window and on mobile data before sharing its URL.

`gcloud` authentication, project/billing setup, Secret Manager secrets, and deployment are account-specific and must be completed by the project owner. Vercel and Netlify are listed in the handbook, but this Python/Tornado app is configured for Cloud Run.

The SQLite database is suitable for local development and a single-instance demo. Cloud Run's container filesystem is ephemeral, so its memory and run history are not durable across instance replacement or redeploy; use persistent managed storage before relying on hosted memory.

## PromptWars readiness checklist

The participant handbook asks for:

- A public GitHub repository with exactly one branch, under 10 MB, and a submission URL ending in `.git`.
- A public deployment on Cloud Run, Vercel, or Netlify.
- A public LinkedIn post that names Challenge 1, explains the fit, names the Google tools actually used (including Antigravity), and links to the live app.

Before sharing, replace the remaining placeholders in [LINKEDIN_POST.md](./LINKEDIN_POST.md), deploy the app, and confirm it is accessible without exposing its access token. The public source repository is https://github.com/GAURAV00000000000/nexus-agent; a public deployment URL is not configured yet.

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

The project includes adapters for Gemini, OpenAI-compatible APIs, Anthropic, and Ollama. Provider model IDs, availability, and pricing change; choose a current model that supports function/tool calling and verify it with a small task before relying on it.

- [Gemini models and function calling](https://ai.google.dev/gemini-api/docs/models)
- [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing)
- [OpenAI models](https://developers.openai.com/api/docs/models)
- [Claude models](https://platform.claude.com/docs/en/models/overview)

Never commit `.env`, provider credentials, or the runtime database. For a live Gemini test, replace any key that has been exposed and verify the replacement through the UI before describing Gemini as a working provider.

`doctor` distinguishes credentials that are **configured** from local services that are **reachable**; a configured key is not proof that the provider accepted it. Run a small task with a fresh key to verify account access. Check provider pricing and billing before running multi-step tasks.

## Public deployment

The public demo uses **Netlify for the static Mission Control UI** and **Render for the Python/Tornado API**. The API requires `NEXUS_ACCESS_TOKEN` on a public interface. Do not commit access tokens or provider credentials.

1. Import this repository into Netlify. Its `netlify.toml` builds and publishes the UI. The first build may fail until the API is deployed and `NEXUS_BACKEND_URL` is set; note the assigned Netlify site's final HTTPS origin.
2. Create a Render Blueprint from this repository's `render.yaml`. Set `NEXUS_ACCESS_TOKEN` to a strong private value and `NEXUS_ALLOWED_ORIGIN` to the exact Netlify origin (for example, `https://your-site.netlify.app`). Keep these values in Render's environment settings.
3. After the Render API is deployed, copy its HTTPS origin into Netlify's `NEXUS_BACKEND_URL` build environment variable and redeploy the site.
4. Open the Netlify URL, enter the access token, and verify that the health panel and API-backed Mission Control views load. The Netlify build enables three-second polling; the local UI retains SSE.

The static UI calls the API directly with a bearer token held only in the browser tab's `sessionStorage`. The API allows browser requests only from the configured `NEXUS_ALLOWED_ORIGIN`. Render's free web service can sleep while idle and has an ephemeral filesystem: first requests may be slow, and SQLite memory/run history can be lost when the service restarts or redeploys. This is suitable for a demo, not durable production storage. Add a persistent database and an always-on backend before relying on hosted memory or time-sensitive tasks.

The Dockerfile reads the hosting platform's `PORT` and binds to `0.0.0.0`. Hosted secrets belong in the provider's secret/environment manager; do not put them in Git, build variables, or command history. Verify the app from a private browser window before sharing its URL.

## PromptWars readiness checklist

The participant handbook asks for:

- A public GitHub repository with exactly one branch, under 10 MB, and a submission URL ending in `.git`.
- A public deployment on Cloud Run, Vercel, or Netlify.
- A public LinkedIn post that names Challenge 1, explains the fit, names the Google tools actually used (including Antigravity), and links to the live app.

Before sharing, replace the remaining placeholders in [LINKEDIN_POST.md](./LINKEDIN_POST.md), deploy the app, and confirm the public UI and API work without exposing the access token. The public source repository is https://github.com/GAURAV00000000000/nexus-agent.

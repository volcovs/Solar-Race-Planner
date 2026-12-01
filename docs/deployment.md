# Deployment

TBD - To Be Decided

## Secrets

| Variable | Service | What |
|---|---|---|
| `GEMINI_API_KEY` | API | Google Gemini API key for the plan explainer (`POST /assistant`), from aistudio.google.com. The free tier is enough; Google may use free-tier content to improve its products. `SRP_ASSISTANT_MODEL` changes the model (default `gemini-3.8-flash`); `SRP_ASSISTANT_FALLBACK_MODEL` (default `gemini-3.5-flash-lite`) answers when it is busy. |

Set the key as a **secret runtime variable** on the API service in Northflank, never in the repo, an image
or a build argument. Without it, the explainer gives canned offline answers.

## Settings

| Variable | Service | What |
|---|---|---|
| `SRP_ASSISTANT_PER_MINUTE`, `SRP_ASSISTANT_PER_DAY` | API | Caps on model calls from the explainer, paid or on a free tier (default 10 per client address a minute, 300 a day for the API); beyond them the explainer answers from the canned templates. Counted in memory per process, so they reset on restart and each worker counts its own. |

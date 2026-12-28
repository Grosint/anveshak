# ADR 0010: Preprod may use a cloud model, production never

- Status: Accepted
- Date: 2026-11-12
- Amends: ADR 0002

## Context

Branch work must be tested on real collected data, on a VM, before any client production deployment.
Running Ollama on that VM is a burden, and the LLM is enrichment rather than the core pipeline.
It writes reports, cluster labels, Situation names and source suggestions.
Collection, clustering, signals and credibility do not depend on it.

ADR 0002 makes cloud inference a development convenience, refused in every environment off `LLM_CLOUD_ALLOWED_ENVIRONMENTS`.
A test VM running on real data is not development.
It is meant to be production in every respect, so that what passes there passes in production.

Every LLM caller already routes through `anveshak.llm.generate`.
Switching one deployment to a cloud model is therefore configuration, not service code.

The risk is drift.
If preprod differs from production in ways nobody wrote down, a test on preprod proves nothing about production.
If the cloud switch can be copied into a production `.env`, rule 10 is one paste away from broken.

## Decision

Add a `preprod` deployment environment that is production except for the LLM provider.

1. Two committed, non-secret profiles, `infra/env/production.env` and `infra/env/preprod.env`, are layered over the per-VM `.env`.
   The VM's `.env` names its profile with `DEPLOY_ENV`.
   The Makefile passes `--env-file .env --env-file infra/env/$DEPLOY_ENV.env` and adds `infra/compose.prod.yml`.
   Compose gives the later file precedence, so the profile wins over `.env` on every key it sets.
   Compose ranks the process environment above every env file, so the Makefile refuses to run when a key the profile sets is also exported in the shell or given on the command line.
   `.env` decides `DEPLOY_ENV`: a shell or command-line value that disagrees with it is refused, and a `.env` naming a real-data `ENVIRONMENT` without a `DEPLOY_ENV` is refused too.
   `scripts/deploy.sh` takes its compose command from the Makefile, so a deploy and a manual `make` target run the same stack.
   Running `docker compose` by hand bypasses these checks; on a VM, use the `make` targets.
2. The profiles set the same keys.
   `tests/unit/test_deploy_env_profiles.py` fails if their values differ on any key outside an explicit allowlist: `ENVIRONMENT`, the `LLM_CLOUD_*` keys, `MOBILIZATION_CONFIRM_ENABLED`, `ANVESHAK_DOMAIN` and `API_ALLOWED_ORIGINS`.
   Making preprod less like production means editing that allowlist, in review, alongside this ADR.
3. `preprod.env` enables the cloud provider and sets `LLM_CLOUD_ALLOWED_ENVIRONMENTS=["preprod"]`.
   `production.env` keeps the flag off and leaves `production` off the allowlist, so a flag forced on in a production `.env` is overridden by the profile, and a flag forced on in the profile is refused by the guard.
4. `LLM_CLOUD_API_KEY` lives in the VM's `.env` only.
   The profiles hold no key, password, secret or token, and a test enforces it.
5. A worker whose configuration the guard refuses stops at startup, rather than failing every LLM job one at a time.
   That includes an unparseable `LLM_CLOUD_EXTRA_HEADERS` or `LLM_CLOUD_EXTRA_BODY`, a `LLM_CLOUD_API_KEY` present in an environment off the allowlist even with the flag off, and `MOBILIZATION_CONFIRM_ENABLED=true` on a cloud provider.
6. The environment is visible.
   `/health` and `/api/v1/deployment` report `environment` and `llm_provider`, and the workbench shows a banner on every page, the login page included, whenever the environment is not production.
7. Log format is its own setting, `LOG_FORMAT`, defaulting to `json`, so preprod logs to Loki exactly as production does.
8. Demonstration accounts are seeded only in `development`, `test`, `local` and `replay`, an allowlist, so a preprod VM holding real data does not acquire them.
   The first account on a VM is a super-admin created by `make create-superadmin`.
   It runs in the api container, prompts on the terminal so the password is in no argv, env var or file, and refuses an existing username.
   Organisations and their users are then created through the API.
9. Hardware is not part of the environment.
   Whether a VM has a GPU is a fact about that VM, so it is the per-VM `.env` key `ANVESHAK_GPU`, never a profile key.
   A production VM may run on CPU, and a preprod VM may have a GPU, without either profile changing.
   `infra/compose.prod.yml` reserves no device.
   The nvidia reservations for `ollama` and `analyse-vision-worker` live in `infra/compose.gpu.yml`, which holds nothing else, and the Makefile adds it when `ANVESHAK_GPU=true`.
   On a VM the key has no default: an empty or unrecognised value is refused, so a GPU VM never drops to CPU because the key was forgotten.
   `make gpu-check` refuses `ANVESHAK_GPU=true` when the Docker daemon has no nvidia runtime, and reports `false` as running on CPU.
   `make up-prod` and `scripts/deploy.sh` run it before anything else, so the failure comes before the backup and the migration.
   `tests/unit/test_gpu_overlay.py` pins the split.

## Conditions

Preprod may use a cloud model only while all of these hold.
The first two are procedural: no code checks them, so they are the operator's responsibility.
The last two are enforced at worker startup.

- No client organisation and no client data is on the preprod VM.
  Preprod holds openly collected content only.
- The provider account has zero data retention and does not train on inputs.
- `MOBILIZATION_CONFIRM_ENABLED=false`.
  A precision measured against a cloud model says nothing about the local model production would run (ADR 0009).
- Every cloud call is logged with a SHA-256 payload hash, as ADR 0002 requires.

## Consequences

The preprod VM is never promoted to production.
Its database holds content that went through a cloud model, so a production deployment starts on a fresh VM with `DEPLOY_ENV=production`.

Until a client production VM exists, the one VM runs preprod and serves `anveshak.grosint.in`.
That VM has no GPU and runs with `ANVESHAK_GPU=false`. Ollama runs on CPU and idles, since every LLM call goes to the cloud model, and stays only because the api and the workers wait on its healthcheck.
The domain is a profile key, so moving preprod to `preprod.anveshak.grosint.in` later is configuration alone.

Report and label quality on preprod reflects the cloud model, not the local one.
A judgement about whether the local model is good enough is still made on a development machine against a labelled set, as ADR 0002 describes.

Rule 10 is unchanged for production: intel data never leaves the deployment boundary there.
The exception is narrow and named.
The profile difference, the key placement and the startup refusals are pinned by tests.
The data conditions, no client organisation and a zero-retention provider account, are procedural until code enforces them.

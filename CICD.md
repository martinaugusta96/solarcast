# SolarCast SG: continuous deployment pipeline (GitHub Actions -> Cloud Run Jobs)

This folder is the repository root. The pipeline adds files only; the application code,
the Dockerfile and the running Google Cloud set-up are unchanged.

```
developer -> feature branch -> pull request -> CI (lint, tests, container build, tests in image, Trivy)
          -> review + merge to protected main -> CD: CI again -> build + push image :<sha>
          -> smoke job runs one real forecast into gs://BUCKET/ci-smoke/<sha>/ -> 24 rows?
          -> approval in Environment "production" -> 3 Cloud Run jobs updated (image only)
          -> automatic rollback if an update fails; manual Rollback workflow by SHA
```

| File | Purpose |
|------|---------|
| `.github/workflows/ci.yml` | CI on every pull request and feature-branch push; also called by CD |
| `.github/workflows/cd.yml` | CD on merge to main: build, push, smoke test, approval, deploy, auto-rollback |
| `.github/workflows/rollback.yml` | Manual rollback to any of the last 10 images by commit SHA |
| `deploy/setup_github_cicd.sh` | One-time GCP set-up: deployer service account, Workload Identity Federation, image cleanup policy, smoke-folder lifecycle |
| `ruff.toml`, `requirements-dev.txt` | Lint rules and CI tools |

## What stays untouched

The three Cloud Scheduler triggers, the `solarcast-runner` service account, the bucket layout
and each job's arguments, memory, timeout and environment variables. CD runs
`gcloud run jobs update <job> --image=<new>` only, so a scheduled run that is already
executing finishes on the old image and the next one starts on the new image. The smoke
test uses a separate job (`smoke-solarcast-forecast`) and a separate folder (`ci-smoke/`),
and its name does not match the `^solarcast-` alert filter, so it cannot overwrite the
published forecast or e-mail the admin.

## One-time set-up (about 15 minutes)

1. Create an empty GitHub repository, e.g. `solarcast`. **Public is recommended**: on the free
   plan, GitHub Actions minutes are free for public repositories, and branch protection and
   Environment required reviewers (the approval gate) are available. In a private repository
   on the free plan these two features are not available (branch protection needs GitHub Pro or
   Team; required reviewers need GitHub Enterprise). No secret is stored in the repository
   (Workload Identity Federation needs none), but check first that the sample ground-sensor file
   `tests/data/realtime-ghi-QC-2026-06-05.csv` may be published.
2. Push this folder:
   ```bash
   cd app
   git init -b main && git add . && git commit -m "SolarCast SG with CI/CD pipeline"
   git remote add origin https://github.com/<you>/solarcast.git && git push -u origin main
   ```
   The first push to main starts CD; it fails at "Build and push" until steps 3 and 4 are
   done. That is expected and touches nothing in Google Cloud.
3. In Cloud Shell:
   ```bash
   PROJECT_ID=<project-id> BUCKET=<bucket> GITHUB_REPO=<you>/solarcast \
     ./deploy/setup_github_cicd.sh
   ```
   It prints seven values. The image cleanup policy is applied in dry-run mode first; after
   a week, check what it would delete, then re-run with `DRY_RUN_CLEANUP=false`.
4. GitHub -> Settings -> Secrets and variables -> Actions -> **Variables**: add the seven values.
5. GitHub -> Settings -> **Environments** -> New environment `production` -> Required reviewers:
   yourself. (Optional: Deployment branches = `main` only.)
6. GitHub -> Settings -> **Branches** (or Rules -> Rulesets) -> protect `main`: require a pull
   request, require status checks `Lint (ruff + bash -n)`, `Unit tests (pytest)` and
   `Container build, test and scan`, block force pushes.
7. Actions -> CD -> **Run workflow** on main. Approve the `production` deployment when asked.

## Demo for the report (and the screenshots it needs)

**A. A change that passes (Figures 9 to 14)**
```bash
git switch -c demo/version-bump
sed -i 's/__version__ = "0.1.0"/__version__ = "0.1.1"/' solarcast/__init__.py
git commit -am "Bump version to 0.1.1" && git push -u origin demo/version-bump
```
Open a pull request to main and capture:
- Fig. 9: the pull request page with the three CI checks green.
- Fig. 10: the CI run graph (Actions -> CI -> the run), lint -> test -> container.
- Fig. 11: the Trivy step log in the container job.
Merge the pull request, then capture:
- Fig. 12: the CD run graph waiting at "Deploy to production jobs" (Review deployments button).
- Fig. 13: the CD run after approval, all stages green, with the job summary (rollback point and deployed image).
- Fig. 14: Artifact Registry -> solarcast repository showing the image tagged with the commit SHA,
  and Cloud Run -> Jobs -> solarcast-forecast showing that image. Also run
  `gcloud run jobs execute solarcast-forecast --region=us-central1 --wait` (or wait for the next
  3-hourly run) and capture the execution succeeding on the new image.

**B. A change that fails (Figure 15)**
```bash
git switch main && git pull && git switch -c demo/broken-test
sed -i '0,/assert /s//assert False and /' tests/test_storage.py
git commit -am "Demo: deliberately failing test" && git push -u origin demo/broken-test
```
Open a pull request and capture Fig. 15: the red "Unit tests (pytest)" check and the disabled
merge button. Close the pull request and delete the branch afterwards.

**C. Rollback (Figure 16)**
Actions -> Rollback -> Run workflow -> paste the SHA of the previous green build -> approve.
Capture Fig. 16: the finished run and the summary line "Rolled back to ...".

## Local checks (same as CI)

```bash
pip install -r requirements-dev.txt
ruff check . && for f in deploy/*.sh; do bash -n "$f"; done
python -m pytest -q tests
docker build -t solarcast:local . && docker run --rm solarcast:local --help
```

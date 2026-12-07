# TryJoy Public CI

Public GitHub Actions verification repository for organization projects using disposable GitHub-hosted Ubuntu runners, 5-minute pre-signed snapshot URLs, silent private output, and zero artifact or cache persistence.

## Security Guarantees

- **Zero long-lived source-read tokens**: `snapshots/dispatch.py` resolves a full 40-character commit SHA locally and requests a ~5-minute pre-signed `codeload.github.com` tarball redirect URL from the maintainer's local GitHub session.
- **Strict snapshot verification & `.git` removal**: Workflows run only on `workflow_dispatch` against `refs/heads/main`, reject `runner.debug`, enforce `umask 077`, verify the download host, repository path, commit prefix, and archive entries (`filter="data"`), and strip `.git`.
- **Silent logs & deterministic cleanup**: Private build, test, and lint stdout/stderr are suppressed (`>/dev/null 2>&1`), reporting only fixed stage statuses, with `if: always()` workspace cleanup and zero `upload-artifact` or `actions/cache` usage.

## Workflows

- [`.github/workflows/verify-activity-landing-pages.yml`](.github/workflows/verify-activity-landing-pages.yml): Runs formatting (`format:check`), Node & Python unit tests, activity builds, and Playwright Chromium/WebKit `validate-skins` UI verification (`profile=all|validate-skins|quick|format|test|build`).
- [`.github/workflows/verify-admin.yml`](.github/workflows/verify-admin.yml): Runs `pnpm` lint (`eslint`, `prettier`, `stylelint`), `vue-tsc` typechecking, and optional production bundle verification (`profile=lint|typecheck|full`).
- [`.github/workflows/controlled-ci.yml`](.github/workflows/controlled-ci.yml): Controlled offline container verification under the `approved-source` Protected Environment.

## Local One-Click Dispatch

```bash
# Activity Landing Pages: full validation (format + tests + build + validate-skins)
python3 snapshots/dispatch.py --target activity-landing-pages --profile all --ref main

# Activity Landing Pages: validate-skins only
python3 snapshots/dispatch.py --target activity-landing-pages --profile validate-skins --ref main

# Activity Landing Pages: fast format + test + build without Playwright browsers
python3 snapshots/dispatch.py --target activity-landing-pages --profile quick --ref main

# Admin frontend: lint + typecheck
python3 snapshots/dispatch.py --target admin --profile lint --ref main
```

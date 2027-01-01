# Maintaining the Django sample

The inventory baseline is upstream `main` at `3a3a5bcd587c3eba12ba624b860627f7a5528442`.
There is one Django project, one requirements file, no lockfile and no .NET
IdWeb project. `manage.py` is the entry point; tox's default command starts a
development server and is not a terminating CI check.

| Sample / scenario | Dependency and feed | Runtime / OS | Check | Expected behavior | Resource / coverage |
|---|---|---|---|---|---|
| Django bootstrap | `ms_identity_python[django]`, [official GitHub source](https://github.com/Azure-Samples/ms-identity-python) | Python 3.8+ / Linux | `python manage.py check`, migrations | App loads; disposable session DB initializes | No Azure resources / build |
| Same app: anonymous, signed in, callback, API and logout | Same | Same | Django client tests in `tests/test_views.py` | Real routes and templates, controlled identity and HTTP responses | Local test sessions / mock |
| Workforce Entra sign-in and delegated API | Same | Linux lab runner | [Protected lab procedure](lab.md) | Browser completes registered callback, application displays the lab user's Graph `/me` result | Isolated web registration and user / protected live only |
| External ID, External ID custom domain, B2C (sign-in/out and API) | Same | Same app | Shared build and view tests only | Provider and policy behavior **not** demonstrated by mocks | Deferred: require separate customer tenants, custom domain or B2C flows and consent |

The helper is the only direct MSAL-family dependency. MSAL Python is installed
through it, so generated PRs report the resolved MSAL version but do not pin it.
`python-dotenv`, `requests` and Django are not identity libraries. Do not switch
the helper to a similarly named PyPI package.

## How the updater works

**Maintenance update** runs every Tuesday and on manual dispatch, only on `main`:

| Job | What it does | Access |
|---|---|---|
| discover | Verifies the helper's published channel, release commit, metadata, ancestry and Python floor. Stops if current or if an open PR overlaps. Compares production advisories with the base. | Read only |
| propose | An AI planner proposes the update from the verified releases. Anything other than a verified release is rejected. | Read, Copilot |
| infer, repair | Test the candidate on the oldest and newest Python. An AI planner then reads the results and the helper's API diff, and a separate AI implementer writes any needed edits. `repair` is the single retry after a failure. | Tests have no AI access; agents never run the candidate |
| validate | Replays the exact candidate, then tests and audits it on Python 3.8 through 3.15. | Read only |
| publish | Replays the same files, rechecks the base, release and open PRs, and opens one PR. | Publisher App |

AI edits are limited to existing `mysite/*.py` files and HTML templates.
Dependency-only updates are tested first and stay that way if nothing breaks.
Tests, workflows and tools cannot be edited by the updater. It never approves or
merges. A failed check or missing evidence stops publication.

If the newest release adds an advisory, the updater tries one earlier verified
release that is still newer than the current pin. The helper has no PyPI
advisory feed, so it is the only package the audit may skip.

To reproduce the offline checks in a fresh environment:

```sh
python -m pip install -r requirements.txt
python -m pip check
DJANGO_SETTINGS_MODULE=tests.settings python manage.py check
bash ci/test-offline.sh /tmp/django-test-reports
```

## Repository setup

1. Allow Copilot requests from GitHub Actions. The agents use the job token with
   `copilot-requests: write`; no personal token is needed.
2. Create the `maintenance-publisher` environment and restrict it to `main`.
   Add required reviewers if publication should wait for approval.
3. In that environment only, add the variable `MAINTENANCE_APP_CLIENT_ID` and the
   secret `MAINTENANCE_APP_PRIVATE_KEY`.
4. Install the publisher App on this repository with Contents and Pull requests
   write and Metadata read. Upstream expects `id4s-sample-maintenance-automation`.
   A fork must use a different App and name it in `FORK_MAINTENANCE_APP_SLUG`.

The publisher token covers this repository only, and the App's identity is checked
before any write. There is no fallback to a personal token or to `GITHUB_TOKEN`.
PRs opened by the App trigger normal CI. Scheduled workflows are off in a new fork
until enabled on its Actions page; manual dispatch works once Actions is enabled.

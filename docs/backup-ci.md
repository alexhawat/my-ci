# Use my-ci as a backup for GitHub Actions

An independently running my-ci worker can pick up a pull request even when GitHub never creates a workflow run. The worker polls GitHub directly. The dashboard can be closed.

## Configure a repository

1. Start the dashboard and worker on a Docker host using the [setup guide](setup.md). The worker login needs access to pull requests, repository contents and Actions run history, plus its usual reporting permissions. A fine-grained token needs **Actions → Read** for private repositories.
2. Open **Repositories → Configure → Backup CI**. Under **Workflows & limits**, confirm the hosted workflow filename, such as `ci.yml` for `.github/workflows/ci.yml`. Choose a grace period from 1 to 1440 minutes. The default is 10.
3. Choose the workflows to execute on the backup worker. For my-ci, add [ci/backup.yml](../ci/backup.yml) through **Add a workflow from any YAML file**, select it, and save. This example checks Python linting, formatting, types, the Python suite and the Node unit tests. Hosted CI also runs browser, workflow, security and SDK checks. Select a locally compatible version of your full CI workflow when you need that coverage. Repository files are read from the PR base, so the file must exist on each target branch. For older branches, the same dialog accepts an uploaded or pasted local copy.
4. Open **Pull requests** and check **Scheduling** in the PR details. A missing hosted run first shows the grace period. After it expires, the worker queues the configured local pipeline at its next poll. Open the local run for its result, logs and artifacts.

The repository API accepts `backup_workflow` (for example `"ci.yml"`) and `backup_delay_minutes` alongside the existing `enabled` and `workflows` settings. In the dashboard, switch to **Run local checks** for immediate scheduling or **Watch** for monitoring only. Existing enabled repositories with a saved hosted workflow appear in **Backup CI** mode automatically.

## When a backup runs

The worker looks for a `pull_request` run of the selected hosted workflow on the PR head and target base revision. Unrelated workflows, push runs and my-ci's own reports do not count. A missing run, a run that stays queued, or a transport or server error from the Actions runs endpoint starts the grace period. A running or completed hosted run resets it. A hosted failure stays visible. Approval waits, ambiguous PR associations, permission errors, unknown workflow filenames and rate-limit errors hold automatic execution for inspection.

The timer survives worker restarts. A new head or base revision starts a fresh observation. The usual pause, draft, fork, bot approval and retry rules still apply. If GitHub starts the hosted workflow after my-ci has queued work, both providers can finish. Results appear separately. GitHub must still serve PR metadata and source, and the worker needs access to the actions, packages and images its workflow uses.

GitHub receives the backup result under the existing **my-ci** status or Check Run. Branch rules requiring a hosted context such as **CI gate** still require that context. Requiring **my-ci** on every PR also requires a local result when hosted CI succeeds, so use always-on local checks for that policy.

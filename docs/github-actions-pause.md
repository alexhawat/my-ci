# Pause GitHub Actions for a pull request

PR pause always controls local my-ci work. A repository owner can opt in to controlling the repository's independent GitHub Actions workflows as well.

1. Create a repository label named `my-ci:paused` in GitHub. Reserve it for this control.
2. Add the job guard below to each hosted PR workflow you want to pause. Preserve existing trigger filters and combine the guard with existing job conditions using `&&`.
3. In my-ci, open **Repositories → Configure** and enable **Include GitHub Actions when pausing a PR** after the workflow changes are available. The GitHub login used by my-ci needs permission to label pull requests and cancel Actions runs. With a fine-grained token, grant **Pull requests: Read and write** and **Actions: Read and write** on the repository. [GitHub labels API](https://docs.github.com/en/rest/issues/labels) · [GitHub Actions workflow runs API](https://docs.github.com/en/rest/actions/workflow-runs)

This `pull_request` example checks the current label through GitHub's REST API before starting CI or review jobs. The check uses a read-only token and runs without checking out the PR. Add `pause_check` to every downstream job's existing `needs` list and combine its output check with any existing `if` condition. The `unlabeled` trigger lets removing the reserved label start fresh work for the current PR.

```yaml
name: Hosted PR checks

on:
  pull_request:
    types: [opened, synchronize, reopened, labeled, unlabeled]

concurrency:
  # Use a different fixed prefix for each workflow in this repository.
  # Other label events get their own group and cannot interrupt PR work.
  group: >-
    ${{ ((github.event.action != 'labeled' && github.event.action != 'unlabeled') ||
         github.event.label.name == 'my-ci:paused') &&
        format('hosted-pr-checks-{0}', github.event.pull_request.number) ||
        format('hosted-pr-checks-event-{0}', github.run_id) }}
  cancel-in-progress: true

jobs:
  pause_check:
    if: >-
      ${{ (github.event.action != 'labeled' && github.event.action != 'unlabeled') ||
          github.event.label.name == 'my-ci:paused' }}
    runs-on: ubuntu-latest
    permissions:
      pull-requests: read
    outputs:
      allowed: ${{ steps.label.outputs.allowed }}
    steps:
      - id: label
        shell: bash
        env:
          GH_TOKEN: ${{ github.token }}
          PR_NUMBER: ${{ github.event.pull_request.number }}
        run: |
          set -euo pipefail
          [[ "$PR_NUMBER" =~ ^[1-9][0-9]*$ ]]
          allowed=$(gh api "repos/$GITHUB_REPOSITORY/issues/$PR_NUMBER/labels?per_page=100" \
            --paginate --slurp | jq -r 'all(.[][]; .name != "my-ci:paused")')
          [[ "$allowed" == true || "$allowed" == false ]]
          printf 'allowed=%s\n' "$allowed" >> "$GITHUB_OUTPUT"

  test:
    needs: [pause_check]
    if: ${{ needs.pause_check.outputs.allowed == 'true' }}
    runs-on: ubuntu-latest
    steps:
      # Replace this example with your existing test steps and permissions.
      - run: echo "Run tests"
```

This concurrency group opts the workflow into keeping one active run per PR. Applying the reserved label can then cancel an older run in the same workflow, even when the REST API omits its PR association. The check fails closed if it cannot read the labels. GitHub may still register the workflow and its skipped jobs. [GitHub workflow concurrency](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#concurrency) · [GitHub CLI API pagination](https://cli.github.com/manual/gh_api)

An existing workflow that uses `pull_request_target` can use the same event types and guard. Keep its trusted checkout and permission boundaries. [GitHub workflow events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request_target) · [GitHub guidance for pull_request_target](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target)

## What happens on pause and resume

- **Pause** applies the label to the PR and asks GitHub to cancel active `pull_request` or `pull_request_target` runs that GitHub explicitly associates with that PR alone. A cancellation request is asynchronous. Check the run on GitHub for the final result.
- GitHub can omit or return ambiguous PR associations, including for fork workflows. Use the Actions tab to inspect and manually cancel any run that is still active after the label is applied. The API control leaves push, scheduled and manually dispatched runs alone even when a branch or commit matches a paused PR.
- The live check covers fresh runs and full reruns that execute the guard. An isolated job rerun may reuse earlier upstream outputs, and workflow revisions without the guard can still run. To cover isolated retries, repeat the live label check before work starts in every independently rerunnable job, or wait until the PR is resumed before using isolated retries.
- **Resume** removes the label. Workflows configured for the `unlabeled` event can start a fresh run. GitHub's trigger rules still apply, including fork approvals and restrictions on workflow-generated events. To start a fresh workflow when that trigger is unavailable, use a new PR update or a repository-supported manual trigger after resuming. [GitHub workflow triggering rules](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)
- If GitHub rejects or cannot confirm part of an operation, the local change still applies. Retry the hosted operation after fixing the GitHub issue. To retire the integration, resume any paused PRs and confirm the GitHub labels are removed before removing the guards or repository label.

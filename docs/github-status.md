# GitHub incident reporting

The execution worker reads the public [GitHub Status unresolved incidents feed](https://www.githubstatus.com/api/v2/incidents/unresolved.json) at startup and every five minutes. The request uses no GitHub credentials and sends no repository or PR identifiers. Allow HTTPS access to `www.githubstatus.com` from the worker host.

An active incident appears above the dashboard views with its affected components, incident phase and a link to GitHub's updates. Incidents in monitoring remain visible until GitHub resolves them. A successful empty response clears the banner. If a refresh fails, the dashboard labels the last successful snapshot as stale. A worker that stops updating for ten minutes also leaves a stale snapshot.

Under **Repositories**, a sync error can be flagged alongside an incident affecting API Requests, Pull Requests or Git Operations. Under **Pull requests**, the GitHub checks column and PR details show possible impact when the repo or check refresh fails during a matching incident, or when an Actions incident coincides with a queued hosted check, a hosted failure completed during the incident, or no external checks reported on the current revision. A check can be absent by design or queued during normal operation. GitHub Status publishes service-wide information and the dashboard labels these correlations as possible impact. Stale incident reports do not generate new correlations.

Reporting is informational. Scheduling, check conclusions, merge decisions and branch protection continue to use their existing inputs.

import json
import time

import httpx
import pytest

from localci import github_status
from localci.store import Store

INCIDENT = {
    "id": "test123",
    "name": "Delayed workflows",
    "impact": "major",
    "status": "monitoring",
    "created_at": "2026-12-07T10:00:00Z",
    "updated_at": "2026-12-07T11:00:00Z",
    "components": [{"name": "Actions"}],
}


async def test_feed_outage_preserves_snapshot_and_empty_refresh_clears_it(tmp_path):
    store = Store(tmp_path / "db")
    responses = iter(
        [
            httpx.Response(200, json={"incidents": [INCIDENT]}),
            httpx.Response(503),
            httpx.Response(200, json={"incidents": []}),
        ]
    )

    def feed(request):
        assert str(request.url) == github_status.FEED
        assert "authorization" not in request.headers
        return next(responses)

    assert github_status.snapshot(store)["stale"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(feed)) as client:
        await github_status.refresh(store, client)
        first = github_status.snapshot(store)
        assert not first["stale"] and first["incidents"][0]["components"] == ["Actions"]
        await github_status.refresh(store, client)
        stale = github_status.snapshot(store)
        assert (
            stale["stale"]
            and stale["checked"] == first["checked"]
            and stale["incidents"] == first["incidents"]
        )
        await github_status.refresh(store, client)
        clear = github_status.snapshot(store)
        assert not clear["stale"] and not clear["incidents"]
    clear["checked"] = time.time() - 601
    store.execute("UPDATE settings SET value=? WHERE key='github_status'", (json.dumps(clear),))
    assert github_status.snapshot(store)["stale"]


@pytest.mark.parametrize(
    ("changes", "matches"),
    [
        ({}, True),
        ({"current": False}, False),
        ({"base_current": False}, False),
        ({"checks": [{"state": "success"}]}, False),
        ({"checks": [{"state": "queued"}], "actions_queued": True}, True),
        ({"checks": [{"state": "failure"}], "last_actions_failure": "2026-12-07T09:00:00Z"}, False),
        ({"checks": [{"state": "failure"}], "last_actions_failure": "2026-12-07T10:30:00Z"}, True),
        ({"head_checks": "unverified"}, False),
    ],
)
def test_incident_correlation_is_scoped_to_component_and_current_head(changes, matches):
    status = {"stale": False, "incidents": github_status.incidents({"incidents": [INCIDENT]})}
    checks = {
        "current": True,
        "base_current": True,
        "head_checks": "no_pass",
        "actions_queued": False,
        "last_actions_failure": None,
        "checks": [],
        "truncated": False,
        **changes,
    }
    assert bool(github_status.pr_impact(status, checks, False)) == matches
    assert not github_status.pr_impact({**status, "stale": True}, checks, True)
    assert not github_status.pr_impact(status, None, True)
    status["incidents"][0]["components"] = ["API Requests"]
    assert github_status.pr_impact(status, None, True)

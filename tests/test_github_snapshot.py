import time

from localci.github_snapshot import compact_github_checks, decision_waiting_since, github_unix
from localci.store import Store

HEAD = "a" * 40
OTHER = "b" * 40


def test_github_unix_parses_zulu_timestamps():
    assert github_unix("2024-01-15T12:00:00Z") == 1705320000.0


def test_compact_github_checks_builds_waiting_since():
    data = {
        "prs": {
            7: {
                "headRefOid": HEAD,
                "reviewDecision": "CHANGES_REQUESTED",
                "isDraft": False,
                "updatedAt": "2024-01-15T10:00:00Z",
                "latestReviews": {
                    "nodes": [
                        {
                            "state": "CHANGES_REQUESTED",
                            "submittedAt": "2024-01-15T09:00:00Z",
                            "commit": {"oid": OTHER},
                        }
                    ]
                },
            }
        }
    }
    prs = compact_github_checks(data)
    row = prs[7]
    assert row["head"] == HEAD
    assert row["review_decision"] == "CHANGES_REQUESTED"
    assert row["waiting_since"] == github_unix("2024-01-15T09:00:00Z")


def test_decision_waiting_since_review_required_uses_updated_at():
    node = {"updatedAt": "2024-01-15T11:00:00Z"}
    assert decision_waiting_since(node, head=HEAD, review_decision="REVIEW_REQUIRED") == github_unix(
        "2024-01-15T11:00:00Z"
    )


def test_store_github_checks_snapshot_round_trip(tmp_path):
    store = Store(tmp_path / "db")
    store.save_github_checks_snapshot("o/r", {1: {"head": HEAD, "review_decision": "REVIEW_REQUIRED"}})
    snapshots = store.github_checks_snapshots()
    assert "o/r" in snapshots
    prs = snapshots["o/r"]["prs"]
    assert prs["1"]["head"] == HEAD
    store.prune_github_checks_snapshot("o/r", {1})
    assert store.github_checks_snapshots()["o/r"]["prs"]["1"]["head"] == HEAD
    store.prune_github_checks_snapshot("o/r", set())
    assert "o/r" not in store.github_checks_snapshots()
    store.close()


async def test_cache_github_checks_keeps_snapshot_on_graphql_failure(tmp_path):
    from unittest.mock import AsyncMock

    from localci.controller import Controller

    controller = Controller(tmp_path)
    controller.store.save_github_checks_snapshot(
        "o/r", {2: {"head": HEAD, "review_decision": "REVIEW_REQUIRED", "waiting_since": time.time()}}
    )
    controller.github.pull_request_checks = AsyncMock(side_effect=RuntimeError("rate limit"))
    await controller.cache_github_checks("o/r")
    assert controller.store.github_checks_snapshots()["o/r"]["prs"]["2"]["head"] == HEAD
    controller.store.close()

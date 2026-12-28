import json
import re
import time

import pytest

from localci import github
from localci.decisions import list_ranked_decisions
from localci.github_snapshot import (
    GITHUB_CHECKS_REFRESH_SECONDS,
    GITHUB_CHECKS_SNAPSHOT_MAX_AGE_SECONDS,
    compact_github_checks,
    decision_waiting_since,
    github_unix,
)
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


def test_snapshot_max_age_exceeds_refresh_interval():
    assert GITHUB_CHECKS_SNAPSHOT_MAX_AGE_SECONDS > GITHUB_CHECKS_REFRESH_SECONDS * 2


def test_list_ranked_decisions_keeps_snapshot_between_refresh_and_max_age(tmp_path):
    repo_name = "o/r"
    store = Store(tmp_path / "db")
    store.discover(
        [
            {
                "full_name": repo_name,
                "private": False,
                "html_url": f"https://github.com/{repo_name}",
                "default_branch": "main",
            }
        ]
    )
    store.execute("UPDATE repos SET enabled=1, config=?", (json.dumps({}),))
    store.replace_prs(
        repo_name,
        [
            {
                "number": 1,
                "title": "Mine",
                "state": "open",
                "draft": False,
                "head": {"sha": HEAD, "ref": "feature", "repo": {"full_name": repo_name}},
                "base": {"sha": OTHER, "repo": {"full_name": repo_name}},
                "user": {"login": "alice"},
            }
        ],
    )
    now = 1_000_000.0
    saved = now - (GITHUB_CHECKS_REFRESH_SECONDS + 60)
    store.execute(
        "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (
            f"github_checks:{repo_name}",
            json.dumps(
                {
                    "saved": saved,
                    "prs": {
                        "1": {
                            "head": HEAD,
                            "review_decision": "REVIEW_REQUIRED",
                            "waiting_since": saved - 3600,
                            "latest_reviews": [],
                        }
                    },
                }
            ),
        ),
    )
    store.execute(
        "INSERT INTO settings VALUES('worker_status',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (json.dumps({"login": "alice"}),),
    )
    items = list_ranked_decisions(store, now=now)
    assert any(row["kind"] == "approval_waiting" for row in items)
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


@pytest.mark.parametrize("name", sorted(name for name in vars(github) if name.endswith("_QUERY")))
def test_graphql_connections_set_a_page_size(name):
    # GitHub rejects the whole query when any connection has neither `first` nor `last`.
    connections = re.findall(
        r"(\w+)\s*(\([^)]*\))?\s*\{\s*(?:pageInfo|totalCount|nodes|edges)\b", getattr(github, name)
    )
    assert connections
    unbounded = [field for field, args in connections if not re.search(r"\b(?:first|last):", args)]
    assert unbounded == []

import pytest

from localci.runner import Runner


@pytest.fixture(autouse=True)
def no_real_docker_network_cleanup(monkeypatch):
    """Run finalization removes the per-run Docker network; unit tests must not shell out."""

    async def remove_network(self, name):
        return None

    monkeypatch.setattr(Runner, "remove_network", remove_network)


@pytest.fixture(autouse=True)
def default_changed_paths_for_execute_tests(monkeypatch, request):
    """CI path-skip loads the PR diff during execute(); most mocks only stub git show."""

    if request.module.__name__.endswith("test_ci_path_skip"):
        return

    async def changed_paths(self, checkout, base, head):
        return ["README.md"]

    monkeypatch.setattr(Runner, "changed_paths", changed_paths)

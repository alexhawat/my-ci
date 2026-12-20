"""Recognise a CI worker whose nested Docker stopped working because of Sysbox.

Sysbox emulates mount, umount2 and openat2 for a system container by answering seccomp
notifications in sysbox-fs. sysbox-fs up to 0.7.1 closes a container's listener on a
transient poll() error (nestybox/sysbox issue 1046, fixed in 0.7.2). The kernel then
answers those syscalls with ENOSYS for the rest of the container's life: the nested
dockerd stays up, but no job can start a container, build an image or copy a file.

Two independent findings are needed before a run is blamed on that. Job output alone
never is: a test may print the same text.

* ``FaultEvidence``: every failed step printed the error itself. One failed step
  without it is a real failure, and the workflow keeps its result.
* ``PROBE``: the nested dockerd, asked by my-ci after the failure, gives the same error.
"""

import re

from localci import ci_report

FAULT_MESSAGE = (
    "Infrastructure error, not a test failure: Docker inside the CI worker stopped working "
    "(mount: function not implemented, a Sysbox fault fixed in Sysbox 0.7.2)"
)

# Run with ``sh -c`` in the CI worker. The request must go through the nested dockerd:
# a process started by ``docker exec`` gets a seccomp listener of its own, so a mount
# tried directly from here works even when dockerd's listener is gone. ``docker cp``
# makes dockerd remount / in a new mount namespace. The image is built from nothing, so
# the probe needs no network and no image that a job could have changed.
PROBE = (
    'exec 2>&1; cid=; cd "$(mktemp -d)" && tar -cf - . | docker import - localci-probe:1 >/dev/null '
    "&& cid=$(docker create localci-probe:1 /probe) "
    '&& docker cp "$cid:/" - >/dev/null; code=$?; '
    '[ -z "$cid" ] || docker rm -f "$cid" >/dev/null; exit $code'
)

_STEP_FAILED = re.compile(r"\s*❌  Failure - ")


def has_fault(text: str) -> bool:
    """Whether one line reports ENOSYS for a syscall that Sysbox emulates."""
    before, found, _ = text.lower().rpartition("function not implemented")
    return bool(found) and ("mount" in before or "openat2" in before)


class _Job:
    def __init__(self):
        self.fault = False  # The current step printed the error.
        self.failed = False  # The current step failed.
        self.ignored = False  # ... under continue-on-error, so it did not fail the job.
        self.failures = 0  # Steps that failed the job.

    def end_step(self) -> bool | None:
        """Close the current step: None unless it failed, else whether it shows the fault."""
        result = self.fault if self.failed and not self.ignored else None
        self.failures += result is not None
        self.fault = self.failed = self.ignored = False
        return result


class FaultEvidence:
    """Follows act's live output for one workflow. Fed before any log limit applies."""

    def __init__(self):
        self._jobs: dict[str, _Job] = {}
        self._explained = False
        self._unexplained = False

    def feed(self, job: str, text: str) -> None:
        """One line of a job: ``text`` follows the ``[job] `` prefix, as in ``job_result``."""
        state = self._jobs.setdefault(job, _Job())
        if text.startswith("⭐ Run "):
            self._settle(state.end_step())
        elif _STEP_FAILED.match(text):
            state.failed = True
        elif text.startswith("Failed but continue next step"):
            state.ignored = True
        elif has_fault(text):
            # A name cut at "]" may stand for several jobs; do not guess which one spoke.
            state.fault = state.fault or "[" not in job
        elif result := ci_report.job_result(job, text):
            # A job can fail outside its steps (an invalid expression, its container).
            if result == "failure" and not state.failures and not state.failed:
                state.failed, state.ignored = True, False
            self._settle(state.end_step())

    def _settle(self, explained: bool | None) -> None:
        self._explained = self._explained or explained is True
        self._unexplained = self._unexplained or explained is False

    def verdict(self) -> bool | None:
        """True if every failed step printed the error, False if any did not, None if none failed."""
        for state in self._jobs.values():  # A timeout or crash leaves steps open.
            self._settle(state.end_step())
        return False if self._unexplained else True if self._explained else None

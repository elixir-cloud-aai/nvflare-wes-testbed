"""Check how an `NVFLARE` run ends when the states of its tasks lag behind its job (#82).

Once the FLARE job has ended, the WES waits up to `WES_FINAL_STATE_TIMEOUT`
seconds for all TES tasks to be final, and the run is `COMPLETE` only if the job
completed with a global model and all tasks are `COMPLETE`. A gateway such as
proTES may still show a task as `QUEUED` after it has ended at its TES. A fake
TES answers in process, in place of `tes_request`, with task states that lag
behind the job by a set time, and the FLARE API is stubbed, so no FL server
starts and no network is needed. Checks that the wait is configurable, that a
lag within it ends the run `COMPLETE`, that one beyond it still ends the run
`EXECUTOR_ERROR` (the strict rule), and that every failed run has a WARNING line
that says why: the job's status, whether there's a model, and each task's site
and state, without a token.

A standalone script, run once per process: it changes globals of the WES.
"""

import json
import logging
import os
import pathlib
import sys
import tempfile
import time
from typing import Any
from unittest import mock

HERE = pathlib.Path(__file__).parent
sys.path.insert(0, str(HERE))

from fedavg_check import Records, Reply

SITES = ("site-1", "site-2")
DECOY = "decoy-csr-token"
REAL_SLEEP = time.sleep


class FakeTes:
    """The TES of all sites, whose tasks look `QUEUED` for `lag` seconds after the job ended, then `COMPLETE`."""

    def __init__(self, lag: float | None, state: Any = "COMPLETE") -> None:
        """Start with no tasks.

        Args:
            lag: Seconds the task states lag behind the job, or None for never final.
            state: The state each task ends in, once the lag is over, as the TES answers it (even if not a string).
        """
        self.lag = lag
        self.state = state
        self.job_ended: float | None = None
        self.tasks: list[dict[str, Any]] = []
        self.canceled: list[int] = []

    def request(self, method: str, site: str, url: str, **kwargs: Any) -> Reply:
        """Answer a request of the WES, as `tes_request` would.

        Args:
            method: The HTTP method.
            site: Name of the site.
            url: The URL.
            **kwargs: The rest, as for `tes_request`.

        Returns:
            The reply.
        """
        if method == "POST" and url.endswith("/tasks"):
            self.tasks.append(kwargs["json"])
            return Reply({"id": str(len(self.tasks) - 1)})
        number = int(url.rsplit("/", 1)[1].split(":")[0])
        if url.endswith(":cancel"):
            self.canceled.append(number)
            return Reply({})
        if number in self.canceled:
            state = "CANCELED"
        elif self.job_ended is None:
            state = "RUNNING"
        elif self.lag is not None and time.monotonic() >= self.job_ended + self.lag:
            state = self.state
        else:
            # What proTES showed for tasks that had ended at their TES (protes#543)
            state = "QUEUED"
        return Reply({"id": str(number), "state": state})


class FakeSession:
    """The FLARE admin API, whose job ends at once with a status, and a model or none."""

    def __init__(self, tes: FakeTes, status: str, model: bool, fail: bool = False, download: float = 0) -> None:
        """Make a session.

        Args:
            tes: The fake TES, told when the job has ended.
            status: The status the job ends with.
            model: Whether the job's result holds a global model.
            fail: Whether submitting the job fails.
            download: Seconds the download of the result takes.
        """
        self.tes = tes
        self.status = status
        self.model = model
        self.fail = fail
        self.download = download

    def submit_job(self, _path: str) -> str:
        """Submit the job.

        Args:
            _path: The job's directory.

        Returns:
            The job's identifier.

        Raises:
            RuntimeError: Submitting fails, if the session was made to.
        """
        if self.fail:
            raise RuntimeError("the FL server refused the job")
        return "job-1"

    def monitor_job_and_return_job_meta(self, *_args: Any) -> tuple[str, dict[str, str]]:
        """Wait for the job, which ends at once.

        Args:
            *_args: Those of the FLARE API.

        Returns:
            The outcome, and the job's metadata.
        """
        self.tes.job_ended = time.monotonic()
        return "FINISHED", {"status": self.status}

    def download_job_result(self, _job_id: str, destination: str) -> str:
        """Download the job's result.

        Args:
            _job_id: The job's identifier.
            destination: Where to.

        Returns:
            The directory of the result.
        """
        REAL_SLEEP(self.download)
        result = pathlib.Path(destination) / "job-1"
        result.mkdir(parents=True)
        if self.model:
            (result / "server.npy").write_bytes(b"model")
        return str(result)

    def shutdown(self, *_args: Any, **_kwargs: Any) -> None:
        """Shut the federation down."""

    def abort_job(self, *_args: Any) -> None:
        """Abort the job."""

    def close(self) -> None:
        """Close the session."""


def run(
    wes: Any,
    directory: str,
    lag: float | None,
    timeout: float,
    status: str = "FINISHED:COMPLETED",
    model: bool = True,
    fail: bool = False,
    state: Any = "COMPLETE",
    download: float = 0,
) -> tuple[str, dict[str, Any], FakeTes, list[logging.LogRecord], float]:
    """Carry out one `NVFLARE` run against the fake TES and FLARE API.

    Args:
        wes: The WES module.
        directory: The working directory, with the job.
        lag: Seconds the task states lag behind the job, or None for never final.
        timeout: `FINAL_STATE_TIMEOUT` of the run.
        status: The status the job ends with.
        model: Whether the job's result holds a global model.
        fail: Whether submitting the job fails.
        state: The state each task ends in, once the lag is over, as the TES answers it.
        download: Seconds the download of the job's result takes.

    Returns:
        The identifier of the run, the run, the fake TES, the WES's log
        records, and the seconds from the job's end to the run's.
    """
    tes = FakeTes(lag, state)
    run_id = f"run-{len(wes.RUNS)}"
    wes.RUNS[run_id] = {"state": "QUEUED", "tasks": [], "outputs": {}}
    flare_api = mock.MagicMock()
    flare_api.new_secure_session.return_value = FakeSession(tes, status, model, fail, download)
    modules = {name: mock.MagicMock() for name in ("nvflare", "nvflare.fuel", "nvflare.fuel.flare_api")}
    modules["nvflare.fuel.flare_api.flare_api"] = flare_api
    records = Records()
    wes.logger.addHandler(records)
    server = mock.MagicMock()
    try:
        with (
            mock.patch.dict(sys.modules, modules),
            mock.patch.object(wes, "tes_request", tes.request),
            mock.patch.object(wes.time, "sleep", lambda _: REAL_SLEEP(0.05)),
            mock.patch.object(wes, "FINAL_STATE_TIMEOUT", timeout),
            mock.patch.object(wes, "ensure_port_free"),
            mock.patch.object(wes, "init_ca", return_value="fingerprint"),
            mock.patch.object(wes, "provision_locally", return_value=pathlib.Path(directory) / "kit"),
            mock.patch.object(wes, "start_server", return_value=server),
            mock.patch.object(wes, "wait_for_port"),
            mock.patch.object(wes, "check_server_bound"),
            mock.patch.object(wes, "wait_for_clients"),
            mock.patch.object(wes, "issue_csr_token", return_value=(DECOY, f"http://hub.invalid/sites/{DECOY}/csr")),
            mock.patch.object(wes, "start_responder"),
        ):
            wes.execute(run_id, pathlib.Path(directory) / "job" / "logreg-fedavg", list(SITES), "x@testbed.invalid")
    finally:
        wes.logger.removeHandler(records)
    took = time.monotonic() - tes.job_ended if tes.job_ended is not None else 0.0
    return run_id, wes.RUNS[run_id], tes, records.records, took


def outcome_lines(run_id: str, records: list[logging.LogRecord]) -> list[logging.LogRecord]:
    """Pick the WARNING lines about a run's outcome.

    Args:
        run_id: Identifier of the run.
        records: The WES's log records.

    Returns:
        Those at WARNING or above that name the run and say how it ended.
    """
    return [
        record
        for record in records
        if record.levelno >= logging.WARNING and run_id in record.getMessage() and "ended" in record.getMessage()
    ]


def says(lines: list[logging.LogRecord], *parts: str) -> bool:
    """Tell whether one line says all of some things.

    Args:
        lines: The lines.
        *parts: What it must say.

    Returns:
        Whether one of the lines holds all parts.
    """
    return any(all(part in line.getMessage() for part in parts) for line in lines)


def main() -> None:
    """Run the scenarios, and check what came out."""
    with tempfile.TemporaryDirectory() as directory:
        os.environ["WES_WORKDIR"] = str(pathlib.Path(directory) / "work")
        os.environ["FL_PROBE_RESPONDER"] = "0"
        os.environ["WES_FINAL_STATE_TIMEOUT"] = "7.5"
        os.environ["WES_SITES"] = json.dumps(
            {site: {"tes": f"http://tes-{site}.invalid", "data": f"file:///data/{site}.csv"} for site in SITES}
        )
        (pathlib.Path(directory) / "job" / "logreg-fedavg").mkdir(parents=True)
        sys.path.insert(0, "/app")
        sys.path.insert(1, str(HERE.parent))
        from wes import app as wes

        configured = wes.FINAL_STATE_TIMEOUT
        # The states catch up within the wait: the run is COMPLETE, as soon as they have
        good_id, good, _, good_log, good_took = run(wes, directory, lag=1, timeout=30)
        # They catch up, but only after the wait: the strict rule fails the run
        late_id, late, late_tes, late_log, late_took = run(wes, directory, lag=3, timeout=0.5)
        # The same lag, with a longer wait, as for a slower gateway
        _, slow, _, _, _ = run(wes, directory, lag=3, timeout=10)
        # Never final
        stale_id, stale, _, stale_log, _ = run(wes, directory, lag=None, timeout=0.5)
        # A task that failed, although the job completed
        broken_id, broken, _, broken_log, _ = run(wes, directory, lag=0, timeout=5, state="EXECUTOR_ERROR")
        # The job completed, without a model
        bare_id, bare, _, bare_log, _ = run(wes, directory, lag=0, timeout=5, model=False)
        # The job didn't complete
        aborted_id, aborted, _, aborted_log, _ = run(
            wes, directory, lag=0, timeout=5, status="FINISHED:EXECUTION_EXCEPTION", model=False
        )
        # The job never ran
        refused_id, refused, _, refused_log, _ = run(wes, directory, lag=0, timeout=5, fail=True)
        # The job didn't finish: its error names the tasks, not their records
        unfinished_id, unfinished, _, unfinished_log, _ = run(wes, directory, lag=None, timeout=5, status="RUNNING")
        # The wait counts from the job's end: a slow download takes from it, rather than adding to it
        _, slow_download, _, _, slow_download_took = run(wes, directory, lag=2, timeout=1.2, download=1)
        # A TES that answers with a state that isn't a string: the run still ends, and cleans up
        _, listed, listed_tes, _, _ = run(wes, directory, lag=0, timeout=0.5, state=["RUNNING"])
        odd_states = wes.describe_tasks(
            [{"site": "site-1", "state": "X\nforged"}, {"site": "site-2", "state": ["RUNNING"]}]
        )
        odd_outcome = wes.describe_outcome({"tasks": [{"site": "site-1", "state": {}}], "outputs": None})

    late_lines = outcome_lines(late_id, late_log)
    stale_lines = outcome_lines(stale_id, stale_log)
    every_log = [*good_log, *late_log, *stale_log, *broken_log, *bare_log, *aborted_log, *refused_log, *unfinished_log]
    checks = {
        "WES_FINAL_STATE_TIMEOUT sets the wait": configured == 7.5,
        "a lag within the wait ends the run COMPLETE": good["state"] == "COMPLETE",
        "the run ends as soon as the tasks are final": good_took < 5,
        "a COMPLETE run has no WARNING line about its outcome": outcome_lines(good_id, good_log) == [],
        "a lag beyond the wait ends the run EXECUTOR_ERROR": late["state"] == "EXECUTOR_ERROR",
        "the run waits no longer than the wait": late_took < 1.5,
        "the wait counts from the job's end, not after the download": slow_download["state"] == "EXECUTOR_ERROR"
        and slow_download_took < 2,
        "the same lag with a longer wait ends the run COMPLETE": slow["state"] == "COMPLETE",
        "states that never become final end the run EXECUTOR_ERROR": stale["state"] == "EXECUTOR_ERROR",
        "a run failed on stale states has a WARNING line": len(late_lines) == 1 and len(stale_lines) == 1,
        "the line names the state, the job's status and the model": says(
            late_lines, "EXECUTOR_ERROR", "FINISHED:COMPLETED", "global model present"
        ),
        # The tasks part alone, as the error repeats the states: canceled ones would hide the reason
        "the line names each task's site and state at the decision": says(
            late_lines, "; tasks: site-1 QUEUED, site-2 QUEUED;"
        )
        and not says(late_lines, "CANCELED"),
        "the line names the wait": says(late_lines, "0.5 s"),
        "the run's error says why, for its log": "site-1 QUEUED" in late.get("error", "")
        and "site-2 QUEUED" in late.get("error", ""),
        "the tasks are canceled after the wait": sorted(late_tes.canceled) == [0, 1],
        "a failed task ends the run EXECUTOR_ERROR, with a WARNING line naming it": broken["state"] == "EXECUTOR_ERROR"
        and says(outcome_lines(broken_id, broken_log), "site-1 EXECUTOR_ERROR", "site-2 EXECUTOR_ERROR"),
        "a job without a model ends the run EXECUTOR_ERROR, with a WARNING line saying so": bare["state"]
        == "EXECUTOR_ERROR"
        and says(outcome_lines(bare_id, bare_log), "global model missing")
        and "global model" in bare.get("error", ""),
        "a job that didn't complete ends the run, with a WARNING line naming its status": aborted["state"]
        == "EXECUTOR_ERROR"
        and says(outcome_lines(aborted_id, aborted_log), aborted["state"], "FINISHED:EXECUTION_EXCEPTION"),
        "a run that fails otherwise ends SYSTEM_ERROR, with a WARNING line saying why": refused["state"]
        == "SYSTEM_ERROR"
        and says(outcome_lines(refused_id, refused_log), "SYSTEM_ERROR", "the FL server refused the job"),
        "no line holds a slot's token": all(DECOY not in record.getMessage() for record in every_log),
        "a job that didn't finish ends the run SYSTEM_ERROR, naming the tasks but not their records": unfinished[
            "state"
        ]
        == "SYSTEM_ERROR"
        and says(outcome_lines(unfinished_id, unfinished_log), "status RUNNING", "site-1 ")
        and not says(outcome_lines(unfinished_id, unfinished_log), "'base'")
        and not says(outcome_lines(unfinished_id, unfinished_log), "tes-site-1.invalid"),
        "a state that isn't one of TES isn't echoed, nor one that isn't a string": odd_states
        == "site-1 (not a TES state), site-2 (not a TES state)",
        "a state that isn't a string ends the run EXECUTOR_ERROR, with its tasks canceled": listed["state"]
        == "EXECUTOR_ERROR"
        and "end_time" in listed
        and sorted(listed_tes.canceled) == [0, 1]
        and all(task["state"] in {"UNKNOWN", "CANCELED"} for task in listed["tasks"]),
        "a run that can't be described still gets a line": odd_outcome.startswith("(not described: "),
    }
    for name, passed in checks.items():
        print(f"[{'ok' if passed else 'FAIL'}] {name}")
    failed = [name for name, passed in checks.items() if not passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

"""Check the WES's plain FedAvg runs (test T10) against a fake TES, with no network.

The fake TES answers in process, as `tes_request` would: it records the tasks
it gets, and ends each one as its scenario says, with what the task prints.
Checks that rounds chain (each round's tasks get the average of the last one),
that a run of three sites averages over all three, that a failed task or a
bad update ends the run as `EXECUTOR_ERROR` at once, without echoing the
output, and that a round that doesn't end in time fails the run, and cancels
its tasks. Also checks which requests the WES refuses, among them `NVFLARE`
runs with another number of sites than the job takes.

A standalone script, run once per process: it changes globals of the WES.
"""

import importlib.util
import json
import logging
import os
import pathlib
import sys
import tempfile
from collections.abc import Callable
from typing import Any
from unittest import mock

# Ends a task: its state, and what it printed, from the task and its number
Outcome = Callable[[dict[str, Any], int], tuple[str, str]]


class Reply:
    """What `requests` would return, as far as the WES reads it."""

    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        """Make a reply.

        Args:
            body: Its JSON body.
            status: Its status.
        """
        self.body = body
        self.status_code = status
        self.ok = status < 400

    def json(self) -> dict[str, Any]:
        """Get the body.

        Returns:
            The body.
        """
        return self.body

    def raise_for_status(self) -> None:
        """Raise on an error status, as `requests` does.

        Raises:
            RuntimeError: The status is an error.
        """
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")


class Records(logging.Handler):
    """Keeps the log records of the WES."""

    def __init__(self) -> None:
        """Start with none."""
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep a record.

        Args:
            record: The record.
        """
        self.records.append(record)


class FakeTes:
    """A TES for all sites, that ends each task as `outcome` says."""

    def __init__(self, outcome: Outcome) -> None:
        """Start with no tasks.

        Args:
            outcome: How each task ends.
        """
        self.outcome = outcome
        self.tasks: list[dict[str, Any]] = []
        self.canceled: list[int] = []

    def request(self, method: str, site: str, url: str, **kwargs: Any) -> Reply:
        """Answer a request of the WES.

        Args:
            method: The HTTP method.
            site: Name of the site.
            url: The URL.
            **kwargs: The rest, as for `requests.request`.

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
        state, stdout = self.outcome(self.tasks[number], number)
        if number in self.canceled and state == "RUNNING":
            state = "CANCELED"
        return Reply({"id": str(number), "state": state, "logs": [{"logs": [{"stdout": stdout}]}]})


def model_of(task: dict[str, Any]) -> list[float]:
    """Get the model a task got.

    Args:
        task: The task.

    Returns:
        The model, from its inline input.
    """
    return json.loads(next(entry["content"] for entry in task["inputs"] if entry["name"] == "model"))


def update(weights: list[float], rows: int) -> str:
    """Print an update, as a site's task does.

    Args:
        weights: The weights.
        rows: The rows.

    Returns:
        The output.
    """
    return "local training done\nFEDAVG_UPDATE " + json.dumps({"weights": weights, "rows": rows}) + "\n"


def run(
    wes: Any, outcome: Outcome, rounds: int = 2, timeout: float = 300, sites: tuple[str, ...] = ("site-1", "site-2")
) -> tuple[str, dict[str, Any], FakeTes]:
    """Carry out one FedAvg run against a fake TES.

    Args:
        wes: The WES module.
        outcome: How each task ends.
        rounds: Number of rounds.
        timeout: Seconds for a round.
        sites: The sites of the run.

    Returns:
        The identifier of the run, the run, and the fake TES.
    """
    tes = FakeTes(outcome)
    run_id = f"run-{len(wes.RUNS)}"
    wes.RUNS[run_id] = {"state": "QUEUED", "tasks": [], "outputs": {}}
    with (
        mock.patch.object(wes, "tes_request", tes.request),
        mock.patch.object(wes.time, "sleep", lambda _: None),
        mock.patch.object(wes, "ROUND_TIMEOUT", timeout),
    ):
        wes.execute_fedavg(run_id, "logreg", list(sites), rounds)
    return run_id, wes.RUNS[run_id], tes


def refusal(wes: Any, **form: str) -> int:
    """Ask the WES for a run, and get the status it refuses it with.

    Args:
        wes: The WES module.
        **form: The form fields; `workflow_type`, `workflow_type_version` and
            `workflow_url` default to a good `FEDAVG` run.

    Returns:
        The status, or 0 if the run was accepted (which no case here should be).
    """
    fields = {"workflow_type": "FEDAVG", "workflow_type_version": "1.0", "workflow_url": "logreg", **form}
    try:
        wes.run_workflow(caller=wes.Identity("checker", "checker@testbed.invalid"), **fields)
    except wes.HTTPException as error:
        return error.status_code
    return 0


def nvflare_refusal(wes: Any, job: str, sites: tuple[str, ...] | None) -> int:
    """Ask the WES for an `NVFLARE` run, and get the status it refuses it with.

    Args:
        wes: The WES module.
        job: Name of the job.
        sites: The sites, or None for none named (so all of the WES).

    Returns:
        The status, or 0 if the run was accepted (which no case here should be).
    """
    params = "{}" if sites is None else json.dumps({"sites": list(sites)})
    return refusal(wes, workflow_type="NVFLARE", workflow_type_version="2.9", workflow_url=job, workflow_params=params)


def load_module(name: str, path: str) -> Any:
    """Load a script of the image as a module.

    Args:
        name: Name to give it.
        path: Its path.

    Returns:
        The module.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    """Run the scenarios, and check what came out."""
    with tempfile.TemporaryDirectory() as directory:
        os.environ["WES_WORKDIR"] = directory
        os.environ["FL_PROBE_RESPONDER"] = "0"
        os.environ["WES_SITES"] = json.dumps(
            {
                "site-1": {"tes": "http://tes-1.invalid", "data": "file:///data/site-1.csv"},
                "site-2": {"tes": "http://tes-2.invalid", "data": "file:///data/site-2.csv"},
                "site-3": {"tes": "http://tes-3.invalid", "data": "file:///data/site-3.csv"},
            }
        )
        sys.path.insert(0, "/app")
        import numpy as np

        from wes import app as wes

        # Site 1 adds 1 to each weight, site 2 adds 3 and has three times the rows: the average adds 2.5.
        # Site 3 adds 4 and has 40 rows: with it, the average adds (10 + 90 + 160) / 80 = 3.25
        steps = {"site-1": (1.0, 10), "site-2": (3.0, 30), "site-3": (4.0, 40)}

        def trains(task: dict[str, Any], _number: int) -> tuple[str, str]:
            model = model_of(task)
            step, rows = steps[task["tags"]["site"]]
            return "COMPLETE", update([w + step for w in model], rows)

        # The lines of the WES about how runs ended (#82)
        handler = Records()
        records = handler.records
        wes.logger.addHandler(handler)
        good_id, good, good_tes = run(wes, trains, rounds=3)
        model_path = pathlib.Path(directory) / good_id / "global_model.npy"
        model = np.load(model_path).tolist() if model_path.is_file() else None

        three_sites = ("site-1", "site-2", "site-3")
        three_id, three, three_tes = run(wes, trains, rounds=2, sites=three_sites)
        three_path = pathlib.Path(directory) / three_id / "global_model.npy"
        three_model = np.load(three_path).tolist() if three_path.is_file() else None

        def fails(task: dict[str, Any], _number: int) -> tuple[str, str]:
            if task["tags"]["site"] == "site-1":
                return "EXECUTOR_ERROR", ""
            return "RUNNING", ""

        failed_id, failed, failed_tes = run(wes, fails)

        def lies(task: dict[str, Any], _number: int) -> tuple[str, str]:
            if task["tags"]["site"] == "site-2":
                return "COMPLETE", "FEDAVG_UPDATE " + json.dumps({"weights": ["decoy-output"], "rows": 1})
            return trains(task, _number)

        _, bad, _ = run(wes, lies)

        # An integer too large for a float, which once got past the checks as an OverflowError
        def overflows(task: dict[str, Any], _number: int) -> tuple[str, str]:
            if task["tags"]["site"] == "site-2":
                return "COMPLETE", 'FEDAVG_UPDATE {"weights": [1' + "0" * 400 + ', 0, 0], "rows": 1}'
            return trains(task, _number)

        _, huge, _ = run(wes, overflows)

        # A bad update fails the run at once, even while the other task of the round still runs
        def lies_early(task: dict[str, Any], _number: int) -> tuple[str, str]:
            if task["tags"]["site"] == "site-1":
                return "COMPLETE", "no update here"
            return "RUNNING", ""

        _, early, early_tes = run(wes, lies_early)
        stuck_id, stuck, stuck_tes = run(wes, lambda _task, _number: ("RUNNING", ""), timeout=0)
        wes.logger.removeHandler(handler)

        refusals = {
            "workflow_params that isn't JSON": refusal(wes, workflow_params="{"),
            "workflow_params that isn't an object": refusal(wes, workflow_params="[]"),
            "sites that aren't a list": refusal(wes, workflow_params='{"sites": "site-1"}'),
            "sites that aren't names": refusal(wes, workflow_params='{"sites": [1]}'),
            "an unknown site": refusal(wes, workflow_params='{"sites": ["site-9"]}'),
            "an unknown workflow type": refusal(wes, workflow_type="CWL"),
            "FEDAVG of version 2.9": refusal(wes, workflow_type_version="2.9"),
            "NVFLARE of version 1.0": refusal(wes, workflow_type="NVFLARE", workflow_url="logreg-fedavg"),
            # The job of two sites would leave a third out of some rounds; the job of three never starts with two
            "NVFLARE with three sites for the job of two": nvflare_refusal(wes, "logreg-fedavg", three_sites),
            "NVFLARE with all sites, by default, for the job of two": nvflare_refusal(wes, "logreg-fedavg", None),
            "NVFLARE with two sites for the job of three": nvflare_refusal(wes, "logreg-fedavg-3", three_sites[:2]),
            "NVFLARE with a site twice for the job of two": nvflare_refusal(wes, "logreg-fedavg", ("site-1",) * 2),
            # Two distinct sites, as the job takes, but one named twice
            "NVFLARE with a site twice among two": nvflare_refusal(
                wes, "logreg-fedavg", ("site-1", "site-1", "site-2")
            ),
            "NVFLARE with three sites for the job of four": nvflare_refusal(wes, "logreg-fedavg-4", three_sites),
        }
        started = [run_id for run_id in wes.RUNS if not run_id.startswith("run-")]

        # The refusal says what the job takes, and which jobs there are
        try:
            wes.run_workflow(
                caller=wes.Identity("checker", "checker@testbed.invalid"),
                workflow_type="NVFLARE",
                workflow_type_version="2.9",
                workflow_url="logreg-fedavg",
                workflow_params=json.dumps({"sites": list(three_sites)}),
            )
            mismatch = ""
        except wes.HTTPException as error:
            mismatch = str(error.detail)

        # A job that doesn't say how many sites it takes is refused, whatever its meta.json holds
        bad_meta: dict[str, int] = {}
        for name, meta in {
            "no meta.json": None,
            "meta.json that isn't JSON": "{",
            "meta.json that isn't an object": "[]",
            "no min_clients": "{}",
            "min_clients as a string": '{"min_clients": "2"}',
            "min_clients as a bool": '{"min_clients": true}',
            "min_clients of 0": '{"min_clients": 0}',
        }.items():
            job = pathlib.Path(directory) / "jobs" / name.replace(" ", "-")
            job.mkdir(parents=True)
            if meta is not None:
                (job / "meta.json").write_text(meta)
            try:
                wes.job_sites(job)
                bad_meta[name] = 0
            except wes.HTTPException as error:
                bad_meta[name] = error.status_code
        good_meta = wes.job_sites(pathlib.Path("/app/testset/job/logreg-fedavg-3"))

        # The round of a site trains as the NVFlare client does, so that T10 and T2 compare
        site_round = load_module("site_round", "/app/testset/fedavg/site_round.py")
        client = load_module("client", "/app/testset/job_src/client.py")
        rng = np.random.default_rng(0)
        x = np.column_stack([rng.uniform(-2, 2, (30, 2)), np.ones(30)])
        y = (rng.uniform(size=30) > 0.5).astype(float)
        start = np.array([0.1, -0.2, 0.3])
        same_training = (site_round.LEARNING_RATE, site_round.LOCAL_STEPS) == (
            client.LEARNING_RATE,
            client.LOCAL_STEPS,
        ) and np.array_equal(site_round.train(start, x, y), client.train(start, x, y))

    rounds = [[model_of(task) for task in good_tes.tasks[i : i + 2]] for i in range(0, 6, 2)]
    checks = {
        "a good run is COMPLETE": good["state"] == "COMPLETE",
        "one task per site and round": len(good["tasks"]) == 6
        and [(t["site"], t["round"]) for t in good["tasks"]]
        == [(site, r) for r in (1, 2, 3) for site in ("site-1", "site-2")],
        "round 1 starts from the workload's model": rounds[0] == [[0.0, 0.0, 0.0]] * 2,
        "each round gets the average of the last, weighted by rows": rounds[1] == [[2.5] * 3] * 2
        and rounds[2] == [[5.0] * 3] * 2,
        "the global model is the last average": model == [7.5] * 3,
        "a run of three sites is COMPLETE": three["state"] == "COMPLETE",
        "one task per site and round, of three sites": [(t["site"], t["round"]) for t in three["tasks"]]
        == [(site, r) for r in (1, 2) for site in three_sites],
        "the average is over all three sites, weighted by rows": [model_of(task) for task in three_tes.tasks[3:]]
        == [[3.25] * 3] * 3
        and three_model == [6.5] * 3,
        "the run names its rounds and model": good["outputs"].get("rounds_completed") == 3
        and good["outputs"].get("global_model", "").endswith("/global_model.npy"),
        "no task record holds a link or a token": all(
            "token" not in json.dumps(task).lower() and json.dumps(task).count("://") == 1 for task in good_tes.tasks
        ),
        "a failed task ends the run as EXECUTOR_ERROR": failed["state"] == "EXECUTOR_ERROR",
        "the error names the site": "site-1" in failed.get("error", ""),
        "no next round after a failed task": len(failed_tes.tasks) == 2,
        "the other task of the round is canceled": failed_tes.canceled == [1],
        "a bad update ends the run as EXECUTOR_ERROR": bad["state"] == "EXECUTOR_ERROR",
        "the error names the site, not the output": "site-2" in bad.get("error", "")
        and "decoy-output" not in bad.get("error", ""),
        "a failed run has no model": "global_model" not in failed["outputs"] and "global_model" not in bad["outputs"],
        "a round that doesn't end in time fails the run": stuck["state"] == "SYSTEM_ERROR"
        and "in time" in stuck.get("error", ""),
        "its tasks are canceled": sorted(stuck_tes.canceled) == [0, 1],
        "a COMPLETE run has no WARNING line": not [
            r for r in records if r.levelno >= logging.WARNING and good_id in r.getMessage()
        ],
        "a failed task's run has a WARNING line naming the site and its state": any(
            r.levelno == logging.WARNING
            and all(part in r.getMessage() for part in (f"{failed_id} ended EXECUTOR_ERROR", "site-1 EXECUTOR_ERROR"))
            for r in records
        ),
        "a run that timed out has a WARNING line saying so": any(
            r.levelno == logging.WARNING
            and all(part in r.getMessage() for part in (f"{stuck_id} ended SYSTEM_ERROR", "in time"))
            for r in records
        ),
        "no log line holds a task's output": all("decoy-output" not in r.getMessage() for r in records),
        "a bad update fails the run while another task still runs": early["state"] == "EXECUTOR_ERROR"
        and early_tes.canceled == [1],
        "an integer too large for a float ends the run as EXECUTOR_ERROR": huge["state"] == "EXECUTOR_ERROR"
        and "site-2" in huge.get("error", ""),
        **{f"{name} is refused": status == 400 for name, status in refusals.items()},
        "no refused request starts a run": started == [],
        "the refusal names what the job takes and the jobs there are": "takes 2 sites, not 3" in mismatch
        and "logreg-fedavg-3" in mismatch,
        **{f"a job with {name} is refused": status == 400 for name, status in bad_meta.items()},
        "the job of three sites takes three": good_meta == 3,
        "a site's round trains as the NVFlare client": same_training,
    }
    for name, passed in checks.items():
        print(f"[{'ok' if passed else 'FAIL'}] {name}")
    failed_checks = [name for name, passed in checks.items() if not passed]
    print(f"{len(checks) - len(failed_checks)}/{len(checks)} checks passed")
    sys.exit(1 if failed_checks else 0)


if __name__ == "__main__":
    main()

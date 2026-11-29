"""Check that the WES sends each run's tasks to the gateway with the token of its submitter (#67).

With `TES_GATEWAY_TOKEN_SOURCE` `{"from_request": true}`, a run's requests to
the gateway (create, poll, logs and cancel) carry the access token of whoever
started it. A fake gateway answers in process, in place of `requests`, and, as
proTES does, shows a task only to the owner of the token that created it. Checks
that the token reaches the gateway per run, that two runs at once each use their
own, that a token that expires or is refused ends the run with a message that
says so, that the gateway's own token takes over for new tasks once a token has
expired if it is configured (`token_file`), and that the token is in no log,
run record, run log or file. Also checks what `TES_GATEWAY_TOKEN_SOURCE` takes.

The WES allows one active run at a time, so the two runs at once are started
directly, past `run_workflow`. A standalone script, run once per process: it
changes globals of the WES.
"""

import json
import logging
import os
import pathlib
import sys
import tempfile
import threading
import time
from typing import Any
from unittest import mock

from fedavg_check import Reply, model_of, update

# Decoys: none of these may show up in a log, record or file
USER_A = "decoy-user-token-a"
USER_B = "decoy-user-token-b"
HUB = "decoy-hub-token"
GATEWAY = "https://protes.example.invalid"
TERMINAL = {"COMPLETE", "EXECUTOR_ERROR", "SYSTEM_ERROR", "CANCELED"}


class FakeGateway:
    """A proTES that accepts some tokens, and shows a task only to the token that created it."""

    def __init__(self, valid: set[str], state: str = "COMPLETE") -> None:
        """Start with no tasks.

        Args:
            valid: The tokens it accepts.
            state: The state each task ends in.
        """
        self.valid = valid
        self.state = state
        self.lock = threading.Lock()
        self.tasks: list[dict[str, Any]] = []
        self.owners: list[str] = []
        # (method, task number or None, view or action, token): every request it got
        self.seen: list[tuple[str, int | None, str, str]] = []
        self.canceled: list[int] = []
        # Called before each answer, e.g., to move a clock on
        self.before: Any = None

    def request(self, method: str, url: str, headers: dict[str, str] | None = None, **kwargs: Any) -> Reply:
        """Answer a request of the WES, as `requests.request` would.

        Args:
            method: The HTTP method.
            url: The URL.
            headers: The headers.
            **kwargs: The rest, as for `requests.request`.

        Returns:
            The reply.
        """
        assert url.startswith(f"{GATEWAY}/ga4gh/tes/v1/tasks"), url
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        with self.lock:
            if method == "POST" and url.endswith("/tasks"):
                if self.before is not None:
                    self.before(None, "create")
                self.seen.append((method, None, "create", token))
                if token not in self.valid:
                    return Reply({}, 401)
                self.tasks.append(kwargs["json"])
                self.owners.append(token)
                return Reply({"id": str(len(self.tasks) - 1)})
            number = int(url.rsplit("/", 1)[1].split(":")[0])
            action = "cancel" if url.endswith(":cancel") else kwargs.get("params", {}).get("view", "")
            if self.before is not None:
                self.before(number, action)
            self.seen.append((method, number, action, token))
            if token not in self.valid:
                return Reply({}, 401)
            if token != self.owners[number]:
                return Reply({}, 404)
            if action == "cancel":
                self.canceled.append(number)
                return Reply({})
            task = self.tasks[number]
            state = "CANCELED" if number in self.canceled else self.state
            return Reply({"id": str(number), "state": state, "logs": [{"logs": [{"stdout": trained(task)}]}]})

    def tokens_of(self, run_id: str) -> set[str]:
        """Get the tokens that created the tasks of a run.

        Args:
            run_id: Identifier of the run.

        Returns:
            The tokens.
        """
        return {
            owner for task, owner in zip(self.tasks, self.owners, strict=True) if task["tags"]["wes_run_id"] == run_id
        }


def trained(task: dict[str, Any]) -> str:
    """Print the update of a site's round: one step up, ten rows.

    Args:
        task: The task.

    Returns:
        What it prints.
    """
    return update([weight + 1 for weight in model_of(task)], 10)


class Clock:
    """A clock that a check moves on."""

    def __init__(self) -> None:
        """Start now."""
        self.now = time.time()

    def __call__(self) -> float:
        """Tell the time.

        Returns:
            The time, in seconds since the epoch.
        """
        return self.now


def wait_for(wes: Any, run_id: str, sleep: Any) -> dict[str, Any]:
    """Wait until a run ends.

    Args:
        wes: The WES module.
        run_id: Identifier of the run.
        sleep: The real `time.sleep`.

    Returns:
        The run.
    """
    for _ in range(3000):
        if wes.RUNS[run_id]["state"] in TERMINAL:
            return wes.RUNS[run_id]
        sleep(0.01)
    raise TimeoutError(run_id)


def direct_run(wes: Any, run_id: str, token: Any, rounds: int = 2) -> dict[str, Any]:
    """Carry out a FedAvg run past `run_workflow`, with a token of its submitter.

    Args:
        wes: The WES module.
        run_id: Identifier of the run.
        token: The run's `RequestToken`.
        rounds: Number of rounds.

    Returns:
        The run.
    """
    wes.RUNS[run_id] = {"state": "QUEUED", "sub": run_id, "submitter": run_id, "tasks": [], "outputs": {}}
    wes.RUN_TOKENS[run_id] = token
    wes.execute_fedavg(run_id, "logreg", ["site-1", "site-2"], rounds)
    return wes.RUNS[run_id]


def main() -> None:
    """Run the scenarios, and check what came out."""
    records: list[str] = []

    class Keep(logging.Handler):
        """Keeps every log record as text, with its traceback."""

        def emit(self, record: logging.LogRecord) -> None:
            """Keep a record.

            Args:
                record: The record.
            """
            trace = logging.Formatter().formatException(record.exc_info) if record.exc_info else ""
            records.append(self.format(record) + trace)

    logging.getLogger().addHandler(Keep(logging.DEBUG))
    logging.getLogger().setLevel(logging.DEBUG)
    real_sleep = time.sleep
    with tempfile.TemporaryDirectory() as directory:
        hub_file = pathlib.Path(directory) / "gateway.token"
        hub_file.write_text(HUB + "\n")
        os.environ["WES_WORKDIR"] = str(pathlib.Path(directory) / "work")
        os.environ["FL_PROBE_RESPONDER"] = "0"
        os.environ["TES_GATEWAY_URL"] = GATEWAY
        os.environ["TES_GATEWAY_TOKEN_SOURCE"] = '{"from_request": true}'
        os.environ["WES_SITES"] = json.dumps(
            {
                "site-1": {"tes": "https://tes-1.example.invalid", "data": "file:///data/site-1.csv"},
                "site-2": {"tes": "https://tes-2.example.invalid", "data": "file:///data/site-2.csv"},
            }
        )
        sys.path.insert(0, "/app")
        from fastapi.security import HTTPAuthorizationCredentials

        from wes import app as wes
        from wes import tokens

        source_is_from_request = (
            isinstance(wes.GATEWAY_TOKEN, tokens.FromRequest) and wes.GATEWAY_TOKEN.fallback is None
        )
        source_dropped = "TES_GATEWAY_TOKEN_SOURCE" not in os.environ
        with_fallback = wes.load_gateway(
            GATEWAY, "", json.dumps({"from_request": True, "token_file": str(hub_file)}), {}
        )
        refused_sources = {}
        for name, url, source in (
            ("from_request that isn't true", GATEWAY, '{"from_request": false}'),
            ("from_request as a string", GATEWAY, '{"from_request": "yes"}'),
            (
                "from_request with two fallbacks",
                GATEWAY,
                json.dumps({"from_request": True, "token": "x", "token_file": "/x"}),
            ),
            ("from_request to a gateway over http", "http://protes.example.invalid", '{"from_request": true}'),
        ):
            try:
                wes.load_gateway(url, "", source, {})
                refused_sources[name] = ""
            except ValueError as error:
                refused_sources[name] = str(error)

        with mock.patch.object(wes.time, "sleep", lambda _: None):
            # One run through the API: create, poll and logs carry the submitter's token
            gateway = FakeGateway({USER_A, USER_B})
            # Whether the WES kept a submitter's token at each request to the gateway
            kept: list[bool] = []
            gateway.before = lambda _number, _action: kept.append(len(wes.RUN_TOKENS) == 1)
            with mock.patch.object(wes.requests, "request", gateway.request):
                claims = {"sub": "user-a", "exp": time.time() + 3600}
                started = wes.run_workflow(
                    workflow_type="FEDAVG",
                    workflow_type_version="1.0",
                    workflow_url="logreg",
                    workflow_params='{"rounds": 2}',
                    credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=USER_A),
                    claims=claims,
                    caller=wes.Identity("user-a", "user-a@testbed.invalid"),
                )
                api_id = started["run_id"]
                api_run = wait_for(wes, api_id, real_sleep)
                kept_while_running = bool(kept) and all(kept)
                api_log = wes.run_log(api_id, wes.Identity("user-a", "user-a@testbed.invalid"))
            api_seen = list(gateway.seen)

            # A token that can't go into a header is refused before a run starts, without echoing it
            try:
                wes.run_workflow(
                    workflow_type="FEDAVG",
                    workflow_type_version="1.0",
                    workflow_url="logreg",
                    credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials="decoy bad token"),
                    claims=claims,
                    caller=wes.Identity("user-a", "user-a@testbed.invalid"),
                )
                bad_token = (0, "")
            except wes.HTTPException as error:
                bad_token = (error.status_code, str(error.detail))
            # A token that expires before a run could create its tasks is refused too
            try:
                wes.run_workflow(
                    workflow_type="FEDAVG",
                    workflow_type_version="1.0",
                    workflow_url="logreg",
                    credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=USER_A),
                    claims={"sub": "user-a", "exp": time.time() + 10},
                    caller=wes.Identity("user-a", "user-a@testbed.invalid"),
                )
                short_token = 0
            except wes.HTTPException as error:
                short_token = error.status_code
            runs_after_bad_token = len(wes.RUNS)

            # Two runs at once, of two users: each run's requests carry its own submitter's token
            gateway = FakeGateway({USER_A, USER_B})
            both = threading.Barrier(2)
            waited: set[str] = set()

            def interleave(number: int | None, action: str) -> None:
                # The first request of each run waits for the other's, so that the runs overlap
                name = threading.current_thread().name
                if name not in waited:
                    waited.add(name)
                    gateway.lock.release()
                    try:
                        both.wait(timeout=10)
                    finally:
                        gateway.lock.acquire()

            gateway.before = interleave
            with mock.patch.object(wes.requests, "request", gateway.request):
                threads = [
                    threading.Thread(
                        target=direct_run,
                        args=(wes, run_id, tokens.RequestToken(token, time.time() + 3600)),
                        name=run_id,
                    )
                    for run_id, token in (("run-a", USER_A), ("run-b", USER_B))
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=30)
            pair_seen = list(gateway.seen)
            pair_owners = list(gateway.owners)
            pair_tokens = {run_id: gateway.tokens_of(run_id) for run_id in ("run-a", "run-b")}
            pair_states = {run_id: wes.RUNS[run_id]["state"] for run_id in ("run-a", "run-b")}

            # A token that expires after round 1: without a fallback, the run ends with a message that says so
            def expires_after_round_1(clock: Clock, gateway: FakeGateway) -> Any:
                def before(number: int | None, action: str) -> None:
                    # The last request of round 1: the update of its second task
                    if (number, action) == (1, "FULL"):
                        clock.now += 7200

                gateway.before = before
                return gateway

            clock = Clock()
            gateway = expires_after_round_1(clock, FakeGateway({USER_A, HUB}))
            with mock.patch.object(wes.requests, "request", gateway.request):
                expired = direct_run(wes, "run-expired", tokens.RequestToken(USER_A, clock.now + 3600, clock))
            expired_creates = [seen for seen in gateway.seen if seen[2] == "create"]

            # The same with the gateway's own token after it: round 2 goes with that one, and is polled with it
            clock = Clock()
            gateway = expires_after_round_1(clock, FakeGateway({USER_A, HUB}))
            with (
                mock.patch.object(wes.requests, "request", gateway.request),
                mock.patch.object(wes, "GATEWAY_TOKEN", with_fallback),
            ):
                fallback = direct_run(wes, "run-fallback", tokens.RequestToken(USER_A, clock.now + 3600, clock))
            fallback_owners = list(gateway.owners)
            fallback_seen = list(gateway.seen)

            # A token that expires between the pick of the token for a new task and its request: with a
            # fallback, the task goes with the gateway's own token
            calls = [0]
            start = time.time()

            def expires_after_first_look() -> float:
                calls[0] += 1
                return start if calls[0] == 1 else start + 7200

            gateway = FakeGateway({USER_A, HUB})
            with (
                mock.patch.object(wes.requests, "request", gateway.request),
                mock.patch.object(wes, "GATEWAY_TOKEN", with_fallback),
            ):
                between = direct_run(
                    wes, "run-between", tokens.RequestToken(USER_A, start + 3600, expires_after_first_look), rounds=1
                )
            between_owners = list(gateway.owners)

            # A token the gateway refuses: the run says so
            gateway = FakeGateway({USER_B})
            with mock.patch.object(wes.requests, "request", gateway.request):
                refused = direct_run(wes, "run-refused", tokens.RequestToken(USER_A, time.time() + 3600))

            # A round that doesn't end in time: its tasks are canceled with the submitter's token
            gateway = FakeGateway({USER_A}, state="RUNNING")
            with (
                mock.patch.object(wes.requests, "request", gateway.request),
                mock.patch.object(wes, "ROUND_TIMEOUT", 0),
            ):
                stuck = direct_run(wes, "run-stuck", tokens.RequestToken(USER_A, time.time() + 3600))
            stuck_cancels = [seen for seen in gateway.seen if seen[2] == "cancel"]

            # A token that comes within 30 s of its expiry while the tasks run: the run fails, and its
            # tasks are still canceled with that token, which proTES still takes
            clock = Clock()
            gateway = FakeGateway({USER_A}, state="RUNNING")

            def nearly_expires(number: int | None, action: str) -> None:
                if action == "MINIMAL":
                    clock.now = max(clock.now, expires_at - tokens.EXPIRY_MARGIN + 10)

            expires_at = clock.now + 3600
            gateway.before = nearly_expires
            with mock.patch.object(wes.requests, "request", gateway.request):
                late = direct_run(wes, "run-late", tokens.RequestToken(USER_A, expires_at, clock))
            late_cancels = [seen for seen in gateway.seen if seen[2] == "cancel"]

            # An NVFLARE run's FLARE callback: an expired token ends the wait, with the error kept for the run
            clock = Clock()
            gateway = FakeGateway({USER_A}, state="RUNNING")
            with mock.patch.object(wes.requests, "request", gateway.request):
                wes.RUN_TOKENS["run-flare"] = tokens.RequestToken(USER_A, clock.now + 3600, clock)
                flare = {"tasks": [], "outputs": {}}
                auth = wes.new_task_auth("run-flare")
                reply = wes.tes_request(
                    "POST",
                    "site-1",
                    f"{GATEWAY}/ga4gh/tes/v1/tasks",
                    run_id="run-flare",
                    auth=auth,
                    json={"tags": {"wes_run_id": "run-flare"}},
                    timeout=1,
                )
                flare["tasks"].append(
                    {
                        "site": "site-1",
                        "id": reply.json()["id"],
                        "base": f"{GATEWAY}/ga4gh/tes/v1",
                        "state": "QUEUED",
                        "run_id": "run-flare",
                        "auth": auth,
                    }
                )
                alive_before: list[Exception] = []
                still_alive = wes.tasks_alive(None, "job", {}, flare, alive_before)
                clock.now += 7200
                alive_after: list[Exception] = []
                ended = not wes.tasks_alive(None, "job", {}, flare, alive_after)
                # In the cleanup, an expired token doesn't stop the run's end
                try:
                    wes.update_tasks(flare, cleanup=True)
                    cleanup_goes_on = True
                except tokens.TokenError:
                    cleanup_goes_on = False
                wes.RUN_TOKENS.pop("run-flare", None)

        files = [
            path.read_bytes() for path in pathlib.Path(directory).rglob("*") if path.is_file() and path != hub_file
        ]

    every_run = [
        api_run,
        expired,
        fallback,
        between,
        refused,
        stuck,
        late,
        *(wes.RUNS[run_id] for run_id in ("run-a", "run-b")),
    ]
    everything = "\n".join([*records, json.dumps(wes.RUNS), json.dumps(api_log)])
    checks = {
        'the gateway takes {"from_request": true}': source_is_from_request,
        "its setting is dropped from the environment": source_dropped,
        "with a token_file, that is its fallback": isinstance(with_fallback, tokens.FromRequest)
        and isinstance(with_fallback.fallback, tokens.FileToken),
        **{f"it refuses {name}": bool(message) and "decoy" not in message for name, message in refused_sources.items()},
        "a run through the API is COMPLETE": api_run["state"] == "COMPLETE",
        "the token is kept while the run lasts": kept_while_running,
        "it creates, polls and reads logs with the submitter's token": {seen[2] for seen in api_seen}
        >= {"create", "MINIMAL", "FULL"}
        and {seen[3] for seen in api_seen} == {USER_A},
        "two runs at once are both COMPLETE": pair_states == {"run-a": "COMPLETE", "run-b": "COMPLETE"},
        "each run's tasks are its submitter's": pair_tokens == {"run-a": {USER_A}, "run-b": {USER_B}},
        "the gateway never showed a run's task to the other": all(
            seen[1] is None or seen[3] == pair_owners[seen[1]] for seen in pair_seen
        ),
        "a token that can't go into a header is refused with 400": bad_token[0] == 400 and "decoy" not in bad_token[1],
        "a token about to expire is refused with 401": short_token == 401,
        "a refused token starts no run": runs_after_bad_token == 1,
        "a token near its expiry fails the run": late["state"] == "SYSTEM_ERROR" and "expired" in late.get("error", ""),
        "its tasks are still canceled with it": len(late_cancels) == 2
        and {seen[3] for seen in late_cancels} == {USER_A},
        "a token that expires ends the run as SYSTEM_ERROR": expired["state"] == "SYSTEM_ERROR",
        "the run says the token expired": "expired" in expired.get("error", "")
        and "submitter" in expired.get("error", ""),
        "without a fallback, nothing more is created": len(expired_creates) == 2,
        "with a fallback, the run is COMPLETE": fallback["state"] == "COMPLETE",
        "round 1 is the submitter's, round 2 the hub's": fallback_owners == [USER_A, USER_A, HUB, HUB],
        "each task is polled with the token that created it": all(
            seen[1] is None or seen[3] == fallback_owners[seen[1]] for seen in fallback_seen
        ),
        "a token that expires just before a task's request falls back": between["state"] == "COMPLETE"
        and between_owners == [HUB, HUB],
        "a refused token ends the run as SYSTEM_ERROR": refused["state"] == "SYSTEM_ERROR",
        "the run says the gateway refused the token": "refused" in refused.get("error", ""),
        "a stuck round's tasks are canceled with the submitter's token": len(stuck_cancels) == 2
        and {seen[3] for seen in stuck_cancels} == {USER_A},
        "the FLARE callback waits while the token is good": still_alive and not alive_before,
        "an expired token ends the FLARE wait, with the error kept": ended
        and len(alive_after) == 1
        and isinstance(alive_after[0], tokens.TokenExpired),
        "the cleanup goes on with an expired token": cleanup_goes_on,
        "no token is kept once its run ended": not wes.RUN_TOKENS,
        "no run record holds a token": all("decoy" not in json.dumps(run) for run in every_run),
        "no log holds a token": all("decoy" not in record for record in records),
        "the run log holds no token": "decoy" not in json.dumps(api_log),
        "no file of the WES holds a token": all(b"decoy" not in content for content in files),
        "the logs were kept, for the check above to mean something": len(records) > 0 and "decoy" not in everything,
    }
    for name, passed in checks.items():
        print(f"[{'ok' if passed else 'FAIL'}] {name}")
    failed = [name for name, passed in checks.items() if not passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

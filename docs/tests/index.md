# Tests

!!! warning "Expected results are not observations"
    Local runs say that the pieces fit. They say nothing about real nodes. On a real site, whatever differs from an expectation is a result: record it.

## The tests

| Test | What it shows | Where | CI |
|---|---|---|---|
| [T1 Simulator](t1-simulator.md) | The job and data work, without any service | Local | Yes |
| [T2 WES to TES](t2-wes-to-tes.md) | A WES run with clients as TES tasks ends with a model | Local | Yes |
| [T3 Isolation](t3-isolation.md) | Tasks reach the hub only; data doesn't reach the hub | Local | Yes |
| [T4 Through proTES](t4-protes.md) | The same through a gateway, with tasks pinned to sites ([stretch goal](../testbed/index.md#goals)) | Local | No (slow build) |
| [T5 Server as a TES task](t5-server-task.md) | What it takes to have all participants as TES tasks | Local | No |
| [T6 Losing a site](t6-site-loss.md) | A run fails soon and cleanly if a client dies | Local | Yes |
| [T7 Only port 443](t7-port-443.md) | Works with a port that's more often open | Local | No |
| [T8 Real sites](t8-real-sites.md) | The direct run, on real nodes. proTES is [tracked separately](../testbed/index.md#goals) | Event | No |
| [T9 The WES's OIDC gate](t9-auth.md) | The WES refuses a caller with no token; every run needs one, mandatory ([H5](../testbed/shortcuts.md#h5)) | Local | Yes |
| [T10 FedAvg as a plain workflow](t10-fedavg.md) | [C4](../testbed/options.md#c4-fedavg-as-a-plain-workflow): a federated model through WES and TES without NVFlare, and with no network between participants | Local | Yes |

## Order for a live session

The [goals](../testbed/index.md#goals) set the order: first the direct run, with the WES calling each TES. proTES only follows if that's done. The plan for the run with two or more sites, which replaces the session plan of the event, is in [#10](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/10).

Prepare, as early as possible:

1. Run T2 locally, on the machine that will be the hub.
2. Run the probe task on each node ([#2](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/2), [#3](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/3)), so that the session isn't spent finding out what's blocked.
3. Have one operator per node at hand.

Then: T8, with T7's port if T3's question came out badly. If that's a dead end at all nodes, stop and record it: that's a result, too. Then [C4](../testbed/options.md#c4-fedavg-as-a-plain-workflow) is the way forward: [T10](t10-fedavg.md) on the same nodes, which only needs tasks that can read their data.

## Local runs

### 2026-11-04
One laptop with Docker 28.3, with NVFlare 2.9.0 from PyPI, Funnel v0.11.14 and proTES v0.4.0, with the test set. No real site was involved.

| Test | Result |
|---|---|
| T1 | Ran. Holdout accuracy: federated 0.975, site 1 alone 0.825, site 2 alone 0.875 |
| T2 | 8/8 checks; about 45 seconds from request to `COMPLETE`, with the same accuracies |
| T2, tasks as non-root (one-off change of the run template) | 8/8 checks |
| T3 | Ran: hub reachable, the other site and the internet not. No data on the hub. A client listens on the loopback interface only (127.0.0.1 and Docker's resolver at 127.0.0.11) |
| T4 | 10/10 checks, tasks at the TES of their sites |
| T5 | 8/8 checks, with the hacked TES |
| T6 | Run ended `SYSTEM_ERROR` about 6 seconds after the kill. No task containers left |
| T7 | 8/8 checks, with `http` (WebSocket) on port 443 |
| Node probe (`tests/probe-node.sh`) | Ran against the local Funnel of site 1, directly and through proTES. Tells a node that can take part from one that can't. In CI, against the FL port of the idle hub, after a run, where its probe responder answers |
| Hub of `compose.hub.yaml` (`tests/hub.sh`) | 10/10 checks with local sites, as an arbitrary non-root user. The proxy passes `/kits` and `/sites`, and the WES only from allowed addresses. The [checks from outside](../setup/real-sites.md#checking-the-hub-from-outside) pass, with a warning for the FL port, as they meet the proxy there, and fail on the WES alone once it's open to all |
| FL port held (`tests/fl_port_check.py`, in `tests/hub.sh`) | 13/13 checks outside the image, with NVFlare stubbed: a run with the FL port held fails at once and submits no tasks, a port that can't be bound for another reason isn't called in use, a failed bind in the server log is refused (also when logged after the admin port), and a run with the FL server in a TES task skips the check. In the image: in CI |
| Probe responder (`tests/probe_responder_test.py`, `tests/probe_responder_check.py` in `tests/hub.sh`) | Unit tests of `wes/probe_responder.py`: it answers, frees the port once stopped, starts again, waits for a held port, and reads `FL_PROBE_RESPONDER`. With NVFlare stubbed: the WES starts it with the service, stops it before a run's port check, which finds the port free, and starts it again after each run; a foreign listener still fails a run; a responder that doesn't let go fails the run by name; one that can't start leaves runs alone; switched off, nothing answers. `tests/hub.sh` checks that the hub answers on the FL port after a run, as an arbitrary user, and not when switched off. In CI |
| Checks from outside (`tests/outside_check_test.py`) | Unit tests of `tests/outside_check.py`, with a local server and mocks, in CI |
| Chart for Rahti (`tests/chart.sh`) | Lint, what it exposes and refuses, a CPU limit at most 5 times the request, and OpenShift's schemas, in CI, without a cluster. Installed on Rahti on 2026-11-12: see [What differed on Rahti](../setup/real-sites.md#what-differed-on-rahti) |
| T8 | Not a local run: on Rahti, 2026-11-12, with both sites on one TESK in the hub's cluster. The first run: `SYSTEM_ERROR` after the start timeout, no site joined. The node probe's listener, left running in the hub's pod, held the FL port, and the FL server started without it. Runs now fail at once in that case. After a restart of the pod: `COMPLETE`, accuracies not checked. Again `COMPLETE` on 2026-11-16, after a fresh restart of the pod. See [Results](../outcomes/results.md) |
| T9 | Not run |

### 2026-11-11

Same versions as above, ARM64 laptop, tests ran after adding the WES's own OIDC gate ([H5](../testbed/shortcuts.md#h5)) and the dynamic provisioning ([H4](../testbed/shortcuts.md#h4) and [H3](../testbed/shortcuts.md#h3).

| Test | Result |
|---|---|
| T1 | Ran. Holdout accuracy: federated 0.975, site-1 alone 0.825, site-2 alone 0.875 |
| T2 | 10/10 checks, 44.6 seconds from container creation to run `COMPLETE`, same accuracies |
| T3 | Ran. Hub is reachable, site-1 and internet are not. No data in the hub.  |
| T4 | 12/12 checks passed |
| T5 | 10/10 checks passed |
| T6 | Run ended with SYSTEM_ERROR, 5 s after the kill. No task container left |
| T7 | 10/10 checks passed. `http` on port 443 |
| Hub of `compose.hub.yaml` (`tests/hub.sh`), now also running `auth-check` | All checks passed |
| `tests/auth_check.py` (claim checks against a fake key, no network) | All checks passed, via `tests/hub.sh` |
| T9 (`docker compose --profile test run --rm auth-e2e-check`) | All checks passed |
| Chart for Rahti (`tests/chart.sh`) | All checks passed |
| T8 | Not run, no real site yet |

### 2026-11-17

Same versions as above, x86-64 laptop with Docker 28, after adding the workflow type `FEDAVG` ([C4](../testbed/options.md#c4-fedavg-as-a-plain-workflow), [#14](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/14)).

| Test | Result |
|---|---|
| T1 | Ran. Holdout accuracy: federated 0.975, site-1 alone 0.825, site-2 alone 0.875 |
| T2 | 11/11 checks |
| T9 | All checks passed |
| T10 (`tests/fedavg_test.py`) | 22 unit tests passed, without the image |
| T10 (`tests/fedavg_check.py`, fake TES) | 28/28 checks |
| T10 (`fedavg-e2e`, two Funnels) | 18/18 checks; 12 seconds from request to `COMPLETE` for 5 rounds, 10 tasks; the same accuracies as T1 |
| Hub of `compose.hub.yaml` (`tests/hub.sh`) | All checks passed |

### 2026-11-19

Same versions as above, x86-64 laptop with Docker 28, after adding shares and jobs for three and four sites ([#53](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/53)). All steps of the CI job "End-to-end tests" passed when run by hand, the new three- and four-site steps included; the two-site runs now also check the federated accuracy.

| Test | Result |
|---|---|
| T1 | Ran. Holdout accuracy: federated 0.975, site-1 alone 0.825, site-2 alone 0.875, site-3 alone 0.925, site-4 alone 0.900. With three sites (`logreg-fedavg-3`): federated 0.975; with four (`logreg-fedavg-4`): 1.000 |
| `tests/evaluate_check.py` | 10/10 checks |
| T3 at site 3 (`probe-site-3`) | Hub reachable; the other two sites and the internet not |
| T2 | 11/11 checks; with public data URLs 13/13; with three sites (`compose.three-sites.yaml`) 13/13, `FINISHED:COMPLETED`, federated 0.975 |
| T10 (`tests/fedavg_check.py`, fake TES) | 46/46 checks, among them a run of three sites, `NVFLARE` runs with another number of sites than the job takes refused, and jobs without a usable `min_clients` |
| T10 (`fedavg-e2e`) | 18/18 checks with two sites, 22/22 with three; federated 0.975 in both |

### 2026-11-28

Same versions as above, x86-64 laptop with Docker 28, after adding real values to the service info ([#71](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/71)).

| Test | Result |
|---|---|
| Service info (`tests/service_info_check.py`, in `tests/hub.sh`) | All checks: the defaults, each `WES_SERVICE_*` setting, the id from `FL_SERVER_NAME` in reverse, empty settings, refused values, and the package's version, which nothing sets. In CI, `tests/hub.sh` passes the version of `pyproject.toml` as `EXPECT_VERSION`, as the image has no `pyproject.toml` |
| Hub of `compose.hub.yaml` (`tests/hub.sh`) | All checks passed, among them the running hub's service info with the id from Compose and the version of `pyproject.toml` |
| Chart for Rahti (`tests/chart.sh`) | All checks passed, among them the `serviceInfo` values, the id from `kitsHost` in reverse by default, and refused values |
| A run from the GA4GH SDK CLI (`tests/sdk_run_check.py`, in `tests/hub.sh`; [#73](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/73)) | 10/10 checks: `scripts/sdk_run.py`, with `ga4gh-cli` 0.1.0 downloaded and checked, refused with `403` for a caller without the entitlement; a member's run `COMPLETE` in about 45 s, federated 0.975 as in T1, a results row without the token or the hub's name. The live runs, through proTES to two TESKs with the submitter's own token, are in [Results](../outcomes/results.md): 2026-11-29, `COMPLETE`, but without the global model, which the public host didn't serve yet; 2026-12-01, `COMPLETE`, federated 0.975 from the model fetched from the hub's public `/outputs`. Its unit tests (`tests/sdk_run_test.py`, fake CLI and hub): 39 tests, among them the checks through a gateway, the checksum, redirects, retries and a token echoed in errors |

### 2026-11-29

Same versions as above, x86-64 laptop with Docker 28, after forwarding the submitter's token to proTES ([#67](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/67)).

| Test | Result |
|---|---|
| The submitter's token for proTES (`tests/gateway_token_check.py`, fake proTES; [T4](t4-protes.md)) | 37/37 checks: per-run tokens for create, poll, logs and cancel, two runs at once, expiry and refusal reported, cancel near expiry, the fallback for later tasks, refused submissions, and no token in logs, records or files |
| Token sources (`tests/tokens_test.py`) | 33 tests, among them `RequestToken` and `FromRequest` |
| T10 (`tests/fedavg_check.py`, fake TES) | 46/46 checks |
| Chart for Rahti (`tests/chart.sh`) | All checks passed, among them `tesGateway.fromRequest` alone, with `tokenFile` and with `oauth` |

Then after waiting for final task states as long as `WES_FINAL_STATE_TIMEOUT` says, and logging why runs fail ([#82](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/82)):

| Test | Result |
|---|---|
| Task states that lag behind the job (`tests/final_state_check.py`, fake TES and FLARE API; [T4](t4-protes.md)) | 24/24 checks: `WES_FINAL_STATE_TIMEOUT` sets the wait, counted from the job's end; a lag within it ends the run `COMPLETE` as soon as the tasks are final, one beyond it `EXECUTOR_ERROR` without waiting longer, as do states that never become final, a failed task, and a job without a model or that didn't complete; every failed run, `SYSTEM_ERROR` included, has one WARNING line with the job's status, the model, and each task's site and state; a job that didn't finish names its tasks, not their records; a TES state that isn't a string is taken as `UNKNOWN`, and the run still ends and cleans up; no token and no state that isn't one of TES in a log line |
| T10 (`tests/fedavg_check.py`, fake TES) | 50/50 checks, among them a WARNING line for each failed run, and none for a `COMPLETE` one |
| Chart for Rahti (`tests/chart.sh`) | All checks passed, among them `run.finalStateTimeout`, its default 120, and refused values |

### 2026-12-25

Python 3.12, Helm 3.22 and yq 4 on an x86-64 laptop, after the hub started reading the sites' image from its own Deployment ([#94](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/94)).

| Test | Result |
|---|---|
| The sites' image after a rollout (`tests/own_image_test.py`, fake Kubernetes API) | 23 tests: after a patch of the hub's image in its Deployment, as Pubgrade-Sidecar does, the hub that starts sends the sites the new image, not the one in `FL_IMAGE`; refusals without a fallback to `FL_IMAGE`, retries of passing outages, no proxy, no redirects, and no token in messages |
| Chart for Rahti (`tests/chart.sh`) | All checks passed, with OpenShift's schemas, among them that the hub reads the container that such a patch changes, and that its Role may only `get` its own Deployment |

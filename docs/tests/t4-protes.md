# T4 Through proTES

!!! note "Stretch goal"
    The plan for real nodes is the [direct run](../testbed/index.md#goals). This test shows locally that a gateway fits, too. On real nodes, it ran at the FI and CZ Nodes on 2026-11-27 ([First run through proTES](../outcomes/report.md#first-run-through-protes), [#18](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/18)).

## Description

As [T2](t2-wes-to-tes.md), with tasks sent to [proTES](https://github.com/elixir-cloud-aai/proTES) instead of directly to the TES of a site. Each task has the tag [`gateway.backends`](https://github.com/elixir-cloud-aai/proTES/blob/dev/docs/plugins.md#choices-of-clients), which lets proTES use only the TES of that site ([H11](../testbed/shortcuts.md#h11)): site 1 by the URL of its TES, site 2 by the identifier that `compose/protes.yaml` gives its TES (`id: site-2`, the site's `backend` in `compose.protes.yaml`). Without it, a client could land on the wrong site, and not find its data. proTES uses a [fake identity provider](../testbed/shortcuts.md#h10) here (`TES_GATEWAY_TOKEN_URL`); a real one takes a token source ([Through proTES](../setup/real-sites.md#through-protes)).

## Expectations

1. As in T2.
2. For each task, proTES's tag `gateway.backend` is the TES of its site.

## Steps

```sh
docker compose -f compose.yaml -f compose.protes.yaml --profile test build
docker compose -f compose.yaml -f compose.protes.yaml --profile test run --rm e2e
docker compose -f compose.yaml -f compose.protes.yaml --profile test down -v
```

It ends with `10/10 checks passed`. The first build takes a few minutes, as it builds proTES from its repository.

The token of each run's submitter (`"from_request": true`, [Whose token proTES gets](../setup/real-sites.md#whose-token-protes-gets)) needs proTES at `https`, so `tests/gateway_token_check.py` checks it against a fake proTES in process, with no network, which shows a task only to the owner of the token that created it. It checks that a run's create, poll, logs and cancel all carry its submitter's token; that two runs at once each use their own; that a token that expires or that proTES refuses ends the run with a message that says so, and one near its expiry still cancels the run's tasks; that the hub's own token takes over only for the tasks created after the submitter's token expired; that a token about to expire, or one that can't go into a header, is refused before a run starts; and that the token is in no log, run record, run log or file:

```sh
docker compose --profile test run --rm -T gateway-token-check
```

It ends with `37/37 checks passed`.

proTES shows a task's state later than its TES has it ([Timing through proTES](../setup/real-sites.md#timing-through-protes)). `tests/final_state_check.py` checks how an `NVFLARE` run ends when the states of its tasks lag behind its job, against a fake TES and a stub of the FLARE API, with no network: a lag within `WES_FINAL_STATE_TIMEOUT` ends the run `COMPLETE`, one beyond it `EXECUTOR_ERROR`, and every failed run has a WARNING line that says why, with each task's site and state:

```sh
docker compose --profile test run --rm -T final-state-check
```

It ends with `22/22 checks passed`.

## Questions it answers

- Does proTES pass on tasks with kit links and site-local data URLs? It does, with the settings of `compose/protes.yaml`.
- Can a client choose a site without any change to proTES? It can. What a plugin of proTES for sites would add: [A site plugin for proTES](../outcomes/protes-plugin.md).
- Does it work at real nodes, with TES that check proTES's own token? It did at the FI and CZ Nodes on 2026-11-27 ([First run through proTES](../outcomes/report.md#first-run-through-protes)).

## What to record

Tags of the tasks; whether site URLs had to be listed differently than expected.

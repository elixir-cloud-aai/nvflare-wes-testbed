# Shortcuts and hacks

All of them, in one place, each with the proper way. Their numbers are referred to from the code. Any of these is a reason not to run this with anything real.

## Credentials and security

### H3

**Startup kits, with private keys, are inputs of TES tasks.** They come from an unguessable link at the WES, over plain HTTP here. That link is in the task records of TES and proTES, and in Funnel's logs: anyone who can read those can get a site's key while the run lasts. The WES kills the link when the run ends; each run has a CA of its own, valid for 2 days, so a leaked key is useless soon after. **Proper way:** a way of handing secrets to tasks that keeps them out of records. That's missing from TES: site-held keys ([H4](#h4)) avoid the need.

**Update:** a site's task now carries an unguessable link to sign its own certificate signing request (`/sites/{token}/csr`) instead of to download a kit. It's still in the same task records and logs, but what it grants is now one certificate over a key the site already made itself, not the key, and the WES deletes the slot the moment it's used, not only at the run's end. The rest holds: a way of handing even this out of task records would still be better, though there's no longer a private key, or a reusable slot, behind it to leak.

### H4

**The WES makes all private keys, including the sites'.** It's central provisioning with `nvflare provision`, so the WES can impersonate anyone. **Proper way:** sites generate their keys and send signing requests, for which NVFlare has [`nvflare cert` and `nvflare package`](../about/references.md#nvflare), or per-job certificates.

**Update:** resolved for sites. Each run's FL server and admin are still provisioned centrally, by the WES itself, through `nvflare cert request`, `approve` and `package` run locally one after another: there's no reason not to for these two, and it's the only way to share one CA with the sites, as there's no documented way to import an existing CA into `nvflare cert init`. A site, though, now makes its own key inside its TES task, and sends this service only a signing request over H3's one-time link; the signed certificate it gets back is the only thing that travels. Certificates stay short-lived (`--valid-days 2` on the run's CA), as in the original design.

### H5

**The thin WES has no authentication, and one admin identity for all users.** Anyone who reaches it can start runs and download models. **Proper way:** LS Login and a real service framework (see [FOCA](https://github.com/elixir-cloud-aai/foca)), or Conquest with its planned access control, with the user's identity passed to NVFlare.

**Update:** `/runs*` and `/outputs` now check a caller's bearer token against one trusted OIDC issuer (`WES_OIDC_ISSUER`), FOCA's own auth model (a trusted-issuer list, JWKS from the issuer's discovery document) borrowed without the rest of FOCA, which is Connexion on Flask and would mean leaving FastAPI. LS Login is the intended issuer for a real deployment; nothing here is specific to it. It's off unless configured, so the local sandbox stays as it was: a deliberate, named gap, not a silent one. `/service-info` stays open regardless, as a client has to discover how to authenticate before it has a token. `/kits` and `/sites/*/csr` are untouched: a different actor (a site or a task holding a one-time link, [H3](#h3)/[H4](#h4)), not a researcher with an identity. Still one admin identity for every caller: the validated identity isn't yet passed to NVFlare, so this closes "anyone can reach it," not "one identity for all users" — that part is a follow-up.

**Update:** the gate is mandatory now, with no unconfigured bypass: a run can't start without a trusted issuer and a valid token, in the sandbox too (`compose.yaml` always runs the fake identity provider of [H10](#h10)). And the caller's identity does now reach NVFlare: the FLARE admin for a run is provisioned under the token's `email`, not a fixed `admin@testbed.invalid`, so FLARE's own session is the real caller, not a shared one. A token without `email`, such as an LS Login access token, or with one that can't name an admin, names the admin after its `sub` instead: the `sub` itself if it can name one (LS Login's `<40 hex>@lifescience-ri.eu` can), otherwise `<first 32 hex of sha256(sub)>@<host of the issuer>`, or `@subject.invalid` if that host can't be part of one. A name can name an admin if it is an address of at most 64 characters, of letters, digits, `.`, `_`, `@` and `-`, starting with a letter or digit, as NVFlare's certificates need. The admin's name is the run's `submitter` and appears in the hub's logs and the run log. It isn't unique: a subject could carry another's `sub` as its `email`. That only changes the name, as runs stay owned by `sub` either way. NVFlare 2.9.0 has no other way to take an externally-authenticated identity: its admin API only ever checks a certificate, its SSO model (an identity-provider-backed CA such as `step-ca`) isn't in this release, and Multi-Study Support only manages study membership for an identity that already has one. Role stays a shortcut: every caller still gets `lead`, fixed, with no mapping from a claim to FLARE's other roles.

**Update:** `WES_OIDC_ISSUER` and `WES_OIDC_AUDIENCE` are each one value: this WES trusts exactly one issuer, for exactly one registered client. A deployment serving more than one IdP, or more than one consortium with its own client registration, needs a redeploy to switch, not a config change at run time.

### H22

**Authorization is a static allow-list, not real access control.** `WES_OIDC_ALLOWED_SUBS`, if set, limits who may use the WES to a fixed list of token subjects; unset, any caller the trusted issuer ([H5](#h5)) vouches for is allowed, with no way to tell a federation's own researchers from anyone else with an account at the same issuer. There's no group, role or study membership behind it, and no connection to NVFlare's own roles ([H5](#h5)'s `lead`, fixed for everyone). The list is of subjects, never of emails or FLARE admin names, which [H5](#h5) derives from the token's `email` or `sub` and which aren't unique. **Proper way:** a claim or group check (e.g. against the issuer's `/userinfo`, at the cost of a network call per request), or NVFlare's own Multi-Study Support, if the provisioning flow here ever supports it.

**Update:** with the WES API public on Rahti (`wesRoute.enabled`, see [The WES API in public](../setup/real-sites.md#the-wes-api-in-public)), an empty list opens the WES to anyone with an account at the issuer, so the chart refuses that unless `wesRoute.allowAnySubject=true` says so. Public too: `service-info` names the sites to anyone, without a token.

**Update:** starting runs can now need an entitlement, the claim check above: `WES_OIDC_REQUIRED_ENTITLEMENTS` (chart: `oidcRequiredEntitlements`), such as the LS Login group EOC-Compute that ELIXIR On-Cloud's other compute services admit, from the token's `eduperson_entitlement` or, as LS Login releases it only there, from the issuer's userinfo, cached per token for at most 5 minutes ([#70](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/70)). The chart accepts it instead of a list of subjects for a public WES; the list stays as an optional extra restriction. What's left of the shortcut: one group, matched exactly, only for starting runs; reading stays with each run's owner, and nothing maps a group to FLARE's roles. A member removed from the group can start runs for up to 5 more minutes with a token it already has.

### H23

**No rate limiting anywhere.** Not at the WES, not at the reverse proxy: any authenticated caller can submit requests as fast as it likes. The one-run-at-a-time lock ([H2](#h2)) keeps a flood of `POST /runs` cheap to refuse, but every gated request still costs a signature verification that didn't exist before the OIDC gate ([H5](#h5)) — a cost an attacker can spend at will, with nothing to slow them down. **Proper way:** rate limiting at the proxy or the WES, per subject or per address.

**Update:** the chart can make the WES API public on Rahti (`wesRoute.enabled`, see [The WES API in public](../setup/real-sites.md#the-wes-api-in-public)), for portals and clients, with no address list in front of it. Then anyone on the internet can spend that signature verification, not only those in `WES_ALLOWED_IPS`; Rahti's router adds no rate limit of its own.

### H7

**Plain HTTP between the WES, proTES and TES, in the local testbed.** Only FLARE's own connections use TLS, there. On [real sites](../setup/real-sites.md#deploying-the-hub), links to kits go over HTTPS, through a reverse proxy. **Proper way:** HTTPS everywhere, which real nodes have anyway.

### H9

**Funnel runs as root with the Docker socket,** to run executors as sibling containers, which amounts to root on the host. The network of a site is hard-coded in its run template, and "pull" is replaced by a check for the local image. **Proper way:** a real node.

### H10

**A fake identity provider for proTES hands out tokens to anyone.** **Proper way:** LS Login, as in the [token exchange testbed](https://github.com/elixir-cloud-aai/token-exchange-flow-testbed).

**Update:** it's no longer proTES-only. The WES's own OIDC gate ([H5](#h5)) needs a trusted issuer too, so `compose.yaml` now always runs it, and every local run (not only T4) gets a token from it.

### H25

**Through a real proTES, the hub calls it with one token of its own** (`TES_GATEWAY_TOKEN_SOURCE`), whoever started the run ([Through proTES](../setup/real-sites.md#through-protes)). proTES then owns every task as that one user, and its access control, accounting and logs can't tell the users of the WES apart; whoever holds that token can read and cancel all of them. **Partly addressed** ([#67](https://github.com/elixir-cloud-aai/nvflare-wes-testbed/issues/67); a live run on 2026-11-29 made proTES the owner of both tasks as the submitter, [Results](../outcomes/results.md)): with `"from_request": true`, the hub forwards the access token of the run's submitter instead, so that proTES owns each task as that user ([Whose token proTES gets](../setup/real-sites.md#whose-token-protes-gets)). That token has the WES's audience rather than proTES's, and isn't renewed: a run that outlives it fails, and long runs still need the hub's own token. **Proper way:** the hub exchanges the caller's token for one for proTES (OAuth 2.0 token exchange, RFC 8693), so that each task belongs to the user who started the run, as the [token exchange testbed](https://github.com/elixir-cloud-aai/token-exchange-flow-testbed) sets out.

## Scheduling

### H1

**The FL server isn't scheduled through TES.** It's a child process of the WES, with a fixed port and name. **Proper way:** a reachable long-running service at a known address, deployed and monitored as such, with [studies](../about/references.md#nvflare) to separate users, or TES with [service tasks](../background/design.md#scheduling-participants).

### H2

**One run at a time, all state in memory, no restart.** Ports are fixed, so a second server wouldn't fit, and a restart forgets runs. **Proper way:** a database and a queue, as in any real WES, and a port per run or one long-running server.

**Update:** now that starting a run needs an identity ([H5](#h5)), the single run slot is also a way for one authenticated caller to shut everyone else out: resubmit the instant each run ends, and no one else ever gets a turn. There's no cancel or evict endpoint to recover the slot from them either. A queue (above) would fix the starvation; a cancel endpoint would at least let an operator recover without a restart.

**Update:** with the WES API public on Rahti (`wesRoute.enabled`), that caller no longer needs access to the Rahti project, only a token the WES accepts: one more reason to keep `oidcAllowedSubs` ([H22](#h22)) short, or the group of `oidcRequiredEntitlements` small.

### H6

**Server as a TES task (T5 only):** that TES is configured to give each of its executors a fixed name on the networks of all sites. There's no such thing in TES, and it only works because everything is on one Docker host. **Proper way:** B1's hub, or TES with service tasks.

### H11

**Sites are a static map in the WES's environment, and tasks are pinned by a TES's URL.** The tag `gateway.backends` does what's needed, but ties a client to an address. A site's `backend` in the sites file pins it by proTES's identifier of its TES instead, which only moves the static map into proTES's configuration. **Proper way:** [Cloud Registry](https://github.com/elixir-cloud-aai/cloud-registry) for what exists, and a routing plugin of proTES by site or by where the data is.

### H14

**Time limits are a `timeout` around the client (30 minutes) and constants in the WES.** Clients retry forever otherwise. **Proper way:** a limit on the task that its backend enforces, which isn't in TES.

### H15

**Tasks end because the admin API shuts the federation down.** A client's exit code says nothing about the job: only the WES knows that. **Proper way:** participants tied to a job, as NVFlare's job launchers do.

### H18

**Any site lost means a failed run** ([T6](../tests/t6-site-loss.md)), and sites never rejoin. `min_clients` is the number of sites, and tasks aren't retried. **Proper way:** let the job tolerate a lost site, by setting `min_clients` and timeouts of the workflow according to what the study needs, and restart a lost client.

## WES

### H8

**`NVFLARE` and `FEDAVG` are invented workflow types, and `workflow_url` is the name of a job or workload in the image.** No uploads, so users can't bring code. **Proper way:** a registered type, jobs from TRS, signed and versioned, which sites can review.

### H17

**Task states are in `system_logs` of `task_logs`,** and `outputs` holds relative URLs and the job's status. **Proper way:** full TES records in the fields of the WES specification, and a real outputs location.

## Data and privacy

### H12

**The test's user compares models using the data of all sites** (`tests/e2e.py` reads the test set directly). Fine for synthetic data, and against the whole idea otherwise. **Proper way:** evaluate at each site, or on a separate public set.

### H13

**A site's data is a `file://` URL into Funnel's container, or a [public URL](../setup/real-sites.md#the-test-set) at the event, and the WES chooses it.** **Proper way:** an identifier that only resolves at the site, as with DRS, and access decided by the site.

### H16

**No privacy filters, no job approval.** Model weights go to the server unprotected, apart from TLS, and sites run whatever job comes. **Proper way:** NVFlare's filters, such as differential privacy or homomorphic encryption, and its [site policies](../about/references.md#nvflare) for approving jobs.

### H24

**A plain FedAvg run (`FEDAVG`, [C4](options.md#c4-fedavg-as-a-plain-workflow)) passes the model and the updates through task records.** Each round's task gets the current model as the `content` of an input, and prints its update, the weights after training and the site's number of rows, to its output, which the WES reads from the TES of the site. No token, key or link is in a record, and no participant listens anywhere. But the records stay at each site's TES after the run, and TES has no way to delete a task: anyone who can read them (the site's operators, the WES's identity at that TES, and with no authentication, as on the local Funnels, anyone who can reach it) can read every round's model and that site's update. The WES sees each site's update, unmasked, and knows its number of rows. For a model as small as this logistic regression, an update tells a lot about the data it came from. A site, in turn, could send any update it likes: the WES only checks that it's well formed and within bounds, not that it's honest. That includes its number of rows, which sets its weight in the average: one site that claims many rows all but sets the model. **Proper way:** NVFlare's filters ([H16](#h16)), or secure aggregation, so that the aggregator only sees the sum; updates through storage that the site controls, with outputs the site can delete; and robust aggregation against bad updates, if sites can't trust each other.

## The testbed itself

### H19

**Two "sites" on one laptop.** They share a kernel, a Docker daemon and an image store. Docker networks without a route stand in for firewalls. **Proper way:** [real sites](../setup/real-sites.md).

### H20

**A loose image.** One image holds all participants, the WES and the tests, on Python 3.12, with version ranges for most packages. Pushed to Docker Hub by CI, as `dev` and `sha-<commit>`, without scans or signatures, with only the default build provenance. **Proper way:** separate images, locked dependencies, and signing, as in the other repositories of the organization.

**Update:** releases (`X.Y.Z`, from version tags) are scanned for fixable critical and high vulnerabilities, signed with Sigstore and attested, as in the other repositories of the organization ([Releasing](../about/index.md#releasing)). It's still one image for all, with version ranges, and the images of `dev` stay unscanned and unsigned.

### H21

**Light process.** A quick proof of concept, by decision: no reviews by other tools and no coverage target. Conventions of the organization apply only to CI and commits.

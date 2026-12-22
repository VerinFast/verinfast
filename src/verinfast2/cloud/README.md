# cloud/

AWS, Azure and GCP behind one provider protocol.

| File | What |
| ---- | ---- |
| `base.py` | the `CloudProvider` protocol and `provider_for()` |
| `aws.py` | Amazon Web Services |
| `azure.py` | Azure |
| `gcp.py` | Google Cloud |

## Six artifacts per account

`costs`, `instances`, `utilization`, `storage`, and — new in v2 —
`user_activity` and `load_balancers`.

Those last two matter: ATD v3 has already shipped the ingest routes, models,
migration and widgets for both, and they stay empty until this agent produces
them. They are the one piece of net-new collection work in v2.

## Why a protocol

v1 dispatched through a 150-line `if provider == "aws": ... if == "azure": ...`
chain inside `Agent.scanCloud`, wrapped in one bare `except:` that made a
credential error and a parse error look identical. Adding a provider or an
artifact meant editing that chain. Here it is additive.

## AWS moves to boto3

v1 shells out to the `aws` CLI with `shell=True` and a config-supplied profile
name interpolated into the command string. `boto3` is already a dependency,
so the shell-out buys nothing and costs an injection surface.

## Current state

| | `costs` | `instances` | `utilization` | `storage` | `user_activity` | `load_balancers` |
| --- | --- | --- | --- | --- | --- | --- |
| **aws** | skipped | skipped | skipped | skipped | **collected** | **collected** |
| **azure** | skipped | skipped | skipped | skipped | skipped | skipped |
| **gcp** | skipped | skipped | skipped | skipped | skipped | skipped |

"Skipped" is a real `ArtifactResult` with `Outcome.SKIPPED` and a reason, not
an exception and not an empty success. A scan of an Azure account today
returns six results saying nobody has written these yet — which is a
different answer from six saying the account has nothing, and `F18` is the
requirement that they never look alike.

The four ported artifacts say `not ported from v1 yet`; GCP costs says
something else, because v1 collected no GCP costs at all and "not ported"
would misdescribe why it is empty.

## The region sweep

Both AWS collectors are regional, so both sweep every region the installed
botocore reports for the service — read from its bundled endpoint data, no
call and no network, rather than the hardcoded list v1 carried, which silently
stops covering any region added after it was written.

A region that refuses is normal, not exceptional: opt-in regions return
`AuthFailure` for accounts that have not enabled them. So a per-region error
is recorded and the sweep continues, and the artifact is `FAILED` only if
*every* region failed. One disabled region must not turn a good inventory into
no inventory; equally, an inventory where every call raised is not an account
with no load balancers.

## Result helpers

`base.py` exports `ok()`, `skipped()` and `failed()`. Providers build results
through them so the three cannot drift into three spellings of "this didn't
run", and so the `F18` distinction stays visible at this layer.

## Known gaps

- `target_count` is left unset for ALB/NLB. A real count means describing
  every target group and then every group's health — two more calls per
  balancer per region — and ATD's column is nullable with the widget reading
  absent as unknown. Classic ELBs report it for free, from `Instances`.
- Classic ELBs have no ARN, so their `id` is `classic/<region>/<name>`. Names
  are only unique within a region, and the ATD upsert key is
  `(report, provider, account, remote_id)` — unqualified, two same-named
  balancers in two regions would collapse onto one row.

## Unknown is not empty

Three fields carry "nobody knows" as a distinct value from "there are none",
because each one was conflated at least once and each conflation produced a
confidently wrong answer rather than a missing one:

- **`listeners`** — `[]` means the API answered and the balancer has no
  listeners; `None` means `describe_listeners` could not be read. Returning
  `[]` for both reported an HTTP-only balancer as having no listeners, which
  is the exact question the field exists to answer.
- **`success`** on a user-activity row — read from the *absence* of
  `errorCode` in the embedded `CloudTrailEvent` JSON. An unparseable payload
  yields an empty dict, which also has no `errorCode`, so a failed console
  sign-in whose payload was truncated read as a successful one. It is `None`
  when the payload did not parse.
- **A region's answer** — one API refusing costs only its own rows. The v2 and
  classic balancer APIs are collected independently; a region counts as
  refusing only when *both* refuse.

## Account attribution

Nothing else in the AWS path reads `account.account`: rows are filed under
whatever the config said, and credentials come from the `profile` named beside
it. A profile that has been renamed, rotated onto another account or assumed
into a different role therefore files one account's data under another
account's id — and since ATD upserts cloud rows on
`(report_id, provider, account, remote_id)`, the mix is permanent and silent.
It is v1's `D4` mislabelling one layer down.

So each sweep checks `sts:GetCallerIdentity` against the configured id and
returns `FAILED` on a definite mismatch. **Cannot-verify is not a mismatch**:
a session with no `sts` client (every injected test fake) and a policy that
denies the call both leave the question open and must still collect.

## Files

Cloud artifacts are written through `Scanner._write_cloud`, which wraps the
rows in `transport.payloads.cloud_envelope` so the file on disk is the upload
payload. `ArtifactResult.data` stays the plain row list, because that is what
a library caller wants.

## Azure

Six artifacts, all collected. `azure_clients.py` builds the SDK clients behind
one injectable seam and carries two pieces worth knowing about:

- **`RegionalMetrics`** — `azure-monitor-query` 2.0.0 removed
  `MetricsQueryClient`; metrics now ship as `azure-monitor-querymetrics`, whose
  client is bound to a *regional* data-plane host. One client can no longer
  serve a subscription, so one is kept per region and callers keep the
  one-resource-at-a-time shape.
- **`CostQuery`** — Cost Management over its REST API, with a token from the
  same credential as everything else. There is no `azure-mgmt-costmanagement`
  in this project's dependencies and the `az` CLI is not used.

`user_activity` is the **Activity Log**: control-plane operations, who created
or deleted what. Entra ID sign-in logs are a different store and need
Microsoft Graph, so they are not collected and each row says so.

## GCP

Five artifacts collected; costs deliberately not. Instances come from
`aggregated_list`, so every zone the API reports is covered in one walk.
`user_activity` reads the admin-activity audit log and needs
**`google-cloud-logging`**, an optional install: absent it, the artifact skips
naming the package. Costs stay uncollected because billing arrives through a
customer-configured BigQuery export rather than a project API — v1 collected
none either, and the skip says that rather than "not ported".

## The instances/utilization pair

Both providers collect VMs once, memoised per subscription or project, and
`utilization` measures what that walk found. So `models.CLOUD_ARTIFACTS` must
keep `instances` ahead of `utilization`; a test pins it. Asking for
utilization alone returns a SKIPPED result saying instances were not
collected, which is a reason rather than an empty series.

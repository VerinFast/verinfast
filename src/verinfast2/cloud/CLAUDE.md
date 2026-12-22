# cloud/ — Claude notes

- **Return, don't raise** — same rule as `scanners/`. One artifact failing
  must not lose the other five, and "no credentials" must be distinguishable
  from "the API returned something we couldn't parse" (`F19`, `N10`).
- **No `shell=True` with interpolated values.** The v1 AWS cost command builds
  a shell string containing a config-supplied profile name (`D9`, `S9`).
  Related: `utils.std_exec` falls back to `check_output(cmd, shell=True)` with
  a *list*, which on POSIX silently runs only `cmd[0]`.
- **Use `boto3` for AWS**, not the CLI. It already ships.
- **Label the upload source correctly.** v1 reported Azure *and* GCP
  utilization uploads as coming from AWS (`D4`). Log-only, but it makes a
  cloud scan unreadable in the logs.
- **`user_activity` and `load_balancers` are new work, not a port.** Nothing
  in v1 produces them. Sources: CloudTrail / Azure sign-in + audit logs / GCP
  admin activity logs; and ELB-ALB-NLB / Azure LB + App Gateway / GCP
  forwarding rules (`F8`).
- The cloud envelope is fixed by ATD:
  `{"metadata": {"provider", "account"}, "data": [...]}`, upserted on
  `(report_id, provider, account, remote_id)`.
- v1 collected no GCP costs at all. If you add them, say so — it changes what
  a GCP report contains.
- The SDKs are moving behind extras (`[aws]`, `[azure]`, `[gcp]`), so don't
  import one at module scope in shared code.
- **Build results with `base.ok()` / `skipped()` / `failed()`**, not by hand.
  Three providers spelling "this didn't run" three ways is how `F18` erodes.
- **A skip carries a reason, always, and the reason must be true.** GCP
  costs must not say "not ported" — v1 never collected them; billing needs a
  customer-configured BigQuery export. A missing SDK is a skip naming the
  package, not a FAILED: nothing was tried, so nothing failed.
- **Regional sweeps tolerate a refusing region and fail only when all of them
  refuse.** Opt-in regions return `AuthFailure` routinely. One region must not
  cost the inventory; every region failing must not read as an empty one.
- **Get regions from `session.get_available_regions(service)`**, not a literal
  list. v1's hardcoded list stopped covering new regions the day it was
  written, and it never said so.
- **`available()` answers, never raises.** `importlib.util.find_spec` raises
  when a *parent* package is absent (no `azure`, no `google` at all), which is
  the ordinary case — catch it. The orchestrator calls this before it can
  report anything, so a raise here loses all six artifacts.
- **The tests inject a session; they never reach a cloud.** `AwsProvider`
  takes a `session_factory` for exactly this. Note the suite is run both with
  and without the SDKs installed — CI installs `.[dev]` and has boto3, a lean
  dev venv does not — so never let a test's outcome depend on which.
- **Unknown is not empty, in three places.** `listeners` is `None` when
  `describe_listeners` could not be read and `[]` only when it answered with
  none — returning `[]` for both reported an HTTP-only balancer as having no
  listeners, the one question the field exists for. `success` on a
  user-activity row is `None` when the embedded `CloudTrailEvent` JSON did not
  parse, because it is read from the *absence* of `errorCode` and an empty
  dict has no `errorCode` either. And a region counts as refusing only when
  **both** balancer APIs refuse: building the v2 and classic lists in one
  expression meant a throttled classic call discarded the ALB rows already
  read (`F18`).
- **Check the credentials belong to the configured account.** Nothing else in
  the AWS path reads `account.account`, so a profile rotated onto another
  account files its data under the configured id, permanently, via ATD's
  `(report, provider, account, remote_id)` upsert — `D4` one layer down. A
  definite mismatch is `FAILED`; **cannot-verify is not a mismatch**, since
  every injected test session and any policy denying `sts:GetCallerIdentity`
  lands there and must still collect.
- **Cloud artifacts are written too, and wrapped.** `_write` is called from
  `_scan_target`, so `_scan_cloud` needs its own call or a cloud scan with an
  `output_dir` writes nothing at all. It goes through `_write_cloud`, which
  applies `cloud_envelope` so the file on disk is the upload payload while
  `result.data` stays the plain rows.
- **Never port v1's Azure cost path.** It set
  `ssl.SSLContext.verify_mode` to `CERT_OPTIONAL` **as a property on the
  class**, disabling certificate verification for every TLS connection in the
  process — the result uploads included — then shelled out to
  `az account set --subscription <id>` with `shell=True` and read its bearer
  token from stdout (`D9`, `S9`). `azure_clients.CostQuery` gets a token from
  the same credential as every other client and posts over verified HTTPS.
- **`instances` and `utilization` are two artifacts over one walk.** Both
  Azure and GCP memoise the instance walk **keyed by subscription/project**,
  because `utilization` measures what `instances` found. Two consequences:
  never make the memo bare (v1's GCP collector kept a module-level list, so a
  second project inherited the first's metrics — `D5`), and never reorder
  `models.CLOUD_ARTIFACTS` so `utilization` precedes `instances`, or it skips
  with "instances were not collected". A test pins that order.
- **Windows are computed per call.** v1's GCP collector built its
  `TimeInterval` from `time.time()` at *module* scope, so "the last 30 days"
  was measured from whenever the module was imported — process start, in
  ATD's worker.
- **Enumerate zones and regions from the API.** GCP's `aggregated_list`
  returns every zone's instances in one paginated walk; v1 looped a 114-line
  hardcoded zone list, which never covered a new zone and paid a call for
  every dead one.
- **Unknown is not empty here either.** An Azure storage account whose
  container list could not be read, and a GCP bucket whose IAM policy could
  not be read, both report `public: None` — `False` would assert the thing is
  definitely not public.
- **`user_activity` is narrower than it sounds, on both clouds.** Azure's
  Activity Log is control-plane operations only; **Entra ID sign-in logs need
  Microsoft Graph**, which is not a dependency, so the rows say so rather than
  implying a complete sign-in history. GCP's audit log needs
  **`google-cloud-logging`**, which is deliberately *not* a dependency — it
  pulls in four more packages including `opentelemetry-api`, and a low-trust
  agent should not carry a telemetry stack it does not use. Absent it, the
  artifact skips naming the package.
- **A GCP load balancer is not one object.** The forwarding rule is its
  address and port and is the enumerable half that carries the `id` ATD
  upserts on; the target proxy behind it decides the protocol.

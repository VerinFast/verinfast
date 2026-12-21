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
- **A skip carries a reason, always.** `not ported from v1 yet` for the four
  ported artifacts; something truthful for anything else. GCP costs must not
  say "not ported" — v1 never collected them.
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

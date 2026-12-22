"""Google Cloud cost and inventory collection.

Ports ``src/verinfast/cloud/gcp/`` and adds the two artifacts ATD has been
waiting on (`F8`).

Five things fixed on the way across:

- **No module-level mutable state.** v1 kept ``metrics = []`` at module scope
  and appended every instance's series to it, so a second GCP project in one
  report inherited the first's utilization — `D5`, the defect this rewrite
  exists to stop repeating. Here the walk is memoised per project, keyed.
- **The window is computed per scan, not at import.** v1 built its
  ``TimeInterval`` from ``time.time()`` at module level, so in a long-running
  process the "last 30 days" was measured from whenever the module was first
  imported. In ATD's worker that is process start.
- **Zones come from the API.** v1 carried a 114-line hardcoded zone list and
  looped over every entry, so a zone added after it was written was never
  scanned and every dead zone cost a call. ``aggregated_list`` returns every
  zone's instances in one paginated walk.
- **No ``gcloud`` shell-out for bucket sizes.** v1 ran ``gcloud storage du``
  through ``std_exec``, which falls back to ``check_output(cmd, shell=True)``
  with a *list* — on POSIX that runs only ``cmd[0]``. The monitoring API
  already carries ``total_bytes``, which v1 also queried.
- **A malformed instance is reported, not dropped.** v1 caught only
  ``KeyError`` around the row build, while its own ``nic = "n/a"`` fallback
  guaranteed an ``AttributeError`` one line later — so a VM with no network
  interface took the whole zone's walk down with it.

## Costs

**v1 collected no GCP costs at all**, and neither does this. Billing data is
not on an API the agent can read with project credentials: it arrives through
a billing export into BigQuery that the customer has to configure. The
artifact is SKIPPED with that reason rather than "not ported from v1", which
would be a false account of why it is empty.
"""

from __future__ import annotations

import importlib.util
from typing import Any, Callable, Iterable

from verinfast2.cloud.base import failed, ok, skipped
from verinfast2.cloud.gcp_rows import (
    UTILIZATION_DAYS,
    _window,
    _activity_row,
    _apply_sizes,
    _bucket_row,
    _forwarding_row,
    _instance_row,
    _series_for,
)
from verinfast2.cloud.gcp_clients import (
    GcpClients,
    default_clients,
    logging_available,
)
from verinfast2.core.context import ScanContext
from verinfast2.models import Artifact, ArtifactResult, CloudAccount

#: The admin-activity audit log keeps 400 days by default; 90 matches the
#: other two providers so a report's three accounts cover the same span.
ACTIVITY_DAYS = 90

#: Why GCP costs are not collected. Not "not ported": v1 never had them.
NO_COSTS = (
    "no GCP costs: billing data requires a customer-configured BigQuery "
    "billing export, not a project API. v1 collected none either"
)

#: Why user activity may be unavailable.
NO_LOGGING = (
    "google-cloud-logging is not installed, so the admin-activity audit log "
    "cannot be read; install it to collect GCP user activity"
)


class GcpProvider:
    """Google Cloud cost and inventory collection."""

    name = "gcp"

    def __init__(
        self, client_factory: Callable[[str], GcpClients] | None = None
    ) -> None:
        """
        Args:
            client_factory: builds the SDK clients for a project. The seam the
                tests use: they hand in fakes and the collectors never reach
                Google, which is what lets this file be covered offline.
        """
        self._factory = client_factory or default_clients
        #: Instance walks, memoised per project. Keyed, never bare: v1's
        #: module-level list is exactly this bug (`D5`).
        self._instances: dict[str, list[dict[str, Any]]] = {}

    # -- Availability ---------------------------------------------------

    def available(self, ctx: ScanContext) -> bool:
        """Whether the Google Cloud SDKs are importable. Answers, never raises."""
        if self._factory is not default_clients:
            return True
        for module in ("google.cloud.compute_v1", "google.cloud.monitoring_v3"):
            try:
                if importlib.util.find_spec(module) is None:
                    return False
            except (ImportError, ValueError):
                return False
        return True

    # -- Collectors ------------------------------------------------------

    def costs(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Not collected. See the module docstring."""
        return skipped(Artifact.COSTS, account, NO_COSTS)

    def instances(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Every Compute Engine instance in the project, across all zones."""
        return self._collect(
            ctx, account, Artifact.INSTANCES, lambda c, a: self._walk(ctx, c, a)
        )

    def utilization(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Per-instance CPU, memory and disk over :data:`UTILIZATION_DAYS`."""
        return self._collect(ctx, account, Artifact.UTILIZATION, self._utilization)

    def storage(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Buckets, their size and whether any grants ``allUsers``."""
        return self._collect(ctx, account, Artifact.STORAGE, self._storage)

    def user_activity(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Admin-activity audit log entries.

        Needs ``google-cloud-logging``, which is an optional extra: see
        :mod:`verinfast2.cloud.gcp_clients`.
        """
        return self._collect(ctx, account, Artifact.USER_ACTIVITY, self._activity)

    def load_balancers(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Forwarding rules — regional and global, collected independently."""
        return self._collect(ctx, account, Artifact.LOAD_BALANCERS, self._balancers)

    # -- Internals -------------------------------------------------------

    def _collect(
        self,
        ctx: ScanContext,
        account: CloudAccount,
        artifact: Artifact,
        collect: Callable[[GcpClients, CloudAccount], list[dict[str, Any]]],
    ) -> ArtifactResult:
        try:
            clients = self._factory(account.account)
        except ImportError as exc:
            # The SDK is not installed. Nothing was tried, so nothing failed:
            # this is a skip with a reason. The orchestrator normally catches
            # it first via `available()`, but a provider called directly --
            # by a library caller, or a test -- must answer the same way.
            return skipped(artifact, account, f"SDK not installed: {exc}")
        except Exception as exc:
            return failed(artifact, account, f"{type(exc).__name__}: {exc}")
        try:
            rows = collect(clients, account)
        except _Unavailable as exc:
            return skipped(artifact, account, str(exc))
        except Exception as exc:
            ctx.log.debug("gcp %s failed: %s", artifact.value, exc)
            return failed(artifact, account, f"{type(exc).__name__}: {exc}")
        return ok(artifact, account, rows)

    def _walk(
        self, ctx: ScanContext, clients: GcpClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        cached = self._instances.get(account.account)
        if cached is not None:
            return cached
        if clients.instances is None:
            raise _Unavailable("no compute client for this project")
        rows: list[dict[str, Any]] = []
        for zone, instance in _aggregated_instances(clients, account.account):
            rows.append(_instance_row(instance, zone))
        self._instances[account.account] = rows
        return rows

    def _utilization(
        self, clients: GcpClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        if clients.monitoring is None:
            raise _Unavailable("no monitoring client for this project")
        instances = self._instances.get(account.account)
        if instances is None:
            raise _Unavailable(
                "instances were not collected, so there is nothing to measure"
            )
        start, end = _window(account, UTILIZATION_DAYS)
        return [
            {
                "id": instance["id"],
                "metrics": _series_for(
                    clients, account.account, instance.get("name"), start, end
                ),
            }
            for instance in instances
        ]

    def _storage(
        self, clients: GcpClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        if clients.storage is None:
            raise _Unavailable("no storage client for this project")
        buckets: dict[str, dict[str, Any]] = {}
        for bucket in clients.storage.list_buckets():
            buckets[bucket.name] = _bucket_row(bucket)
        _apply_sizes(clients, account, buckets)
        return list(buckets.values())

    def _activity(
        self, clients: GcpClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        if clients.logging is None:
            raise _Unavailable(
                NO_LOGGING
                if not logging_available()
                else "no logging client for this project"
            )
        start, end = _window(account, ACTIVITY_DAYS)
        query = (
            'logName:"cloudaudit.googleapis.com%2Factivity" '
            f'AND timestamp >= "{start.isoformat()}" '
            f'AND timestamp <= "{end.isoformat()}"'
        )
        return [
            _activity_row(entry)
            for entry in clients.logging.list_entries(filter_=query)
        ]

    def _balancers(
        self, clients: GcpClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        if clients.forwarding_rules is None and clients.global_forwarding_rules is None:
            raise _Unavailable("no compute client for this project")
        rows: list[dict[str, Any]] = []
        failures: list[str] = []

        if clients.forwarding_rules is not None:
            try:
                for scope, rule in _aggregated(
                    clients.forwarding_rules, account.account, "forwarding_rules"
                ):
                    rows.append(_forwarding_row(rule, _region_of(scope)))
            except Exception as exc:
                failures.append(f"regional: {type(exc).__name__}: {exc}")

        if clients.global_forwarding_rules is not None:
            try:
                for rule in clients.global_forwarding_rules.list(
                    project=account.account
                ):
                    rows.append(_forwarding_row(rule, "global"))
            except Exception as exc:
                failures.append(f"global: {type(exc).__name__}: {exc}")

        if len(failures) == 2:
            raise RuntimeError("; ".join(failures))
        return rows


class _Unavailable(Exception):
    """A client this collector needs was not supplied, or an optional package
    is missing. A skip with a reason, not a failure: nothing was tried, so
    nothing failed (`F18`)."""


# -- Walks ----------------------------------------------------------------------


def _aggregated(client: Any, project: str, key: str) -> Iterable[tuple[str, Any]]:
    """Yield ``(scope, item)`` from an ``aggregated_list`` response.

    The response is a mapping of scope name (``zones/us-central1-a``,
    ``regions/us-central1``) to a bucket holding the items under *key* plus a
    ``warning`` for scopes with none.
    """
    for scope, bucket in client.aggregated_list(project=project):
        for item in getattr(bucket, key, None) or []:
            yield scope, item


def _aggregated_instances(
    clients: GcpClients, project: str
) -> Iterable[tuple[str, Any]]:
    """Yield ``(zone, instance)`` for every instance in the project."""
    for scope, instance in _aggregated(clients.instances, project, "instances"):
        yield _zone_of(scope), instance


def _zone_of(scope: str) -> str:
    """``zones/us-central1-a`` → ``us-central1-a``."""
    return scope.split("/")[-1] if scope else ""


def _region_of(scope: str) -> str:
    """``regions/us-central1`` → ``us-central1``."""
    return scope.split("/")[-1] if scope else ""

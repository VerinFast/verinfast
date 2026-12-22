"""Azure cost and inventory collection.

Ports ``src/verinfast/cloud/azure/`` and adds the two artifacts ATD has been
waiting on (`F8`).

Four things fixed on the way across:

- **No shell, no CLI, no disabled TLS.** v1's cost collector set
  ``ssl.SSLContext.verify_mode`` to ``CERT_OPTIONAL`` as a class property —
  turning off certificate verification for every TLS connection in the
  process, the result uploads included — then ran ``az account set
  --subscription <id>`` through ``shell=True`` with the id interpolated, and
  read its bearer token out of the CLI's stdout (`D9`, `S9`). The query here
  goes over HTTPS with a token from the same credential every other client
  uses. See :class:`~verinfast2.cloud.azure_clients.CostQuery`.
- **``instances`` and ``utilization`` are two artifacts, collected once.** v1
  produced both from one ``get_instances`` call that wrote a second file by
  hand. Here they are separate methods over one memoised VM walk, keyed by
  subscription — never keyed on nothing, which is how a second account reuses
  the first's inventory.
- **A VM whose network interface cannot be read is still reported.** v1 built
  the whole row inside one ``try`` and ``continue``d on any exception, so a
  VM with no IP configuration was dropped silently rather than reported
  without its subnet. Worse, ``vnet_name`` was only ever assigned inside the
  per-NIC loop, so an empty NIC list raised ``NameError`` into that same
  handler (`F18`).
- **No region guessing.** ``normalize_region`` handles the SDK reporting
  ``eastus`` from some operations and ``East US`` from others.

## What `user_activity` covers, and what it does not

Azure splits the audit trail in two. The **Activity Log** — control-plane
operations, who created or deleted what — comes from ``azure-mgmt-monitor``
and is what this collects. **Entra ID sign-in logs** need Microsoft Graph,
which is not a dependency of this project, so they are *not* collected and
the rows say so rather than implying a complete sign-in history.
"""

from __future__ import annotations

import datetime
import importlib.util
from typing import Any, Callable

from verinfast2.cloud.azure_clients import AzureClients, default_clients
from verinfast2.cloud.azure_rows import (
    _activity_row,
    _balancer_row,
    _cost_row,
    _cpu_series,
    _gateway_row,
    _instance_row,
    _storage_row,
)
from verinfast2.cloud.base import failed, ok, skipped
from verinfast2.core.context import ScanContext
from verinfast2.models import Artifact, ArtifactResult, CloudAccount

#: The Activity Log keeps 90 days. Asking for more returns nothing older, so
#: an unbounded default would look like a window that lies about its span.
ACTIVITY_DAYS = 90


class AzureProvider:
    """Azure cost and inventory collection."""

    name = "azure"

    def __init__(
        self, client_factory: Callable[[str], AzureClients] | None = None
    ) -> None:
        """
        Args:
            client_factory: builds the SDK clients for a subscription. The
                seam the tests use: they hand in fakes and the collectors
                never reach Azure, which is what lets this file be covered by
                an offline suite.
        """
        self._factory = client_factory or default_clients
        #: VM walks, memoised per subscription. Keyed, not bare: two
        #: subscriptions in one report must not share an inventory.
        self._vms: dict[str, list[dict[str, Any]]] = {}

    # -- Availability ---------------------------------------------------

    def available(self, ctx: ScanContext) -> bool:
        """Whether the Azure SDKs are importable.

        Answers, never raises: ``find_spec`` raises rather than returning None
        when a *parent* package is missing, which is the ordinary case here —
        no ``azure`` namespace at all.
        """
        if self._factory is not default_clients:
            return True
        for module in ("azure.identity", "azure.mgmt.compute"):
            try:
                if importlib.util.find_spec(module) is None:
                    return False
            except (ImportError, ValueError):
                return False
        return True

    # -- Collectors ------------------------------------------------------

    def costs(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Daily cost by service, from Cost Management."""
        return self._collect(ctx, account, Artifact.COSTS, self._costs)

    def instances(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Every virtual machine in the subscription."""
        return self._collect(
            ctx, account, Artifact.INSTANCES, lambda c, a: self._walk_vms(ctx, c, a)
        )

    def utilization(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Per-VM CPU over :data:`UTILIZATION_DAYS`."""
        return self._collect(ctx, account, Artifact.UTILIZATION, self._utilization)

    def storage(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Storage accounts, their used capacity and whether any container is
        publicly readable."""
        return self._collect(ctx, account, Artifact.STORAGE, self._storage)

    def user_activity(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Control-plane operations from the Activity Log.

        Not sign-in events: those live in Entra ID and need Microsoft Graph,
        which this project does not depend on. See the module docstring.
        """
        return self._collect(ctx, account, Artifact.USER_ACTIVITY, self._activity)

    def load_balancers(self, ctx: ScanContext, account: CloudAccount) -> ArtifactResult:
        """Load Balancers and Application Gateways.

        Two independent APIs, collected independently: one refusing must not
        discard the other's rows, the same rule AWS's two balancer APIs
        follow.
        """
        return self._collect(ctx, account, Artifact.LOAD_BALANCERS, self._balancers)

    # -- Internals -------------------------------------------------------

    def _collect(
        self,
        ctx: ScanContext,
        account: CloudAccount,
        artifact: Artifact,
        collect: Callable[[AzureClients, CloudAccount], list[dict[str, Any]]],
    ) -> ArtifactResult:
        """Build the clients, run *collect*, and return rather than raise."""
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
            ctx.log.debug("azure %s failed: %s", artifact.value, exc)
            return failed(artifact, account, f"{type(exc).__name__}: {exc}")
        return ok(artifact, account, rows)

    def _costs(
        self, clients: AzureClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        if clients.cost is None:
            raise _Unavailable("no Cost Management client for this subscription")
        start, end = _window(account, ACTIVITY_DAYS)
        rows = clients.cost.rows(account.account, start.date(), end.date())
        return [row for row in (_cost_row(raw) for raw in rows) if row]

    def _walk_vms(
        self, ctx: ScanContext, clients: AzureClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        """Every VM as an ATD instance row, memoised per subscription."""
        cached = self._vms.get(account.account)
        if cached is not None:
            return cached
        if clients.compute is None:
            raise _Unavailable("no compute client for this subscription")
        rows: list[dict[str, Any]] = []
        for vm in clients.compute.virtual_machines.list_all():
            rows.append(_instance_row(ctx, clients, vm))
        self._vms[account.account] = rows
        return rows

    def _utilization(
        self, clients: AzureClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        if clients.metrics is None:
            raise _Unavailable("no metrics client for this subscription")
        vms = self._vms.get(account.account)
        if vms is None:
            raise _Unavailable(
                "instances were not collected, so there is nothing to measure"
            )
        rows = []
        for vm in vms:
            rows.append(
                {
                    "id": vm["id"],
                    "metrics": _cpu_series(clients.metrics, vm["id"], vm.get("region")),
                }
            )
        return rows

    def _storage(
        self, clients: AzureClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        if clients.storage is None or clients.resource is None:
            raise _Unavailable("no storage client for this subscription")
        rows = []
        for group in clients.resource.resource_groups.list():
            accounts = clients.storage.storage_accounts.list_by_resource_group(
                resource_group_name=group.name
            )
            for storage_account in accounts:
                rows.append(_storage_row(clients, group.name, storage_account))
        return rows

    def _activity(
        self, clients: AzureClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        if clients.monitor is None:
            raise _Unavailable("no monitor client for this subscription")
        start, end = _window(account, ACTIVITY_DAYS)
        query = (
            f"eventTimestamp ge '{start.isoformat()}' and "
            f"eventTimestamp le '{end.isoformat()}'"
        )
        return [
            _activity_row(event)
            for event in clients.monitor.activity_logs.list(filter=query)
        ]

    def _balancers(
        self, clients: AzureClients, account: CloudAccount
    ) -> list[dict[str, Any]]:
        if clients.network is None:
            raise _Unavailable("no network client for this subscription")
        rows: list[dict[str, Any]] = []
        failures: list[str] = []
        for attribute, builder in (
            ("load_balancers", _balancer_row),
            ("application_gateways", _gateway_row),
        ):
            try:
                api = getattr(clients.network, attribute)
                rows.extend(builder(item) for item in api.list_all())
            except Exception as exc:
                failures.append(f"{attribute}: {type(exc).__name__}: {exc}")
        if len(failures) == 2:
            raise RuntimeError("; ".join(failures))
        return rows


class _Unavailable(Exception):
    """A client this collector needs was not supplied. A skip, not a failure:
    nothing was tried, so nothing failed (`F18`)."""


# -- Windows -------------------------------------------------------------------


def _window(
    account: CloudAccount, days: int
) -> tuple[datetime.datetime, datetime.datetime]:
    """The collection window, as timezone-aware UTC datetimes.

    Config dates are bare (``YYYY-MM-DD``) and are pinned to midnight UTC
    rather than handed to something that fills in the current time of day —
    the trap `D42` records in the git window.
    """
    utc = datetime.timezone.utc
    end = (
        datetime.datetime.combine(account.end, datetime.time.min, tzinfo=utc)
        if account.end
        else datetime.datetime.now(utc)
    )
    start = (
        datetime.datetime.combine(account.start, datetime.time.min, tzinfo=utc)
        if account.start
        else end - datetime.timedelta(days=days)
    )
    return start, end

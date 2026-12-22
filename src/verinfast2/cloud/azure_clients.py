"""The Azure SDK clients one subscription's collectors need.

Separated from :mod:`verinfast2.cloud.azure` for two reasons: the collectors
stay under the folder's 500-line rule, and the SDK construction sits behind a
single seam the tests replace. Nothing in the collectors imports an
``azure.*`` module; they reach everything through :class:`AzureClients`.

**The SDKs are imported inside the factory, never at module scope.** The
clouds are moving behind extras and ``cloud/__init__`` imports all three
providers, so a GCP-only scan must not need ``azure-mgmt-*`` installed to
start.

## The metrics endpoint is regional

``azure-monitor-query`` 2.0.0 removed ``MetricsQueryClient``; the metrics half
ships separately as ``azure-monitor-querymetrics``, and its ``MetricsClient``
is built against a *regional* data-plane host
(``https://<region>.metrics.monitor.azure.com``) rather than the single
control-plane host. One client can no longer serve a whole subscription, so
:class:`RegionalMetrics` keeps one per region and hands callers back the
one-resource-at-a-time shape the collectors want.

Ported from ``src/verinfast/cloud/azure/metrics.py``, which is the one part of
v1's Azure code that was already right.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any, Sequence

#: Resources with no region of their own are queried through the global
#: endpoint.
GLOBAL_REGION = "global"

#: The control-plane host. Also the scope a management token is issued for.
MANAGEMENT_HOST = "management.azure.com"

#: Cost Management's API version. Pinned: an unpinned call gets whatever the
#: service defaults to, and the row order below depends on the version.
COST_API_VERSION = "2023-03-01"


def normalize_region(region: str | None) -> str:
    """An Azure location in the spelling the metrics endpoints use.

    The management SDKs report locations inconsistently — ``eastus`` from some
    operations, ``East US`` from others — while the endpoint host wants the
    compact lowercase form.
    """
    if not region or not region.strip():
        return GLOBAL_REGION
    return region.replace(" ", "").lower()


def metrics_endpoint(region: str | None) -> str:
    """The regional metrics data-plane endpoint for *region*."""
    return f"https://{normalize_region(region)}.metrics.monitor.azure.com"


class RegionalMetrics:
    """Queries one resource at a time, through its own region's endpoint.

    A ``MetricsClient`` is bound to one region, so one is built per region
    encountered and reused for every later resource in that region.
    """

    def __init__(self, credential: Any) -> None:
        self._credential = credential
        self._clients: dict[str, Any] = {}

    def client_for(self, region: str | None) -> Any:
        normalized = normalize_region(region)
        if normalized not in self._clients:
            from azure.monitor.querymetrics import MetricsClient

            self._clients[normalized] = MetricsClient(
                metrics_endpoint(normalized), self._credential
            )
        return self._clients[normalized]

    def query_resource(
        self,
        *,
        resource_id: str,
        region: str | None,
        metric_namespace: str,
        metric_names: Sequence[str],
        timespan: Any = None,
        granularity: datetime.timedelta | None = None,
        aggregations: Sequence[Any] | None = None,
    ) -> Any:
        """One resource in, one ``MetricsQueryResult`` out.

        Raises:
            ValueError: the service returned no result for this resource.
                Callers treat it as a failed lookup for that one resource.
        """
        results = self.client_for(region).query_resources(
            resource_ids=[resource_id],
            metric_namespace=metric_namespace,
            metric_names=list(metric_names),
            timespan=timespan,
            granularity=granularity,
            aggregations=aggregations,
        )
        if not results:
            raise ValueError(f"no metrics returned for {resource_id}")
        return results[0]

    def close(self) -> None:
        for client in self._clients.values():
            try:
                client.close()
            except Exception:  # noqa: BLE001 - closing must not fail a scan
                pass
        self._clients.clear()


class CostQuery:
    """Cost Management queries, over the REST API with an SDK token.

    There is no ``azure-mgmt-costmanagement`` in this project's dependencies,
    so the query goes to the REST endpoint directly. The token comes from the
    same ``DefaultAzureCredential`` every other client uses.

    v1 did this three ways that are not repeated here:

    - it set ``ssl.SSLContext.verify_mode`` to ``CERT_OPTIONAL`` **as a
      property on the class**, disabling certificate verification for every
      TLS connection in the process, including the uploads;
    - it ran ``az account set --subscription <id>`` through ``shell=True``
      with the id interpolated into the string (`D9`, `S9`);
    - it read the bearer token out of ``az account get-access-token``'s
      stdout, which needs the CLI installed and logged in.
    """

    def __init__(self, credential: Any) -> None:
        self._credential = credential

    def rows(
        self, subscription: str, start: datetime.date, end: datetime.date
    ) -> list[list[Any]]:
        """The raw ``properties.rows`` for a daily cost-by-service query."""
        import httpx

        token = self._credential.get_token(f"https://{MANAGEMENT_HOST}/.default")
        body = {
            "type": "ActualCost",
            "timeframe": "custom",
            "timePeriod": {"from": str(start), "to": str(end)},
            "dataset": {
                "granularity": "Daily",
                "aggregation": {"totalCost": {"name": "PreTaxCost", "function": "Sum"}},
                "grouping": [{"type": "Dimension", "name": "ServiceName"}],
            },
        }
        response = httpx.post(
            f"https://{MANAGEMENT_HOST}/subscriptions/{subscription}"
            f"/providers/Microsoft.CostManagement/query",
            params={"api-version": COST_API_VERSION},
            headers={"Authorization": f"Bearer {token.token}"},
            json=body,
            timeout=60.0,
        )
        response.raise_for_status()
        payload = response.json()
        if "error" in payload:
            raise RuntimeError(str(payload["error"]))
        return list((payload.get("properties") or {}).get("rows") or [])


@dataclass
class AzureClients:
    """Everything the Azure collectors reach for, in one injectable object.

    Every field defaults to ``None`` so a test supplies only what the
    collector under test uses. A collector that needs a client it was not
    given reports that as a failure rather than raising.
    """

    subscription: str = ""
    compute: Any = None
    network: Any = None
    storage: Any = None
    resource: Any = None
    monitor: Any = None
    metrics: Any = None
    cost: Any = None
    _opened: list = field(default_factory=list, repr=False)

    def close(self) -> None:
        if self.metrics is not None and hasattr(self.metrics, "close"):
            try:
                self.metrics.close()
            except Exception:  # noqa: BLE001
                pass


def default_clients(subscription: str) -> AzureClients:
    """Build the real SDK clients for *subscription*.

    Credentials are ambient: ``DefaultAzureCredential`` reads the environment,
    a managed identity or the developer's own login, in that order. Nothing
    here stores or logs one.
    """
    from azure.identity import DefaultAzureCredential
    from azure.mgmt.compute import ComputeManagementClient
    from azure.mgmt.monitor import MonitorManagementClient
    from azure.mgmt.network import NetworkManagementClient
    from azure.mgmt.resource.resources import ResourceManagementClient
    from azure.mgmt.storage import StorageManagementClient

    credential = DefaultAzureCredential()
    return AzureClients(
        subscription=subscription,
        compute=ComputeManagementClient(credential, subscription_id=subscription),
        network=NetworkManagementClient(credential, subscription_id=subscription),
        storage=StorageManagementClient(credential, subscription_id=subscription),
        resource=ResourceManagementClient(credential, subscription_id=subscription),
        monitor=MonitorManagementClient(credential, subscription_id=subscription),
        metrics=RegionalMetrics(credential),
        cost=CostQuery(credential),
    )

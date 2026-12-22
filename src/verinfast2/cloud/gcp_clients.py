"""The Google Cloud clients one project's collectors need.

Separated from :mod:`verinfast2.cloud.gcp` so the collectors stay under the
folder's 500-line rule and the SDK construction sits behind one seam the tests
replace. Nothing in the collectors imports a ``google.*`` module.

**The SDKs are imported inside the factory, never at module scope** — the
clouds are moving behind extras and ``cloud/__init__`` imports all three
providers.

## Cloud Logging is optional

``user_activity`` reads the admin-activity audit log, which needs
``google-cloud-logging``. That package is **not** a dependency of this
project: it pulls in four more, ``opentelemetry-api`` among them, and a
low-trust agent that runs inside a customer's perimeter should not carry a
telemetry stack it does not use. So the collector is written and works
wherever the package is installed, and reports a SKIPPED result naming the
missing package where it is not — which is a reason, not a silent empty
(`F18`). Install it with ``pip install google-cloud-logging`` if you want GCP
user activity.
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from typing import Any

#: The monitoring metric that carries a bucket's size.
BUCKET_SIZE_METRIC = "storage.googleapis.com/storage/total_bytes"

#: Per-instance utilization metrics, by the key ATD stores them under. The
#: ``agent.*`` two need the Ops Agent installed on the VM; absent it, the
#: series is simply empty, which is why a missing one is not an error.
INSTANCE_METRICS = {
    "cpu": "compute.googleapis.com/instance/cpu/utilization",
    "mem": "agent.googleapis.com/memory/percent_used",
    "hdd": "agent.googleapis.com/disk/percent_used",
}


def logging_available() -> bool:
    """Whether ``google-cloud-logging`` is importable. Answers, never raises."""
    try:
        return importlib.util.find_spec("google.cloud.logging_v2") is not None
    except (ImportError, ValueError):
        return False


@dataclass
class GcpClients:
    """Everything the GCP collectors reach for, in one injectable object.

    Every field defaults to ``None`` so a test supplies only what the
    collector under test uses; a collector that needs a client it was not
    given reports a skip rather than raising.
    """

    project: str = ""
    instances: Any = None
    zones: Any = None
    monitoring: Any = None
    storage: Any = None
    forwarding_rules: Any = None
    global_forwarding_rules: Any = None
    logging: Any = None

    def close(self) -> None:
        for client in (self.monitoring, self.storage):
            if client is not None and hasattr(client, "close"):
                try:
                    client.close()
                except Exception:  # noqa: BLE001 - closing must not fail a scan
                    pass


def default_clients(project: str) -> GcpClients:
    """Build the real SDK clients for *project*.

    Credentials are ambient: Application Default Credentials read the
    environment, a service account or the developer's own login. Nothing here
    stores or logs one.
    """
    from google.cloud import compute_v1, monitoring_v3, storage

    logging_client = None
    if logging_available():
        from google.cloud import logging_v2

        logging_client = logging_v2.Client(project=project)

    return GcpClients(
        project=project,
        instances=compute_v1.InstancesClient(),
        zones=compute_v1.ZonesClient(),
        monitoring=monitoring_v3.MetricServiceClient(),
        storage=storage.Client(project=project),
        forwarding_rules=compute_v1.ForwardingRulesClient(),
        global_forwarding_rules=compute_v1.GlobalForwardingRulesClient(),
        logging=logging_client,
    )

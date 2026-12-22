"""Azure API objects mapped onto ATD's wire shapes.

Split out of :mod:`verinfast2.cloud.azure` to keep both files under the
folder's 500-line rule. These are pure functions over SDK objects: every
field is read defensively with ``getattr``, because a VM whose instance view
or network interface could not be read is reported with those fields unknown
rather than dropped (`F18`, `F19`).
"""

from __future__ import annotations

import datetime
from typing import Any, Iterator

from verinfast2.cloud.azure_clients import AzureClients
from verinfast2.core.context import ScanContext

#: Azure Monitor's metric namespaces.
VM_NAMESPACE = "Microsoft.Compute/virtualMachines"
STORAGE_NAMESPACE = "Microsoft.Storage/storageAccounts"

#: The utilization window, and the resolution within it. v1 computed its
#: window at *import* time, so a long-running process asked for 30 days
#: measured from whenever the module happened to be loaded.
UTILIZATION_DAYS = 30
UTILIZATION_GRANULARITY = datetime.timedelta(hours=1)

#: Arm-based VM sizes. v1 tested ``"D2p" in hw or "E2p" in hw``, which misses
#: every other p-suffixed size; the suffix is what marks the family.
_ARM_MARKERS = ("ps_v5", "ps_v6", "pds_v5", "pds_v6", "pls_v5", "plds_v5")


# -- Row builders ---------------------------------------------------------------


def _cost_row(raw: Any) -> dict[str, Any] | None:
    """One Cost Management row, in ATD's cost shape.

    The service returns positional rows: cost, date, service name, currency.
    The date arrives as an 8-digit integer (``20240201``), which v1 reformatted
    with a regex; the same reformat is kept because ATD stores the string.
    """
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    date = str(raw[1])
    if len(date) == 8 and date.isdigit():
        date = f"{date[0:4]}-{date[4:6]}-{date[6:8]}"
    return {
        "Date": date,
        "Cost": str(raw[0]),
        "Group": raw[2],
        "Currency": raw[3],
    }


def _instance_row(ctx: ScanContext, clients: AzureClients, vm: Any) -> dict[str, Any]:
    """One VM in ATD's instance shape.

    Every lookup past the VM itself is optional: a VM whose instance view or
    network interface cannot be read is reported with those fields unknown,
    not dropped (`F18`, `F19`).
    """
    group = _resource_group(getattr(vm, "id", "") or "")
    size = getattr(getattr(vm, "hardware_profile", None), "vm_size", None)
    zones = getattr(vm, "zones", None) or []

    state = None
    if clients.compute is not None and group and getattr(vm, "name", None):
        try:
            view = clients.compute.virtual_machines.instance_view(
                vm_name=vm.name, resource_group_name=group
            )
            statuses = getattr(view, "statuses", None) or []
            if statuses:
                state = getattr(statuses[-1], "display_status", None)
        except Exception as exc:
            ctx.log.debug("azure instance view for %s: %s", vm.name, exc)

    subnet, public_ip, vnet = _network_for(ctx, clients, vm, group)

    return {
        "id": getattr(vm, "id", None),
        "name": getattr(vm, "name", None),
        "type": size,
        "state": state,
        "zone": zones[0] if zones else None,
        "region": getattr(vm, "location", None),
        "subnet": subnet,
        "architecture": _architecture(size),
        # "n/a" rather than None: it is what v1 emitted and what ATD's column
        # holds for a VM with no public address.
        "publicIp": public_ip or "n/a",
        "vpc": vnet,
    }


def _network_for(
    ctx: ScanContext, clients: AzureClients, vm: Any, group: str
) -> tuple[str | None, str | None, str | None]:
    """``(subnet, public_ip, vnet)`` for a VM, each ``None`` when unknown."""
    profile = getattr(vm, "network_profile", None)
    interfaces = getattr(profile, "network_interfaces", None) or []
    if not interfaces or clients.network is None or not group:
        return None, None, None
    nic_id = getattr(interfaces[0], "id", "") or ""
    if "networkInterfaces/" not in nic_id:
        return None, None, None
    nic_name = nic_id.split("networkInterfaces/")[1].split("/")[0]

    subnet = public_ip = vnet = None
    try:
        configurations = clients.network.network_interface_ip_configurations.list(
            resource_group_name=group, network_interface_name=nic_name
        )
        for configuration in configurations:
            config_subnet = getattr(configuration, "subnet", None)
            if config_subnet is not None:
                subnet = getattr(config_subnet, "name", None) or subnet
                # The vnet is the third-from-last segment of the subnet id.
                parts = (getattr(config_subnet, "id", "") or "").split("/")
                if len(parts) >= 3:
                    vnet = parts[-3]
            address = getattr(configuration, "public_ip_address", None)
            if address is not None and getattr(address, "id", None):
                public_ip = _public_ip(ctx, clients, group, address.id) or public_ip
    except Exception as exc:
        ctx.log.debug("azure nic %s: %s", nic_name, exc)
    return subnet, public_ip, vnet


def _public_ip(
    ctx: ScanContext, clients: AzureClients, group: str, address_id: str
) -> str | None:
    try:
        name = address_id.rstrip("/").split("/")[-1]
        return getattr(
            clients.network.public_ip_addresses.get(group, name), "ip_address", None
        )
    except Exception as exc:
        ctx.log.debug("azure public ip %s: %s", address_id, exc)
        return None


def _storage_row(clients: AzureClients, group: str, account: Any) -> dict[str, Any]:
    """One storage account in ATD's storage shape."""
    size = None
    if clients.metrics is not None:
        try:
            result = clients.metrics.query_resource(
                resource_id=account.id,
                region=getattr(account, "location", None),
                metric_namespace=STORAGE_NAMESPACE,
                metric_names=["UsedCapacity"],
                timespan=datetime.timedelta(days=1),
            )
            size = _first_metric_value(result)
        except Exception:
            size = None

    public = False
    permissions: list[str] = []
    try:
        containers = clients.storage.blob_containers.list(
            resource_group_name=group, account_name=account.name
        )
        for container in containers:
            if getattr(container, "public_access", None):
                public = True
                permissions.append(f"{container.name}:public")
    except Exception:
        # Unknown rather than "none": a container list we could not read must
        # not report the account as definitely private.
        return {
            "name": getattr(account, "name", None),
            "size": size,
            "retention": None,
            "public": None,
            "permissions": None,
        }

    return {
        "name": getattr(account, "name", None),
        "size": size,
        "retention": None,
        "public": public,
        "permissions": permissions,
    }


def _activity_row(event: Any) -> dict[str, Any]:
    """One Activity Log entry in ATD's user-activity shape."""
    status = _localized(getattr(event, "status", None))
    http_request = getattr(event, "http_request", None)
    claims = getattr(event, "claims", None) or {}
    return {
        "id": getattr(event, "event_data_id", None),
        "event_time": _isoformat(getattr(event, "event_timestamp", None)),
        "event_name": _localized(getattr(event, "operation_name", None)),
        "event_source": getattr(event, "resource_provider_name", None)
        and _localized(event.resource_provider_name),
        "event_category": _localized(getattr(event, "category", None)),
        "user_name": getattr(event, "caller", None),
        "user_arn": getattr(event, "resource_id", None),
        "user_type": claims.get(
            "http://schemas.microsoft.com/identity/claims/identityprovider"
        ),
        "source_ip": getattr(http_request, "client_ip_address", None),
        "user_agent": None,
        "region": None,
        # Azure states the outcome rather than implying it from an error
        # field, so this is read, not inferred. Unknown stays unknown.
        "success": (
            None if status is None else status.lower() in {"succeeded", "success"}
        ),
        # Entra ID holds the MFA claim and needs Graph; this is not it.
        "mfa_used": None,
        "details": {
            k: v
            for k, v in (
                ("status", status),
                ("level", str(getattr(event, "level", "") or "") or None),
                ("correlation_id", getattr(event, "correlation_id", None)),
                ("resource_group", getattr(event, "resource_group_name", None)),
                ("source", "activity-log (not Entra ID sign-in logs)"),
            )
            if v
        }
        or None,
    }


def _balancer_row(lb: Any) -> dict[str, Any]:
    """One Azure Load Balancer in ATD's load-balancer shape."""
    rules = list(getattr(lb, "load_balancing_rules", None) or [])
    pools = list(getattr(lb, "backend_address_pools", None) or [])
    frontends = list(getattr(lb, "frontend_ip_configurations", None) or [])
    return {
        "id": getattr(lb, "id", None),
        "name": getattr(lb, "name", None),
        "dns_name": None,
        "lb_type": (getattr(getattr(lb, "sku", None), "name", None) or "load-balancer"),
        "scheme": _scheme(frontends),
        "state": getattr(lb, "provisioning_state", None),
        "region": getattr(lb, "location", None),
        "vpc": _vnet_of(frontends),
        "ip_address_type": None,
        "target_count": len(pools) or None,
        "provider_created_at": None,
        "availability_zones": sorted(
            {
                zone
                for front in frontends
                for zone in (getattr(front, "zones", None) or [])
            }
        ),
        "subnets": [
            name for name in (_subnet_name(front) for front in frontends) if name
        ],
        "security_groups": [],
        "listeners": [
            {
                "port": getattr(rule, "frontend_port", None),
                "protocol": str(getattr(rule, "protocol", "") or "") or None,
                "ssl_policy": None,
            }
            for rule in rules
        ],
        "attributes": None,
    }


def _gateway_row(gateway: Any) -> dict[str, Any]:
    """One Application Gateway, in the same shape."""
    listeners = list(getattr(gateway, "http_listeners", None) or [])
    ports = {
        getattr(port, "id", None): getattr(port, "port", None)
        for port in (getattr(gateway, "frontend_ports", None) or [])
    }
    pools = list(getattr(gateway, "backend_address_pools", None) or [])
    return {
        "id": getattr(gateway, "id", None),
        "name": getattr(gateway, "name", None),
        "dns_name": None,
        "lb_type": "application-gateway",
        "scheme": None,
        "state": getattr(gateway, "provisioning_state", None),
        "region": getattr(gateway, "location", None),
        "vpc": None,
        "ip_address_type": None,
        "target_count": sum(
            len(getattr(pool, "backend_addresses", None) or []) for pool in pools
        )
        or None,
        "provider_created_at": None,
        "availability_zones": list(getattr(gateway, "zones", None) or []),
        "subnets": [],
        "security_groups": [],
        "listeners": [
            {
                "port": ports.get(
                    getattr(getattr(item, "frontend_port", None), "id", None)
                ),
                "protocol": str(getattr(item, "protocol", "") or "") or None,
                "ssl_policy": getattr(getattr(item, "ssl_profile", None), "id", None),
            }
            for item in listeners
        ],
        "attributes": None,
    }


# -- Small conversions ------------------------------------------------------------


def _cpu_series(
    metrics: Any, resource_id: str, region: str | None
) -> list[dict[str, Any]]:
    """CPU min/avg/max per hour for one VM, or ``[]`` when it has none."""
    try:
        result = metrics.query_resource(
            resource_id=resource_id,
            region=region,
            metric_namespace=VM_NAMESPACE,
            metric_names=["Percentage CPU"],
            # `granularity`, not `interval`. Passing `interval` landed it in
            # **kwargs beside the parameter it was meant to set, so every call
            # raised TypeError and each VM reported no utilization.
            granularity=UTILIZATION_GRANULARITY,
            aggregations=["minimum", "average", "maximum"],
            timespan=datetime.timedelta(days=UTILIZATION_DAYS),
        )
    except Exception:
        return []
    series = []
    for point in _metric_points(result):
        series.append(
            {
                "timestamp": (
                    int(point.timestamp.timestamp())
                    if getattr(point, "timestamp", None)
                    else None
                ),
                "cpu": {
                    "minimum": getattr(point, "minimum", None),
                    "average": getattr(point, "average", None),
                    "maximum": getattr(point, "maximum", None),
                },
                "mem": None,
                "hdd": None,
            }
        )
    return series


def _metric_points(result: Any) -> Iterator[Any]:
    for metric in getattr(result, "metrics", None) or []:
        for timeseries in getattr(metric, "timeseries", None) or []:
            yield from getattr(timeseries, "data", None) or []


def _first_metric_value(result: Any) -> float | None:
    for point in _metric_points(result):
        value = getattr(point, "average", None)
        if value is not None:
            return value
    return None


def _resource_group(resource_id: str) -> str:
    """The resource group out of an ARM resource id, or ``""``."""
    marker = "resourceGroups/"
    if marker not in resource_id:
        # Azure is inconsistent about the capital G in resource ids.
        marker = "resourcegroups/"
        if marker not in resource_id.lower():
            return ""
        lowered = resource_id.lower()
        start = lowered.index(marker) + len(marker)
        return resource_id[start:].split("/")[0]
    return resource_id.split(marker, 1)[1].split("/")[0]


def _architecture(size: str | None) -> str:
    """``Arm`` for an Arm VM size, ``x86_64`` otherwise.

    v1 tested ``"D2p" in hw or "E2p" in hw``, which matched two sizes out of a
    family identified by its ``p`` suffix.
    """
    if not size:
        return "x86_64"
    lowered = size.lower()
    return "Arm" if any(marker in lowered for marker in _ARM_MARKERS) else "x86_64"


def _scheme(frontends: list) -> str | None:
    """``internet-facing`` when any frontend has a public IP."""
    for front in frontends:
        if getattr(front, "public_ip_address", None) is not None:
            return "internet-facing"
    return "internal" if frontends else None


def _vnet_of(frontends: list) -> str | None:
    for front in frontends:
        subnet_id = getattr(getattr(front, "subnet", None), "id", "") or ""
        parts = subnet_id.split("/")
        if len(parts) >= 3:
            return parts[-3]
    return None


def _subnet_name(front: Any) -> str | None:
    return getattr(getattr(front, "subnet", None), "name", None)


def _localized(value: Any) -> str | None:
    """Activity Log fields arrive as ``{value, localizedValue}`` objects."""
    if value is None or isinstance(value, str):
        return value
    return getattr(value, "value", None) or getattr(value, "localized_value", None)


def _isoformat(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    return str(value)

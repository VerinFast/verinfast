"""Google Cloud API objects mapped onto ATD's wire shapes.

Split out of :mod:`verinfast2.cloud.gcp` to keep both files under the folder's
500-line rule. Pure functions over SDK objects, every field read defensively:
v1 built each instance row inside a ``try`` and skipped the instance on any
failure, which dropped VMs silently rather than reporting them with unknown
fields (`F18`).
"""

from __future__ import annotations

import datetime
from typing import Any, Iterable

from verinfast2.cloud.gcp_clients import (
    BUCKET_SIZE_METRIC,
    INSTANCE_METRICS,
    GcpClients,
)
from verinfast2.models import CloudAccount

#: The utilization window and its resolution.
UTILIZATION_DAYS = 30
ALIGNMENT_SECONDS = 3600


def _window(
    account: CloudAccount, days: int
) -> tuple[datetime.datetime, datetime.datetime]:
    """The collection window, as timezone-aware UTC datetimes, computed now.

    Config dates are bare and are pinned to midnight UTC rather than handed to
    something that fills in the current time of day (`D42`).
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


# -- Row builders ---------------------------------------------------------------


def _instance_row(instance: Any, zone: str) -> dict[str, Any]:
    """One instance in ATD's instance shape.

    Every field past the id is optional. v1 built the row inside a ``try`` and
    skipped the instance on any failure, which silently dropped VMs rather
    than reporting them with unknown fields.
    """
    disks = list(getattr(instance, "disks", None) or [])
    interfaces = list(getattr(instance, "network_interfaces", None) or [])
    nic = interfaces[0] if interfaces else None
    access = list(getattr(nic, "access_configs", None) or []) if nic else []

    return {
        "id": str(getattr(instance, "id", "") or "") or None,
        "name": getattr(instance, "name", None),
        "type": _last_segment(getattr(instance, "machine_type", None)),
        "state": getattr(instance, "status", None),
        # The zone's trailing letter, as ATD stores it; the region is the rest.
        "zone": zone[-1:] if zone else None,
        "region": zone[:-2].rstrip("-") if len(zone) > 2 else None,
        "subnet": _last_segment(getattr(nic, "subnetwork", None)) if nic else None,
        "architecture": (
            getattr(disks[0], "architecture", None) or "n/a" if disks else "n/a"
        ),
        "publicIp": (getattr(access[0], "nat_i_p", None) or "n/a") if access else "n/a",
        "vpc": _last_segment(getattr(nic, "network", None)) if nic else None,
    }


def _bucket_row(bucket: Any) -> dict[str, Any]:
    """One bucket in ATD's storage shape.

    ``public`` is ``True`` when any IAM binding names ``allUsers`` or
    ``allAuthenticatedUsers``, and ``None`` when the policy could not be read —
    unknown must not read as "definitely private".
    """
    retention = getattr(bucket, "retention_period", None)
    row: dict[str, Any] = {
        "name": getattr(bucket, "name", None),
        "size": None,
        "retention": None if retention is None else str(retention),
        "public": None,
        "permissions": None,
    }
    try:
        policy = bucket.get_iam_policy()
    except Exception:
        return row

    permissions = []
    public = False
    for binding in getattr(policy, "bindings", None) or []:
        members = list(binding.get("members") or [])
        permissions.append({"permission": binding.get("role"), "roles": members})
        if {"allUsers", "allAuthenticatedUsers"} & set(members):
            public = True
    row["public"] = public
    row["permissions"] = permissions
    return row


def _apply_sizes(
    clients: GcpClients, account: CloudAccount, buckets: dict[str, dict[str, Any]]
) -> None:
    """Fill each bucket's ``size`` from the monitoring API.

    A failure here costs the sizes, never the inventory: the bucket rows carry
    their IAM answer, which is the one the report is mostly for.
    """
    if clients.monitoring is None or not buckets:
        return
    start, end = _window(account, 1)
    try:
        series = clients.monitoring.list_time_series(
            request={
                "name": f"projects/{account.account}",
                "filter": f'metric.type = "{BUCKET_SIZE_METRIC}"',
                "interval": {
                    "start_time": {"seconds": int(start.timestamp())},
                    "end_time": {"seconds": int(end.timestamp())},
                },
            }
        )
    except Exception:
        return
    for result in series:
        labels = getattr(getattr(result, "resource", None), "labels", None) or {}
        name = labels.get("bucket_name")
        points = list(getattr(result, "points", None) or [])
        if name in buckets and points:
            buckets[name]["size"] = getattr(
                getattr(points[-1], "value", None), "double_value", None
            )


def _series_for(
    clients: GcpClients,
    project: str,
    instance_name: str | None,
    start: datetime.datetime,
    end: datetime.datetime,
) -> list[dict[str, Any]]:
    """CPU/mem/hdd min, average and max per hour for one instance.

    One request per metric rather than v1's one per metric *per aggregation*:
    a ``REDUCE_*`` cross-series reducer is not needed to get three statistics
    when ``ALIGN_*`` already aligns them, so this is three calls where v1 made
    nine, and the three statistics come back aligned on the same timestamps
    instead of being stitched together by string-formatted dates.
    """
    if not instance_name:
        return []
    by_timestamp: dict[int, dict[str, Any]] = {}
    for key, metric in INSTANCE_METRICS.items():
        for aggregation, statistic in (
            ("ALIGN_MIN", "minimum"),
            ("ALIGN_MEAN", "average"),
            ("ALIGN_MAX", "maximum"),
        ):
            for point, seconds in _points(
                clients, project, metric, instance_name, start, end, aggregation
            ):
                slot = by_timestamp.setdefault(
                    seconds,
                    {"timestamp": seconds, "cpu": None, "mem": None, "hdd": None},
                )
                if slot.get(key) is None:
                    slot[key] = {"minimum": None, "average": None, "maximum": None}
                slot[key][statistic] = point * 100
    return [by_timestamp[key] for key in sorted(by_timestamp)]


def _points(
    clients: GcpClients,
    project: str,
    metric: str,
    instance_name: str,
    start: datetime.datetime,
    end: datetime.datetime,
    aligner: str,
) -> Iterable[tuple[float, int]]:
    """Yield ``(value, epoch_seconds)`` for one metric and one aligner.

    A metric the project does not have — ``agent.*`` without the Ops Agent
    installed — comes back empty or ``NotFound``; neither is an error.
    """
    request = {
        "name": f"projects/{project}",
        "filter": (
            f'metric.type = "{metric}" AND '
            f'metric.labels.instance_name = "{instance_name}"'
        ),
        "interval": {
            "start_time": {"seconds": int(start.timestamp())},
            "end_time": {"seconds": int(end.timestamp())},
        },
        "aggregation": {
            "alignment_period": {"seconds": ALIGNMENT_SECONDS},
            "per_series_aligner": aligner,
        },
    }
    try:
        results = clients.monitoring.list_time_series(request=request)
    except Exception:
        return
    for result in results:
        for point in getattr(result, "points", None) or []:
            value = getattr(getattr(point, "value", None), "double_value", None)
            interval = getattr(point, "interval", None)
            started = getattr(interval, "start_time", None)
            if value is None or started is None:
                continue
            try:
                seconds = int(started.timestamp())
            except Exception:
                continue
            yield value, seconds


def _activity_row(entry: Any) -> dict[str, Any]:
    """One audit-log entry in ATD's user-activity shape."""
    payload = getattr(entry, "payload", None)
    if not isinstance(payload, dict):
        payload = {}
    authentication = payload.get("authenticationInfo") or {}
    request_metadata = payload.get("requestMetadata") or {}
    status = payload.get("status") or {}
    resource = getattr(entry, "resource", None)
    labels = getattr(resource, "labels", None) or {}

    return {
        "id": getattr(entry, "insert_id", None),
        "event_time": _isoformat(getattr(entry, "timestamp", None)),
        "event_name": payload.get("methodName"),
        "event_source": payload.get("serviceName"),
        "event_category": getattr(resource, "type", None),
        "user_name": authentication.get("principalEmail"),
        "user_arn": payload.get("resourceName"),
        "user_type": authentication.get("principalSubject"),
        "source_ip": request_metadata.get("callerIp"),
        "user_agent": request_metadata.get("callerSuppliedUserAgent"),
        "region": labels.get("location") or labels.get("zone"),
        # An audit entry carries a status whose absent `code` means success.
        # `None` when there is no status object at all: unknown, not success.
        "success": (
            None if not status and "status" not in payload else not status.get("code")
        ),
        # GCP does not report MFA on an audit entry.
        "mfa_used": None,
        "details": {
            k: v
            for k, v in (
                ("severity", str(getattr(entry, "severity", "") or "") or None),
                ("error_message", status.get("message")),
                ("log_name", getattr(entry, "log_name", None)),
            )
            if v
        }
        or None,
    }


def _forwarding_row(rule: Any, region: str) -> dict[str, Any]:
    """One forwarding rule in ATD's load-balancer shape.

    A GCP load balancer is not one object: the forwarding rule is its address
    and port, and the target proxy behind it decides the protocol. The rule is
    the stable, enumerable half and carries the ``id`` ATD upserts on.
    """
    scheme = getattr(rule, "load_balancing_scheme", None)
    port_range = getattr(rule, "port_range", None)
    ports = [p for p in (getattr(rule, "ports", None) or []) if p]
    return {
        "id": getattr(rule, "self_link", None)
        or (str(getattr(rule, "id", "") or "") or None),
        "name": getattr(rule, "name", None),
        "dns_name": getattr(rule, "ip_address", None),
        "lb_type": _last_segment(getattr(rule, "target", None)) or "forwarding-rule",
        "scheme": (
            "internal"
            if scheme and "INTERNAL" in str(scheme)
            else "internet-facing" if scheme else None
        ),
        "state": None,
        "region": region,
        "vpc": _last_segment(getattr(rule, "network", None)),
        "ip_address_type": getattr(rule, "ip_version", None)
        or getattr(rule, "i_p_version", None),
        "target_count": None,
        "provider_created_at": getattr(rule, "creation_timestamp", None),
        "availability_zones": [],
        "subnets": [s for s in [_last_segment(getattr(rule, "subnetwork", None))] if s],
        "security_groups": [],
        "listeners": [
            {
                "port": port,
                "protocol": str(getattr(rule, "i_p_protocol", None) or "") or None,
                "ssl_policy": None,
            }
            for port in (ports or ([port_range] if port_range else []))
        ],
        "attributes": None,
    }


# -- Small conversions -----------------------------------------------------------


def _last_segment(value: Any) -> str | None:
    """``.../machineTypes/e2-medium`` → ``e2-medium``."""
    if not value:
        return None
    return str(value).rstrip("/").split("/")[-1]


def _isoformat(value: Any) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    return str(value)

"""Google Cloud collection: five artifacts and one honest refusal, offline.

Every test injects a ``GcpClients`` of fakes. The suite runs with and without
``google-cloud-*`` installed, so no test may depend on which.
"""

from __future__ import annotations

import datetime
from types import SimpleNamespace as NS

import pytest

from verinfast2.cloud.gcp import GcpProvider
from verinfast2.cloud.gcp_clients import GcpClients
from verinfast2.cloud.gcp_rows import _last_segment
from verinfast2.config.schema import ScanConfig
from verinfast2.core.context import scan_context
from verinfast2.models import Artifact, CloudAccount, Outcome

ACCOUNT = CloudAccount(provider="gcp", account="startupos-328814")
UTC = datetime.timezone.utc


@pytest.fixture
def ctx():
    with scan_context(ScanConfig(write_files=False)) as context:
        yield context


def provider_with(**clients) -> GcpProvider:
    built = GcpClients(project=ACCOUNT.account, **clients)
    return GcpProvider(client_factory=lambda project: built)


# -- costs ---------------------------------------------------------------------


def test_gcp_costs_say_why_rather_than_claiming_a_port(ctx):
    """v1 collected no GCP costs at all, so "not ported from v1" would be a
    false account of why the artifact is empty."""
    result = provider_with().costs(ctx, ACCOUNT)

    assert result.outcome is Outcome.SKIPPED
    assert "not ported" not in result.error
    assert "no GCP costs" in result.error
    assert "BigQuery" in result.error


# -- instances -----------------------------------------------------------------


def instance(**overrides):
    base = dict(
        id=4312847,
        name="web-1",
        machine_type="https://www.googleapis.com/compute/v1/projects/p/zones/z/machineTypes/e2-medium",
        status="RUNNING",
        disks=[NS(architecture="X86_64")],
        network_interfaces=[
            NS(
                subnetwork=".../regions/us-central1/subnetworks/default-sub",
                network=".../global/networks/default-net",
                access_configs=[NS(nat_i_p="203.0.113.11")],
            )
        ],
    )
    base.update(overrides)
    return NS(**base)


def instances_client(by_zone):
    """``aggregated_list`` yields ``(scope, bucket)`` pairs."""

    def aggregated_list(project):
        for zone, items in by_zone.items():
            yield f"zones/{zone}", NS(instances=items)

    return NS(aggregated_list=aggregated_list)


def test_instances_are_walked_across_every_zone_the_api_reports(ctx):
    """v1 looped a 114-line hardcoded zone list, so a zone added after it was
    written was never scanned and every dead zone cost a call."""
    provider = provider_with(
        instances=instances_client(
            {
                "us-central1-a": [instance(name="web-1")],
                "europe-west4-b": [instance(name="web-2")],
            }
        )
    )

    result = provider.instances(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    assert [row["name"] for row in result.data] == ["web-1", "web-2"]


def test_an_instance_maps_to_atds_row(ctx):
    provider = provider_with(
        instances=instances_client({"us-central1-a": [instance()]})
    )

    (row,) = provider.instances(ctx, ACCOUNT).data

    assert row["id"] == "4312847"
    assert row["name"] == "web-1"
    assert row["type"] == "e2-medium"
    assert row["state"] == "RUNNING"
    assert row["zone"] == "a"
    assert row["region"] == "us-central1"
    assert row["subnet"] == "default-sub"
    assert row["vpc"] == "default-net"
    assert row["publicIp"] == "203.0.113.11"
    assert row["architecture"] == "X86_64"


def test_an_instance_with_no_network_interface_is_reported_not_dropped(ctx):
    """v1 caught only KeyError around the row build while its own
    `nic = "n/a"` fallback guaranteed an AttributeError a line later, so a VM
    with no interface took the whole zone's walk down with it."""
    bare = instance(network_interfaces=[], disks=[])
    provider = provider_with(instances=instances_client({"us-central1-a": [bare]}))

    result = provider.instances(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    (row,) = result.data
    assert row["name"] == "web-1"
    assert row["subnet"] is None
    assert row["publicIp"] == "n/a"
    assert row["architecture"] == "n/a"


def test_an_instance_with_no_public_address_reports_n_a(ctx):
    private = instance(
        network_interfaces=[
            NS(subnetwork=".../s/private-sub", network=".../n/vpc", access_configs=[])
        ]
    )
    provider = provider_with(instances=instances_client({"us-central1-a": [private]}))

    (row,) = provider.instances(ctx, ACCOUNT).data
    assert row["publicIp"] == "n/a"


def test_two_projects_do_not_share_an_instance_walk(ctx):
    """v1 accumulated every project's metrics into one module-level list, so a
    second project inherited the first's (`D5`)."""
    other = CloudAccount(provider="gcp", account="other-project")

    def factory(project):
        return GcpClients(
            project=project,
            instances=instances_client(
                {"us-central1-a": [instance(name=f"vm-in-{project}")]}
            ),
        )

    provider = GcpProvider(client_factory=factory)

    first = provider.instances(ctx, ACCOUNT)
    second = provider.instances(ctx, other)

    assert first.data[0]["name"] == "vm-in-startupos-328814"
    assert second.data[0]["name"] == "vm-in-other-project"


# -- utilization ---------------------------------------------------------------


def point(value, seconds):
    return NS(
        value=NS(double_value=value),
        interval=NS(start_time=NS(timestamp=lambda: seconds)),
    )


class FakeMonitoring:
    def __init__(self, series=None, raises=False):
        self._series = series or []
        self._raises = raises
        self.requests = []

    def list_time_series(self, request):
        self.requests.append(request)
        if self._raises:
            raise RuntimeError("PermissionDenied")
        return iter(self._series)


def test_utilization_needs_instances_first_and_says_so(ctx):
    result = provider_with(monitoring=FakeMonitoring()).utilization(ctx, ACCOUNT)

    assert result.outcome is Outcome.SKIPPED
    assert "instances were not collected" in result.error


def test_utilization_aligns_the_three_statistics_on_one_timestamp(ctx):
    """v1 made nine calls per instance and stitched the statistics together by
    string-formatted dates; three aligned calls give the same answer."""
    monitoring = FakeMonitoring([NS(points=[point(0.42, 1700000000)], resource=None)])
    provider = provider_with(
        instances=instances_client({"us-central1-a": [instance()]}),
        monitoring=monitoring,
    )

    provider.instances(ctx, ACCOUNT)
    result = provider.utilization(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    (row,) = result.data
    assert row["id"] == "4312847"
    (sample,) = row["metrics"]
    assert sample["timestamp"] == 1700000000
    # Every aligner returns the same fake point, so all three land together
    # and the value is scaled to a percentage.
    assert sample["cpu"] == {"minimum": 42.0, "average": 42.0, "maximum": 42.0}


def test_a_metric_the_project_does_not_have_is_not_an_error(ctx):
    """`agent.*` metrics need the Ops Agent on the VM; without it the series
    is empty or NotFound, and neither is a failure."""
    provider = provider_with(
        instances=instances_client({"us-central1-a": [instance()]}),
        monitoring=FakeMonitoring(raises=True),
    )

    provider.instances(ctx, ACCOUNT)
    result = provider.utilization(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    assert result.data[0]["metrics"] == []


def test_the_utilization_window_is_computed_per_call_not_at_import(ctx):
    """v1 built its TimeInterval from `time.time()` at module scope, so in a
    long-running process the "last 30 days" was measured from process start."""
    monitoring = FakeMonitoring()
    provider = provider_with(
        instances=instances_client({"us-central1-a": [instance()]}),
        monitoring=monitoring,
    )
    before = int(datetime.datetime.now(UTC).timestamp())

    provider.instances(ctx, ACCOUNT)
    provider.utilization(ctx, ACCOUNT)

    end = monitoring.requests[0]["interval"]["end_time"]["seconds"]
    assert end >= before


# -- storage -------------------------------------------------------------------


def bucket(
    name="artifacts",
    members=("user:dana@example.com",),
    retention=2592000,
    raises=False,
):
    def get_iam_policy():
        if raises:
            raise RuntimeError("Forbidden")
        return NS(
            bindings=[{"role": "roles/storage.objectViewer", "members": list(members)}]
        )

    return NS(name=name, retention_period=retention, get_iam_policy=get_iam_policy)


def storage_client(buckets):
    return NS(list_buckets=lambda: iter(buckets))


def test_storage_reports_a_private_bucket(ctx):
    provider = provider_with(storage=storage_client([bucket()]))

    result = provider.storage(ctx, ACCOUNT)

    (row,) = result.data
    assert row["name"] == "artifacts"
    assert row["public"] is False
    assert row["retention"] == "2592000"
    assert row["permissions"][0]["permission"] == "roles/storage.objectViewer"


@pytest.mark.parametrize("member", ["allUsers", "allAuthenticatedUsers"])
def test_a_bucket_granting_everyone_is_public(ctx, member):
    provider = provider_with(storage=storage_client([bucket(members=(member,))]))

    (row,) = provider.storage(ctx, ACCOUNT).data
    assert row["public"] is True


def test_an_unreadable_iam_policy_is_unknown_not_private(ctx):
    """`public: False` would assert the bucket is definitely not public (`F18`)."""
    provider = provider_with(storage=storage_client([bucket(raises=True)]))

    (row,) = provider.storage(ctx, ACCOUNT).data
    assert row["public"] is None
    assert row["permissions"] is None


def test_bucket_sizes_come_from_the_monitoring_api_not_the_gcloud_cli(ctx):
    """v1 ran `gcloud storage du` through `std_exec`, which falls back to
    `check_output(cmd, shell=True)` with a list — on POSIX that runs only
    `cmd[0]`."""
    series = [
        NS(
            resource=NS(labels={"bucket_name": "artifacts"}),
            points=[NS(value=NS(double_value=4096.0))],
        )
    ]
    provider = provider_with(
        storage=storage_client([bucket()]), monitoring=FakeMonitoring(series)
    )

    (row,) = provider.storage(ctx, ACCOUNT).data
    assert row["size"] == 4096.0


def test_a_failing_size_lookup_costs_the_size_not_the_inventory(ctx):
    provider = provider_with(
        storage=storage_client([bucket()]), monitoring=FakeMonitoring(raises=True)
    )

    result = provider.storage(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    (row,) = result.data
    assert row["size"] is None
    assert row["public"] is False  # the answer the report is mostly for


# -- user_activity ---------------------------------------------------------------


def audit_entry(**payload_overrides):
    payload = {
        "methodName": "v1.compute.instances.delete",
        "serviceName": "compute.googleapis.com",
        "resourceName": "projects/p/zones/z/instances/web-1",
        "authenticationInfo": {
            "principalEmail": "dana@example.com",
            "principalSubject": "user:dana@example.com",
        },
        "requestMetadata": {
            "callerIp": "203.0.113.12",
            "callerSuppliedUserAgent": "google-cloud-sdk",
        },
        "status": {},
    }
    payload.update(payload_overrides)
    return NS(
        insert_id="log-1",
        timestamp=datetime.datetime(2026, 9, 1, 12, tzinfo=UTC),
        payload=payload,
        resource=NS(type="gce_instance", labels={"zone": "us-central1-a"}),
        severity="NOTICE",
        log_name="projects/p/logs/cloudaudit.googleapis.com%2Factivity",
    )


def logging_client(entries):
    return NS(list_entries=lambda filter_: iter(entries))


def test_user_activity_maps_an_audit_entry(ctx):
    provider = provider_with(logging=logging_client([audit_entry()]))

    result = provider.user_activity(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    (row,) = result.data
    assert row["id"] == "log-1"
    assert row["event_name"] == "v1.compute.instances.delete"
    assert row["event_source"] == "compute.googleapis.com"
    assert row["user_name"] == "dana@example.com"
    assert row["source_ip"] == "203.0.113.12"
    assert row["region"] == "us-central1-a"
    assert row["success"] is True


def test_an_audit_entry_with_an_error_code_is_not_a_success(ctx):
    entry = audit_entry(status={"code": 7, "message": "PERMISSION_DENIED"})
    provider = provider_with(logging=logging_client([entry]))

    (row,) = provider.user_activity(ctx, ACCOUNT).data
    assert row["success"] is False
    assert row["details"]["error_message"] == "PERMISSION_DENIED"


def test_user_activity_without_the_logging_package_skips_with_the_reason(ctx):
    """`google-cloud-logging` is an optional extra: it pulls in four more
    packages, opentelemetry-api among them. A missing one is a skip naming
    the package, not a silent empty (`F18`)."""
    result = provider_with().user_activity(ctx, ACCOUNT)

    assert result.outcome is Outcome.SKIPPED
    assert "google-cloud-logging" in result.error
    assert result.data is None


# -- load_balancers --------------------------------------------------------------


def forwarding_rule(name="web-fr", scheme="EXTERNAL_MANAGED", ports=("80",)):
    return NS(
        self_link=f"https://www.googleapis.com/compute/v1/projects/p/regions/r/forwardingRules/{name}",
        id=99,
        name=name,
        ip_address="203.0.113.20",
        target=".../targetHttpProxies/web-proxy",
        load_balancing_scheme=scheme,
        network=".../global/networks/default-net",
        subnetwork=".../subnetworks/default-sub",
        ports=list(ports),
        port_range=None,
        i_p_protocol="TCP",
        ip_version="IPV4",
        creation_timestamp="2026-03-04T00:00:00Z",
    )


def regional_rules(by_region, raises=False):
    def aggregated_list(project):
        if raises:
            raise RuntimeError("Forbidden")
        for region, items in by_region.items():
            yield f"regions/{region}", NS(forwarding_rules=items)

    return NS(aggregated_list=aggregated_list)


def global_rules(items, raises=False):
    def listing(project):
        if raises:
            raise RuntimeError("Forbidden")
        return iter(items)

    return NS(list=listing)


def test_load_balancers_collect_regional_and_global_rules(ctx):
    provider = provider_with(
        forwarding_rules=regional_rules({"us-central1": [forwarding_rule()]}),
        global_forwarding_rules=global_rules([forwarding_rule(name="global-fr")]),
    )

    result = provider.load_balancers(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    regional, world = result.data
    assert regional["name"] == "web-fr"
    assert regional["region"] == "us-central1"
    assert regional["lb_type"] == "web-proxy"
    assert regional["scheme"] == "internet-facing"
    assert regional["vpc"] == "default-net"
    assert regional["listeners"] == [
        {"port": "80", "protocol": "TCP", "ssl_policy": None}
    ]
    assert world["region"] == "global"


def test_an_internal_scheme_is_labelled_internal(ctx):
    provider = provider_with(
        forwarding_rules=regional_rules(
            {"us-central1": [forwarding_rule(scheme="INTERNAL_MANAGED")]}
        )
    )

    (row,) = provider.load_balancers(ctx, ACCOUNT).data
    assert row["scheme"] == "internal"


def test_a_global_failure_does_not_discard_the_regional_rules(ctx):
    provider = provider_with(
        forwarding_rules=regional_rules({"us-central1": [forwarding_rule()]}),
        global_forwarding_rules=global_rules([], raises=True),
    )

    result = provider.load_balancers(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    assert [row["name"] for row in result.data] == ["web-fr"]


def test_both_forwarding_apis_failing_is_a_failure(ctx):
    provider = provider_with(
        forwarding_rules=regional_rules({}, raises=True),
        global_forwarding_rules=global_rules([], raises=True),
    )

    result = provider.load_balancers(ctx, ACCOUNT)

    assert result.outcome is Outcome.FAILED
    assert "Forbidden" in result.error


def test_a_rule_with_a_port_range_still_reports_a_listener(ctx):
    rule = forwarding_rule(ports=())
    rule.port_range = "443-443"
    provider = provider_with(forwarding_rules=regional_rules({"us-central1": [rule]}))

    (row,) = provider.load_balancers(ctx, ACCOUNT).data
    assert row["listeners"] == [
        {"port": "443-443", "protocol": "TCP", "ssl_policy": None}
    ]


# -- Shared --------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (".../machineTypes/e2-medium", "e2-medium"),
        ("plain", "plain"),
        (None, None),
        ("", None),
    ],
)
def test_the_last_path_segment_is_taken_safely(value, expected):
    assert _last_segment(value) == expected


def test_an_injected_factory_reports_available_without_the_sdk(ctx):
    assert provider_with().available(ctx) is True


def test_every_artifact_returns_rather_than_raises(ctx):
    provider = provider_with()

    for artifact in (
        Artifact.COSTS,
        Artifact.INSTANCES,
        Artifact.UTILIZATION,
        Artifact.STORAGE,
        Artifact.USER_ACTIVITY,
        Artifact.LOAD_BALANCERS,
    ):
        result = getattr(provider, artifact.value)(ctx, ACCOUNT)
        assert result.outcome in {Outcome.SKIPPED, Outcome.FAILED}
        assert result.error

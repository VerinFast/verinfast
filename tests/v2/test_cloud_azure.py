"""Azure collection: all six artifacts, offline.

Every test injects an ``AzureClients`` of fakes, so nothing here can reach
Azure even if the socket guard is not installed. The suite runs both with and
without ``azure-mgmt-*`` present — CI installs `.[dev]`, a lean dev venv does
not — so no test may depend on which.
"""

from __future__ import annotations

import datetime
from types import SimpleNamespace as NS

import pytest

from verinfast2.cloud.azure import AzureProvider
from verinfast2.cloud.azure_clients import (
    AzureClients,
    metrics_endpoint,
    normalize_region,
)
from verinfast2.cloud.azure_rows import _architecture, _resource_group
from verinfast2.config.schema import ScanConfig
from verinfast2.core.context import scan_context
from verinfast2.models import Artifact, CloudAccount, Outcome

ACCOUNT = CloudAccount(provider="azure", account="sub-123")
UTC = datetime.timezone.utc


@pytest.fixture
def ctx():
    with scan_context(ScanConfig(write_files=False)) as context:
        yield context


def provider_with(**clients) -> AzureProvider:
    built = AzureClients(subscription=ACCOUNT.account, **clients)
    return AzureProvider(client_factory=lambda subscription: built)


class Pager(list):
    """An SDK paged iterable: a list with the operations the collectors call."""

    def list_all(self, *a, **k):
        return iter(self)

    def list(self, *a, **k):
        return iter(self)


# -- costs ---------------------------------------------------------------------


class FakeCost:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []

    def rows(self, subscription, start, end):
        self.calls.append((subscription, start, end))
        return self._rows


def test_costs_map_positional_rows_and_reformat_the_date(ctx):
    cost = FakeCost([[12.34, 20240201, "Virtual Machines", "USD"]])
    provider = provider_with(cost=cost)

    result = provider.costs(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    assert result.data == [
        {
            "Date": "2024-02-01",
            "Cost": "12.34",
            "Group": "Virtual Machines",
            "Currency": "USD",
        }
    ]


def test_a_short_cost_row_is_dropped_not_crashed(ctx):
    provider = provider_with(cost=FakeCost([[1.0, 20240201], "nonsense"]))

    result = provider.costs(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    assert result.data == []


def test_an_already_formatted_cost_date_is_left_alone(ctx):
    provider = provider_with(cost=FakeCost([[1.0, "2024-02-01", "VM", "USD"]]))

    assert provider.costs(ctx, ACCOUNT).data[0]["Date"] == "2024-02-01"


def test_costs_without_a_cost_client_is_a_skip_with_a_reason(ctx):
    result = provider_with().costs(ctx, ACCOUNT)

    # Nothing was tried, so nothing failed (`F18`).
    assert result.outcome is Outcome.SKIPPED
    assert "Cost Management" in result.error
    assert result.data is None


# -- instances -----------------------------------------------------------------


def vm(**overrides):
    base = dict(
        id=(
            "/subscriptions/sub-123/resourceGroups/rg-web"
            "/providers/Microsoft.Compute/virtualMachines/web-1"
        ),
        name="web-1",
        location="eastus",
        zones=["1"],
        hardware_profile=NS(vm_size="Standard_D2s_v5"),
        network_profile=NS(
            network_interfaces=[
                NS(
                    id="/subscriptions/s/resourceGroups/rg-web"
                    "/providers/Microsoft.Network/networkInterfaces/web-nic"
                )
            ]
        ),
    )
    base.update(overrides)
    return NS(**base)


def compute_with(vms, state="VM running"):
    return NS(
        virtual_machines=NS(
            list_all=lambda: iter(vms),
            instance_view=lambda vm_name, resource_group_name: NS(
                statuses=[NS(display_status=state)]
            ),
        )
    )


def network_with(subnet="web-subnet", public_ip="203.0.113.7"):
    return NS(
        network_interface_ip_configurations=NS(
            list=lambda resource_group_name, network_interface_name: iter(
                [
                    NS(
                        subnet=NS(
                            name=subnet,
                            id="/subscriptions/s/resourceGroups/rg/providers"
                            "/Microsoft.Network/virtualNetworks/web-vnet"
                            f"/subnets/{subnet}",
                        ),
                        public_ip_address=NS(id="/x/y/publicIPAddresses/web-ip"),
                    )
                ]
            )
        ),
        public_ip_addresses=NS(get=lambda group, name: NS(ip_address=public_ip)),
    )


def test_instances_map_a_vm_to_atds_row(ctx):
    provider = provider_with(compute=compute_with([vm()]), network=network_with())

    result = provider.instances(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    (row,) = result.data
    assert row["name"] == "web-1"
    assert row["type"] == "Standard_D2s_v5"
    assert row["state"] == "VM running"
    assert row["zone"] == "1"
    assert row["region"] == "eastus"
    assert row["subnet"] == "web-subnet"
    assert row["vpc"] == "web-vnet"
    assert row["publicIp"] == "203.0.113.7"
    assert row["architecture"] == "x86_64"


def test_a_vm_with_no_network_interface_is_reported_not_dropped(ctx):
    """v1 built the row inside one try/continue, and `vnet_name` was only
    assigned inside the per-NIC loop — so an empty NIC list raised NameError
    into that handler and the VM vanished from the inventory (`F18`)."""
    bare = vm(network_profile=NS(network_interfaces=[]))
    provider = provider_with(compute=compute_with([bare]), network=network_with())

    result = provider.instances(ctx, ACCOUNT)

    (row,) = result.data
    assert row["name"] == "web-1"
    assert row["subnet"] is None
    assert row["vpc"] is None
    assert row["publicIp"] == "n/a"


def test_a_vm_whose_instance_view_fails_keeps_its_other_fields(ctx):
    def boom(vm_name, resource_group_name):
        raise RuntimeError("Forbidden")

    compute = NS(virtual_machines=NS(list_all=lambda: iter([vm()]), instance_view=boom))
    provider = provider_with(compute=compute, network=network_with())

    (row,) = provider.instances(ctx, ACCOUNT).data
    assert row["state"] is None
    assert row["name"] == "web-1"


@pytest.mark.parametrize(
    "size,expected",
    [
        ("Standard_D2ps_v5", "Arm"),
        ("Standard_D4pds_v5", "Arm"),
        ("Standard_D2s_v5", "x86_64"),
        (None, "x86_64"),
    ],
)
def test_arm_sizes_are_detected_by_suffix(size, expected):
    """v1 tested `"D2p" in hw or "E2p" in hw`, matching two sizes out of a
    family identified by its p suffix."""
    assert _architecture(size) == expected


@pytest.mark.parametrize(
    "resource_id,group",
    [
        ("/subscriptions/s/resourceGroups/rg-web/providers/x", "rg-web"),
        ("/subscriptions/s/resourcegroups/rg-low/providers/x", "rg-low"),
        ("/nothing/here", ""),
    ],
)
def test_the_resource_group_is_read_case_insensitively(resource_id, group):
    assert _resource_group(resource_id) == group


# -- utilization ---------------------------------------------------------------


class FakeMetrics:
    def __init__(self, points=(), raises=False):
        self._points = list(points)
        self._raises = raises
        self.queries = []

    def query_resource(self, **kwargs):
        self.queries.append(kwargs)
        if self._raises:
            raise RuntimeError("Throttled")
        return NS(metrics=[NS(timeseries=[NS(data=self._points)])])

    def close(self):
        pass


def test_utilization_needs_instances_first_and_says_so(ctx):
    result = provider_with(metrics=FakeMetrics()).utilization(ctx, ACCOUNT)

    assert result.outcome is Outcome.SKIPPED
    assert "instances were not collected" in result.error


def test_utilization_reuses_the_memoised_instance_walk(ctx):
    point = NS(
        timestamp=datetime.datetime(2026, 9, 1, 12, tzinfo=UTC),
        minimum=1.0,
        average=5.0,
        maximum=20.0,
    )
    metrics = FakeMetrics([point])
    compute = compute_with([vm()])
    provider = provider_with(compute=compute, network=network_with(), metrics=metrics)

    provider.instances(ctx, ACCOUNT)
    result = provider.utilization(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    (row,) = result.data
    assert row["metrics"][0]["cpu"] == {
        "minimum": 1.0,
        "average": 5.0,
        "maximum": 20.0,
    }
    assert row["metrics"][0]["mem"] is None
    # `granularity`, not `interval`: passing `interval` landed in **kwargs
    # beside the parameter it meant to set, so every VM reported nothing.
    assert "granularity" in metrics.queries[0]
    assert "interval" not in metrics.queries[0]


def test_a_vm_whose_metrics_throttle_reports_an_empty_series_not_a_failure(ctx):
    provider = provider_with(
        compute=compute_with([vm()]),
        network=network_with(),
        metrics=FakeMetrics(raises=True),
    )

    provider.instances(ctx, ACCOUNT)
    result = provider.utilization(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    assert result.data[0]["metrics"] == []


def test_two_subscriptions_do_not_share_an_instance_walk(ctx):
    """The memo is keyed by subscription. v1's GCP walk kept its results in a
    module-level list, so a second account inherited the first's (`D5`)."""
    other = CloudAccount(provider="azure", account="sub-999")
    calls = []

    def factory(subscription):
        calls.append(subscription)
        name = f"vm-in-{subscription}"
        return AzureClients(
            subscription=subscription,
            compute=compute_with([vm(name=name)]),
            network=network_with(),
        )

    provider = AzureProvider(client_factory=factory)

    first = provider.instances(ctx, ACCOUNT)
    second = provider.instances(ctx, other)

    assert first.data[0]["name"] == "vm-in-sub-123"
    assert second.data[0]["name"] == "vm-in-sub-999"


# -- storage -------------------------------------------------------------------


def storage_clients(containers, public=False, raises=False):
    def list_containers(resource_group_name, account_name):
        if raises:
            raise RuntimeError("Forbidden")
        return iter(containers)

    return dict(
        resource=NS(resource_groups=NS(list=lambda: iter([NS(name="rg-web")]))),
        storage=NS(
            storage_accounts=NS(
                list_by_resource_group=lambda resource_group_name: iter(
                    [NS(id="/x/storageAccounts/acct", name="acct", location="eastus")]
                )
            ),
            blob_containers=NS(list=list_containers),
        ),
    )


def test_storage_reports_a_public_container(ctx):
    provider = provider_with(
        **storage_clients([NS(name="public-c", public_access="Blob")])
    )

    result = provider.storage(ctx, ACCOUNT)

    (row,) = result.data
    assert row["name"] == "acct"
    assert row["public"] is True
    assert row["permissions"] == ["public-c:public"]


def test_storage_reports_a_private_account_as_not_public(ctx):
    provider = provider_with(
        **storage_clients([NS(name="private-c", public_access=None)])
    )

    (row,) = provider.storage(ctx, ACCOUNT).data
    assert row["public"] is False
    assert row["permissions"] == []


def test_an_unreadable_container_list_is_unknown_not_private(ctx):
    """`public: False` would say the account is definitely not public. It is
    not known to be either way (`F18`)."""
    provider = provider_with(**storage_clients([], raises=True))

    (row,) = provider.storage(ctx, ACCOUNT).data
    assert row["public"] is None
    assert row["permissions"] is None


def test_storage_size_comes_from_the_metrics_api(ctx):
    clients = storage_clients([])
    clients["metrics"] = FakeMetrics([NS(average=1024.0)])
    provider = provider_with(**clients)

    (row,) = provider.storage(ctx, ACCOUNT).data
    assert row["size"] == 1024.0


# -- user_activity ---------------------------------------------------------------


def activity_event(**overrides):
    base = dict(
        event_data_id="evt-1",
        event_timestamp=datetime.datetime(2026, 9, 1, 12, tzinfo=UTC),
        operation_name=NS(value="Microsoft.Compute/virtualMachines/write"),
        resource_provider_name=NS(value="Microsoft.Compute"),
        category=NS(value="Administrative"),
        caller="dana@example.com",
        resource_id="/subscriptions/sub-123/resourceGroups/rg-web",
        resource_group_name="rg-web",
        status=NS(value="Succeeded"),
        level="Informational",
        correlation_id="corr-1",
        http_request=NS(client_ip_address="203.0.113.9"),
        claims={},
    )
    base.update(overrides)
    return NS(**base)


def monitor_with(events):
    return NS(activity_logs=NS(list=lambda filter: iter(events)))


def test_user_activity_maps_an_activity_log_entry(ctx):
    provider = provider_with(monitor=monitor_with([activity_event()]))

    result = provider.user_activity(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    (row,) = result.data
    assert row["id"] == "evt-1"
    assert row["event_name"] == "Microsoft.Compute/virtualMachines/write"
    assert row["user_name"] == "dana@example.com"
    assert row["source_ip"] == "203.0.113.9"
    assert row["success"] is True


def test_a_failed_operation_is_not_a_success(ctx):
    provider = provider_with(
        monitor=monitor_with([activity_event(status=NS(value="Failed"))])
    )

    (row,) = provider.user_activity(ctx, ACCOUNT).data
    assert row["success"] is False


def test_an_entry_with_no_status_leaves_success_unknown(ctx):
    provider = provider_with(monitor=monitor_with([activity_event(status=None)]))

    (row,) = provider.user_activity(ctx, ACCOUNT).data
    assert row["success"] is None


def test_user_activity_says_it_is_not_sign_in_logs(ctx):
    """Entra ID sign-in logs need Microsoft Graph, which is not a dependency.
    The row must not imply a complete sign-in history."""
    provider = provider_with(monitor=monitor_with([activity_event()]))

    (row,) = provider.user_activity(ctx, ACCOUNT).data
    assert "not Entra ID sign-in logs" in row["details"]["source"]
    assert row["mfa_used"] is None


def test_the_activity_window_is_pinned_to_midnight(ctx):
    seen = {}

    def monitor_capturing(events):
        def listing(filter):
            seen["filter"] = filter
            return iter(events)

        return NS(activity_logs=NS(list=listing))

    account = CloudAccount(
        provider="azure",
        account="sub-123",
        start=datetime.date(2026, 1, 1),
        end=datetime.date(2026, 2, 1),
    )
    provider_with(monitor=monitor_capturing([])).user_activity(ctx, account)

    assert "2026-01-01T00:00:00+00:00" in seen["filter"]
    assert "2026-02-01T00:00:00+00:00" in seen["filter"]


# -- load_balancers --------------------------------------------------------------


def load_balancer():
    return NS(
        id="/subscriptions/s/providers/Microsoft.Network/loadBalancers/web-lb",
        name="web-lb",
        location="eastus",
        provisioning_state="Succeeded",
        sku=NS(name="Standard"),
        load_balancing_rules=[NS(frontend_port=80, protocol="Tcp")],
        backend_address_pools=[NS(), NS()],
        frontend_ip_configurations=[
            NS(
                public_ip_address=NS(id="/x/publicIPAddresses/lb-ip"),
                subnet=None,
                zones=["1", "2"],
            )
        ],
    )


def gateway():
    return NS(
        id="/subscriptions/s/providers/Microsoft.Network/applicationGateways/web-ag",
        name="web-ag",
        location="eastus",
        provisioning_state="Succeeded",
        zones=["1"],
        frontend_ports=[NS(id="fp-1", port=443)],
        http_listeners=[
            NS(frontend_port=NS(id="fp-1"), protocol="Https", ssl_profile=None)
        ],
        backend_address_pools=[NS(backend_addresses=[NS(), NS(), NS()])],
    )


def network_balancers(lbs=(), gateways=(), lb_raises=False, ag_raises=False):
    def listing(items, raises):
        def list_all():
            if raises:
                raise RuntimeError("Forbidden")
            return iter(items)

        return NS(list_all=list_all)

    return NS(
        load_balancers=listing(lbs, lb_raises),
        application_gateways=listing(gateways, ag_raises),
    )


def test_load_balancers_collects_both_apis(ctx):
    provider = provider_with(network=network_balancers([load_balancer()], [gateway()]))

    result = provider.load_balancers(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    lb, ag = result.data
    assert lb["name"] == "web-lb"
    assert lb["lb_type"] == "Standard"
    assert lb["scheme"] == "internet-facing"
    assert lb["availability_zones"] == ["1", "2"]
    assert lb["listeners"] == [{"port": 80, "protocol": "Tcp", "ssl_policy": None}]
    assert ag["lb_type"] == "application-gateway"
    assert ag["listeners"][0]["port"] == 443
    assert ag["target_count"] == 3


def test_a_gateway_failure_does_not_discard_the_load_balancers(ctx):
    """One API refusing costs only its own rows — the rule AWS's two balancer
    APIs follow."""
    provider = provider_with(
        network=network_balancers([load_balancer()], ag_raises=True)
    )

    result = provider.load_balancers(ctx, ACCOUNT)

    assert result.outcome is Outcome.OK
    assert [row["name"] for row in result.data] == ["web-lb"]


def test_both_balancer_apis_failing_is_a_failure(ctx):
    provider = provider_with(network=network_balancers(lb_raises=True, ag_raises=True))

    result = provider.load_balancers(ctx, ACCOUNT)

    assert result.outcome is Outcome.FAILED
    assert "Forbidden" in result.error


# -- The client seam ---------------------------------------------------------------


@pytest.mark.parametrize(
    "region,expected",
    [("eastus", "eastus"), ("East US", "eastus"), (None, "global"), ("  ", "global")],
)
def test_regions_are_normalized_for_the_metrics_endpoint(region, expected):
    """The management SDKs report `eastus` from some operations and `East US`
    from others, while the endpoint host wants the compact form."""
    assert normalize_region(region) == expected
    assert metrics_endpoint(region) == f"https://{expected}.metrics.monitor.azure.com"


def test_an_injected_factory_reports_available_without_the_sdk(ctx):
    assert provider_with().available(ctx) is True


def test_every_artifact_returns_rather_than_raises(ctx):
    """`F19`: one artifact failing must not lose the other five. Each method
    is called with no clients at all."""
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


# -- Through the orchestrator ------------------------------------------------


def test_a_real_azure_provider_runs_through_scan_cloud(tmp_path, monkeypatch):
    """The collectors, the provider registry and the envelope writer together.

    `test_cloud.py` drives `_scan_cloud` with a stub; this drives it with the
    real `AzureProvider` over fake clients, which is what catches a mismatch
    between the orchestrator's `getattr(provider, artifact.value)` and the
    methods this class actually defines.
    """
    from verinfast2.core.scanner import Scanner

    clients = AzureClients(
        subscription=ACCOUNT.account,
        compute=compute_with([vm()]),
        network=network_with(),
        monitor=monitor_with([activity_event()]),
        cost=FakeCost([[12.34, 20240201, "Virtual Machines", "USD"]]),
        metrics=FakeMetrics([NS(average=1024.0)]),
        **storage_clients([NS(name="c", public_access=None)]),
    )
    monkeypatch.setattr(
        "verinfast2.cloud.base.provider_for",
        lambda name: AzureProvider(client_factory=lambda s: clients),
    )
    config = ScanConfig(write_files=True, output_dir=tmp_path, cloud=[ACCOUNT])

    result = Scanner(config).scan()

    by_artifact = {r.artifact: r for r in result.artifacts}
    assert len(result.artifacts) == 6
    for artifact in (
        Artifact.COSTS,
        Artifact.INSTANCES,
        Artifact.STORAGE,
        Artifact.USER_ACTIVITY,
    ):
        assert by_artifact[artifact].outcome is Outcome.OK, artifact

    # Utilization runs after instances in CLOUD_ARTIFACTS order, so the
    # memoised walk is populated by the time it is asked for.
    assert by_artifact[Artifact.UTILIZATION].outcome is Outcome.OK

    # And the files carry ATD's envelope, named by provider and account.
    import json

    written = by_artifact[Artifact.INSTANCES].path
    assert written is not None and written.name.startswith("azure-sub-123")
    body = json.loads(written.read_text(encoding="utf-8"))
    assert body["metadata"] == {"provider": "azure", "account": "sub-123"}
    assert body["data"][0]["name"] == "web-1"


def test_instances_are_collected_before_utilization():
    """Azure and GCP both measure the VMs their `instances` walk found, so
    `utilization` skips with "instances were not collected" if it runs first.
    The order lives in `CLOUD_ARTIFACTS`, one module away from both providers,
    so it is pinned here rather than left to be rediscovered.
    """
    from verinfast2.models import CLOUD_ARTIFACTS

    order = list(CLOUD_ARTIFACTS)
    assert order.index(Artifact.INSTANCES) < order.index(Artifact.UTILIZATION)

"""UpCloud fleet adapter against a double built from the documented API 1.3
shapes and UpCloud's own recorded sessions (upcloud-go-api fixtures) - no
network. Placeholder identifiers and documentation-range addresses only."""
import base64
import copy
import json
from decimal import Decimal

import httpx
import pytest

from server.adapters import upcloud
from server.adapters.base import AdapterError, Capability, ServerStatus, TrafficCounting
from server.adapters.upcloud import UpcloudAdapter

CRED = json.dumps({"username": "omni-api-a7f3", "password": "fixture-pass-0000"})
UUID = "00aa0000-0000-4000-8000-0000000000a1"
NEW = "00aa0000-0000-4000-8000-0000000000a2"
TEMPLATE = "01000000-0000-4000-8000-0000000000b1"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFixtureKeyOnlyNotARealKey0000000000000 ops@example.test"
GIB = 1024 ** 3


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(upcloud, "POLL_INTERVAL_S", 0)
    monkeypatch.setattr(upcloud.phttp, "BACKOFF_LADDER", (0.0, 0.0, 0.0))


def upcloud_mock(*, state="started", plan="1xCPU-1GB", credits=2550.5, acpi_ignored=False,
                 ip_add_status=201, price_status=200, currency="EUR", usage_status=200,
                 second_server=False):
    srv = {"uuid": UUID, "title": "srv-ams1-01", "hostname": "srv-ams1-01.example.test",
           "state": state, "zone": "nl-ams1", "plan": plan, "core_number": "1",
           "memory_amount": "1024", "license": 0, "created": 1793000000,
           "labels": {"label": [{"key": "env", "value": "prod"}]},
           "tags": {"tag": []},
           # observed live 2026-10-31: these two add up to the plan's allowance
           # (1024 GiB here), whatever the server sent - never usage
           "plan_ipv4_bytes": str(1024 * GIB - 845443), "plan_ipv6_bytes": "845443"}
    other = dict(srv, uuid="00aa0000-0000-4000-8000-0000000000a9", title="srv-ams1-09")
    ips = [
        {"access": "utility", "address": "10.5.0.20", "family": "IPv4", "floating": "no",
         "server": UUID, "mac": "mm:mm:mm:mm:mm:01", "zone": "nl-ams1"},
        {"access": "public", "address": "203.0.113.40", "family": "IPv4", "floating": "no",
         "part_of_plan": "yes", "server": UUID, "mac": "mm:mm:mm:mm:mm:02", "zone": "nl-ams1"},
        {"access": "public", "address": "2001:db8::40", "family": "IPv6", "floating": "no",
         "server": UUID, "mac": "mm:mm:mm:mm:mm:03", "zone": "nl-ams1"},
        {"access": "public", "address": "203.0.113.41", "family": "IPv4", "floating": "yes",
         "server": UUID, "mac": "mm:mm:mm:mm:mm:02", "zone": "nl-ams1"},
        # a detached floating IP belongs to no server
        {"access": "public", "address": "203.0.113.99", "family": "IPv4", "floating": "yes",
         "zone": "nl-ams1"},
    ]
    calls = []
    # the restart sequence UpCloud recorded: started -> maintenance -> started
    pending: list[str] = []
    deleted: list[dict] = []
    created_states: list[str] = []
    usage_params: list[dict] = []

    def details():
        mine = [i for i in ips if i.get("server") == UUID]
        ifaces = []
        for idx, (kind, fam) in enumerate((("utility", "IPv4"), ("public", "IPv4"),
                                           ("public", "IPv6")), 1):
            addrs = [i for i in mine if i["access"] == kind and i["family"] == fam]
            if addrs:
                ifaces.append({"index": idx, "type": kind, "mac": addrs[0]["mac"],
                               "ip_addresses": {"ip_address": [
                                   {"address": a["address"], "family": fam,
                                    "floating": a["floating"]} for a in addrs]}})
        d = {k: v for k, v in srv.items() if k != "created"}
        d["networking"] = {"interfaces": {"interface": ifaces}}
        return d

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "api.upcloud.com"
        auth = base64.b64encode(b"omni-api-a7f3:fixture-pass-0000").decode()
        assert req.headers["Authorization"] == f"Basic {auth}"
        p, m = req.url.path.removeprefix("/1.3"), req.method
        body = json.loads(req.content) if req.content else None
        calls.append((m, p, body))
        if p == "/server" and m == "GET":
            rows = [srv] + ([other] if second_server else [])
            if req.url.params.get("uuid"):
                rows = [r for r in rows if r["uuid"] == req.url.params["uuid"]]
            return httpx.Response(200, json={"servers": {"server": copy.deepcopy(rows)}})
        if p == f"/server/{UUID}" and m == "GET":
            if srv["uuid"] == "gone":
                return httpx.Response(404, json={"error": {"error_code": "SERVER_NOT_FOUND",
                                                           "error_message": "no server"}})
            if pending:
                srv["state"] = pending.pop(0)
            return httpx.Response(200, json={"server": details()})
        if p == f"/server/{UUID}/stop" and m == "POST":
            resp = httpx.Response(200, json={"server": details()})
            soft = body["stop_server"].get("stop_type", "soft") == "soft"
            if not (soft and acpi_ignored):
                pending[:] = ["stopped"]
            return resp
        if p == f"/server/{UUID}/start" and m == "POST":
            resp = httpx.Response(200, json={"server": details()})
            pending[:] = ["maintenance", "started"]
            return resp
        if p == f"/server/{UUID}/restart" and m == "POST":
            resp = httpx.Response(200, json={"server": details()})
            pending[:] = ["maintenance", "started"]
            return resp
        if p == f"/server/{UUID}" and m == "PUT":
            for k in ("title", "labels"):
                if k in body["server"]:
                    srv[k] = body["server"][k]
            return httpx.Response(202, json={"server": details()})
        if p == f"/server/{UUID}" and m == "DELETE":
            if srv["state"] != "stopped":
                return httpx.Response(409, json={"error": {"error_code": "SERVER_STATE_ILLEGAL",
                                                           "error_message": "not stopped"}})
            deleted.append(dict(req.url.params))
            srv["uuid"] = "gone"
            return httpx.Response(204)
        if p == "/ip_address" and m == "POST":
            if ip_add_status != 201:
                return httpx.Response(ip_add_status, json={"error": {
                    "error_code": "IP_ADDRESS_RESOURCES_UNAVAILABLE", "error_message": "none left"}})
            new = {"access": "public", "address": "203.0.113.42", "family": "IPv4",
                   "floating": "yes", "mac": body["ip_address"]["mac"], "server": UUID,
                   "zone": "nl-ams1"}
            ips.append(new)
            return httpx.Response(201, json={"ip_address": new})
        if p.startswith("/ip_address/"):
            addr = p.removeprefix("/ip_address/")
            hit = next((i for i in ips if i["address"] == addr), None)
            if hit is None:
                return httpx.Response(404, json={"error": {"error_code": "IP_ADDRESS_NOT_FOUND",
                                                           "error_message": "no such address"}})
            if m == "DELETE":
                ips.remove(hit)
                return httpx.Response(204)
            return httpx.Response(200, json={"ip_address": hit})
        if p == "/ip_address" and m == "GET":
            return httpx.Response(200, json={"ip_addresses": {"ip_address": copy.deepcopy(ips)}})
        if p == "/server" and m == "POST":
            created_states[:] = ["maintenance", "started"]
            return httpx.Response(202, json={"server": {"uuid": NEW, "state": "maintenance"}})
        if p == f"/server/{NEW}" and m == "GET":
            return httpx.Response(200, json={"server": {"uuid": NEW, "state": (
                created_states.pop(0) if len(created_states) > 1 else created_states[0])}})
        if p == "/storage/template":
            return httpx.Response(200, json={"storages": {"storage": [
                {"uuid": TEMPLATE, "title": "Ubuntu Server 24.04 LTS (Noble Numbat)",
                 "access": "public", "type": "template", "template_type": "cloud-init",
                 "state": "online", "size": 4},
                {"uuid": "01000000-0000-4000-8000-0000000000b2", "title": "my-golden-image",
                 "access": "private", "type": "template", "template_type": "native",
                 "state": "online", "size": 10},
                {"uuid": "01000000-0000-4000-8000-0000000000b3", "title": "half-copied",
                 "access": "private", "type": "template", "state": "maintenance", "size": 10},
            ]}})
        if p == "/account/resource_network_usage":
            if usage_status != 200:
                return httpx.Response(usage_status, json={"error": {"error_code": "X",
                                                                    "error_message": "down"}})
            usage_params.append(dict(req.url.params))
            day = lambda rid, n, d: {"resource_id": rid, "sent_bytes": n, "zone": "nl-ams1",  # noqa: E731
                                     "service": "server_public", "start_time": d}
            return httpx.Response(200, json={"stats": {"stat": [
                day(UUID, 2 * GIB, "2026-10-30T00:00:00Z"),
                day(UUID, 1 * GIB, "2026-10-31T00:00:00Z"),
                day("00aa0000-0000-4000-8000-0000000000a9", 5 * GIB, "2026-10-31T00:00:00Z"),
            ]}})
        if p == "/account/current_network_usage":
            if usage_status != 200:
                return httpx.Response(usage_status, json={"error": {"error_code": "X",
                                                                    "error_message": "down"}})
            return httpx.Response(200, json={"stats": {"current_network_usage": {
                "accumulated_quota_bytes": 26996937264, "hourly_quota_increase_bytes": 818089008,
                "projected_monthly_quota_bytes": 33541649328,
                "total_sent_bytes": 641165749824, "updated": "2026-10-31T15:00:00Z"}}})
        if p == "/account":
            return httpx.Response(200, json={"account": {"credits": credits,
                                                         "username": "omni-api-a7f3"}})
        if p == "/plan":
            return httpx.Response(200, json={"plans": {"plan": [
                {"name": "1xCPU-1GB", "core_number": 1, "memory_amount": 1024,
                 "storage_size": 25, "storage_tier": "maxiops", "public_traffic_out": 1024},
                {"name": "2xCPU-4GB", "core_number": 2, "memory_amount": 4096,
                 "storage_size": 80, "storage_tier": "maxiops", "public_traffic_out": 4096},
                {"name": "DEV-1xCPU-1GB", "core_number": 1, "memory_amount": 1024,
                 "storage_size": 20, "storage_tier": None, "public_traffic_out": 1024},
            ]}})
        if p == "/price":
            if price_status != 200:
                return httpx.Response(price_status, json={"error": {"error_code": "X",
                                                                    "error_message": "down"}})
            return httpx.Response(200, json={"prices": {"currency": currency, "zone": [
                {"name": "nl-ams1", "ipv4_address": {"amount": 1, "price": 0.45},
                 "server_plan_1xCPU-1GB": {"amount": 1, "price": 0.744},
                 "server_plan_2xCPU-4GB": {"amount": 1, "price": 2.976}},
            ]}})
        if p == "/zone":
            return httpx.Response(200, json={"zones": {"zone": [
                {"id": "nl-ams1", "description": "Amsterdam #1", "public": "yes"}]}})
        return httpx.Response(404, json={"error": {"error_code": "NOT_FOUND",
                                                   "error_message": f"no double for {m} {p}"}})

    handler.deleted = deleted
    handler.usage_params = usage_params
    return httpx.MockTransport(handler), calls, srv, ips


def adapter(transport):
    return UpcloudAdapter(1, "upcloud-a", CRED, http=transport)


async def test_fleet_maps_state_ips_traffic_and_price():
    t, _, _, _ = upcloud_mock()
    [s] = await adapter(t).list_servers()
    assert (s.provider_id, s.name, s.status) == (UUID, "srv-ams1-01", ServerStatus.RUNNING)
    assert s.ipv4 == "203.0.113.40" and s.region == "nl-ams1 / Amsterdam #1"
    assert s.server_type == "1xCPU-1GB" and s.labels == {"env": "prod"}
    assert s.created is not None and s.created.year == 2026
    # utility (private) and other servers' addresses are not this server's public IPs
    assert [(i.address, i.version, i.primary, i.kind) for i in s.ips] == [
        ("203.0.113.40", 4, True, "public"),
        ("2001:db8::40", 6, True, "public"),
        ("203.0.113.41", 4, False, "floating"),
    ]
    # what UpCloud measured leaving this server this month (2 + 1 GiB), against
    # the account's fair transfer limit - the account's only server owns it
    a = s.allowance
    assert a.used_bytes == 3 * GIB and a.included_bytes == 33541649328
    assert a.counting is TrafficCounting.OUTGOING_ONLY
    assert a.overage_price is None and a.projected_overage_cost is None  # never billed
    month = t.handler.usage_params[0]
    assert month["from"].endswith("-01T00:00:00Z") and month["service"] == "server_public"
    # 0.744 cents/hour x 672 h = EUR 5.00, UpCloud's advertised monthly price
    assert s.monthly_price.amount == Decimal("5.00") and s.monthly_price.currency == "EUR"


async def test_power_off_is_a_hard_stop_confirmed_by_the_stopped_state():
    t, calls, srv, _ = upcloud_mock()
    res = await adapter(t).perform_action(Capability.POWER_OFF, UUID, {})
    assert ("POST", f"/server/{UUID}/stop", {"stop_server": {"stop_type": "hard"}}) in calls
    assert srv["state"] == "stopped" and "stopped" in res.detail


async def test_reboot_waits_for_the_restart_to_be_seen_then_started():
    """restart answers 200 while the server still reads started; done only
    after UpCloud shows it leave and come back (recorded sequence)."""
    t, calls, _, _ = upcloud_mock()
    res = await adapter(t).perform_action(Capability.REBOOT, UUID, {})
    restart = next(b for m, p, b in calls if p.endswith("/restart"))
    assert restart["restart_server"]["stop_type"] == "soft"
    assert restart["restart_server"]["timeout_action"] == "destroy"
    states = [p for m, p, _ in calls if m == "GET" and p == f"/server/{UUID}"]
    assert len(states) == 2 and "started" in res.detail


async def test_power_on_from_stopped():
    t, _, srv, _ = upcloud_mock(state="stopped")
    await adapter(t).perform_action(Capability.POWER_ON, UUID, {})
    assert srv["state"] == "started"


async def test_a_shutdown_the_os_ignores_times_out_never_succeeds(monkeypatch):
    """soft stop is ACPI only: an OS that ignores it never reaches stopped."""
    t, calls, srv, _ = upcloud_mock(acpi_ignored=True)
    monkeypatch.setitem(upcloud.POLL_BUDGET_S, Capability.SHUTDOWN, 0.05)
    with pytest.raises(upcloud.ActionTimeout):
        await adapter(t).perform_action(Capability.SHUTDOWN, UUID, {})
    assert ("POST", f"/server/{UUID}/stop", {"stop_server": {"stop_type": "soft"}}) in calls
    assert srv["state"] == "started"


async def test_rename_sets_the_title_and_confirms_it():
    t, calls, srv, _ = upcloud_mock()
    await adapter(t).perform_action(Capability.RENAME, UUID, {"name": "srv-ams1-02"})
    assert ("PUT", f"/server/{UUID}", {"server": {"title": "srv-ams1-02"}}) in calls
    assert srv["title"] == "srv-ams1-02"


async def test_relabel_replaces_the_label_set():
    t, calls, srv, _ = upcloud_mock()
    await adapter(t).perform_action(Capability.RELABEL, UUID, {"labels": {"role": "relay"}})
    assert srv["labels"] == {"label": [{"key": "role", "value": "relay"}]}


async def test_get_server_reads_one_server_with_its_ips():
    t, calls, _, _ = upcloud_mock()
    s = await adapter(t).get_server(UUID)
    assert s.provider_id == UUID and s.ipv4 == "203.0.113.40"
    with pytest.raises(AdapterError) as e:
        await adapter(t).get_server("00aa0000-0000-4000-8000-00000000dead")
    assert e.value.status_code == 404


async def test_delete_stops_the_server_first_and_confirms_it_is_gone():
    """UpCloud deletes only stopped servers; storage goes with it, backups
    stay (UpCloud's default)."""
    t, calls, srv, _ = upcloud_mock()
    res = await adapter(t).perform_action(Capability.DELETE, UUID, {})
    verbs = [(m, p) for m, p, _ in calls if m != "GET"]
    assert verbs == [("POST", f"/server/{UUID}/stop"), ("DELETE", f"/server/{UUID}")]
    assert t.handler.deleted == [{"storages": "1"}]
    assert "deleted" in res.detail


async def test_add_ip_attaches_one_floating_ip_to_the_public_interface():
    t, calls, _, _ = upcloud_mock()
    ip = await adapter(t).add_ip(UUID)
    posts = [b for m, p, b in calls if (m, p) == ("POST", "/ip_address")]
    assert posts == [{"ip_address": {"family": "IPv4", "floating": "yes",
                                     "mac": "mm:mm:mm:mm:mm:02"}}]
    assert (ip.address, ip.primary, ip.kind) == ("203.0.113.42", False, "floating")


async def test_add_ip_is_sent_exactly_once_even_on_a_server_error():
    """buying an IP is never retried: a 5xx may still have bought it"""
    t, calls, _, _ = upcloud_mock(ip_add_status=500)
    with pytest.raises(AdapterError):
        await adapter(t).add_ip(UUID)
    assert [(m, p) for m, p, _ in calls].count(("POST", "/ip_address")) == 1


async def test_release_ip_gives_back_a_floating_ip_and_confirms_it_is_gone():
    t, calls, _, ips = upcloud_mock()
    await adapter(t).release_ip(UUID, "203.0.113.41")
    assert ("DELETE", "/ip_address/203.0.113.41", None) in calls
    assert "203.0.113.41" not in {i["address"] for i in ips}


async def test_release_ip_never_touches_the_servers_own_address():
    t, calls, _, _ = upcloud_mock()
    with pytest.raises(AdapterError, match="never released"):
        await adapter(t).release_ip(UUID, "203.0.113.40")
    assert not [c for c in calls if c[0] == "DELETE"]


async def test_release_ip_of_another_servers_ip_is_refused():
    t, calls, _, _ = upcloud_mock()
    with pytest.raises(AdapterError, match="not attached"):
        await adapter(t).release_ip(UUID, "203.0.113.99")
    assert not [c for c in calls if c[0] == "DELETE"]


async def test_ip_cost_is_the_zones_hourly_ipv4_price():
    t, _, _, _ = upcloud_mock()
    cost = await adapter(t).ip_cost(UUID)
    # 0.45 cents an hour in the account's currency
    assert cost.per == "hour" and cost.price.amount == Decimal("0.0045")
    assert cost.price.currency == "EUR"


async def test_billing_reads_the_credit_balance_in_cents():
    t, _, _, _ = upcloud_mock(credits=2550.5)
    b = await adapter(t).get_billing()
    assert b.balance.amount == Decimal("25.505") and b.balance.currency == "EUR"
    # no invoice or month-to-date figure this adapter can vouch for
    assert {"invoices", "month_to_date", "upcoming", "renewals"} <= set(b.not_exposed)
    assert "balance" not in b.not_exposed


async def test_a_price_list_outage_fails_billing_instead_of_hiding_the_balance():
    """momentarily unreadable is "-", never "not exposed" (design.md 6)"""
    t, _, _, _ = upcloud_mock(price_status=503)
    with pytest.raises(AdapterError):
        await adapter(t).get_billing()
    assert await adapter(t).ip_cost(UUID) is None


async def test_zero_credits_reads_not_exposed_never_a_zero_balance():
    """UpCloud shows 0 to a user without billing permission (upctl: Denied)"""
    t, _, _, _ = upcloud_mock(credits=0)
    b = await adapter(t).get_billing()
    assert b.balance is None and "balance" in b.not_exposed


async def test_plan_catalog_one_row_per_plan_and_zone_with_hourly_and_monthly_price():
    t, _, _, _ = upcloud_mock()
    plans = {(p.name, p.location): p for p in await adapter(t).list_plans()}
    p = plans[("1xCPU-1GB", "nl-ams1")]
    assert (p.adapter, p.cpu_cores, p.ram_gb, p.disk_gb, p.disk_type) == ("upcloud", 1, 1.0, 25, "maxiops")
    assert p.price_hourly.amount == Decimal("0.00744")
    assert p.price_monthly.amount == Decimal("5.00")
    assert p.included_traffic_bytes == 1024 * GIB
    assert p.counting is TrafficCounting.OUTGOING_ONLY and p.overage_price is None
    # one floating IP: 0.45 c/h x 672 h
    assert p.extra_ip.kind == "floating" and p.extra_ip.price.amount == Decimal("3.02")
    # five public addresses per server, two of them the new server's own IPv4 + IPv6
    assert p.extra_ip.limit == 3
    assert plans[("2xCPU-4GB", "nl-ams1")].price_monthly.amount == Decimal("20.00")


async def test_a_price_list_outage_fails_the_catalog_instead_of_emptying_it():
    t, _, _, _ = upcloud_mock(price_status=503)
    with pytest.raises(AdapterError):
        await adapter(t).list_plans()


async def test_a_price_list_outage_leaves_the_fleet_readable():
    t, _, _, _ = upcloud_mock(price_status=503)
    [s] = await adapter(t).list_servers()
    assert s.monthly_price is None and s.ipv4 == "203.0.113.40"


async def test_images_are_the_online_public_templates():
    """public templates are the same in every account; a private one would
    fail when the order lands on another account"""
    t, _, _, _ = upcloud_mock()
    imgs = await adapter(t).list_images()
    assert [i["id"] for i in imgs] == [TEMPLATE]
    assert imgs[0]["name"].startswith("Ubuntu Server 24.04")


async def test_provision_clones_the_template_with_the_ssh_key_and_waits_for_started():
    t, calls, _, _ = upcloud_mock()
    pid = await adapter(t).provision("1xCPU-1GB", "nl-ams1", {
        "hostname": "srv-new-01", "image": TEMPLATE, "ssh_key": KEY})
    assert pid == NEW
    [order] = [b["server"] for m, p, b in calls if (m, p) == ("POST", "/server")]
    assert (order["zone"], order["plan"], order["hostname"], order["title"]) == ("nl-ams1", "1xCPU-1GB", "srv-new-01", "srv-new-01")
    [disk] = order["storage_devices"]["storage_device"]
    # the plan's own disk: 25 GB MaxIOPS
    assert (disk["action"], disk["storage"], disk["size"], disk["tier"]) == ("clone", TEMPLATE, 25, "maxiops")
    assert order["login_user"]["ssh_keys"]["ssh_key"] == [KEY]
    assert order["metadata"] == "yes"  # cloud-init templates read the key from it
    kinds = [(i["type"], i["ip_addresses"]["ip_address"][0]["family"])
             for i in order["networking"]["interfaces"]["interface"]]
    assert kinds == [("public", "IPv4"), ("utility", "IPv4"), ("public", "IPv6")]


async def test_provision_never_guesses_a_storage_tier():
    t, calls, _, _ = upcloud_mock()
    await adapter(t).provision("DEV-1xCPU-1GB", "nl-ams1", {"image": TEMPLATE, "ssh_key": KEY})
    [order] = [b["server"] for m, p, b in calls if (m, p) == ("POST", "/server")]
    [disk] = order["storage_devices"]["storage_device"]
    assert "tier" not in disk and disk["size"] == 20


async def test_provision_without_an_ssh_key_buys_nothing():
    """the panel never handles root passwords"""
    t, calls, _, _ = upcloud_mock()
    with pytest.raises(AdapterError, match="SSH public key"):
        await adapter(t).provision("1xCPU-1GB", "nl-ams1", {"image": TEMPLATE})
    assert not [c for c in calls if c[0] == "POST"]


async def test_an_address_the_account_does_not_allow_gets_an_actionable_error():
    """the exact answer UpCloud gives an account whose API access excludes
    the panel's IP"""
    def handler(req):
        return httpx.Response(403, json={"error": {
            "error_code": "UNAUTHORIZED_ADDRESS",
            "error_message": "your account is not allowed to access the API from this IP address"}})
    with pytest.raises(AdapterError) as e:
        await adapter(httpx.MockTransport(handler)).list_servers()
    assert e.value.status_code == 403
    # names the panel's account, never the login (only its last 4 are ever shown)
    assert "Allow Basic Auth API access" in str(e.value) and "upcloud-a" in str(e.value)
    assert "omni-api-a7f3" not in str(e.value)


async def test_each_account_prices_in_its_own_currency():
    """two accounts, two currencies: one account's price list never leaks
    into another's servers"""
    eur, _, _, _ = upcloud_mock(currency="EUR")
    usd, _, _, _ = upcloud_mock(currency="USD")
    [a] = await UpcloudAdapter(1, "upcloud-eu", CRED, http=eur).list_servers()
    [b] = await UpcloudAdapter(2, "upcloud-us", CRED, http=usd).list_servers()
    assert (a.monthly_price.currency, b.monthly_price.currency) == ("EUR", "USD")
    billing = await UpcloudAdapter(1, "upcloud-eu", CRED, http=eur).get_billing()
    assert billing.balance.currency == "EUR"


# -- the panel: registry, credentials, several UpCloud accounts -----------------

HDRS = {"X-Requested-With": "XMLHttpRequest"}


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from server.main import create_app
    with TestClient(create_app()) as c:
        c.post("/api/auth/setup", json={"username": "admin", "password": "pw123456"},
               headers=HDRS)
        yield c


def test_upcloud_is_a_full_fleet_provider_with_a_username_password_form(client):
    row = {a["key"]: a for a in client.get("/api/adapters").json()}["upcloud"]
    assert row["display_name"] == "UpCloud" and row["orders"] is True
    assert [(f["name"], f["secret"]) for f in row["credential_fields"]] == \
        [("username", False), ("password", True)]
    assert {"power_off", "reboot", "rename", "delete", "ip_change"} <= set(row["capabilities"])
    # UpCloud keeps no SSH keys at account level: an order must carry one
    assert row["order_ssh_key"] is True


def test_several_upcloud_accounts_live_side_by_side(client):
    for name, user in (("upcloud-a", "omni-api-a7f3"), ("upcloud-b", "omni-api-b2c9")):
        r = client.post("/api/accounts", headers=HDRS, json={
            "adapter": "upcloud", "name": name,
            "fields": {"username": user, "password": "fixture-pass-0000"}})
        assert r.status_code == 200, r.text
    rows = [a for a in client.get("/api/accounts").json() if a["adapter"] == "upcloud"]
    # only the login name's tail is ever shown, never the password's
    assert [(a["name"], a["last4"]) for a in rows] == [("upcloud-a", "a7f3"),
                                                      ("upcloud-b", "b2c9")]
    r = client.post("/api/accounts", headers=HDRS, json={
        "adapter": "upcloud", "name": "x", "fields": {"username": "omni-api-c1"}})
    assert r.status_code == 400 and "Password" in r.json()["detail"]


def _blocked(req):
    return httpx.Response(403, json={"error": {"error_code": "UNAUTHORIZED_ADDRESS",
                                               "error_message": "not from this IP"}})


def _two_accounts(monkeypatch):
    """account 1's API access excludes the panel; account 2 works"""
    from server import accounts
    blocked = accounts.create_account("upcloud", "upcloud-blocked", fields={
        "username": "omni-api-a7f3", "password": "fixture-pass-0000"})
    good = accounts.create_account("upcloud", "upcloud-ok", fields={
        "username": "omni-api-a7f3", "password": "fixture-pass-0000"})
    t, _, _, _ = upcloud_mock()
    monkeypatch.setattr(accounts, "build_adapter", lambda a: UpcloudAdapter(
        a["id"], a["name"], CRED,
        http=httpx.MockTransport(_blocked) if a["id"] == blocked else t))
    return blocked, good


async def test_the_live_catalog_uses_any_working_account(monkeypatch):
    from server import catalog
    monkeypatch.setattr(catalog, "LIVE", {"upcloud": UpcloudAdapter})
    monkeypatch.setattr(catalog, "SEEDED", {})
    _two_accounts(monkeypatch)
    await catalog.sync_all_once()
    data = catalog.read()
    assert {(r["plan_name"], r["location"]) for r in data["plans"]} == \
        {("1xCPU-1GB", "nl-ams1"), ("2xCPU-4GB", "nl-ams1")}
    [state] = [s for s in data["state"] if s["adapter"] == "upcloud"]
    assert state["last_error"] is None


async def test_an_account_whose_credential_will_not_load_is_skipped(monkeypatch):
    from server import accounts, catalog
    blocked, good = _two_accounts(monkeypatch)
    built = accounts.build_adapter

    def build(a):
        if a["id"] == blocked:
            raise AdapterError("stored credential is not in this provider's field format")
        return built(a)
    monkeypatch.setattr(accounts, "build_adapter", build)
    plans = await catalog.from_any_account("upcloud", lambda a: a.list_plans())
    assert plans and all(p.adapter == "upcloud" for p in plans)


def test_order_images_come_from_any_working_account(client, monkeypatch):
    _two_accounts(monkeypatch)
    imgs = client.get("/api/catalog/images?adapter=upcloud").json()
    assert TEMPLATE in [i["id"] for i in imgs]


async def test_a_shared_fair_transfer_limit_is_no_single_servers_allowance():
    """two servers draw on one account-wide limit: each shows what it sent,
    the pool is stated once as a facet, never split by guesswork"""
    t, _, _, _ = upcloud_mock(second_server=True)
    a, b = await adapter(t).list_servers()
    assert (a.allowance.used_bytes, b.allowance.used_bytes) == (3 * GIB, 5 * GIB)
    assert a.allowance.included_bytes is None and b.allowance.included_bytes is None
    pool = {f.label: f.value for f in a.facets}["account transfer"]
    assert "641.17 GB sent" in pool and "33.54 GB" in pool


async def test_a_usage_outage_leaves_traffic_missing_not_zero():
    t, _, _, _ = upcloud_mock(usage_status=503)
    [s] = await adapter(t).list_servers()
    assert s.ipv4 == "203.0.113.40"
    assert s.allowance is None or s.allowance.used_bytes is None

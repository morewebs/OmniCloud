"""UpCloud adapter (api.upcloud.com/1.3, HTTP Basic).

Verified against the API 1.3 docs (developers.upcloud.com/1.3), UpCloud's
own SDKs (upcloud-go-api, upcloud-cli, the OpenAPI-generated
upcloud-php-api) and the sessions upcloud-go-api recorded against the live
API (upcloud/service/fixtures/*.yaml), and read-only against a live account
on 2026-10-31 - see docs/provider-truth.md:
- Auth: HTTP Basic with an UpCloud (sub)account whose "Allow Basic Auth API
  access" is on (account `allow_api`), from an allowed address
  (`ip_filters`); otherwise 403 UNAUTHORIZED_ADDRESS. Both are set in the
  Hub (Account -> Permissions). Errors are {"error": {"error_code",
  "error_message"}}. The Hub's own sign-in needs an hCaptcha, so it is not
  a route for the panel.
- Lists are wrapped twice: {"servers": {"server": [...]}}. Server rows carry
  title (display name), hostname, state, zone, plan, labels and created
  (UNIX seconds). Their plan_ipv4_bytes / plan_ipv6_bytes are NOT usage:
  live, the two add up to the plan's allowance whatever the server sent.
- States: started | stopped | maintenance | error.
- Traffic: zero-cost egress (2024-05-07) - public egress is included and
  never charged; past the account-wide Fair Transfer Limit UpCloud may
  throttle to 100 Mbit/s. Ingress is free. What each server sent is
  GET /account/resource_network_usage (daily, service server_public); the
  pool is GET /account/current_network_usage, whose quota accrues hourly
  while resources exist (projected_monthly_quota_bytes).
- Prices (GET /price): per zone, "server_plan_<plan>" and "ipv4_address"
  in CENTS per hour, in the account's currency (prices.currency); VAT is
  not stated. A plan's hourly price x 672 h is its advertised monthly
  price (1xCPU-1GB: 0.744 c/h x 672 = EUR 5.00), shown as the monthly price.
- Credits (GET /account) are in cents (upcloud-cli "Credits are returned
  in cents"); 0 is what a user without billing permission sees (upctl
  prints it as "Denied"), so 0 reads as not exposed.
- Extra IPv4 = floating IPs: POST /ip_address {family, floating: yes, mac
  of the server's public IPv4 interface} -> 201, attached to a running
  server (recorded session attachmodifyreleasefloatingipaddress); DELETE
  /ip_address/{address} -> 204. At most five public IPs per server. A
  floating IP must be configured on the server's OS. The server's own
  (non-floating) addresses are never released here.
- Actions answer 200/202 with the server as it was; completion is the
  state the provider reports afterwards (start/stop/restart, PUT for
  title/labels, DELETE -> 204 then 404).
"""
from __future__ import annotations

import asyncio
import base64
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from . import http as phttp
from .base import (
    ActionResult, ActionTimeout, AdapterError, Allowance, Billing, Capability, CredentialField,
    Facet, IpAddress, IpCost, IpOffer, Money, Plan, ProviderAdapter, Server, ServerStatus,
    TrafficCounting, UnsupportedAction,
)

API = "https://api.upcloud.com/1.3"
POLL_INTERVAL_S = 3.0
# seconds per capability; past it the action is failed, never "done"
POLL_BUDGET_S = {
    Capability.POWER_ON: 300, Capability.POWER_OFF: 180, Capability.SHUTDOWN: 180,
    Capability.REBOOT: 300,
}
PROVISION_BUDGET_S = 900
# (path verb, body, state that confirms it). Soft stop is ACPI only; the
# restart's soft stop falls back to a hard one after 60 s (timeout_action
# destroy). Bodies mirror UpCloud's recorded requests.
POWER = {
    Capability.POWER_ON: ("start", {"server": {}}, "started"),
    Capability.POWER_OFF: ("stop", {"stop_server": {"stop_type": "hard"}}, "stopped"),
    Capability.SHUTDOWN: ("stop", {"stop_server": {"stop_type": "soft"}}, "stopped"),
    Capability.REBOOT: ("restart", {"restart_server": {
        "stop_type": "soft", "timeout": "60", "timeout_action": "destroy"}}, "started"),
}
GIB = 1024 ** 3
HOURS_PER_MONTH = 672  # hourly price x 672 = UpCloud's advertised monthly price
CATALOG_TTL_S = 24 * 3600

STATUS_MAP = {
    "started": ServerStatus.RUNNING,
    "stopped": ServerStatus.OFF,
    "maintenance": ServerStatus.UNKNOWN,
    "error": ServerStatus.UNKNOWN,
}

# account_id -> ({plans, prices, currency, zones}, monotonic ts). Prices are
# in each account's own currency, so the cache is per account.
_catalogs: dict[int, tuple[dict, float]] = {}


def _items(obj: Any, outer: str, inner: str) -> list[dict]:
    """UpCloud's double wrapping: {"servers": {"server": [...]}}."""
    return ((obj or {}).get(outer) or {}).get(inner) or []


def _labels(row: dict) -> dict[str, str]:
    return {lb["key"]: str(lb.get("value", ""))
            for lb in _items(row, "labels", "label") if lb.get("key")}


def _cents(price: Any, factor: int = 1) -> Decimal | None:
    try:
        return (Decimal(str(price)) * factor / 100).quantize(Decimal("0.01"))
    except (ArithmeticError, ValueError):
        return None


def _zone_price(cat: dict, zone: str, item: str) -> Any:
    """Cents per hour of one price-list item in one zone; None = unpriced."""
    return ((cat["prices"].get(zone) or {}).get(item) or {}).get("price")


def _gib(n: int | None) -> int | None:
    return n * GIB if n is not None else None


def _iface(kind: str, family: str) -> dict:
    return {"type": kind, "ip_addresses": {"ip_address": [{"family": family}]}}


class UpcloudAdapter(ProviderAdapter):
    key = "upcloud"
    display_name = "UpCloud"
    # explicit, never frozenset(Capability)
    capabilities = frozenset({
        Capability.POWER_ON, Capability.POWER_OFF, Capability.SHUTDOWN, Capability.REBOOT,
        Capability.RENAME, Capability.RELABEL, Capability.DELETE,
        Capability.IP_ADD, Capability.IP_RELEASE, Capability.IP_CHANGE,
    })
    credential_fields = (
        CredentialField(name="username", label="API username", secret=False,
                        help="an UpCloud account or subaccount with API access"),
        CredentialField(name="password", label="Password"),
    )
    order_ssh_key = True

    def __init__(self, account_id: int, account_name: str, token: str, http=None):
        super().__init__(account_id, account_name, token, http)
        cred = self.credential()
        basic = "Basic " + base64.b64encode(
            f"{cred.get('username', '')}:{cred.get('password', '')}".encode()).decode()
        self.h = phttp.ProviderHttpClient(
            API, lambda req: req.headers.__setitem__("Authorization", basic), transport=http)

    async def close(self) -> None:
        await self.h.aclose()

    async def _get_json(self, path: str, params: dict | None = None) -> Any:
        """GET, with UpCloud's two access refusals turned into what to fix."""
        try:
            return await self.h.get_json(path, params)
        except AdapterError as e:
            if e.status_code == 403 and "UNAUTHORIZED_ADDRESS" in str(e):
                raise AdapterError(
                    f"UpCloud refuses API access for account {self.account_name} - in the "
                    "Hub (Account -> Permissions) turn on \"Allow Basic Auth API access\" and "
                    "add the panel server's IP to its addresses", status_code=403) from e
            if e.status_code == 401:
                raise AdapterError(f"UpCloud rejected the login of account {self.account_name} "
                                   "(401) - check the username and password",
                                   status_code=401) from e
            raise

    # -- reads -----------------------------------------------------------

    async def list_servers(self) -> list[Server]:
        rows = _items(await self._get_json("/server"), "servers", "server")
        ips = _items(await self._get_json("/ip_address"), "ip_addresses", "ip_address")
        cat = await self._catalog()
        sent, pool = await self._usage()
        return [self._server(row, ips, cat, sent, pool, alone=len(rows) == 1) for row in rows]

    async def get_server(self, provider_id: str) -> Server:
        # the fleet read, so one server never reads differently from the list
        # (its allowance depends on how many servers share the account's pool)
        server = next((s for s in await self.list_servers() if s.provider_id == provider_id), None)
        if server is None:
            raise AdapterError(f"no such server: {provider_id}", status_code=404)
        return server

    async def _usage(self) -> tuple[dict[str, int] | None, dict | None]:
        """(public bytes each server sent this calendar month, the account's
        fair transfer pool), as UpCloud measured them. Unreadable -> None:
        momentarily missing, never zero."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        month = now.replace(day=1, hour=0, minute=0, second=0)
        try:
            stats = _items(await self._get_json("/account/resource_network_usage", {
                "from": month.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "to": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "accumulate": "day", "service": "server_public"}), "stats", "stat")
            pool = ((await self._get_json("/account/current_network_usage")).get("stats")
                    or {}).get("current_network_usage")
        except AdapterError:
            return None, None
        sent: dict[str, int] = {}
        for st in stats:
            if st.get("service") == "server_public" and st.get("sent_bytes") is not None:
                sent[st["resource_id"]] = sent.get(st["resource_id"], 0) + int(st["sent_bytes"])
        return sent, pool or None

    async def _details(self, uuid: str) -> dict:
        return (await self._get_json(f"/server/{uuid}")).get("server") or {}

    async def _state(self, uuid: str) -> str:
        return str((await self._details(uuid)).get("state", ""))

    # -- actions ----------------------------------------------------------

    async def perform_action(self, cap: Capability, server_id: str,
                             params: dict[str, Any]) -> ActionResult:
        if cap in POWER:
            verb, body, target = POWER[cap]
            await self.h.post_json(f"/server/{server_id}/{verb}", body)
            # restart answers while the server still reads started: it is
            # done only once UpCloud has shown it leave that state and return
            await self._await_state(server_id, target, POLL_BUDGET_S[cap],
                                    must_leave=cap is Capability.REBOOT)
            return ActionResult(detail=f"{verb}: server {target}")
        if cap is Capability.RENAME:
            await self.h.put_json(f"/server/{server_id}", {"server": {"title": params["name"]}})
            if (await self._details(server_id)).get("title") != params["name"]:
                raise AdapterError("rename not confirmed by provider view")
            return ActionResult(detail="renamed")
        if cap is Capability.RELABEL:
            labels = {str(k): str(v) for k, v in params["labels"].items()}
            await self.h.put_json(f"/server/{server_id}", {"server": {"labels": {"label": [
                {"key": k, "value": v} for k, v in labels.items()]}}})
            if _labels(await self._details(server_id)) != labels:
                raise AdapterError("labels not confirmed by provider view")
            return ActionResult(detail="labels updated")
        if cap is Capability.DELETE:
            # UpCloud deletes only stopped servers
            if await self._state(server_id) != "stopped":
                verb, body, target = POWER[Capability.POWER_OFF]
                await self.h.post_json(f"/server/{server_id}/{verb}", body)
                await self._await_state(server_id, target, POLL_BUDGET_S[Capability.POWER_OFF])
            r = await self.h.request("DELETE", f"/server/{server_id}", params={"storages": "1"})
            self.h._raise_for_status(r)
            if (await self.h.request("GET", f"/server/{server_id}")).status_code != 404:
                raise AdapterError(f"server {server_id} still lists after delete")
            return ActionResult(detail="deleted with its storage; backups kept (UpCloud default)")
        raise UnsupportedAction(self.key, cap)

    # -- IPs: floating IPs are the swappable extras ------------------------

    async def add_ip(self, server_id: str) -> IpAddress:
        ifaces = _items((await self._details(server_id)).get("networking"), "interfaces", "interface")
        mac = next((i.get("mac") for i in ifaces if i.get("type") == "public" and any(
            a.get("family") == "IPv4" for a in _items(i, "ip_addresses", "ip_address"))), None)
        if not mac:
            raise AdapterError(f"server {server_id} has no public IPv4 interface to attach "
                               "a floating IP to")
        # a purchase: sent once, never retried
        r = await self.h.request("POST", "/ip_address", retry=False, json={
            "ip_address": {"family": "IPv4", "floating": "yes", "mac": mac}})
        self.h._raise_for_status(r)
        address = ((r.json() or {}).get("ip_address") or {}).get("address")
        if not address:
            raise AdapterError("upcloud created a floating IP but returned no address - check "
                               "IP addresses in the Hub (it bills hourly)")
        try:
            got = (await self._get_json(f"/ip_address/{address}")).get("ip_address") or {}
            if got.get("server") != server_id:
                raise AdapterError(f"floating IP {address} is not attached to {server_id}")
        except AdapterError as e:
            try:
                await self.h.delete(f"/ip_address/{address}")
            except AdapterError as cleanup:
                raise AdapterError(f"{e}; floating IP {address} could NOT be released "
                                   f"({cleanup}) - release it in the Hub")
            raise
        return IpAddress(address=address, primary=False, kind="floating")

    async def release_ip(self, server_id: str, address: str) -> None:
        r = await self.h.request("GET", f"/ip_address/{address}")
        if r.status_code == 404:
            return  # already gone
        self.h._raise_for_status(r)
        ip = r.json().get("ip_address") or {}
        if ip.get("server") != server_id:
            raise AdapterError(f"{address} is not attached to server {server_id}")
        if ip.get("floating") != "yes":
            raise AdapterError(f"{address} is the server's own address - never released here")
        await self.h.delete(f"/ip_address/{address}")
        if (await self.h.request("GET", f"/ip_address/{address}")).status_code != 404:
            raise AdapterError(f"floating IP {address} still exists after release")

    async def ip_cost(self, server_id: str) -> IpCost | None:
        note = ("billed hourly while it exists (the zone's ipv4_address price); configure "
                "the floating IP on the server's OS")
        try:
            zone = (await self._details(server_id)).get("zone") or ""
        except AdapterError:
            return None
        cat = await self._catalog()
        if not cat["currency"]:
            return None  # price list unreadable right now
        price = _zone_price(cat, zone, "ipv4_address")
        if price is None:
            return IpCost(price=None, per="hour", note=note)
        return IpCost(price=Money(amount=Decimal(str(price)) / 100, currency=cat["currency"]),
                      per="hour", note=note)

    # -- orders -------------------------------------------------------------

    async def list_images(self) -> list[dict]:
        """Online public templates: the same in every account, so an image
        listed from one account can be ordered on any other."""
        rows = _items(await self._get_json("/storage/template"), "storages", "storage")
        return [{"id": r["uuid"], "name": r.get("title", ""), "os": r.get("template_type") or "",
                 "version": None}
                for r in rows if r.get("state") == "online" and r.get("access") == "public"]

    async def provision(self, plan_name: str, location: str, options: dict) -> str:
        """POST /server: clone the chosen template onto the plan's own disk
        with the operator's SSH key - the panel never handles root passwords.
        The order is sent once; done when UpCloud reports the server started."""
        key = str(options.get("ssh_key") or "").strip()
        if not key:
            raise AdapterError("UpCloud orders need an SSH public key - the panel never "
                               "handles root passwords")
        if not options.get("image"):
            raise AdapterError("choose an image for the new server")
        plan = (await self._fetch_catalog())["plans"].get(plan_name)
        if not plan:
            raise AdapterError(f"no UpCloud plan {plan_name!r}")
        name = options.get("hostname") or f"omni-{plan_name}-{location}".lower()
        disk = {"action": "clone", "storage": str(options["image"]), "title": f"{name}-disk1",
                "size": plan.get("storage_size")}
        if plan.get("storage_tier"):  # never guess a billable tier
            disk["tier"] = plan["storage_tier"]
        r = await self.h.request("POST", "/server", retry=False, json={"server": {
            "zone": location, "plan": plan_name, "title": name, "hostname": name,
            "metadata": "yes",
            "storage_devices": {"storage_device": [disk]},
            "networking": {"interfaces": {"interface": [
                _iface("public", "IPv4"), _iface("utility", "IPv4"), _iface("public", "IPv6")]}},
            "login_user": {"username": "root", "create_password": "no",
                           "ssh_keys": {"ssh_key": [key]}},
        }})
        self.h._raise_for_status(r)
        uuid = str(((r.json() or {}).get("server") or {}).get("uuid") or "")
        if not uuid:
            raise AdapterError("upcloud accepted the order but returned no server id - "
                               "check the Hub before ordering again")
        await self._await_state(uuid, "started", PROVISION_BUDGET_S)
        return uuid

    # -- billing ------------------------------------------------------------

    async def get_billing(self) -> Billing:
        credits = (await self._get_json("/account")).get("account", {}).get("credits")
        # fresh, never the fleet's degraded view: an outage fails the refresh
        # (the panel shows "-"), it never reads as "not exposed"
        currency = (await self._fetch_catalog())["currency"]
        balance = None
        if credits and currency:  # 0 = no billing permission, not an empty wallet
            balance = Money(amount=Decimal(str(credits)) / 100, currency=currency)
        return Billing(model="credit balance; resources are billed hourly against it",
                       balance=balance,
                       not_exposed=(["balance"] if balance is None else [])
                       + ["invoices", "month_to_date", "upcoming", "renewals"])

    async def _await_state(self, uuid: str, target: str, budget: float,
                           must_leave: bool = False) -> None:
        deadline = time.monotonic() + budget
        left, state = not must_leave, "?"
        while time.monotonic() < deadline:
            state = await self._state(uuid)
            if state != target:
                left = True
            elif left:
                return
            if state == "error":
                raise AdapterError(f"upcloud server {uuid} entered the error state")
            await asyncio.sleep(POLL_INTERVAL_S)
        raise ActionTimeout(f"upcloud server {uuid} (last state {state}, waiting for {target})")

    async def _catalog(self) -> dict:
        """Plans, the account's price list and zone names, cached per account.
        Auxiliary to the fleet: unreadable -> prices/allowances not exposed."""
        hit = _catalogs.get(self.account_id)
        if hit and time.monotonic() - hit[1] < CATALOG_TTL_S:
            return hit[0]
        try:
            return await self._fetch_catalog()
        except AdapterError:
            return {"plans": {}, "prices": {}, "currency": None, "zones": {}}

    async def _fetch_catalog(self) -> dict:
        plans = {p["name"]: p for p in _items(await self._get_json("/plan"), "plans", "plan")}
        price_list = (await self._get_json("/price")).get("prices") or {}
        zones = {z["id"]: z.get("description", "")
                 for z in _items(await self._get_json("/zone"), "zones", "zone")}
        cat = {"plans": plans, "zones": zones, "currency": price_list.get("currency"),
               "prices": {z.get("name"): z for z in price_list.get("zone") or []}}
        _catalogs[self.account_id] = (cat, time.monotonic())
        return cat

    async def list_plans(self) -> list[Plan]:
        """One Plan per (plan, zone) the account's price list prices. Fetched
        fresh: a failed read raises, so the previous catalog is kept."""
        cat = await self._fetch_catalog()
        cur, out = cat["currency"], []
        if not cur:
            raise AdapterError("upcloud price list carries no currency - refusing to guess one")
        for zone, zp in cat["prices"].items():
            ip_hourly = _zone_price(cat, zone, "ipv4_address")
            for name, pl in cat["plans"].items():
                hourly = _zone_price(cat, zone, f"server_plan_{name}")
                if hourly is None:
                    continue
                out.append(Plan(
                    adapter=self.key, name=name, location=zone,
                    cpu_cores=pl.get("core_number"),
                    ram_gb=pl["memory_amount"] / 1024 if pl.get("memory_amount") else None,
                    disk_gb=pl.get("storage_size"), disk_type=pl.get("storage_tier"),
                    price_hourly=Money(amount=Decimal(str(hourly)) / 100, currency=cur),
                    price_monthly=Money(amount=_cents(hourly, HOURS_PER_MONTH), currency=cur),
                    included_traffic_bytes=_gib(pl.get("public_traffic_out")),
                    counting=TrafficCounting.OUTGOING_ONLY,
                    traffic_note="pooled into the account-wide fair transfer limit; never "
                                 "billed, may be throttled to 100 Mbit/s past it",
                    extra_ip=IpOffer(
                        kind="floating", included=1,
                        price=(Money(amount=_cents(ip_hourly, HOURS_PER_MONTH), currency=cur)
                               if ip_hourly is not None else None),
                        # five public IPs per server; a new server holds its IPv4 + IPv6
                        limit=3, note="billed hourly; at most five public IPs per server"),
                    billing_model="credit balance, billed hourly",
                ))
        return out

    def _server(self, row: dict, ips: list[dict], cat: dict, sent: dict[str, int] | None,
                pool: dict | None, alone: bool) -> Server:
        uuid, zone, plan_name = row["uuid"], row.get("zone") or "", row.get("plan") or ""
        mine = [i for i in ips if i.get("server") == uuid and i.get("access") == "public"]
        # every non-floating address is the server's own (never swapped), the
        # plan's IPv4 first; floating IPs are the swappable extras
        mine.sort(key=lambda i: (i.get("floating") == "yes", i.get("family") != "IPv4",
                                 i.get("part_of_plan") != "yes"))
        addresses = [IpAddress(address=i["address"], version=6 if i.get("family") == "IPv6" else 4,
                               primary=i.get("floating") != "yes",
                               kind="floating" if i.get("floating") == "yes" else "public")
                     for i in mine]
        ipv4 = next((a.address for a in addresses if a.primary and a.version == 4), None)

        # plan_ipv4_bytes/plan_ipv6_bytes are not usage: live they add up to
        # the plan's allowance. The measurement is the network-usage stats.
        # The fair transfer limit is one pool per account: it is this
        # server's allowance only when the server is the account's only one.
        used = sent.get(uuid, 0) if sent is not None else None
        included = pool.get("projected_monthly_quota_bytes") if pool and alone else None
        allowance = Allowance(
            included_bytes=included,
            used_bytes=used,
            counting=TrafficCounting.OUTGOING_ONLY,
            window="public outbound this calendar month (UTC), as UpCloud measured it; "
                   + ("against the account's fair transfer limit (UpCloud's projection "
                      "for this month)" if included is not None
                      else "the fair transfer limit is account-wide (account transfer)")
                   + " - never billed, UpCloud may throttle to 100 Mbit/s past it",
        ) if used is not None else None

        monthly = None
        hourly = _zone_price(cat, zone, f"server_plan_{plan_name}")
        if hourly is not None and cat["currency"]:
            try:  # the OS licence is charged per core on top of the plan
                hourly = Decimal(str(hourly)) + Decimal(str(row.get("license") or 0)) * int(
                    row.get("core_number") or 0)
            except (ArithmeticError, ValueError):
                hourly = None
            amount = _cents(hourly, HOURS_PER_MONTH) if hourly is not None else None
            if amount is not None:
                monthly = Money(amount=amount, currency=cat["currency"])

        facets = [Facet(label="zone", value=zone)] if zone else []
        if row.get("hostname"):
            facets.append(Facet(label="hostname", value=row["hostname"]))
        if pool and pool.get("total_sent_bytes") is not None:
            facets.append(Facet(label="account transfer", value=(
                f"{pool['total_sent_bytes'] / 1e9:.2f} GB sent, "
                f"{(pool.get('accumulated_quota_bytes') or 0) / 1e9:.2f} GB quota so far "
                f"({(pool.get('projected_monthly_quota_bytes') or 0) / 1e9:.2f} GB "
                "projected this month)")))
        created = row.get("created")
        return Server(
            provider_id=uuid,
            name=row.get("title") or row.get("hostname") or uuid,
            adapter=self.key,
            account_id=self.account_id,
            status=STATUS_MAP.get(row.get("state", ""), ServerStatus.UNKNOWN),
            ipv4=ipv4,
            region=" / ".join(x for x in (zone, cat["zones"].get(zone, "")) if x) or None,
            server_type=plan_name or None,
            created=(datetime.fromtimestamp(int(created), tz=timezone.utc)
                     if isinstance(created, (int, float)) else None),
            labels=_labels(row) or None,
            monthly_price=monthly,
            allowance=allowance,
            facets=facets,
            ips=addresses,
        )

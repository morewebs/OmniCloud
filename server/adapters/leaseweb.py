"""LeaseWeb PublicCloud v1 adapter (api.leaseweb.com, X-LSW-Auth header).

Semantics verified against the official developer docs (developer.leaseweb.com,
Oct 2026) and the LeaseWeb metering/billing KB - see docs/provider-truth.md:
- Resource: GET /publicCloud/v1/instances (NOT the legacy /vps). Instance
  fields: reference (human name, not "name"), region (not "datacenter"),
  type (e.g. lsw.m3.large), state, ips[], contract, startedAt.
- Traffic counting: Public Cloud instances bill EGRESS ONLY ("Public Cloud,
  VPS and Object Storage do not charge incoming traffic") - same direction
  as Hetzner, NOT both directions. upPublic is the billable series.
- Metrics response: {metrics: {downPublic: {values: [{value, timestamp}], unit},
  upPublic: {...}}, _metadata: {summary: {downPublic: {total}, upPublic: {total}}}}.
  values are integers in BYTES. Monthly usage = upPublic (egress only).
- Allowance: Public Cloud includes 1 TB per ACCOUNT (KB), not per instance;
  instance contracts carry no dataTraffic field (that exists only on legacy
  /vps). included_bytes is therefore marked not-exposed at the server level.
- Power: POST /instances/{id}/start|stop|reboot (all 202, empty body);
  there is no powerOn/powerOff/shutdown. State enum: CREATING, DESTROYED,
  DESTROYING, FAILED, RUNNING, STARTING, STOPPED, STOPPING, UNKNOWN.
- Rename: PUT /instances/{id} {"reference": ...} - "name" is not a field.
- Delete: DELETE /instances/{id}; MONTHLY contracts REQUIRE a reasonCode body
  and terminate at contract end (DELETE_SCHEDULED); HOURLY terminate now.
- Price: not on the instance, but GET /instanceTypes?region= exposes
  {hourly, monthly} per type - fetched per region and joined by type.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from . import http as phttp
from .base import (
    ActionTimeout, ActionResult, AdapterError, Allowance, Billing, Capability,
    Facet, Invoice, IpAddress, IpOffer, Money, Plan, ProviderAdapter, Server,
    ServerStatus, TrafficCounting, parse_dt,
)

API = "https://api.leaseweb.com/publicCloud/v1"
# Invoices API v1 (developer.leaseweb.com): invoices carry dueDate,
# openAmount and status OPEN|PAID|READY|CANCELLED|OVERDUE; /proforma is the
# next invoice's running estimate. Post-paid - there is no balance.
INVOICES_API = "https://api.leaseweb.com/invoices/v1"
PROVISION_BUDGET_S = 900

# Verified state enum (developer.leaseweb.com instance schema).
STATE_MAP = {
    "RUNNING": ServerStatus.RUNNING,
    "STARTING": ServerStatus.UNKNOWN,
    "STOPPING": ServerStatus.UNKNOWN,
    "STOPPED": ServerStatus.OFF,
    "CREATING": ServerStatus.UNKNOWN,
    "DESTROYING": ServerStatus.UNKNOWN,
    "DESTROYED": ServerStatus.OFF,
    "FAILED": ServerStatus.UNKNOWN,
    "UNKNOWN": ServerStatus.UNKNOWN,
    # Monthly-contract termination: the instance keeps RUNNING until contract
    # end (docs). OFF/UNKNOWN would be a false 'down' alert - it is not down.
    # Least-wrong given the enum: still running, deletion deferred.
    "DELETE_SCHEDULED": ServerStatus.RUNNING,
}

POLL_BUDGET = {
    Capability.POWER_ON: 120, Capability.POWER_OFF: 120,
    Capability.REBOOT: 120, Capability.SHUTDOWN: 120,
    Capability.RENAME: 30, Capability.DELETE: 60,
}
POLL_INTERVAL = 2.0

# Verified power verbs: start/stop/reboot only.
POWER_VERB = {
    Capability.POWER_ON: "start",
    Capability.POWER_OFF: "stop",
    Capability.REBOOT: "reboot",
    Capability.SHUTDOWN: "stop",  # no distinct shutdown; stop is the verb
}

CAPABILITIES = frozenset({
    Capability.POWER_ON, Capability.POWER_OFF, Capability.REBOOT, Capability.SHUTDOWN,
    Capability.RENAME, Capability.DELETE,
    # relabel removed: instances have no labels in the API
})

# Public Cloud includes 1 TB egress per ACCOUNT (KB) - allowance is an
# account-level fact, rendered at server level as not-exposed.
ACCOUNT_ALLOWANCE_NOTE = "included per account, not per instance"

# reasonCode required for MONTHLY-contract termination (docs: terminateInstance).
DELETE_REASON_CODE = "TERMINATED_BY_CUSTOMER"

# (region, type_name) -> {monthly, hourly}, fetched per region - prices are
# per-region, so a name-only key would poison every other region (and every
# account) with the first region's prices. Keyed like OVH's _region_pricings.
# A fetch failure is NOT cached: one blip must not blank prices for the TTL.
_instance_types: dict[tuple[str, str], dict] = {}
TYPES_TTL = 24 * 3600
_instance_types_ts: dict[str, float] = {}  # region -> monotonic fetch time


class LeasewebAdapter(ProviderAdapter):
    key = "leaseweb"
    display_name = "LeaseWeb"
    capabilities = CAPABILITIES

    def __init__(self, account_id: int, account_name: str, token: str, http=None):
        super().__init__(account_id, account_name, token, http)
        self.h = phttp.ProviderHttpClient(
            API, lambda req: req.headers.__setitem__("X-LSW-Auth", token),
            transport=http,
        )

    # -- reads -----------------------------------------------------------

    async def list_servers(self) -> list[Server]:
        rows, offset, total = [], 0, 1
        while offset < total:
            data = await self.h.get_json("/instances", params={"limit": 50, "offset": offset})
            rows.extend(data.get("instances", []))
            total = data.get("_metadata", {}).get("totalCount", len(rows))
            offset += 50
        return [await self._server(row) for row in rows]

    async def get_server(self, provider_id: str) -> Server:
        row = await self.h.get_json(f"/instances/{provider_id}")
        return await self._server(row)

    async def _server(self, row: dict) -> Server:
        sid = str(row.get("id"))
        contract = row.get("contract") or {}
        region = row.get("region")
        itype = row.get("type")

        used_bytes = await self._monthly_egress(sid)
        price = await self._price_for(region, itype)

        allowance = None
        if used_bytes is not None:
            allowance = Allowance(
                included_bytes=None,  # allowance is per account (1TB), not per instance
                used_bytes=used_bytes,
                counting=TrafficCounting.OUTGOING_ONLY,
                window="outgoing (egress) traffic, current calendar month; "
                       "1 TB included per account",
                reset_at=_next_month_utc(),
            )

        ipv4 = next((ip["ip"] for ip in (row.get("ips") or [])
                     if ip.get("version") == 4 and ip.get("mainIp") is not False), None)
        # fallback: any v4
        if ipv4 is None:
            ipv4 = next((ip["ip"] for ip in (row.get("ips") or [])
                         if ip.get("version") == 4), None)

        # list only: the Public Cloud API has no endpoint to add or release
        # an IP (GET list, reverse lookup and null-route only)
        ips = [IpAddress(address=ip["ip"], version=int(ip.get("version") or 4),
                         primary=ip.get("mainIp") is not False or ip["ip"] == ipv4,
                         kind="main" if ip.get("mainIp") else "additional")
               for ip in (row.get("ips") or [])
               if ip.get("ip") and str(ip.get("networkType", "PUBLIC")).upper() == "PUBLIC"]
        null_routed = next((ip["ip"] for ip in row.get("ips") or []
                            if ip.get("nullRouted")), None)

        facets = []
        if null_routed:
            facets.append(Facet(label="null-routed", value=null_routed))
        if itype:
            facets.append(Facet(label="instance type", value=str(itype)))
        speed = (row.get("resources") or {}).get("publicNetworkSpeed") or {}
        if speed.get("value"):
            facets.append(Facet(label="port speed", value=f"{speed['value']} {speed.get('unit', 'Gbps')}"))
        if contract.get("type"):
            facets.append(Facet(label="contract", value=f"{contract['type'].lower()} / "
                                                       f"{contract.get('billingFrequency', '?')} mo"))
        if row.get("rootDiskSize"):
            facets.append(Facet(label="root disk", value=f"{row['rootDiskSize']} GB"))

        return Server(
            provider_id=sid,
            name=row.get("reference") or sid,  # "name" is not a field; reference is
            adapter=self.key,
            account_id=self.account_id,
            status=STATE_MAP.get(str(row.get("state", "")).upper(), ServerStatus.UNKNOWN),
            ipv4=ipv4,
            region=region,
            server_type=itype,
            created=parse_dt(row.get("startedAt")),
            labels=None,
            monthly_price=price,
            allowance=allowance,
            ips=ips,
            facets=facets,
            not_exposed=["labels", "allowance_bytes_per_instance"],
        )

    async def _monthly_egress(self, sid: str) -> int | None:
        """Egress-only monthly usage: sum of upPublic values (bytes) over the
        current calendar month. Ingress (downPublic) is free for Public Cloud."""
        now = datetime.now(timezone.utc)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        params = {
            "from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "to": (now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "granularity": "DAY", "aggregation": "SUM",
        }
        try:
            data = await self.h.get_json(f"/instances/{sid}/metrics/datatraffic", params)
        except AdapterError:
            return None  # metric missing = "-", never zero
        metrics = data.get("metrics") or {}
        up = (metrics.get("upPublic") or {}).get("values") or []
        total = sum(int(v.get("value", 0)) for v in up)
        return total if up else None

    async def _price_for(self, region: str | None, itype: str | None) -> Money | None:
        """Per-instance monthly price via GET /instanceTypes?region= - not on
        the instance object itself. Cached per (region, type); a failed fetch
        is not cached (a blip = one missed price, not a day of them)."""
        if not region or not itype:
            return None
        # never-fetched must mean stale: monotonic() counts from boot, so a
        # default of 0 read as "fresh" on any host up for less than the TTL
        fetched = _instance_types_ts.get(region)
        if fetched is None or time.monotonic() - fetched > TYPES_TTL:
            try:
                data = await self.h.get_json("/instanceTypes", params={"region": region})
            except AdapterError:
                return None  # never cache a failure for the TTL
            for t in data.get("instanceTypes", []):
                _instance_types[(region, t.get("name", ""))] = t.get("prices") or {}
            _instance_types_ts[region] = time.monotonic()
        monthly = (_instance_types.get((region, itype)) or {}).get("monthly")
        if monthly is None:
            return None
        return Money(amount=Decimal(str(monthly)), currency="EUR", vat_inclusive=None)

    # -- plan catalog -----------------------------------------------------

    async def list_plans(self) -> list[Plan]:
        """All instance types across the regions the API exposes, with the
        resources (cpu/ram/disk) the type schema carries. One Plan per
        (type, region)."""
        plans = []
        region_failures: list[str] = []
        for region in await self._regions():
            try:
                data = await self.h.get_json("/instanceTypes", params={"region": region})
            except AdapterError:
                # Data honesty: a partial catalog is not a success. Raise at the
                # end so the previous catalog stays instead of vanishing plans.
                region_failures.append(region)
                continue
            for t in data.get("instanceTypes", []):
                res = t.get("resources") or {}
                prices = t.get("prices") or {}
                monthly = prices.get("monthly")
                hourly = prices.get("hourly")
                disk = res.get("rootDiskSize") or t.get("rootDiskSize")
                plans.append(Plan(
                    adapter=self.key,
                    name=t.get("name", ""),
                    location=region,
                    cpu_cores=(res.get("cpu") or {}).get("value"),
                    ram_gb=(res.get("memory") or {}).get("value"),
                    disk_gb=disk,
                    disk_type=t.get("rootDiskStorageType", "").lower() or None,
                    price_monthly=Money(amount=Decimal(str(monthly)), currency="EUR",
                                        vat_inclusive=None) if monthly else None,
                    price_hourly=Money(amount=Decimal(str(hourly)), currency="EUR",
                                       vat_inclusive=None) if hourly else None,
                    included_traffic_bytes=None,  # allowance is per account (1TB), not per plan
                    counting=TrafficCounting.OUTGOING_ONLY,
                    extra_ip=IpOffer(
                        kind="public ipv4",
                        included=1,
                        price=None,  # not published in the API
                        note="additional IPs orderable; price not published in the API",
                    ),
                    billing_model="monthly invoice (term contracts) or hourly prepaid",
                ))
        if region_failures:
            raise AdapterError(
                f"partial catalog refused: {len(region_failures)} region(s) failed "
                f"({', '.join(region_failures[:5])}) - keeping the previous catalog")
        return plans

    async def _regions(self) -> list[str]:
        # A regions-endpoint outage must NOT become a one-region catalog
        # stored as a fresh full success. Raise like a per-region failure:
        # the error-recording path then keeps the previous catalog.
        data = await self.h.get_json("/regions")
        return [r.get("name", "") for r in data.get("regions", []) if r.get("name")]

    async def list_images(self) -> list[dict]:
        """Orderable images: GET /images with PUBLIC availability."""
        try:
            data = await self.h.get_json("/images", params={"limit": 100, "offset": 0})
        except AdapterError:
            return []
        out = []
        for img in data.get("images", []):
            if img.get("availability") == "PUBLIC":
                out.append({"id": str(img.get("id")), "name": img.get("name", ""),
                            "os": img.get("family", ""), "version": img.get("version")})
        return out

    # -- actions ----------------------------------------------------------

    async def perform_action(self, cap: Capability, server_id: str,
                             params: dict[str, Any]) -> ActionResult:
        if cap not in self.capabilities:
            raise AdapterError(f"leaseweb does not support {cap.value}")
        if cap == Capability.RENAME:
            # "reference" is the update field; "name" is not a schema field.
            r = await self.h.put_json(f"/instances/{server_id}",
                                      {"reference": params["name"]})
            if r.status_code != 200:
                raise AdapterError("rename not confirmed")
            return ActionResult(detail="renamed")
        if cap == Capability.RELABEL:
            raise AdapterError("leaseweb does not support relabel")
        if cap == Capability.DELETE:
            # Monthly contracts require a reasonCode; hourly instances accept a
            # bare DELETE. Pass it always - hourly accepts it too.
            row = await self.h.get_json(f"/instances/{server_id}")
            contract = (row.get("contract") or {})
            if contract.get("type") == "MONTHLY":
                r = await self.h.request("DELETE", f"/instances/{server_id}",
                                         json={"reasonCode": DELETE_REASON_CODE})
            else:
                r = await self.h.delete(f"/instances/{server_id}")
            if r.status_code >= 400:
                raise AdapterError(f"delete failed: {r.status_code}")
            # Monthly termination is DEFERRED to contract end - state becomes
            # DELETE_SCHEDULED, not DESTROYED. Report which happened.
            detail = "delete scheduled at contract end" if contract.get("type") == "MONTHLY" \
                else "deleted"
            return ActionResult(detail=detail)
        # power family: verified verbs start/stop/reboot, 202 + empty body,
        # then poll the instance state.
        verb = POWER_VERB[cap]
        await self.h.post_json(f"/instances/{server_id}/{verb}", {})
        return await self._poll_state(server_id, cap)

    async def _poll_state(self, server_id: str, cap: Capability) -> ActionResult:
        """Poll until the instance state reflects the request. Verified enum:
        CREATING DESTROYED DESTROYING FAILED RUNNING STARTING STOPPED STOPPING
        UNKNOWN. start/reboot -> RUNNING; stop -> STOPPED."""
        want = {
            Capability.POWER_ON: {"RUNNING"},
            Capability.POWER_OFF: {"STOPPED"},
            Capability.REBOOT: {"RUNNING"},
            Capability.SHUTDOWN: {"STOPPED"},
        }[cap]
        deadline = time.monotonic() + POLL_BUDGET[cap]
        last = ""
        while time.monotonic() < deadline:
            row = await self.h.get_json(f"/instances/{server_id}")
            last = str(row.get("state", "")).upper()
            if last in want:
                return ActionResult(detail=f"state now {last}")
            await asyncio.sleep(POLL_INTERVAL)
        raise ActionTimeout(f"leaseweb power action on {server_id} (last state {last})")

    async def provision(self, plan_name: str, location: str, options: dict) -> str:
        """POST /instances (monthly contract, 1-month term, billed monthly),
        then poll until the provider reports RUNNING. The OS credentials
        stay at LeaseWeb (GET .../credentials) - never stored here."""
        if not options.get("image"):
            raise AdapterError("choose an image for the new instance")
        r = await self.h.request("POST", "/instances", retry=False, json={
            "region": location, "type": plan_name, "imageId": str(options["image"]),
            "reference": options.get("hostname") or f"omni-{plan_name}",
            "contractType": "MONTHLY", "contractTerm": 1, "billingFrequency": 1,
            "rootDiskStorageType": "LOCAL"})
        self.h._raise_for_status(r)
        iid = str(r.json().get("id") or "")
        if not iid:
            raise AdapterError("leaseweb accepted the order but returned no instance id - "
                               "check the customer portal before ordering again")
        deadline = time.monotonic() + PROVISION_BUDGET_S
        state = "?"
        while time.monotonic() < deadline:
            state = str((await self.h.get_json(f"/instances/{iid}")).get("state", "?")).upper()
            if state == "RUNNING":
                return iid
            if state in ("FAILED", "DESTROYED"):
                raise AdapterError(f"leaseweb instance {iid} ended in state {state}")
            await asyncio.sleep(POLL_INTERVAL)
        raise ActionTimeout(f"leaseweb instance {iid} still {state}")

    async def get_billing(self) -> Billing:
        data = await self.h.get_json(f"{INVOICES_API}/invoices", params={"limit": 20})
        invoices = []
        for inv in data.get("invoices", []):
            cur = inv.get("currency") or "EUR"
            money = lambda v: (Money(amount=Decimal(str(v)), currency=cur)  # noqa: E731
                               if v is not None else None)
            invoices.append(Invoice(
                id=str(inv.get("id")), date=parse_dt(inv.get("date")),
                due_date=parse_dt(inv.get("dueDate")),
                total=money(inv.get("total")), open_amount=money(inv.get("openAmount")),
                status=str(inv.get("status") or ""),
            ))
        upcoming = None
        try:
            pf = await self.h.get_json(f"{INVOICES_API}/invoices/proforma")
            if pf.get("total") is not None:
                upcoming = Money(amount=Decimal(str(pf["total"])),
                                 currency=pf.get("currency") or "EUR")
        except AdapterError:
            pass
        return Billing(model="monthly invoice in arrears (post-paid)",
                       invoices=invoices, upcoming=upcoming,
                       not_exposed=["balance", "month_to_date", "renewals"]
                                   + ([] if upcoming else ["upcoming"]))

    async def close(self) -> None:
        await self.h.aclose()


def _next_month_utc() -> datetime:
    now = datetime.now(timezone.utc)
    if now.month == 12:
        return now.replace(year=now.year + 1, month=1, day=1,
                           hour=0, minute=0, second=0, microsecond=0)
    return now.replace(month=now.month + 1, day=1,
                       hour=0, minute=0, second=0, microsecond=0)

"""Tests for GET /smart-plugs/energy/history (snapshot-based time series)."""

from datetime import datetime

import pytest
from httpx import AsyncClient

from backend.app.models.smart_plug import SmartPlug
from backend.app.models.smart_plug_energy_snapshot import SmartPlugEnergySnapshot


async def _make_plug(db_session, name="Test Plug", printer_id=None) -> SmartPlug:
    plug = SmartPlug(name=name, plug_type="tasmota", ip_address="192.168.1.50", printer_id=printer_id)
    db_session.add(plug)
    await db_session.commit()
    await db_session.refresh(plug)
    return plug


async def _snapshot(db_session, plug_id: int, recorded_at: datetime, kwh: float) -> None:
    db_session.add(SmartPlugEnergySnapshot(plug_id=plug_id, recorded_at=recorded_at, lifetime_kwh=kwh))
    await db_session.commit()


class TestEnergyHistory:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_route_not_shadowed_by_plug_id(self, async_client: AsyncClient):
        """/energy/history must resolve before /{plug_id} (no 422)."""
        response = await async_client.get("/api/v1/smart-plugs/energy/history?bucket=day")
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_no_plugs_returns_zeros(self, async_client: AsyncClient):
        response = await async_client.get("/api/v1/smart-plugs/energy/history?date_from=2024-06-01&date_to=2024-06-02")
        assert response.status_code == 200
        data = response.json()
        assert data["total_kwh"] == 0
        assert data["plugs"] == []
        assert data["warming_up"] is False
        # Zero-filled combined series covers the whole window
        assert [b["period"] for b in data["buckets"]] == ["2024-06-01", "2024-06-02"]

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_daily_buckets_from_hourly_snapshots(self, async_client: AsyncClient, db_session):
        plug = await _make_plug(db_session)
        # Baseline before window, then 0.5 kWh on day 1 and 0.3 kWh on day 2
        await _snapshot(db_session, plug.id, datetime(2024, 5, 31, 23, 0), 100.0)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 6, 0), 100.2)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 12, 0), 100.5)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 2, 12, 0), 100.8)

        response = await async_client.get("/api/v1/smart-plugs/energy/history?date_from=2024-06-01&date_to=2024-06-02")
        assert response.status_code == 200
        data = response.json()
        assert data["warming_up"] is False
        assert data["total_kwh"] == pytest.approx(0.8)
        by_period = {b["period"]: b["kwh"] for b in data["buckets"]}
        assert by_period["2024-06-01"] == pytest.approx(0.5)
        assert by_period["2024-06-02"] == pytest.approx(0.3)
        assert data["plugs"][0]["plug_name"] == "Test Plug"
        assert data["plugs"][0]["total_kwh"] == pytest.approx(0.8)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_counter_reset_is_clamped(self, async_client: AsyncClient, db_session):
        plug = await _make_plug(db_session)
        await _snapshot(db_session, plug.id, datetime(2024, 5, 31, 23, 0), 100.0)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 6, 0), 100.4)
        # Counter reset (plug re-flashed): lifetime drops to 0, then grows
        await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 12, 0), 0.0)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 18, 0), 0.2)

        response = await async_client.get("/api/v1/smart-plugs/energy/history?date_from=2024-06-01&date_to=2024-06-01")
        data = response.json()
        # 0.4 before reset + 0 (clamped) + 0.2 after reset
        assert data["total_kwh"] == pytest.approx(0.6)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_plug_without_baseline_sets_warming_up(self, async_client: AsyncClient, db_session):
        plug = await _make_plug(db_session)
        # First snapshot mid-window: no baseline, first pair delta only
        await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 12, 0), 50.0)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 13, 0), 50.3)

        response = await async_client.get("/api/v1/smart-plugs/energy/history?date_from=2024-06-01&date_to=2024-06-01")
        data = response.json()
        assert data["warming_up"] is True
        assert data["total_kwh"] == pytest.approx(0.3)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_tz_offset_shifts_bucket_assignment(self, async_client: AsyncClient, db_session):
        plug = await _make_plug(db_session)
        # 01:00 UTC on Jun 15 == 15:00 Jun 14 for a UTC-10 client
        await _snapshot(db_session, plug.id, datetime(2024, 6, 15, 0, 0), 10.0)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 15, 1, 0), 10.5)

        response = await async_client.get(
            "/api/v1/smart-plugs/energy/history?date_from=2024-06-14&date_to=2024-06-14&tz_offset_minutes=-600"
        )
        data = response.json()
        by_period = {b["period"]: b["kwh"] for b in data["buckets"]}
        assert by_period["2024-06-14"] == pytest.approx(0.5)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_hour_buckets(self, async_client: AsyncClient, db_session):
        plug = await _make_plug(db_session)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 5, 0), 1.0)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 6, 0), 1.2)

        response = await async_client.get(
            "/api/v1/smart-plugs/energy/history?date_from=2024-06-01&date_to=2024-06-01&bucket=hour"
        )
        data = response.json()
        assert data["bucket"] == "hour"
        by_period = {b["period"]: b["kwh"] for b in data["buckets"]}
        assert len(by_period) == 24
        assert by_period["2024-06-01T06:00"] == pytest.approx(0.2)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_tz_names_the_zone_of_the_days(self, async_client: AsyncClient, db_session):
        """An IANA zone, as the rest of the Stats page sends: it knows DST,
        which the fixed offset of the day the page was opened does not."""
        plug = await _make_plug(db_session)
        # 22:30 UTC on 30 June is 00:30 on 1 July in Berlin (UTC+2 in summer).
        await _snapshot(db_session, plug.id, datetime(2024, 6, 30, 21, 30), 10.0)
        await _snapshot(db_session, plug.id, datetime(2024, 6, 30, 22, 30), 10.5)

        # tz wins over the offset: a winter page sends +60 for this July day.
        response = await async_client.get(
            "/api/v1/smart-plugs/energy/history?date_from=2024-07-01&date_to=2024-07-01"
            "&tz=Europe/Berlin&tz_offset_minutes=60"
        )
        data = response.json()
        assert {b["period"]: b["kwh"] for b in data["buckets"]} == {"2024-07-01": pytest.approx(0.5)}
        assert data["warming_up"] is False

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_cost_is_each_hour_at_its_own_price(self, async_client: AsyncClient, db_session):
        """As Quick Stats costs the same range, not all of it at today's price."""
        from backend.app.api.routes.settings import set_setting
        from backend.app.services.energy_price import new_snapshot

        plug = await _make_plug(db_session)
        for when, kwh, price in (
            (datetime(2024, 5, 31, 23, 0), 100.0, 0.10),
            (datetime(2024, 6, 1, 6, 0), 104.0, 0.50),
            (datetime(2024, 6, 1, 12, 0), 106.0, 0.50),
        ):
            db_session.add(
                await new_snapshot(db_session, plug_id=plug.id, recorded_at=when, lifetime_kwh=kwh, price=price)
            )
            await db_session.flush()
        await set_setting(db_session, "energy_cost_per_kwh", "3.0")  # today's price, must not apply
        await db_session.commit()

        response = await async_client.get("/api/v1/smart-plugs/energy/history?date_from=2024-06-01&date_to=2024-06-01")
        data = response.json()
        assert data["total_kwh"] == pytest.approx(6.0)
        assert data["total_cost"] == pytest.approx(4 * 0.10 + 2 * 0.50)

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_team_sees_only_its_printers_plugs(self, async_client: AsyncClient, db_session, printer_factory):
        """Energy keeps to the caller's printers, on the widget and in Quick Stats (#1727)."""
        from backend.tests.integration.test_printer_scope_1727 import (
            TEAM_PERMISSIONS,
            _admin_token,
            _auth,
            _group,
            _user,
        )

        a, b = await printer_factory(name="A"), await printer_factory(name="B")
        plug_a = await _make_plug(db_session, name="Plug A", printer_id=a.id)
        plug_b = await _make_plug(db_session, name="Plug B", printer_id=b.id)
        for plug, used in ((plug_a, 0.5), (plug_b, 7.0)):
            await _snapshot(db_session, plug.id, datetime(2024, 5, 31, 23, 0), 100.0)
            await _snapshot(db_session, plug.id, datetime(2024, 6, 1, 12, 0), 100.0 + used)
        admin = await _admin_token(async_client)
        perms = await _group(async_client, admin, "perms", permissions=[*TEAM_PERMISSIONS, "stats:read"])
        team = await _group(async_client, admin, "team", printer_ids=[a.id])
        member = _auth((await _user(async_client, admin, "member", [perms, team]))[0])
        window = "date_from=2024-06-01&date_to=2024-06-01&tz=UTC"

        history = (await async_client.get(f"/api/v1/smart-plugs/energy/history?{window}", headers=member)).json()
        stats = (await async_client.get(f"/api/v1/archives/stats?{window}", headers=member)).json()
        everything = (await async_client.get(f"/api/v1/archives/stats?{window}", headers=_auth(admin))).json()

        assert [p["plug_name"] for p in history["plugs"]] == ["Plug A"]
        assert history["total_kwh"] == pytest.approx(0.5)
        assert stats["total_energy_kwh"] == pytest.approx(0.5)
        assert everything["total_energy_kwh"] == pytest.approx(7.5)

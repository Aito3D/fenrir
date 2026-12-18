import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session

from backend.app.core.database import Base, load_all_models
from backend.app.models.calculator import CalculatorDefaults, CalculatorPrinter
from backend.app.models.print_log import RUN_OPEN, PrintLogEntry
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.services.revenue.production import (
    COSTS_START,
    DEPRECIATION_KEY,
    FilamentPrices,
    MachineRate,
    Run,
    asset_services,
    costs_by_day,
    depreciation_by_day,
    labor_by_day,
    machine_rate,
    match_rate,
    read_depreciation,
    read_production_costs,
    run_cost,
    run_details,
    selected_assets,
)

RATE = MachineRate(watts=200, wear_per_hour=100)


def run(seconds=3600, grams=None, cost=None, energy=None, wear=None, at=datetime(2026, 9, 1, 20), printer=1):
    return Run(at, printer, seconds, grams, cost, energy, wear)


def test_machine_rate_is_depreciation_plus_repairs_per_lifetime_hour():
    p = CalculatorPrinter(
        purchase_price=1825, lifetime_years=1, daily_usage_hours=5, power_watts=150, repair_rate_pct=20
    )
    assert machine_rate(p) == MachineRate(watts=150, wear_per_hour=1.2)


def test_match_rate_prefers_the_model_then_the_longest_name_prefix():
    rates = {"h2s": RATE, "x1": MachineRate(1, 1), "x1c": MachineRate(2, 2)}
    assert match_rate("H2S", "Shop 1", rates) is RATE
    assert match_rate(None, "X1C04", rates) == MachineRate(2, 2)
    assert match_rate("A1", "A101", rates) is None


def test_run_cost_uses_measured_figures_and_estimates_the_rest():
    # 2 h: energy 0.2 kW × 50 × 2 = 20, wear 200, filament 10 g × 3 = 30.
    assert run_cost(run(7200, grams=10), RATE, 50, 3) == {"filament": 30, "energy": 20, "wear": 200}
    assert run_cost(run(7200, cost=5, energy=1, wear=2), RATE, 50, 3) == {"filament": 5, "energy": 1, "wear": 2}
    # A measured 0 is a dead counter: estimated like a print that measured nothing.
    assert run_cost(run(7200, cost=5, energy=0, wear=2), RATE, 50, 3)["energy"] == 20
    # An unknown printer still counts its filament.
    assert run_cost(run(7200, cost=5), None, 50, 3) == {"filament": 5, "energy": 0, "wear": 0}
    # Known grams are priced at the purchase price, whatever the print recorded.
    assert run_cost(run(7200, grams=10, cost=99), None, 50, 3)["filament"] == 30
    # A reconciled abort's months-long "duration" is not machine time.
    assert run_cost(run(90 * 86400, cost=5), RATE, 50, 3) == {"filament": 5, "energy": 0, "wear": 0}


def test_costs_by_day_buckets_on_the_org_day_from_the_start_date():
    runs = [
        run(cost=10, energy=1, wear=0, at=datetime(2026, 9, 2, 5)),  # 19:00 on 09-01 in Tahiti
        run(cost=7, energy=0, wear=0, at=datetime(2026, 6, 30, 20)),
    ]
    out = costs_by_day(runs, {1: RATE}, 50, FilamentPrices([]), since="2026-07-01")
    assert out.by_day == {"2026-09-01": {"filament": 10, "energy": 1, "wear": 0}}
    assert out.first_day == "2026-09-01"


def test_costs_by_day_sums_printer_hours_per_org_day_and_skips_reconciled_aborts():
    runs = [
        run(seconds=5400, at=datetime(2026, 9, 2, 5)),
        run(seconds=1800, at=datetime(2026, 9, 2, 6)),
        run(seconds=73 * 3600, at=datetime(2026, 9, 2, 7)),
        run(seconds=3600, at=datetime(2026, 6, 30, 20)),
    ]
    out = costs_by_day(runs, {1: RATE}, 50, FilamentPrices([]), since="2026-07-01")
    assert out.hours_by_day == {"2026-09-01": 2.0}


def test_labor_costs_each_provider_on_its_working_days_from_its_start_up_to_yesterday():
    alice = {"hourlyRate": 1500, "hoursPerDay": 8, "daysPerWeek": 5, "since": None}
    bob = {"hourlyRate": 1800, "hoursPerDay": 8, "daysPerWeek": 6, "since": "2026-11-14"}
    # 2026-11-13 is a Friday; 11-14 a Saturday, 11-15 a Sunday, 11-16 a Monday.
    out = labor_by_day([alice, bob], today="2026-11-17", since="2026-11-13")
    assert out == {"2026-11-13": 12000, "2026-11-14": 14400, "2026-11-16": 12000 + 14400}
    # Today (the 17th) only counts for the share of the working window gone.
    assert "2026-11-17" not in out
    assert labor_by_day([alice], today="2026-11-17", since="2026-11-17", today_share=0.5) == {"2026-11-17": 6000}
    assert labor_by_day([alice], today="2026-11-15", since="2026-11-15", today_share=0.5) == {}  # a Sunday
    assert labor_by_day([{**alice, "since": "2026-12-01"}], today="2026-11-16") == {}


def test_fixed_by_day_spreads_real_and_estimate():
    from backend.app.services.revenue.fixed_accounts import Charge
    from backend.app.services.revenue.production import fixed_by_day

    charges = {"2026-10": Charge(31000, 62000), "2026-11": Charge(30000, 60000, 3000, 6000)}
    every, goods = fixed_by_day(charges, today="2026-11-16", since="2026-10-30", today_share=0.5)
    assert every["2026-10-31"] == {"fixed": 3000} and goods["2026-10-31"] == {"fixed": 1000}
    assert every["2026-11-01"] == every["2026-11-15"] == {"fixed": 3000, "fixedEstimated": 300}
    assert goods["2026-11-15"] == {"fixed": 1000, "fixedEstimated": 100}
    assert every["2026-11-16"] == {"fixed": 1500, "fixedEstimated": 150}
    assert sorted(every) == sorted(goods) and min(every) == "2026-10-30" and max(every) == "2026-11-16"
    assert "2026-11-16" not in fixed_by_day(charges, today="2026-11-16", since="2026-10-30")[0]
    # A month with services only has no goods part.
    assert fixed_by_day({"2026-11": Charge(0, 30000)}, today="2026-11-02", since="2026-11-01")[1] == {}


def test_no_cache_charges_nothing():
    from backend.app.services.revenue.production import fixed_by_day

    assert fixed_by_day({}, today="2026-11-03") == ({}, {})


def test_day_shares_follow_the_org_clock_to_the_minute():
    from zoneinfo import ZoneInfo

    from backend.app.services.revenue.config import ORG_TIME_ZONE
    from backend.app.services.revenue.production import day_shares

    at = lambda h, m=0: datetime(2026, 11, 17, h, m, tzinfo=ZoneInfo(ORG_TIME_ZONE))  # noqa: E731
    assert day_shares(at(6)) == (0.25, 0.0)
    assert day_shares(at(12, 30)) == (12.5 / 24, 0.5)
    assert day_shares(at(20)) == (20 / 24, 1.0)


def test_filament_prices_take_the_cheapest_sheet_of_the_material_then_a_named_sheet_then_the_median():
    prices = FilamentPrices(
        [("PLA", 2000), ("PETG", 2200), ("PETG", 2400), ("TPU 95A", 3000), ("PPS-CF", 27000), ("", 9), ("ASA", 0)]
    )
    assert prices.per_g("pla") == 2.0
    assert prices.per_g("PETG") == 2.2  # the cheapest of the two PETG sheets
    assert prices.per_g("TPU") == 3.0
    assert prices.per_g("PETG, PLA") == 2.2  # the first of a mix
    # Unknown or missing: the median (2400), not the mean the PPS-CF would drag up.
    assert prices.per_g("PA-CF") == prices.per_g(None) == 2.4
    assert FilamentPrices([]).per_g("PLA") is None


def _save(sync_conn, rows):
    with Session(sync_conn) as session:
        session.add_all(rows)
        session.flush()


@pytest.fixture
async def engine(tmp_path):
    load_all_models()
    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'production.db'}")
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


async def test_read_production_costs_prices_each_stored_run_on_its_org_day(engine):
    def log(started, duration=None, completed=None, status="completed", cost=None):
        return PrintLogEntry(
            printer_id=1,
            status=status,
            started_at=started,
            duration_seconds=duration,
            completed_at=completed,
            cost=cost,
        )

    d1, d2 = datetime(2026, 9, 1, 20), datetime(2026, 9, 2, 20)
    async with engine.begin() as conn:
        await conn.execute(
            Printer.__table__.insert().values(
                name="H2S01", model="H2S", serial_number="S1", ip_address="1.1.1.1", access_code="x"
            )
        )
        await conn.execute(
            CalculatorPrinter.__table__.insert().values(
                name="H2S",
                purchase_price=1825,
                lifetime_years=1,
                daily_usage_hours=5,
                power_watts=1000,
                repair_rate_pct=0,
            )  # wear 1/h, energy 1 kW × 10 = 10/h
        )
        await conn.execute(Settings.__table__.insert().values(key="energy_cost_per_kwh", value="10"))
        providers = [{"name": "A", "hourlyRate": 10, "hoursPerDay": 2, "daysPerWeek": 7, "since": "2026-09-01"}]
        await conn.execute(Settings.__table__.insert().values(key="revenue_labor", value=json.dumps(providers)))
        rows = [
            log(d1, duration=7200, cost=5),  # stored duration: 2 h
            log(d1 + timedelta(hours=2), duration=0, completed=d1 + timedelta(hours=3), cost=1),  # a stored 0 wins
            log(d2, completed=d2 + timedelta(minutes=30), cost=2),  # no duration: completed - started = 0.5 h
            log(d2 + timedelta(hours=1), cost=4),  # neither: 0 s
            log(None, duration=3600, cost=50),  # never started
            log(d1, duration=3600, status=RUN_OPEN, cost=100),  # still running
        ]
        await conn.run_sync(lambda sync: _save(sync, rows))
    async with engine.connect() as conn:
        out = await read_production_costs(conn, today="2026-09-03")
    assert out.by_day == {
        "2026-09-01": {"filament": 6, "energy": 20, "wear": 2, "labor": 20},
        "2026-09-02": {"filament": 6, "energy": 5, "wear": 0.5, "labor": 20},
    }
    assert out.hours_by_day == {"2026-09-01": 2, "2026-09-02": 0.5}
    assert out.first_day == "2026-09-01"


ASSET = {
    "id": "a1",
    "number": "IMMO-1",
    "name": "H2S01",
    "type": "Machine 3D",
    "cost": 360000,
    "start": "2026-09-01",
    "months": 36,
    "status": "active",
}


def test_depreciation_is_spread_per_day_with_todays_share():
    got = depreciation_by_day([ASSET], "2026-09-03", today_share=0.5)
    assert {d: round(v, 2) for d, v in got.items()} == {
        "2026-09-01": 333.33,
        "2026-09-02": 333.33,
        "2026-09-03": 166.67,
    }


def test_depreciation_stops_at_the_end_of_the_assets_life_and_sums_to_its_cost():
    one = {**ASSET, "cost": 3100, "start": "2026-07-10", "months": 1}
    got = depreciation_by_day([one], "2026-12-01")
    assert min(got) == "2026-07-10" and max(got) == "2026-08-09"
    assert round(sum(got.values()), 6) == 3100


def test_depreciation_starts_no_earlier_than_the_costs_start():
    old = {**ASSET, "start": "2025-09-30"}
    assert min(depreciation_by_day([old], "2026-07-05")) == COSTS_START


@pytest.mark.parametrize("patch", [{"months": 0}, {"months": None}, {"start": None}, {"cost": None}])
def test_depreciation_skips_an_asset_it_cannot_compute(patch):
    assert depreciation_by_day([{**ASSET, **patch}], "2026-09-03") == {}


def test_selected_assets_keeps_selected_active_ones_only():
    dep = {
        "assets": [ASSET, {**ASSET, "id": "a2"}, {**ASSET, "id": "a3", "status": "sold"}],
        "selected": ["a1", "a3", "gone"],
        "readAt": None,
    }
    assert [a["id"] for a in selected_assets(dep)] == ["a1"]


async def test_selected_depreciation_replaces_wear_and_an_empty_selection_brings_it_back(engine):
    stored = {"assets": [ASSET], "selected": ["a1"], "readAt": None}
    async with engine.begin() as conn:
        await conn.execute(Settings.__table__.insert().values(key=DEPRECIATION_KEY, value=json.dumps(stored)))
        entry = PrintLogEntry(
            status="completed", started_at=datetime(2026, 9, 2, 20), duration_seconds=60, wear_cost=50
        )
        await conn.run_sync(lambda sync: _save(sync, [entry]))
    async with engine.connect() as conn:
        assert await read_depreciation(conn) == {"services": {}, **stored}
        day = (await read_production_costs(conn, today="2026-09-03")).by_day["2026-09-02"]
    assert "wear" not in day
    assert round(day["depreciation"], 2) == 333.33
    async with engine.begin() as conn:
        await conn.execute(
            Settings.__table__.update()
            .where(Settings.key == DEPRECIATION_KEY)
            .values(value=json.dumps({**stored, "selected": []}))
        )
    async with engine.connect() as conn:
        day = (await read_production_costs(conn, today="2026-09-03")).by_day["2026-09-02"]
    assert day["wear"] == 50
    assert "depreciation" not in day


async def test_read_depreciation_without_a_stored_row_is_empty(engine):
    async with engine.connect() as conn:
        assert await read_depreciation(conn) == {"services": {}, "assets": [], "selected": [], "readAt": None}


def test_run_details_groups_the_window():
    runs = [
        Run(datetime(2026, 11, 3, 20), 1, 3600, 100.0, None, 5.0, 2.0, "PLA"),
        Run(datetime(2026, 11, 4, 20), 2, 3600, None, 30.0, 1.0, None, None),
        Run(datetime(2026, 12, 1, 20), 1, 3600, 100.0, None, 5.0, 2.0, "PLA"),
    ]
    d = run_details(runs, {}, 0.0, FilamentPrices([("PLA", 2000.0)]), "2026-11-01", "2026-11-30")
    assert d == {
        "count": 2,
        "filament": {"PLA": 200.0, "": 30.0},
        "energy": {1: 5.0, 2: 1.0},
        "wear": {1: 2.0, 2: 0.0},
    }


def test_asset_services_defaults_and_stored():
    assert asset_services({"id": "a", "type": "Machine 3D", "name": "H2S01"}, {}) == ["Impression3D"]
    assert asset_services({"id": "b", "type": "Ordinateur", "name": "Scan 3D SERMOON"}, {}) == ["Scan3D"]
    assert asset_services({"id": "c", "type": "Ordinateur", "name": "Station Graphique 1"}, {}) == [
        "Impression3D",
        "Modelisation3D",
    ]
    assert asset_services({"id": "c", "type": "Ordinateur", "name": "x"}, {"c": ["Scan3D"]}) == ["Scan3D"]

"""Energy consumption time series built from hourly smart-plug snapshots.

The snapshot loop (smart_plug_manager) records each plug's lifetime kWh
counter once per hour. Consumption per bucket is the sum of consecutive-pair
deltas ``max(0, s[i] - s[i-1])`` assigned to the bucket of ``s[i]``'s local
time — clamping handles counter resets, and a plug added mid-window simply
contributes nothing before its first snapshot pair. Because snapshots are
hourly, sub-hour usage smears into the neighbouring bucket; that's accepted,
matching the /archives/stats snapshot-delta behaviour.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone, tzinfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes.settings import get_energy_cost_per_kwh
from backend.app.core.printer_scope import PrinterScope
from backend.app.models.smart_plug import SmartPlug
from backend.app.models.smart_plug_energy_snapshot import SmartPlugEnergySnapshot
from backend.app.schemas.smart_plug import (
    EnergyHistoryBucket,
    EnergyHistoryPlugSeries,
    EnergyHistoryResponse,
)
from backend.app.services.energy_price import cost_at_average_price, snapshot_cost
from backend.app.utils.local_time import local_date_end, local_date_start, to_naive_utc

DEFAULT_WINDOW_DAYS = 30


def _bucket_key(recorded_at: datetime, day_zone: tzinfo, bucket: str) -> str:
    """Bucket key for a naive-UTC timestamp in the client's local time."""
    local = recorded_at.replace(tzinfo=timezone.utc).astimezone(day_zone)
    if bucket == "hour":
        return local.strftime("%Y-%m-%dT%H:00")
    return local.date().isoformat()


def _zero_filled_keys(date_from: date, date_to: date, bucket: str) -> list[str]:
    """All bucket keys spanning the inclusive local-day window."""
    keys: list[str] = []
    current = date_from
    while current <= date_to:
        if bucket == "hour":
            keys.extend(f"{current.isoformat()}T{h:02d}:00" for h in range(24))
        else:
            keys.append(current.isoformat())
        current += timedelta(days=1)
    return keys


async def get_energy_history(
    db: AsyncSession,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    day_zone: tzinfo = timezone.utc,
    bucket: str = "day",
    printer_scope: PrinterScope | None = None,
) -> EnergyHistoryResponse:
    """Per-bucket energy usage across the smart plugs in ``printer_scope``, plus per-plug series.

    ``day_zone``: the zone the dates and the buckets are in.
    """
    # Default to the last DEFAULT_WINDOW_DAYS local days ending today
    if date_to is None:
        date_to = datetime.now(day_zone).date()
    if date_from is None:
        date_from = date_to - timedelta(days=DEFAULT_WINDOW_DAYS - 1)
    # Naive UTC, as recorded_at is stored.
    dt_from = to_naive_utc(local_date_start(date_from, day_zone))
    dt_to = to_naive_utc(local_date_end(date_to, day_zone))

    cost_per_kwh = await get_energy_cost_per_kwh(db)

    plugs_query = select(SmartPlug.id, SmartPlug.name, SmartPlug.printer_id)
    # Only plugs on printers the caller may see (#1727)
    if printer_scope is not None and (clause := printer_scope.where(SmartPlug.printer_id)) is not None:
        plugs_query = plugs_query.where(clause)
    plugs_result = await db.execute(plugs_query)
    plugs = plugs_result.all()

    # Latest snapshot at/before the window start, per plug (single query)
    ranked = (
        select(
            SmartPlugEnergySnapshot.plug_id,
            SmartPlugEnergySnapshot.lifetime_kwh,
            func.row_number()
            .over(
                partition_by=SmartPlugEnergySnapshot.plug_id,
                order_by=SmartPlugEnergySnapshot.recorded_at.desc(),
            )
            .label("rn"),
        )
        .where(SmartPlugEnergySnapshot.recorded_at <= dt_from)
        .subquery()
    )
    baselines_result = await db.execute(select(ranked.c.plug_id, ranked.c.lifetime_kwh).where(ranked.c.rn == 1))
    baselines: dict[int, float] = dict(baselines_result.all())

    # All in-window snapshots for all plugs (single query), grouped per plug
    rows_result = await db.execute(
        select(
            SmartPlugEnergySnapshot.plug_id,
            SmartPlugEnergySnapshot.recorded_at,
            SmartPlugEnergySnapshot.lifetime_kwh,
        )
        .where(
            SmartPlugEnergySnapshot.recorded_at > dt_from,
            SmartPlugEnergySnapshot.recorded_at <= dt_to,
        )
        .order_by(SmartPlugEnergySnapshot.recorded_at.asc())
    )
    rows_by_plug: dict[int, list[tuple[datetime, float]]] = defaultdict(list)
    for row_plug_id, recorded_at, lifetime_kwh in rows_result.all():
        rows_by_plug[row_plug_id].append((recorded_at, lifetime_kwh))

    combined: dict[str, float] = dict.fromkeys(_zero_filled_keys(date_from, date_to, bucket), 0.0)
    plug_series: list[EnergyHistoryPlugSeries] = []
    warming_up = False
    total_kwh = 0.0

    for plug_id, plug_name, printer_id in plugs:
        baseline = baselines.get(plug_id)
        if baseline is None:
            # No snapshot before the window start (fresh install/upgrade or a
            # plug added mid-window) — the window's beginning is undercounted.
            warming_up = True

        per_bucket: dict[str, float] = {}
        prev = baseline
        plug_total = 0.0
        for recorded_at, lifetime_kwh in rows_by_plug.get(plug_id, []):
            if prev is not None:
                delta = max(0.0, lifetime_kwh - prev)
                if delta > 0:
                    key = _bucket_key(recorded_at, day_zone, bucket)
                    per_bucket[key] = per_bucket.get(key, 0.0) + delta
                    plug_total += delta
            prev = lifetime_kwh

        for key, kwh in per_bucket.items():
            if key in combined:
                combined[key] += kwh
        total_kwh += plug_total

        plug_series.append(
            EnergyHistoryPlugSeries(
                plug_id=plug_id,
                plug_name=plug_name,
                printer_id=printer_id,
                total_kwh=round(plug_total, 4),
                buckets=[EnergyHistoryBucket(period=key, kwh=round(kwh, 4)) for key, kwh in sorted(per_bucket.items())],
            )
        )

    # Each hour at its own price, as Quick Stats costs the same range (#1251).
    costed = await snapshot_cost(
        db, fallback_price=cost_per_kwh, dt_from=dt_from, dt_to=dt_to, printer_scope=printer_scope
    )
    return EnergyHistoryResponse(
        bucket=bucket,
        total_kwh=round(total_kwh, 4),
        total_cost=round(cost_at_average_price(total_kwh, costed.kwh, costed.cost, cost_per_kwh), 2),
        cost_per_kwh=cost_per_kwh,
        buckets=[EnergyHistoryBucket(period=key, kwh=round(kwh, 4)) for key, kwh in combined.items()],
        plugs=plug_series,
        warming_up=warming_up,
    )

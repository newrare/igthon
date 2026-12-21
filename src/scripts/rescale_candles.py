"""One-off: bring the stored candles back to the dealing scale.

IG's Lightstreamer feed quotes some markets in points — the dealing price times
the instrument's scaling factor (GBP/USD at 13098.7 for 1.30987) — and a few the
other way round. From 2026-11-06 to 2026-11-20 the candles of every
``CS.D.*.CFD.IP`` pair, spot silver and three commodities were stored as they
came. The stream now rescales each candle before it is stored
(``IGStreamingClient.set_reference_prices``) and the scheduler does the same for
the buffer it rehydrates, so trading is not affected by the old rows; the day
charts and the weekly archive still read them. This tool rewrites them.

For each epic and UTC day, the stored prices are compared with the epic's live
REST snapshot bid and divided by the power of ten that separates them. A day on
the dealing scale is left untouched, so the tool can be run again safely. A day
whose lowest and highest prices disagree on the scale is reported and skipped.

Run it with the bot stopped (the bot writes the same table):

    python -m src.scripts.rescale_candles            # report only
    python -m src.scripts.rescale_candles --apply    # rewrite the rows
"""

import argparse
import asyncio
import logging
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select, update

from src.core.api.client import IGClient
from src.core.config import get_settings
from src.feed.price_buffer import stream_price_divisor
from src.markets.market_scanner import MarketScanner
from src.models.candle import CandleRecord
from src.models.database import create_session_factory

logging.basicConfig(
    level=logging.WARNING, format="%(levelname)s %(name)s — %(message)s"
)

PRICE_COLUMNS = (
    "bid_open",
    "bid_close",
    "bid_high",
    "bid_low",
    "offer_open",
    "offer_close",
    "offer_high",
    "offer_low",
)


def day_divisor(low: float, high: float, reference: float) -> float | None:
    """Divisor that brings one epic-day to the dealing scale.

    ``low`` and ``high`` are the day's extreme bid closes. Returns ``1.0`` when
    the day is already on the dealing scale, and ``None`` when the two extremes
    do not agree — a day holding both scales, which is left alone.
    """
    low_divisor = stream_price_divisor(low, reference)
    high_divisor = stream_price_divisor(high, reference)
    return high_divisor if low_divisor == high_divisor else None


async def _reference_prices(epics: list[str]) -> dict[str, float]:
    settings = get_settings()
    async with IGClient(settings) as client:
        infos = await MarketScanner(client, settings).get_all_market_infos(epics)
    return {m.epic: m.bid for m in infos if m.bid and m.bid > 0}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true", help="Rewrite the rows (default: report)."
    )
    args = parser.parse_args()

    session_factory = create_session_factory(get_settings())
    async with session_factory() as session:
        day = func.date(CandleRecord.timestamp)
        rows = (
            await session.execute(
                select(
                    CandleRecord.epic,
                    day,
                    func.min(CandleRecord.bid_close),
                    func.max(CandleRecord.bid_close),
                    func.count(),
                ).group_by(CandleRecord.epic, day)
            )
        ).all()
        references = await _reference_prices(sorted({row[0] for row in rows}))

        todo: list[tuple[str, date, float, int]] = []
        for epic, raw_day, low, high, count in rows:
            reference = references.get(epic)
            if reference is None:
                continue
            divisor = day_divisor(float(low), float(high), reference)
            if divisor is None:
                print(f"mixed scales, left alone: {epic} {raw_day} ({low}–{high})")
            elif divisor != 1.0:
                todo.append(
                    (epic, date.fromisoformat(str(raw_day)[:10]), divisor, count)
                )

        epics = {epic for epic, *_ in todo}
        total = sum(count for *_, count in todo)
        print(
            f"{len(epics)} epic(s), {len(todo)} epic-day(s), {total} row(s) to rescale"
        )
        for epic in sorted(epics):
            divisors = sorted({d for e, _, d, _ in todo if e == epic})
            print(f"  {epic}: stored at {', '.join(f'{d:g}' for d in divisors)} x")
        if not args.apply:
            print("report only — run again with --apply to rewrite the rows")
            return

        for epic, day_value, divisor, _ in todo:
            start = datetime.combine(day_value, datetime.min.time(), tzinfo=UTC)
            await session.execute(
                update(CandleRecord)
                .where(
                    CandleRecord.epic == epic,
                    CandleRecord.timestamp >= start,
                    CandleRecord.timestamp < start + timedelta(days=1),
                )
                .values(
                    {
                        name: getattr(CandleRecord, name) / divisor
                        for name in PRICE_COLUMNS
                    }
                )
            )
        await session.commit()
        print("applied")


if __name__ == "__main__":
    asyncio.run(main())

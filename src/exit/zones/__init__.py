"""Per-zone stop updaters composed by a close profile.

The four zones (underwater / break-even band / secure / real profit) and their
updaters are described in :mod:`src.exit.zones.base`. Each zone has its **own
registry** of selectable updaters, so the behaviour of every zone is chosen
independently in ``.env``:

- ``CLOSE_ZONESTART``  → :data:`ZONESTART_UPDATERS`  (follower → break-even);
- ``CLOSE_ZONEMARGE``  → :data:`ZONEMARGE_UPDATERS`  (break-even → margin);
- ``CLOSE_ZONESECURE`` → :data:`ZONESECURE_UPDATERS` (margin → profit trigger);
- ``CLOSE_ZONEPROFIT`` → :data:`ZONEPROFIT_UPDATERS` (above the profit trigger).

:class:`~src.exit.zones.basket.BasketCloseStop` (``basket``) is registered in
zone 1, where it makes the profile close the whole book at once, and in the
profit zone as a plain hold, so a basket leg is never trailed out on its own.
:class:`~src.exit.zones.basketlock.BasketLockStop` (``basketlock``) is its zone-1
variant: at the same instant it banks the winners and locks the rest behind
stops instead of closing everything.
:class:`~src.exit.zones.basketguard.BasketGuardStop` (``basketguard``) is
``basketlock`` plus a risk limiter on a book still unlocked at 13:00: a closer
stop on the legs that hold, a close on the only-losing legs their market's
five-day trend goes against.

:class:`~src.exit.zones.daytrail.DayTrailStop` (``daytrail``) is registered in
**all four** registries: it trails the best price at the opening stop distance
and closes at the day's end, a rule that does not depend on the zone — the four
selectors take it together.

One updater is registered in **three** of the registries at once:
:class:`~src.exit.zones.adaptive.AdaptiveReadStop` (``adaptive``) reads the market
since the open and decides hold-or-close, which is a question the first three zones
share — only the price of closing changes between them.

:class:`~src.exit.close_zoneprofit.CloseZoneProfit` composes one updater from each
registry via :func:`build_zone_updater`. Adding a new per-zone behaviour is a new
:class:`~src.exit.zones.base.StopUpdater` subclass registered in the relevant
registry below — the other zones are untouched.
"""

from __future__ import annotations

from src.exit.zones.adaptive import AdaptiveReadStop, Situation
from src.exit.zones.base import (
    BreakevenLockParams,
    StopContext,
    StopUpdater,
    StopZone,
    ZoneDecision,
    breakeven_lock_level,
    build_zone_updater,
    classify_zone,
)
from src.exit.zones.basket import (
    BASKET_WIN_REASON,
    BasketCloseStop,
    BasketParams,
    basket_target_euro,
    explain_basket,
)
from src.exit.zones.basketguard import (
    BASKET_GUARD_REASON,
    BasketGuardParams,
    BasketGuardStop,
    explain_basket_guard,
)
from src.exit.zones.basketlock import (
    BASKET_BANK_REASON,
    BASKET_RECOVER_REASON,
    BasketLockParams,
    BasketLockStop,
    explain_basket_lock,
)
from src.exit.zones.breakeven_band import (
    BreakevenBandStop,
    BreakevenLockStop,
    BreakevenSafeStop,
    LimitLooseStop,
)
from src.exit.zones.daytrail import (
    DAY_END_CLOSE_REASON,
    DayTrailParams,
    DayTrailStop,
)
from src.exit.zones.secure import BreakevenHalfStop, SecureHoldStop
from src.exit.zones.smartgroup import (
    GroupMember,
    GroupPlanReport,
    MemberValuation,
    SmartGroupParams,
    SmartGroupStop,
    candidate_stop,
    explain_group_tightening,
    plan_group_tightening,
)
from src.exit.zones.timedlift import UnderwaterTimedLiftStop
from src.exit.zones.trailing_noise import TrailingNoiseStop
from src.exit.zones.trailing_ratchet import (
    TrailingRatchetMoreStop,
    TrailingRatchetStop,
)
from src.exit.zones.underwater import UnderwaterStop, UnderwaterTrendCutStop

#: Zone 1 (follower → break-even). Name → class; keys are valid ``CLOSE_ZONESTART``.
ZONESTART_UPDATERS: dict[str, type[StopUpdater]] = {
    UnderwaterStop.name: UnderwaterStop,
    AdaptiveReadStop.name: AdaptiveReadStop,
    UnderwaterTrendCutStop.name: UnderwaterTrendCutStop,
    UnderwaterTimedLiftStop.name: UnderwaterTimedLiftStop,
    SmartGroupStop.name: SmartGroupStop,
    BasketCloseStop.name: BasketCloseStop,
    BasketLockStop.name: BasketLockStop,
    BasketGuardStop.name: BasketGuardStop,
    DayTrailStop.name: DayTrailStop,
}

#: Zone 2 (break-even → margin). Name → class; keys are valid ``CLOSE_ZONEMARGE``.
ZONEMARGE_UPDATERS: dict[str, type[StopUpdater]] = {
    BreakevenBandStop.name: BreakevenBandStop,
    AdaptiveReadStop.name: AdaptiveReadStop,
    BreakevenLockStop.name: BreakevenLockStop,
    BreakevenSafeStop.name: BreakevenSafeStop,
    LimitLooseStop.name: LimitLooseStop,
    DayTrailStop.name: DayTrailStop,
}

#: Zone 3 (margin → profit trigger). Keys are valid ``CLOSE_ZONESECURE``.
ZONESECURE_UPDATERS: dict[str, type[StopUpdater]] = {
    SecureHoldStop.name: SecureHoldStop,
    AdaptiveReadStop.name: AdaptiveReadStop,
    BreakevenHalfStop.name: BreakevenHalfStop,
    DayTrailStop.name: DayTrailStop,
}

#: Zone 4 (above the profit trigger). Keys are valid ``CLOSE_ZONEPROFIT``.
ZONEPROFIT_UPDATERS: dict[str, type[StopUpdater]] = {
    TrailingRatchetStop.name: TrailingRatchetStop,
    TrailingRatchetMoreStop.name: TrailingRatchetMoreStop,
    TrailingNoiseStop.name: TrailingNoiseStop,
    BasketCloseStop.name: BasketCloseStop,
    DayTrailStop.name: DayTrailStop,
}

__all__ = [
    "StopContext",
    "StopUpdater",
    "StopZone",
    "ZoneDecision",
    "AdaptiveReadStop",
    "Situation",
    "BreakevenLockParams",
    "breakeven_lock_level",
    "classify_zone",
    "build_zone_updater",
    "BASKET_WIN_REASON",
    "BasketCloseStop",
    "BasketParams",
    "basket_target_euro",
    "explain_basket",
    "BASKET_BANK_REASON",
    "BASKET_RECOVER_REASON",
    "BasketLockParams",
    "BasketLockStop",
    "explain_basket_lock",
    "BASKET_GUARD_REASON",
    "BasketGuardParams",
    "BasketGuardStop",
    "explain_basket_guard",
    "DAY_END_CLOSE_REASON",
    "DayTrailParams",
    "DayTrailStop",
    "GroupMember",
    "GroupPlanReport",
    "MemberValuation",
    "SmartGroupParams",
    "SmartGroupStop",
    "candidate_stop",
    "explain_group_tightening",
    "plan_group_tightening",
    "UnderwaterStop",
    "UnderwaterTrendCutStop",
    "UnderwaterTimedLiftStop",
    "BreakevenBandStop",
    "BreakevenLockStop",
    "BreakevenSafeStop",
    "LimitLooseStop",
    "SecureHoldStop",
    "BreakevenHalfStop",
    "TrailingRatchetStop",
    "TrailingRatchetMoreStop",
    "TrailingNoiseStop",
    "ZONESTART_UPDATERS",
    "ZONEMARGE_UPDATERS",
    "ZONESECURE_UPDATERS",
    "ZONEPROFIT_UPDATERS",
]

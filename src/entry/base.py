"""Entry domain — the *open* side of the decoupled trading pipeline.

An :class:`EntryStrategy` is the single decision point that turns a price
buffer into a decision to **open** a position. It is deliberately ignorant of
how that position will later be closed: it produces an :class:`EntryIntent`
carrying only the direction (and an optional sizing hint), *never* any exit
level. Everything about the exit — the protective stop, any take-profit, the
trailing behaviour — is owned independently by a :class:`~src.exit.base.CloseProfile`.

This is the core of the open/close decoupling: an entry idea and an exit
scenario are composed at runtime by the orchestration layer, can be swapped
independently, and can each be unit-tested on their own without the other.

Strategies are selected by name through the registry in :mod:`src.entry`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass

from src.feed.price_buffer import EpicBuffer


@dataclass(slots=True)
class EntryIntent:
    """A decision to open a position — and nothing about closing it.

    Attributes:
        epic: Market identifier the intent targets.
        direction: ``"BUY"`` or ``"SELL"``.
        size_hint: Multiplier applied by the sizing layer on top of the
            minimum deal size (default ``1.0`` = no scaling). It is a *hint*,
            not a quantity: the execution layer deals whole multiples, so the
            rolling selector rounds it to the nearest integer, never below one.
            A ranker sets it from :meth:`EntryStrategy.filter_by_risk`, the one
            hook that knows what an epic costs in euros.
        score: Diagnostic confidence figure for logging/UI only (e.g. the
            efficiency ratio). It has no effect on the exit.
    """

    epic: str
    direction: str
    size_hint: float = 1.0
    score: float = 0.0


class EntryStrategy(ABC):
    """Entry-signal generator — the *open* decision, exit-agnostic."""

    #: Registry key and ``OPEN_STRATEGY`` value (snake_case, stable).
    name: str = "base"

    #: Whether this strategy is allowed to emit ``SELL`` intents on the
    #: automatic path. The default is long-only: the orchestration layer drops a
    #: SELL intent from a strategy that has not opted in, and the shared pre-open
    #: gate (:func:`~src.execution.gates.evaluate_open_gates`) refuses it too, so
    #: a long-only entry cannot short by accident. A strategy that genuinely
    #: trades both ways sets this to True; the scheduler then keeps its SELL
    #: intents and passes ``allow_short`` down to the gate. Manual dashboard
    #: opens are unaffected — they carry their own ``allow_short``.
    emits_shorts: bool = False

    #: How the orchestration layer drives this strategy. The default per-epic
    #: entries are evaluated by the 30-second analysis loop, which opens on every
    #: BUY intent. A ``cross_epic_selection`` entry is a *ranker* instead:
    #: :meth:`evaluate` always returns a comparable ``score`` for ranking, the
    #: per-epic auto-open loop leaves it alone, and the scheduler scores all
    #: tradable epics, ranks them and opens the best one(s) to maintain a target
    #: number of open positions. See
    #: :class:`~src.entry.open_ranking.OpenRanking`.
    cross_epic_selection: bool = False

    #: Rolling cross-epic selection knobs — consulted by the scheduler only when
    #: ``cross_epic_selection`` is True. These defaults define the contract; a
    #: ranker sets its own values as constants in its own class. They are
    #: deliberately *not* loaded from settings/``.env``: strategy parameters live
    #: as constants in the strategy class, and the strategy is chosen at runtime
    #: from the dashboard.
    concurrent_positions: int = 1  # target number of open positions to hold
    # Wallet-bounded selection. When False (default) the selector holds exactly
    # ``concurrent_positions`` open positions. When True the fixed count target is
    # dropped: the selector keeps opening the best-ranked affordable epics until
    # the spendable balance (available funds minus ``wallet_reserve``) can no
    # longer cover another margin. ``concurrent_positions`` then serves only as a
    # conservative fallback cap for the pass when the balance cannot be read.
    wallet_bounded: bool = False
    # Legacy warm-up delay: no longer enforced live (the per-epic ``warmup``
    # candle count is the warm-up, and live opens are gated by ``marketStatus``
    # rather than a wall clock). Kept for reference / the simulator's own gating.
    open_after_minutes: int = 60
    wallet_reserve: float = 0.10  # fraction of available funds kept free
    # Minimum fraction of the livestreamed tradable universe that must be
    # warmed up (``len(buf) >= warmup``) before a winner is declared. Guards
    # against "false tournaments" — e.g. just after a mid-session restart only a
    # handful of epics have rebuilt enough history, so the ranker would crown the
    # least-bad of a tiny pool instead of the best of the day. ``0.5`` = strictly
    # more than half the universe must be ready to participate.
    min_participation_ratio: float = 0.5
    # Absolute floor on the same warmed-up count, checked alongside the ratio
    # above (both must pass). 0 (default) disables it. Use it instead of the ratio
    # when the rule is a *count* rather than a fraction of the universe — e.g.
    # ``open_steady`` requires strictly more than 20 candidate epics for a ranking
    # to be valid, which no ratio expresses on a universe whose size drifts
    # between 40 and 51 epics across a session.
    min_participation_count: int = 0
    # When True the rolling selector opens nothing while any open position is
    # already *alive* — its software stop (``level_follower``) has ratcheted past
    # ``level_margin`` while the close-out price is in profit, so the gain is
    # locked in. The point is to stop adding risk once a winner is secured. A
    # position that is merely *waiting* (flat since open, drifting between
    # break-even and its stop, or heading for it) is NOT alive and does not block:
    # it must never sit on an opportunity. False (default) keeps the historic
    # behaviour, where only the count/wallet bounds limit opening.
    block_open_while_alive: bool = False
    # When True the rolling selector opens **nothing** while *any* position is
    # open, whatever its state. Stricter and simpler than
    # ``block_open_while_alive`` (which only steps aside for a secured winner):
    # this is the "open in series" model — a basket is opened in one pass and the
    # next basket waits for the book to be completely empty, so the strategy is
    # always judged on a whole series rather than on a drip of overlapping trades.
    # See :class:`~src.entry.open_five.OpenFive`.
    require_flat_book: bool = False
    # When True the rolling selector opens **nothing more today** once any
    # position has been opened today (open or already closed). Paired with
    # ``require_flat_book`` it makes the basket a once-a-day decision: a basket
    # closed minutes after its open is not followed by a second one. Any opening
    # of the day counts, manual dashboard opens included.
    # See :class:`~src.entry.open_basket.OpenBasket`.
    one_series_per_day: bool = False
    # When True the rolling selector opens nothing unless **every** currently open
    # position sits in a market the regime calls ``RANGE`` — the move it was opened
    # for is over and the price is chopping inside a contained band. A single open
    # position whose epic still reads ``TREND_UP`` / ``TREND_DOWN`` / ``VOLATILE``,
    # or whose curve is too short to be judged at all, blocks the whole pass: the
    # brake opens only into a book that is *demonstrably* quiet, never into an
    # unknown one. Different from ``require_flat_book`` (which waits for an empty
    # book) and from ``block_open_while_alive`` (which only steps aside for a
    # secured winner): here what matters is whether the money already committed is
    # still riding a move. The regime is read on the epic's live buffer by the
    # scheduler — the strategy itself never sees the open positions. See
    # :class:`~src.entry.open_momentum.OpenMomentum`.
    require_range_book: bool = False
    # Window (in candles/minutes) the ``require_range_book`` regime is judged on.
    # Keep it equal to the window the strategy's own regime gate uses, so the entry
    # and the brake speak about the same stretch of curve.
    book_regime_window: int = 30
    # NOTE: the same-day re-open policy is NOT a strategy knob. It is global to
    # every open strategy and read from ``ALLOW_SAME_DAY_REOPEN`` in .env: False
    # = one opening per epic per day (BUY or SELL), True = an epic is a candidate
    # again as soon as it holds no open position. It is enforced both by the
    # rolling selector's candidate filter and by the shared pre-open gate
    # (:func:`~src.execution.gates.evaluate_open_gates`), so per-epic strategies
    # obey it too. Concurrent duplicates on a still-open epic are always blocked
    # by ``epic_already_open``, whatever the policy.
    # Minimum minutes the rolling selector must wait between two opens. 0
    # (default) means no cooldown — the wallet-bounded selector may open several
    # positions in a single pass. When > 0 the selector opens at most one
    # position per pass and only once at least this many minutes have elapsed
    # since the most recent open, so positions are spaced out instead of fired in
    # a burst.
    open_cooldown_minutes: int = 0
    # Ceiling (euros) on the worst-case risk of one position this strategy opens,
    # checked by the execution layer on the figures of the order itself (live
    # contract value, quantity, broker stop). ``None`` (default) = no ceiling.
    # A strategy that multiplies its quantity sets it: the multiplier is chosen
    # from an estimate, and this is what stops a wrong estimate at the door.
    max_position_risk_eur: float | None = None
    # When True the rolling selector prices every ranked candidate in euros
    # (estimated worst-case loss = its candidate stop distance x the epic's
    # euro-per-point, floored by IG's minimum stop distance) and hands the
    # ranking to :meth:`filter_by_risk` together with the day's realised P&L.
    # False (default) skips that whole estimation pass, which costs one
    # ``initial_plan`` per candidate. See
    # :class:`~src.entry.open_progressive.OpenProgressive`.
    uses_risk_ladder: bool = False

    @property
    @abstractmethod
    def warmup(self) -> int:
        """Minimum number of buffered candles required before evaluating."""

    @classmethod
    @abstractmethod
    def from_settings(cls, settings) -> EntryStrategy:
        """Build the strategy.

        Parameters are constants in each strategy class, so most strategies build
        from their own defaults and ignore ``settings``; the argument is kept for
        the few entries that still read shared infra knobs and for interface
        stability with the registry.
        """

    @abstractmethod
    def evaluate(self, epic: str, buf: EpicBuffer) -> EntryIntent | None:
        """Evaluate the latest market state for one epic.

        Returns:
            An :class:`EntryIntent` (direction only, no exit levels) when a
            setup is present, or ``None`` to stay flat.
        """

    def filter_ranked(
        self, ranked: list[tuple[EntryIntent, EpicBuffer]]
    ) -> list[tuple[EntryIntent, EpicBuffer]]:
        """Post-ranking, cross-epic filter — identity by default.

        :meth:`evaluate` scores one epic in isolation, so it cannot see anything
        that is a property of the *set* of winners. This hook runs once per
        selection pass, after the scheduler has sorted the candidates
        highest-score-first and before it starts opening them, and returns the
        candidates it accepts, in the order they should be opened.

        Consulted only for a ``cross_epic_selection`` ranker (the per-epic path
        never builds a ranking). The list may be shortened or reordered but must
        not be extended: every element has already passed :meth:`evaluate`, the
        direction gate and the score floor.

        The reason it exists: a basket-opening ranker must reject *duplicates of
        shape* among its winners — two listings of the same commodity score alike
        and would fill the basket with one bet taken several times. That is a
        pairwise property, invisible to a per-epic score. See
        :meth:`~src.entry.open_five.OpenFive.filter_ranked`.
        """
        return ranked

    def next_pick(
        self,
        remaining: list[tuple[EntryIntent, EpicBuffer]],
        taken: list[tuple[EntryIntent, EpicBuffer]],
    ) -> tuple[EntryIntent, EpicBuffer] | None:
        """The next candidate to open — the best one left, by default.

        The rolling selector opens its candidates one at a time and calls this
        before each order. ``remaining`` holds the candidates not tried yet, in
        ranking order; ``taken`` the ones already opened (or signalled) in this
        pass. A candidate the gates, the wallet or the broker refused is dropped
        from ``remaining`` and never added to ``taken``.

        :meth:`filter_ranked` judges the ranking once, before any order, so it
        can only plan for the candidates it *expects* to be opened. This hook is
        asked again after every outcome: a strategy whose choice depends on what
        is already in the book (a basket of unrelated markets) can replace a
        refused candidate by the best one that still fits the others. Returning
        ``None`` ends the pass.
        """
        return remaining[0] if remaining else None

    def filter_by_risk(
        self,
        ranked: list[tuple[EntryIntent, EpicBuffer]],
        *,
        risks: Mapping[str, float | None],
        realised_today: float,
    ) -> list[tuple[EntryIntent, EpicBuffer]]:
        """Money-side filter on the ranking — identity by default.

        Consulted only when the strategy declares ``uses_risk_ladder`` and only
        for a ``cross_epic_selection`` ranker, right after :meth:`filter_ranked`
        and before any order is placed. It is the one hook that sees **euros**:
        :meth:`evaluate` reads a price curve and knows nothing of what a stop-out
        on that epic would cost, nor of what the day has already earned.

        Args:
            ranked: Candidates, already sorted highest-score-first.
            risks: Estimated worst-case euro loss per epic — the candidate stop
                distance times the epic's euro-per-point, floored by IG's padded
                minimum stop distance. An epic maps to ``None`` (or is absent)
                when the figure cannot be resolved; a filter must then decide
                explicitly rather than assume a cost.
            realised_today: Euros already **banked** today — the sum of today's
                closed positions. Unrealised P&L is deliberately excluded: an
                open position is not a gain until it is closed.

        Returns:
            The accepted candidates, in the order they should be opened. As with
            :meth:`filter_ranked` the list may be shortened or reordered but must
            never be extended.
        """
        return ranked

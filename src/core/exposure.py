"""Instrument exposure — what an epic is a bet on, read from the epic itself.

Correlating two curves over one morning is a noisy test of whether two markets
are the same bet: EUR/JPY and EUR/GBP, both bought, both carry the euro, yet two
hours of one-minute returns can correlate below any sensible threshold because
the yen and the pound add their own noise. Some relations are structural and
known in advance, so they are read from the instrument instead:

- a **currency pair** is a bet on both of its currencies — two pairs sharing a
  currency share an exposure, whatever their curves did this morning;
- an **equity index** is a bet on its region's equities — the DAX, the CAC and
  the EuroStoxx are one bet on Europe;
- a **commodity** is a bet on its underlying — spot silver and a silver future
  are one bet.

:func:`exposure_of` returns the instrument's **asset class** (one of
:data:`ASSET_CLASSES`, or the epic's own two-letter prefix for an unknown kind)
and its **exposure tags**. Purely a reading of the epic string: an epic this
module does not recognise gets its own unique tag, so it is never wrongly
grouped with another one.

:func:`relation` then grades a pair, from the measured same-day co-movement
(five-minute returns, 10:00–17:30 Paris, archive W24–W46, mean absolute
correlation; two unrelated markets sit at 0.11–0.25):

==============  =======================================================  =========
Relation        Pairs                                                    Mean |r|
==============  =======================================================  =========
``same``        two listings of one underlying                           0.97–1.00
..              two metals (gold and silver)                             0.80
..              two indices of one region / of two regions               0.67 / 0.52
..              two energies (crude and heating oil 0.78, natgas 0.33)   0.41–0.65
..              two currency pairs sharing a currency                    0.50
``linked``      an index and a metal                                     0.42
..              gold or silver and a pair carrying the dollar            0.40
``alike``       two pairs with no common currency                        0.26
..              two agricultural commodities                             0.29
``unrelated``   everything else                                          0.11–0.25
==============  =======================================================  =========

The two-region index pair is the lesson of that table: the Dow and the DAX
co-move as much as two pairs sharing a currency, so an asset class listed in
:data:`ONE_BET_CLASSES` counts as a single bet whatever its tags say.
"""

from __future__ import annotations

from dataclasses import dataclass

#: ISO codes of the currencies IG quotes in pairs (``CS.D.EURUSD.CFD.IP``).
CURRENCIES: frozenset[str] = frozenset(
    {
        "AUD", "BRL", "CAD", "CHF", "CNH", "CZK", "DKK", "EUR", "GBP", "HKD",
        "HUF", "ILS", "INR", "JPY", "KRW", "MXN", "NOK", "NZD", "PHP", "PLN",
        "SEK", "SGD", "TRY", "TWD", "USD", "ZAR",
    }
)  # fmt: skip

#: Equity-index codes (third epic field) → region.
INDEX_REGIONS: dict[str, str] = {
    "DAX": "europe",
    "CAC": "europe",
    "STXE": "europe",
    "StoxxBank": "europe",
    "FTSE": "europe",
    "IBEX": "europe",
    "AEX": "europe",
    "SMI": "europe",
    "MIB": "europe",
    "DOW": "us",
    "SPTRD": "us",
    "NASDAQ": "us",
    "RUSSELL": "us",
    "NIKFUT": "asia",
    "NIKKEI": "asia",
    "TOPIX": "asia",
    "HANGSENG": "asia",
    "HSTECH": "asia",
    "ASX": "asia",
    "CHINAA": "asia",
    "TAIWAN": "asia",
    "EMGMKT": "emerging",
}

#: Commodity codes → (asset class, underlying).
COMMODITIES: dict[str, tuple[str, str]] = {
    "CL": ("energy", "crude"),
    "LCO": ("energy", "crude"),
    "NG": ("energy", "natgas"),
    "ICENG": ("energy", "natgas"),
    "HO": ("energy", "heating_oil"),
    "RB": ("energy", "gasoline"),
    "LGO": ("energy", "gasoil"),
    "BO": ("agri", "soybean_oil"),
    "S": ("agri", "soybeans"),
    "SM": ("agri", "soybean_meal"),
    "W": ("agri", "wheat"),
    "C": ("agri", "corn"),
    "SB": ("agri", "sugar"),
    "LSU": ("agri", "sugar"),
    "KC": ("agri", "coffee"),
    "LKD": ("agri", "coffee"),
    "CC": ("agri", "cocoa"),
    "LCC": ("agri", "cocoa"),
    "CT": ("agri", "cotton"),
    "SI": ("metal", "silver"),
    "CFDSILVER": ("metal", "silver"),
    "GC": ("metal", "gold"),
    "CFDGOLD": ("metal", "gold"),
    "CFEGOLD": ("metal", "gold"),
    "HG": ("metal", "copper"),
    "COPPER": ("metal", "copper"),
    "PL": ("metal", "platinum"),
    "PA": ("metal", "palladium"),
}

ASSET_CLASSES: tuple[str, ...] = ("forex", "index", "energy", "agri", "metal")

#: Asset classes whose members move together whatever their region or
#: underlying — two of them are one bet (see the module docstring).
ONE_BET_CLASSES: frozenset[str] = frozenset({"index", "metal", "energy"})

#: Underlyings priced against the dollar closely enough to follow it.
DOLLAR_METALS: frozenset[str] = frozenset({"underlying:gold", "underlying:silver"})

#: Grades returned by :func:`relation`, from the closest to the most distant.
SAME, LINKED, ALIKE, UNRELATED = "same", "linked", "alike", "unrelated"


@dataclass(frozen=True, slots=True)
class Exposure:
    """What one epic is a bet on.

    Attributes:
        asset_class: ``forex`` / ``index`` / ``energy`` / ``agri`` / ``metal``,
            or the epic's two-field prefix (``"XX.D"``) when unknown.
        tags: Exposures that make two instruments the same bet when shared —
            ``ccy:EUR``, ``region:europe``, ``underlying:silver``…
    """

    asset_class: str
    tags: frozenset[str]

    def shares_exposure(self, other: Exposure) -> bool:
        """True when the two instruments carry a common exposure."""
        return bool(self.tags & other.tags)


def exposure_of(epic: str) -> Exposure:
    """The asset class and exposure tags of ``epic`` (see the module docstring)."""
    parts = epic.split(".")
    code = parts[2] if len(parts) >= 3 else epic
    prefix = ".".join(parts[:2])

    if len(code) == 6 and code[:3] in CURRENCIES and code[3:] in CURRENCIES:
        return Exposure("forex", frozenset({f"ccy:{code[:3]}", f"ccy:{code[3:]}"}))
    if code in COMMODITIES:
        asset_class, underlying = COMMODITIES[code]
        return Exposure(asset_class, frozenset({f"underlying:{underlying}"}))
    if prefix == "IX.D":
        region = INDEX_REGIONS.get(code)
        tag = f"region:{region}" if region else f"index:{code}"
        return Exposure("index", frozenset({tag}))
    return Exposure(prefix, frozenset({f"instrument:{code}"}))


def relation(a: Exposure, b: Exposure) -> str:
    """How close two instruments are as bets (see the module docstring).

    Returns:
        :data:`SAME` — one bet taken twice: a shared exposure tag, or two
        members of a class in :data:`ONE_BET_CLASSES`;
        :data:`LINKED` — different classes that still co-move: an index with a
        metal, gold or silver with a pair carrying the dollar;
        :data:`ALIKE` — the same asset class and nothing else in common (two
        currency pairs with no shared currency, two agricultural commodities);
        :data:`UNRELATED` — none of the above.
    """
    if a.shares_exposure(b):
        return SAME
    if a.asset_class == b.asset_class:
        return SAME if a.asset_class in ONE_BET_CLASSES else ALIKE
    classes = {a.asset_class, b.asset_class}
    if classes == {"index", "metal"}:
        return LINKED
    if classes == {"metal", "forex"}:
        metal, pair = (a, b) if a.asset_class == "metal" else (b, a)
        if metal.tags & DOLLAR_METALS and "ccy:USD" in pair.tags:
            return LINKED
    return UNRELATED

"""Tests for the instrument exposure reading (src/core/exposure.py)."""

from src.core.exposure import (
    ALIKE,
    LINKED,
    SAME,
    UNRELATED,
    exposure_of,
    relation,
)


class TestExposureOf:
    def test_currency_pair_carries_both_currencies(self):
        exposure = exposure_of("CS.D.EURJPY.CFD.IP")

        assert exposure.asset_class == "forex"
        assert exposure.tags == {"ccy:EUR", "ccy:JPY"}

    def test_pairs_sharing_a_currency_are_one_bet(self):
        assert exposure_of("CS.D.EURJPY.CFD.IP").shares_exposure(
            exposure_of("CS.D.EURGBP.CFD.IP")
        )
        assert not exposure_of("CS.D.EURJPY.CFD.IP").shares_exposure(
            exposure_of("CS.D.GBPUSD.CFD.IP")
        )

    def test_indices_of_one_region_are_one_bet(self):
        dax, cac, topix = (
            exposure_of(epic)
            for epic in ("IX.D.DAX.IFMM.IP", "IX.D.CAC.IDF.IP", "IX.D.TOPIX.IFU.IP")
        )

        assert dax.asset_class == "index"
        assert dax.shares_exposure(cac)
        assert not dax.shares_exposure(topix)

    def test_spot_and_future_on_one_metal_are_one_bet(self):
        spot = exposure_of("CS.D.CFDSILVER.CFDSI.IP")
        future = exposure_of("MT.D.SI.FWM1.IP")

        assert spot.asset_class == future.asset_class == "metal"
        assert spot.shares_exposure(future)
        assert exposure_of("CS.D.CFEGOLD.CFE.IP").asset_class == "metal"

    def test_commodity_classes(self):
        assert exposure_of("CC.D.CL.UEF.IP").asset_class == "energy"
        assert exposure_of("EN.D.ICENG.FWS0.IP").asset_class == "energy"
        assert exposure_of("CO.D.BO.FWM4.IP").asset_class == "agri"
        assert exposure_of("CC.D.W.UNC.IP").asset_class == "agri"

    def test_emerging_market_pairs_are_forex(self):
        # Streamed pairs whose currency was missing from the table fell back to
        # "its own bet", so the basket could hold USD/PHP next to EUR/USD.
        for epic in (
            "CS.D.USDPHP.CFD.IP",
            "CS.D.USDKRW.CFD.IP",
            "CS.D.USDTWD.CFD.IP",
            "CS.D.BRLJPY.CFD.IP",
        ):
            assert exposure_of(epic).asset_class == "forex", epic
        assert (
            relation(
                exposure_of("CS.D.USDPHP.CFD.IP"), exposure_of("CS.D.EURUSD.CFD.IP")
            )
            == SAME
        )

    def test_london_and_new_york_contracts_share_their_underlying(self):
        for london, new_york in (
            ("CC.D.LCC.UNC.IP", "CC.D.CC.UNC.IP"),  # cocoa
            ("CC.D.LKD.UNC.IP", "CC.D.KC.UNC.IP"),  # coffee
            ("CC.D.LSU.UNC.IP", "CC.D.SB.UNC.IP"),  # sugar
        ):
            assert relation(exposure_of(london), exposure_of(new_york)) == SAME, london

    def test_spot_copper_is_a_metal(self):
        assert exposure_of("CS.D.COPPER.CFD.IP").asset_class == "metal"

    def test_unknown_instrument_is_its_own_bet(self):
        a = exposure_of("XX.D.FOO.IP")
        b = exposure_of("XX.D.BAR.IP")

        assert a.asset_class == "XX.D"
        assert not a.shares_exposure(b)


class TestRelation:
    @staticmethod
    def _grade(a: str, b: str) -> str:
        grade = relation(exposure_of(a), exposure_of(b))
        assert relation(exposure_of(b), exposure_of(a)) == grade  # symmetric
        return grade

    def test_a_shared_exposure_is_the_same_bet(self):
        assert self._grade("CS.D.EURJPY.CFD.IP", "CS.D.EURGBP.CFD.IP") == SAME
        assert self._grade("CS.D.CFDSILVER.CFDSI.IP", "MT.D.SI.FWM1.IP") == SAME

    def test_two_of_a_one_bet_class_are_the_same_bet(self):
        # Measured mean |r|: two regions 0.52, gold/silver 0.80, crude/natgas 0.33
        # but crude/heating oil 0.78.
        assert self._grade("IX.D.DOW.IFE.IP", "IX.D.DAX.IFMM.IP") == SAME
        assert self._grade("CS.D.CFEGOLD.CFE.IP", "CS.D.CFDSILVER.CFDSI.IP") == SAME
        assert self._grade("CC.D.CL.UEF.IP", "CC.D.NG.UNC.IP") == SAME

    def test_an_index_and_a_metal_are_linked(self):
        assert self._grade("IX.D.TOPIX.IFU.IP", "CS.D.CFEGOLD.CFE.IP") == LINKED

    def test_a_dollar_metal_and_a_dollar_pair_are_linked(self):
        assert self._grade("CS.D.CFEGOLD.CFE.IP", "CS.D.USDJPY.CFD.IP") == LINKED
        assert self._grade("CS.D.CFEGOLD.CFE.IP", "CS.D.EURGBP.CFD.IP") == UNRELATED

    def test_two_of_a_loose_class_are_alike(self):
        assert self._grade("CS.D.EURJPY.CFD.IP", "CS.D.GBPUSD.CFD.IP") == ALIKE
        assert self._grade("CO.D.BO.FWM4.IP", "CC.D.W.UNC.IP") == ALIKE

    def test_different_classes_without_a_link_are_unrelated(self):
        assert self._grade("CS.D.EURJPY.CFD.IP", "IX.D.DOW.IFE.IP") == UNRELATED
        assert self._grade("CC.D.CL.UEF.IP", "CS.D.CFEGOLD.CFE.IP") == UNRELATED
        assert self._grade("XX.D.FOO.IP", "IX.D.DOW.IFE.IP") == UNRELATED

    def test_taiwan_is_an_asian_index(self):
        assert exposure_of("IX.D.TAIWAN.IFM.IP").tags == {"region:asia"}

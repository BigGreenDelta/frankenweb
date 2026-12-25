import re
from datetime import date

import pytest

from frankenweb.plates import NI_CODES, Candidate, current_start, plate_ideas, spellings

TODAY = date(2026, 12, 25)
GB = "A-HJ-PR-Y"  # no I, Q or Z
YEAR = "A-HJ-NPR-TV-Y"  # no I, O, Q, U or Z
NI = "|".join(
    "AZ BZ CZ DZ EZ FZ GZ HZ IA IB IG IJ IL IW JI JZ KZ LZ MZ NZ OI OZ PZ RZ SZ TZ UI UZ VI VZ WZ "
    "XI XZ YZ".split()
)
LEGAL = {
    "current": rf"[ABCDEFGHKLMNOPRSVWY][{GB}]\d\d [A-HJ-PR-Z]{{3}}",
    "prefix": rf"[{YEAR}][1-9]\d{{0,2}} [{GB}]{{3}}",
    "suffix": rf"[{GB}]{{3}} [1-9]\d{{0,2}}[{YEAR}]",
    "dateless": rf"[{GB}]{{1,3}} [1-9]\d{{0,3}}|[1-9]\d{{0,3}} [{GB}]{{1,3}}",
    "ni": rf"[{GB}]?(?:{NI}) [1-9]\d{{0,3}}",
}
ISSUED = [f"{n:02d}" for n in (*range(2, 27), *range(51, 77))]


def ideas(
    seeds: list[str], registered: str = "2020-10", initials: str | None = None
) -> list[Candidate]:
    return plate_ideas(seeds, registered, initials, limit=200, today=TODAY)


def filled(c: Candidate) -> str:
    """Fill free characters with legal ones so the format regex can judge the rest."""
    plate = c.plate.replace("#", "1")
    if c.format == "current":
        ids = [i for i in ISSUED if re.fullmatch(plate[2:4].replace("?", "."), i)]
        assert ids, c
        plate = plate[:2] + ids[0] + plate[4:]
    return plate.replace("?", "A")


@pytest.mark.parametrize("seeds", [["CODE", "LEX", "MAX"], ["BOSS", "4X4", "QI", "SIGN"]])
def test_every_candidate_is_a_legal_plate(seeds: list[str]) -> None:
    found = ideas(seeds, initials="AB")
    assert found
    for c in found:
        assert re.fullmatch(LEGAL[c.format], filled(c)), c
        assert "Q" not in c.plate
        if c.reads_around_age:  # the whole word, read across the free age digits
            assert c.search_term == c.plate.replace(" ", "").replace("?", "")
        else:
            assert c.search_term and c.search_term in c.plate.replace(" ", "")


def test_age_rule_for_a_70_car() -> None:
    lex = {c.plate: c for c in ideas(["LEX"])}
    ids = lex["???? LEX"].age_identifiers
    assert ids and {"02", "20", "51", "70"} <= set(ids)
    assert not {"01", "21", "26", "50", "71", "76"} & set(ids)
    late = {c.plate: c for c in ideas(["LEX"], "2021-02-28")}["???? LEX"].age_identifiers
    assert late and "70" in late and "21" not in late
    assert lex["LEX #"].age_fit and lex["LEX #"].age_identifiers is None


def test_fixed_identifier_fits_or_not() -> None:
    old = {c.plate: c for c in ideas(["BOSSLEX"], "2005-08")}
    new = {c.plate: c for c in ideas(["BOSSLEX"], "2005-09")}
    assert old["BO55 LEX"].age_fit is False and new["BO55 LEX"].age_fit is True
    assert new["BO55 LEX"].tier == "near" and new["BO55 LEX"].reads_across_gap
    assert new["BO55 LEX"].swaps == ("5=S", "5=S")
    assert new["BO55 LEX"].search_term == "BO55LEX"
    # Unfit plates rank after every fitting one.
    ranked = ideas(["BOSSLEX"], "2005-08")
    fits = [c.age_fit for c in ranked]
    assert fits == sorted(fits, reverse=True)


def test_unissued_identifiers_never_appear() -> None:
    assert current_start("01") is None and current_start("50") is None
    assert current_start("70") == date(2020, 9, 1)
    # 27 and 77 are not issued until 2027.
    plates = {c.plate for c in ideas(["ST27ABC", "ST77ABC", "ST01ABC", "ST26ABC"], "2030-01")}
    assert not any(p.startswith(("ST27", "ST77", "ST01")) for p in plates)
    assert "ST26 ABC" in plates


def test_prefix_and_suffix_age_letters() -> None:
    prefix = {c.plate: c for c in ideas(["LEX"], "1999-05")}["?# LEX"].age_identifiers
    assert prefix and "T" in prefix and "V" not in prefix
    suffix = {c.plate: c for c in ideas(["LEX"], "1970-09")}["LEX #?"].age_identifiers
    assert suffix and "J" in suffix and "K" not in suffix
    before = {c.plate: c for c in ideas(["LEX"], "1960-01")}
    assert not before["LEX #?"].age_fit and before["LEX #"].age_fit


def test_platespeak_both_ways() -> None:
    boss = {s.text: s for s in spellings("BOSS")}
    assert boss["BOSS"].cost == 0
    assert boss["B055"].swaps == ("0=O", "5=S", "5=S")
    assert boss["13OSS"].squint and not boss["8OSS"].squint
    assert {"AXA", "4XA", "AX4"} <= {s.text for s in spellings("4X4")}
    assert "B" in {s.text for s in spellings("13")}
    assert "GG" in {s.text for s in spellings("69")}


def test_readability_tiers() -> None:
    by = {c.plate: c for c in ideas(["CODE", "LEX"])}
    assert by["???? LEX"].tier == "exact"
    assert by["COD 3"].tier == "near" and by["COD 3"].swaps == ("3=E",)
    assert by["13 X"].tier == "squint"
    ranked = ideas(["CODE", "LEX"])
    order = ["exact", "near", "squint"]
    assert [order.index(c.tier) for c in ranked] == sorted(order.index(c.tier) for c in ranked)


def test_initials_lead_the_plate() -> None:
    by = {c.plate: c for c in ideas(["LEX"], initials="AB")}
    assert by["AB?? LEX"].seed == "AB+LEX"
    assert by["AB?? LEX"].search_term == "LEX"


def test_limit_and_bad_input() -> None:
    assert len(plate_ideas(["MAX"], "2020-10", limit=3, today=TODAY)) == 3
    with pytest.raises(ValueError):
        plate_ideas(["MAX"], "October 2020")
    with pytest.raises(ValueError):
        plate_ideas(["TOOLONGX"], "2020-10")
    with pytest.raises(ValueError):
        plate_ideas([" "], "2020-10")
    with pytest.raises(ValueError):
        plate_ideas(["MAX"], "2020-10", initials="ABCD")


def test_ni_codes_match_the_issued_list() -> None:
    # VI was allocated to Derry in 2023; ID was never a Northern Ireland code.
    assert NI_CODES == frozenset(NI.split("|"))
    assert "VI" in NI_CODES and "ID" not in NI_CODES
    assert "AVI #" in {c.plate for c in ideas(["AVI"]) if c.format == "ni"}
    assert not [c for c in ideas(["AID"]) if c.format == "ni"]


def test_a_word_splits_around_the_current_age_digits() -> None:
    """LE70 XUS reads LEXUS: the age digits sit inside the word (live run 2026-12-25)."""
    by = {c.plate: c for c in ideas(["LEXUS"], registered="2020-09")}
    split = by["LE?? XUS"]
    assert split.format == "current" and split.reads_around_age and split.reads_across_gap
    assert split.tier == "near" and split.age_fit and split.search_term == "LEXUS"
    assert split.age_identifiers is not None
    assert "70" in split.age_identifiers and "71" not in split.age_identifiers
    assert "?LEX? US?" not in by
    # An older car still gets the candidate, with only the identifiers it may carry.
    old = {c.plate: c for c in ideas(["LEXUS"], registered="2003-04")}["LE?? XUS"]
    assert old.age_identifiers == ("02", "03", "51", "52")
    assert not any(c.reads_around_age for c in ideas(["LEX"]))


def test_a_split_word_still_obeys_the_letters_dvla_issues() -> None:
    # LEXI would need an I in the random letters, which DVLA never issues.
    assert not any(c.reads_around_age for c in ideas(["LEXI"]))


def test_a_free_letter_beside_a_split_word_blurs_it() -> None:
    """CA?? RS? leaves a random letter free beside CARS: it pays the blur penalty that
    LE?? XUS, which fills every letter, does not."""
    ranked = ideas(["CARS"], registered="2020-09")
    by = {c.plate: c for c in ranked}
    assert by["CA?? RS?"].penalty == by["?C?? ARS"].penalty == 2
    assert {c.plate: c for c in ideas(["LEXUS"], registered="2020-09")}["LE?? XUS"].penalty == 1
    # Before the fix the split (penalty 1) beat CAR 5, which fills the whole plate.
    order = [c.plate for c in ranked]
    assert order.index("CAR 5") < order.index("?C?? ARS") < order.index("CA?? RS?")

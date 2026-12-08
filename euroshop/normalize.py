"""Ensretning af EAN/GTIN, producentnumre og brands.

Reglen er 100 % match. Her ensretter vi kun FORMATET (mellemrum, bindestreger,
store/små bogstaver, foranstillede nuller i EAN). Vi gætter aldrig på indhold.
"""

import re

_GTIN_LENGTHS = (8, 12, 13, 14)
_MPN_STRIP = re.compile(r"[\s\-\.]+")
_WS = re.compile(r"\s+")


class InvalidGTIN(ValueError):
    pass


def gtin_check_digit_ok(digits: str) -> bool:
    """Kontrolciffer efter GS1-standarden (gælder EAN-8/UPC-12/EAN-13/GTIN-14)."""
    body, check = digits[:-1], int(digits[-1])
    total = 0
    # Vægt 3 og 1 skiftevis, regnet fra højre (cifferet lige før kontrolcifferet har vægt 3)
    for i, ch in enumerate(reversed(body)):
        total += int(ch) * (3 if i % 2 == 0 else 1)
    return (10 - total % 10) % 10 == check


def normalize_gtin(raw: str) -> str:
    """Returnerer GTIN-14 (14 cifre) eller kaster InvalidGTIN."""
    if raw is None:
        raise InvalidGTIN("tom EAN")
    s = re.sub(r"[\s\-]", "", str(raw).strip())
    # Excel gemmer nogle gange EAN som tal: "5.70123E+12" eller "5701234567890.0"
    if s.endswith(".0"):
        s = s[:-2]
    if not s.isdigit():
        raise InvalidGTIN(f"'{raw}' indeholder andet end cifre")
    if len(s) not in _GTIN_LENGTHS:
        raise InvalidGTIN(f"'{raw}' har {len(s)} cifre (skal være 8, 12, 13 eller 14)")
    if set(s) == {"0"}:
        raise InvalidGTIN(f"'{raw}' består kun af nuller")
    if not gtin_check_digit_ok(s):
        raise InvalidGTIN(f"'{raw}' har forkert kontrolciffer")
    return s.zfill(14)


def display_gtin(gtin14: str) -> str:
    """Viser GTIN-14 som EAN-13, når det første ciffer er 0."""
    return gtin14[1:] if gtin14.startswith("0") else gtin14


def normalize_mpn(raw: str) -> str:
    """Producentnummer: store bogstaver, uden mellemrum, bindestreger og punktummer."""
    if raw is None:
        return ""
    return _MPN_STRIP.sub("", str(raw)).upper()


def normalize_brand(raw: str) -> str:
    if raw is None:
        return ""
    return _WS.sub(" ", str(raw)).strip().casefold()


def split_multi(value: str) -> list[str]:
    """Flere værdier i én CSV-celle adskilles med |."""
    if not value:
        return []
    return [v.strip() for v in str(value).split("|") if v.strip()]

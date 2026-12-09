"""EU-lande, standardmomssatser og valuta.

Momssatser: EU-Kommissionens oversigt (Your Europe, "VAT rules and rates", sidst tjekket 13.07.2026).
Printere, blæk og papir har standardmoms i alle EU-lande, så kategori-satser er ikke nødvendige endnu.
Satserne seedes i databasen (tabellen vat_rates) og kan rettes uden kodeændring.

Valutakurser (1 EUR = x): seed-værdier fra ECB-referencekurser primo december 2026.
I produktion hentes kurserne dagligt fra ECB.
"""

from decimal import Decimal

# code: (dansk navn, standardmoms i %, valuta)
EU_COUNTRIES: dict[str, tuple[str, str, str]] = {
    "AT": ("Østrig", "20", "EUR"),
    "BE": ("Belgien", "21", "EUR"),
    "BG": ("Bulgarien", "20", "EUR"),   # euro siden 1. januar 2026
    "CY": ("Cypern", "19", "EUR"),
    "CZ": ("Tjekkiet", "21", "CZK"),
    "DE": ("Tyskland", "19", "EUR"),
    "DK": ("Danmark", "25", "DKK"),
    "EE": ("Estland", "24", "EUR"),
    "ES": ("Spanien", "21", "EUR"),
    "FI": ("Finland", "25.5", "EUR"),
    "FR": ("Frankrig", "20", "EUR"),
    "GR": ("Grækenland", "24", "EUR"),  # EU bruger koden EL, feeds bruger ISO-koden GR
    "HR": ("Kroatien", "25", "EUR"),
    "HU": ("Ungarn", "27", "HUF"),
    "IE": ("Irland", "23", "EUR"),
    "IT": ("Italien", "22", "EUR"),
    "LT": ("Litauen", "21", "EUR"),
    "LU": ("Luxembourg", "17", "EUR"),
    "LV": ("Letland", "21", "EUR"),
    "MT": ("Malta", "18", "EUR"),
    "NL": ("Holland", "21", "EUR"),
    "PL": ("Polen", "23", "PLN"),
    "PT": ("Portugal", "23", "EUR"),
    "RO": ("Rumænien", "21", "RON"),
    "SE": ("Sverige", "25", "SEK"),
    "SI": ("Slovenien", "22", "EUR"),
    "SK": ("Slovakiet", "23", "EUR"),
}

# 1 EUR = x enheder
FX_SEED: dict[str, str] = {
    "EUR": "1",
    "DKK": "7.4731",
    "SEK": "11.2360",
    "CZK": "24.3980",
    "HUF": "369.65",
    "PLN": "4.4490",
    "RON": "5.3496",
}
FX_SEED_DATE = "2026-12-04"

COUNTRY_ALIASES = {"EL": "GR", "UK": None}


def normalize_country(code: str | None) -> str | None:
    if not code:
        return None
    c = code.strip().upper()
    c = COUNTRY_ALIASES.get(c, c)
    return c if c in EU_COUNTRIES else None


def country_name(code: str) -> str:
    return EU_COUNTRIES[code][0]


def currency_for(code: str) -> str:
    return EU_COUNTRIES[code][2]


def parse_country_list(text: str) -> list[str]:
    """'DK, DE se' -> ['DK','DE','SE'];  'ALL'/'EU' -> alle 27."""
    t = (text or "").strip().upper()
    if t in ("ALL", "EU", "ALLE"):
        return sorted(EU_COUNTRIES)
    out = []
    for part in t.replace(";", ",").replace(" ", ",").split(","):
        c = normalize_country(part)
        if c and c not in out:
            out.append(c)
    return out


def seed_rates(conn) -> None:
    for code, (_, rate, _) in EU_COUNTRIES.items():
        conn.execute("INSERT OR IGNORE INTO vat_rates (country, standard_rate) VALUES (?, ?)",
                     (code, rate))
    for cur, rate in FX_SEED.items():
        conn.execute("INSERT OR IGNORE INTO fx_rates (currency, per_eur, rate_date) VALUES (?,?,?)",
                     (cur, rate, FX_SEED_DATE))


def D(x) -> Decimal:
    return Decimal(str(x))

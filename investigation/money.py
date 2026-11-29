"""Exact minor-unit to major-unit conversion for evidence shown to the agent.

amount_minor (an integer in the currency's minor unit) stays the authoritative value. The
major-unit string is derived with Decimal arithmetic using the ISO 4217 number of decimal
places. No floating point is involved. Currencies missing from the table get no
major-unit value (and a note) rather than an assumed precision.
"""

import re
from decimal import Decimal

# ISO 4217 minor-unit exponents for currencies RiskLens may see. Extend deliberately.
CURRENCY_EXPONENTS = {
    "USD": 2, "EUR": 2, "GBP": 2, "CAD": 2, "AUD": 2, "CHF": 2, "INR": 2, "SGD": 2,
    "JPY": 0, "KRW": 0, "CLP": 0, "ISK": 0,
    "BHD": 3, "KWD": 3, "OMR": 3, "JOD": 3, "TND": 3,
}


def exponent(currency: str) -> int | None:
    return CURRENCY_EXPONENTS.get(currency)


def to_major(amount_minor, currency: str) -> str | None:
    """'1000.00' for (100000, 'USD'), '25' for (25, 'JPY'), None for unknown currencies.

    Accepts integer amounts and exact Decimal values (for example a median of two integers,
    which can end in .5 of a minor unit); such values keep their extra digits instead of
    being rounded."""
    if isinstance(amount_minor, float):
        raise TypeError("amount_minor must be an integer or Decimal, not float")
    places = exponent(currency)
    if places is None or amount_minor is None:
        return None
    value = amount_minor if isinstance(amount_minor, Decimal) else Decimal(int(amount_minor))
    major = value.scaleb(-places)
    quantum = Decimal(1).scaleb(-places)
    if major == major.quantize(quantum):
        major = major.quantize(quantum)
    return format(major, "f")


def money(amount_minor, currency: str, prefix: str = "") -> dict:
    """Evidence fields for one monetary value: authoritative minor units plus derived major units."""
    major = to_major(amount_minor, currency)
    fields = {f"{prefix}amount_minor": amount_minor if not isinstance(amount_minor, Decimal) else str(amount_minor),
              f"{prefix}amount_major": major, f"{prefix}currency": currency}
    if major is None and amount_minor is not None:
        fields[f"{prefix}amount_major_note"] = f"Minor-unit precision for {currency} is not configured"
    return fields


# Money mentions such as "USD 1,000.00", "1,000.00 USD", "$1,000" or "US$25".
_MENTION = re.compile(
    r"(?:(?P<code1>[A-Z]{3})\s?|(?P<sym>US\$|\$|€|£))(?P<num1>\d[\d,]*(?:\.\d+)?)"
    r"|(?P<num2>\d[\d,]*(?:\.\d+)?)\s?(?P<code2>[A-Z]{3})\b")
_SYMBOLS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP"}


def money_mentions(text: str) -> list[tuple[str, Decimal, str]]:
    """(currency, value, original text) for each money mention in free text."""
    found = []
    for match in _MENTION.finditer(text):
        currency = match.group("code1") or match.group("code2") or _SYMBOLS.get(match.group("sym") or "")
        number = match.group("num1") or match.group("num2")
        if currency not in CURRENCY_EXPONENTS or number is None:
            continue
        found.append((currency, Decimal(number.replace(",", "")), match.group(0)))
    return found


def unsupported_money_mentions(texts: list[str], evidence_amounts: set[tuple[str, Decimal]]) -> list[str]:
    """Mentions whose (currency, value) matches no amount_major in the returned evidence.

    This catches misread units (for example minor units presented as dollars). It does not
    establish that other statements are correct."""
    return [original for text in texts for currency, value, original in money_mentions(text)
            if (currency, value) not in evidence_amounts]


def evidence_amounts(items: list[dict]) -> set[tuple[str, Decimal]]:
    """All (currency, Decimal(amount_major)) pairs found anywhere in evidence data."""
    amounts = set()

    def walk(value):
        if isinstance(value, dict):
            for key, inner in value.items():
                if key.endswith("amount_major") and isinstance(inner, str):
                    currency = value.get(key[: -len("amount_major")] + "currency")
                    if currency:
                        amounts.add((currency, Decimal(inner)))
                walk(inner)
        elif isinstance(value, list):
            for inner in value:
                walk(inner)

    walk(items)
    return amounts

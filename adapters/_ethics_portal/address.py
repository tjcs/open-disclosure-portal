"""Strict privacy-isolating address and string normalization helpers for civic ethics portals."""

from __future__ import annotations

import re
from typing import Any

_EXCEL_WRAPPER_RE = re.compile(r'^="(.*)"$')
_ZIP_RE = re.compile(r"^(\d{5}(?:-\d{4})?)$")
_STATE_ZIP_RE = re.compile(r"^([A-Za-z][A-Za-z .]{1,28}?)\s+(\d{5}(?:-\d{4})?)$")
_LOOKS_LIKE_STREET_RE = re.compile(
    r"(?:\d|"
    r"^\s*(?:P\.?\s*O\.?\s*BOX|APT|APARTMENT|SUITE|STE|UNIT|BLDG|BUILDING|FLOOR|FL|RM|ROOM|#)\b|"
    r"\b(?:ST|STREET|AVE|AVENUE|RD|ROAD|BLVD|BOULEVARD|DR|DRIVE|LN|LANE|CT|COURT|WAY|PL|PLACE|"
    r"PKWY|PARKWAY|HWY|HIGHWAY|CIR|CIRCLE|TRL|TRAIL|SQ|SQUARE|TER|TERRACE)\.?\s*$)",
    re.IGNORECASE,
)

US_STATE_MAP: dict[str, str] = {
    "ALABAMA": "AL", "ALASKA": "AK", "ARIZONA": "AZ", "ARKANSAS": "AR",
    "CALIFORNIA": "CA", "COLORADO": "CO", "CONNECTICUT": "CT", "DELAWARE": "DE",
    "DISTRICT OF COLUMBIA": "DC", "FLORIDA": "FL", "GEORGIA": "GA", "HAWAII": "HI",
    "IDAHO": "ID", "ILLINOIS": "IL", "INDIANA": "IN", "IOWA": "IA", "KANSAS": "KS",
    "KENTUCKY": "KY", "LOUISIANA": "LA", "MAINE": "ME", "MARYLAND": "MD",
    "MASSACHUSETTS": "MA", "MICHIGAN": "MI", "MINNESOTA": "MN", "MISSISSIPPI": "MS",
    "MISSOURI": "MO", "MONTANA": "MT", "NEBRASKA": "NE", "NEVADA": "NV",
    "NEW HAMPSHIRE": "NH", "NEW JERSEY": "NJ", "NEW MEXICO": "NM", "NEW YORK": "NY",
    "NORTH CAROLINA": "NC", "NORTH DAKOTA": "ND", "OHIO": "OH", "OKLAHOMA": "OK",
    "OREGON": "OR", "PENNSYLVANIA": "PA", "PUERTO RICO": "PR", "RHODE ISLAND": "RI",
    "SOUTH CAROLINA": "SC", "SOUTH DAKOTA": "SD", "TENNESSEE": "TN", "TEXAS": "TX",
    "UTAH": "UT", "VERMONT": "VT", "VIRGINIA": "VA", "WASHINGTON": "WA",
    "WEST VIRGINIA": "WV", "WISCONSIN": "WI", "WYOMING": "WY",
}
VALID_STATE_CODES: frozenset[str] = frozenset(US_STATE_MAP.values()) | {"DC", "PR", "VI", "GU", "AS", "MP"}


def clean_str(raw: Any) -> str | None:
    """Collapse internal whitespace and return None for blank strings."""
    if raw is None:
        return None
    s = " ".join(str(raw).split()).strip()
    return s if s else None


def clean_excel_str(raw: Any) -> str | None:
    """Strip Excel formula quoting wrappers like `=\"30026\"` or `=\"\"`."""
    s = clean_str(raw)
    if not s:
        return None
    m = _EXCEL_WRAPPER_RE.match(s)
    if m:
        inner = m.group(1).strip()
        return inner if inner else None
    if s in ('""', "=''"):
        return None
    return s


def normalize_state(raw: Any) -> str | None:
    """Normalize a US state name or 2-letter postal code into uppercase 2-letter code."""
    s = clean_excel_str(raw)
    if not s:
        return None
    u = s.upper().rstrip(".")
    if u in VALID_STATE_CODES:
        return u
    if u in US_STATE_MAP:
        return US_STATE_MAP[u]
    if len(u) == 2 and u.isalpha():
        return u
    return u[:2] if len(u) >= 2 else u


def _as_exact_state(token: str) -> str | None:
    u = token.strip().upper().rstrip(".")
    if u in VALID_STATE_CODES:
        return u
    return US_STATE_MAP.get(u)


def parse_comma_address(raw: Any) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Parse a comma-delimited agency address string from right to left into:
        (raw_street_address, city, state, zip_code)

    Street tokens are isolated strictly in `raw_street_address` ONLY and NEVER leak into
    `city`, `state`, or `zip_code`.
    """
    s = clean_excel_str(raw)
    if not s:
        return None, None, None, None

    parts = [p.strip() for p in s.split(",") if p.strip()]
    if not parts:
        return None, None, None, None

    if len(parts) == 1:
        only = parts[0]
        if _ZIP_RE.match(only):
            return None, None, None, only[:10]
        m_sz = _STATE_ZIP_RE.match(only)
        if m_sz:
            st = _as_exact_state(m_sz.group(1))
            if st:
                return None, None, st, m_sz.group(2)[:10]
        return only, None, None, None

    zip_code: str | None = None
    state: str | None = None

    last = parts[-1]
    if _ZIP_RE.match(last):
        zip_code = last[:10]
        parts.pop()
        if parts:
            st = _as_exact_state(parts[-1])
            if st:
                state = st
                parts.pop()
    else:
        m_sz = _STATE_ZIP_RE.match(last)
        if m_sz:
            st = _as_exact_state(m_sz.group(1))
            if st:
                state = st
                zip_code = m_sz.group(2)[:10]
                parts.pop()
        else:
            st = _as_exact_state(last)
            if st:
                state = st
                parts.pop()

    if not parts:
        return None, None, state, zip_code

    city: str | None = None
    street_parts: list[str]
    if len(parts) >= 2:
        cand_city = parts[-1]
        if _LOOKS_LIKE_STREET_RE.search(cand_city):
            street_parts = parts
        else:
            city = cand_city
            street_parts = parts[:-1]
    else:
        only_rem = parts[0]
        if (state or zip_code) and not _LOOKS_LIKE_STREET_RE.search(only_rem):
            city = only_rem
            street_parts = []
        else:
            street_parts = [only_rem]

    raw_street = ", ".join(street_parts) if street_parts else None
    return raw_street, city, state, zip_code


_PURE_DIGITS_RE = re.compile(r"^\d+$")
_CITY_CONCAT_ZIP_RE = re.compile(r"^([A-Za-z][A-Za-z .'-]{2,}?)(\d{5}(?:-\d{4})?)$")
_CITY_TRAILING_COUNTRY_RE = re.compile(r",?\s*\b(?:US|USA|UNITED STATES)\s*$", re.IGNORECASE)
_CITY_STREET_LEAK_RE = re.compile(
    r"(?:"
    r"^\s*\d|"
    r"\d|"
    r"^\s*(?:P\.?\s*O\.?\s*BOX(?:ES)?|PMB|APT|APARTMENT|SUITE|UNIT|BLDG|BUILDING|FLOOR|FL|RM|ROOM)\b|"
    r"\b(?:P\.?\s*O\.?\s*BOX(?:ES)?|PMB|APT|APARTMENT|SUITE|UNIT|BLDG|BUILDING|BLVD|BOULEVARD|PKWY|PARKWAY|HWY|HIGHWAY)\b|"
    r"(?<!Sault\s)\bSTE\b\.?(?:\s+(?:#|\d|[A-Za-z](?:\s|$|,)|\bBOX\b)|\s*$)|"
    r"\b(?:ST|AVE|AVENUE|BLVD|BOULEVARD|DR|DRIVE|PKWY|PARKWAY|HWY|HIGHWAY|RD|LN|CR|TRL|TER)\b\.?(?:\s+(?:N|S|E|W|NE|NW|SE|SW))?\.?\s*$"
    r")",
    re.IGNORECASE,
)


def sanitize_zip_code(raw: Any) -> str | None:
    """Normalize ZIP/postal codes; drop pure-alphabetic city tokens mistakenly entered in ZIP."""
    s = clean_excel_str(raw)
    if not s:
        return None
    if not any(ch.isdigit() for ch in s):
        return None
    return s[:10]


def sanitize_city_field(raw_city: Any) -> tuple[str | None, str | None]:
    """
    Sanitize an explicit agency `City` column.

    Filers occasionally enter a full street address, PO Box, Suite, or `City, ST ZIP` into the
    `City` column. Returns `(clean_city, leaked_street_for_raw_only)` so street tokens NEVER
    enter `city`, `v_allowlisted_lines`, or `search_tsv`.
    """
    s = clean_excel_str(raw_city)
    if not s:
        return None, None
    if _PURE_DIGITS_RE.match(s):
        return None, None

    s_norm = _CITY_TRAILING_COUNTRY_RE.sub("", s).strip().rstrip(",").strip()
    if not s_norm:
        return None, None

    # Handle concatenated `City30168`
    m_concat = _CITY_CONCAT_ZIP_RE.match(s_norm)
    if m_concat and not _CITY_STREET_LEAK_RE.search(m_concat.group(1)):
        cand = m_concat.group(1).strip(" ,.-")
        return (cand or None), None

    # Handle `City, ST ZIP` or `Street, City, ST ZIP` accidentally stuffed into City
    if "," in s_norm:
        street_part, parsed_city, _, _ = parse_comma_address(s_norm)
        if parsed_city and not _CITY_STREET_LEAK_RE.search(parsed_city):
            return parsed_city, street_part
        return None, s_norm

    if _CITY_STREET_LEAK_RE.search(s_norm):
        return None, s_norm

    return s_norm, None

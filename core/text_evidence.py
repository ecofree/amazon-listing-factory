from __future__ import annotations

import re
import unicodedata
from fractions import Fraction
from decimal import Decimal, ROUND_HALF_UP, ROUND_FLOOR
from typing import Any

_QUOTE_MAP = str.maketrans({
    "\u201c": '"',
    "\u201d": '"',
    "\u2033": '"',
    "\uff02": '"',
    "\u2018": "'",
    "\u2019": "'",
    "\u2032": "'",
    "\u00d7": "x",
    "\u2715": "x",
    "\u2716": "x",
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2013": "-",
    "\u2014": "-",
    "\u2212": "-",
})
_NUMBER_RE = r"[+-]?(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+|,\d{1,2}(?!\d))?)"
_UNIT_RE = (
    r"feet|foot|ft|inches|inch|in|centimeters|centimeter|cm|millimeters|millimeter|mm|"
    r"meters|meter|m|lbs|lb|pounds|pound|kilograms|kilogram|kg|grams|gram|g|ounces|ounce|oz|[\"']"
)
_MEASURE_RE = re.compile(rf"(?<![\w./])({_NUMBER_RE})\s*-?\s*({_UNIT_RE})(?![A-Za-z])", re.I)
_RANGE_MEASURE_RE = re.compile(
    rf"(?<![\w./])({_NUMBER_RE})\s*({_UNIT_RE})?\s*(?:\bto\b|[-~])\s*({_NUMBER_RE})\s*({_UNIT_RE})(?![A-Za-z])", re.I)
_QUOTE_MEASURE_RE = re.compile(rf"\b({_NUMBER_RE})\s*([\"'])(?!\s*[,:\]\}}\n\r])", re.I)
_DIMENSION_CHAIN_RE = re.compile(
    rf"\b({_NUMBER_RE}(?:\s*(?:x|\*)\s*{_NUMBER_RE}){{1,5}})\s*-?\s*({_UNIT_RE})\b",
    re.I,
)
_LABELLED_DIMENSION_CHAIN_RE = re.compile(
    rf"\b((?:{_NUMBER_RE}\s*(?:L|W|H|D|length|width|height|depth)\s*(?:x|\*)\s*)+"
    rf"{_NUMBER_RE}\s*(?:L|W|H|D|length|width|height|depth))\s*-?\s*({_UNIT_RE})\b",
    re.I,
)
_LABELLED_DIMENSION_ITEM_RE = re.compile(
    rf"({_NUMBER_RE})\s*(L|W|H|D|length|width|height|depth)\b", re.I,
)
_UNIT_ALIASES = {
    "feet": ("length_mm", 304.8, "ft"),
    "foot": ("length_mm", 304.8, "ft"),
    "ft": ("length_mm", 304.8, "ft"),
    "'": ("length_mm", 304.8, "ft"),
    "inches": ("length_mm", 25.4, "in"),
    "inch": ("length_mm", 25.4, "in"),
    "in": ("length_mm", 25.4, "in"),
    '"': ("length_mm", 25.4, "in"),
    "centimeters": ("length_mm", 10.0, "cm"),
    "centimeter": ("length_mm", 10.0, "cm"),
    "cm": ("length_mm", 10.0, "cm"),
    "millimeters": ("length_mm", 1.0, "mm"),
    "millimeter": ("length_mm", 1.0, "mm"),
    "mm": ("length_mm", 1.0, "mm"),
    "meters": ("length_mm", 1000.0, "m"),
    "meter": ("length_mm", 1000.0, "m"),
    "m": ("length_mm", 1000.0, "m"),
    "pounds": ("weight_g", 453.59237, "lb"),
    "pound": ("weight_g", 453.59237, "lb"),
    "lbs": ("weight_g", 453.59237, "lb"),
    "lb": ("weight_g", 453.59237, "lb"),
    "kilograms": ("weight_g", 1000.0, "kg"),
    "kilogram": ("weight_g", 1000.0, "kg"),
    "kg": ("weight_g", 1000.0, "kg"),
    "grams": ("weight_g", 1.0, "g"),
    "gram": ("weight_g", 1.0, "g"),
    "g": ("weight_g", 1.0, "g"),
    "ounces": ("weight_g", 28.349523125, "oz"),
    "ounce": ("weight_g", 28.349523125, "oz"),
    "oz": ("weight_g", 28.349523125, "oz"),
}
_MOJIBAKE_MARKERS = (
    "\ufffd",
    "\u00c3",
    "\u00c2",
    "\ufffd",
    "\u951f",
    "\u951b",
    "\u9225",
    "\u95bf",
    "\u95c1",
    "\u95b3",
    "\u6d94",
)


def plain_fractions(text: str) -> str:
    for char, fraction in zip('¼½¾⅐⅑⅒⅓⅔⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞',
                              ('1/4','1/2','3/4','1/7','1/9','1/10','1/3','2/3','1/5','2/5','3/5','4/5','1/6','5/6','1/8','3/8','5/8','7/8')):
        text = text.replace(char, ' ' + fraction)
    # An adjacent proper fraction with a length unit is part of the mixed
    # number. Preserve separated range ends, dates and non-measurement IDs.
    if '/' in text or '⁄' in text:
        text=re.sub(r'(?<![\w./⁄])([1-9]\d*)-(\d{1,3})[/⁄](\d{1,3})(?=\s*(?:["″“”＂]|in(?:ch(?:es)?)?\b|ft\b|feet\b))',
                    lambda m: m[0].replace('-', ' ') if 0<int(m[2])<int(m[3]) else m[0],text,flags=re.I)
    return text.strip()


def normalize_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", plain_fractions(str(value or ""))).translate(_QUOTE_MAP).replace('⁄', '/')
    text = re.sub(r'(?<=\d)\s*/\s*(?=\d)', '/', text)
    text = re.sub(r"(?<=\d)\s*\u00a1[\u00e5\u00b1]", '"', text)
    text = re.sub(r"(?<=\d)\s*'{2,}", '"', text)
    text = re.sub(r"(?<=\d)\s+([\"'])", r"\1", text)
    text = re.sub(r"(?<=\d)\s+[Ii]bs\b", " lbs", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def has_bad_encoding(value: Any) -> bool:
    text = normalize_text(value)
    if not text:
        return False
    return any(marker in text for marker in _MOJIBAKE_MARKERS)


def clean_evidence_text(value: Any) -> str:
    text = normalize_text(value)
    for marker in _MOJIBAKE_MARKERS:
        text = text.replace(marker, " ")
    return re.sub(r"\s+", " ", text).strip(" ,;:-")


_LABEL_STOP_WORDS = {
    "a", "an", "the", "for", "with", "and", "or", "to", "of", "on",
    "is", "are", "be", "can", "your", "our",
}
_BARE_UNIT_WORDS = {
    "in", "inch", "inches", "ft", "feet", "foot", "cm", "mm", "meter",
    "meters", "m", "lb", "lbs", "pound", "pounds", "kg", "kilogram",
    "kilograms",
}


def extract_measurements(value: Any) -> list[dict[str, Any]]:
    text = normalize_text(value)
    # A printed unit can touch the next multiplication sign, as in 80.6"x59.2".
    text = re.sub(r"""(?<=["'])\s*[xX]\s*(?=\d)""", " x ", text)
    # Separate a unit-to-unit slash without disturbing numerical fractions such as 1/2 in.
    text = re.sub(r'(?<=[a-zA-Z"′″])/(?=\d)', ' / ', text)
    if not re.search(r'\d',text):
        return []
    # Slash-separated counts (LEDs, branch tips, options) are not measurements.
    for fraction in re.findall(rf'(?<![\w/])(\d+(?:/+\d*)+)\s*(?:{_UNIT_RE})(?![A-Za-z])', text, re.I):
        if not re.fullmatch(r'\d+/[1-9]\d*', fraction):
            raise ValueError('Invalid measurement fraction')
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    occupied: list[range] = []
    for match in _RANGE_MEASURE_RE.finditer(text):
        for number, unit in ((match[1], match[2] or match[4]), (match[3], match[4])):
            _append_measurement(results, seen, number, _UNIT_ALIASES[unit.casefold()], match[0], allow_duplicate=True)
        occupied.append(range(match.start(), match.end()))
    for match in re.finditer(rf"\b({_NUMBER_RE})\s*(?:ft|feet|foot|')\s*({_NUMBER_RE})\s*(?:inches|inch|in|\")", text, re.I):
        inches = _number_value(match[1]) * 12 + _number_value(match[2])
        _append_measurement(results, seen, str(inches), _UNIT_ALIASES['in'], match[0], allow_duplicate=True)
        occupied.append(range(match.start(), match.end()))
    for match in _LABELLED_DIMENSION_CHAIN_RE.finditer(text):
        unit = _unit(match.group(2))
        if unit is None:
            continue
        occupied.append(range(match.start(), match.end()))
        for number, axis in _LABELLED_DIMENSION_ITEM_RE.findall(match.group(1)):
            _append_measurement(
                results, seen, number, unit, match.group(0),
                allow_duplicate=True, axis_hint=axis.casefold(),
            )
    for match in _DIMENSION_CHAIN_RE.finditer(text):
        if any(match.start() in span and match.end() - 1 in span for span in occupied):
            continue
        unit = _unit(match.group(2))
        if unit is None:
            continue
        occupied.append(range(match.start(), match.end()))
        for number in re.findall(_NUMBER_RE, match.group(1)):
            _append_measurement(results, seen, number, unit, match.group(0), allow_duplicate=True)
    for match in _MEASURE_RE.finditer(text):
        if any(match.start() in span and match.end() - 1 in span for span in occupied):
            continue
        # N-in-1 names combined functions, not inches. Real ranges were consumed
        # above; a following unit still makes this a measurement, not a feature.
        compound = re.match(r'(?:\s*-\s*|\s+)(?:1|one)\b(?![./]\d)', text[match.end():], re.I)
        if (match[2].casefold() == 'in' and match[1].isdigit() and int(match[1]) > 1 and compound
                and not re.match(rf'\s*-?\s*(?:{_UNIT_RE})(?![A-Za-z])', text[match.end()+compound.end():], re.I)):
            continue
        unit = _unit(match.group(2))
        if unit is not None:
            _append_measurement(results, seen, match.group(1), unit, match.group(0), allow_duplicate=True)
            occupied.append(range(match.start(), match.end()))
    for match in _QUOTE_MEASURE_RE.finditer(text):
        if any(match.start() in span and match.end() - 1 in span for span in occupied):
            continue
        unit = _quote_unit(match.group(1), match.group(2))
        if unit is not None:
            _append_measurement(results, seen, match.group(1), unit, match.group(0))
    return results


def dimension_axes(value: Any, *, source_field: str = '') -> dict[str, str]:
    """Project explicit product axes only; category and magnitude never supply order."""
    field=normalize_text(source_field)
    if re.search(r'\b(?:package|packaging|shipping|carton)\b',field,re.I):return {}
    labels={'l':'length','length':'length','w':'width','width':'width','h':'height','height':'height','d':'item_depth','depth':'item_depth'}
    axis=r'(?:length|width|height|depth|[LWHD])'
    parts=re.split(r'\s*[x*]\s*',normalize_text(value),flags=re.I)
    if not 2<=len(parts)<=3:return {}
    matches=[re.fullmatch(rf'({_NUMBER_RE})\s*({_UNIT_RE})?\s*({axis})?\s*({_UNIT_RE})?',part,re.I) for part in parts]
    if not all(matches):return {}
    declared=[labels[a.casefold()] for a in re.findall(rf'(?<![A-Za-z])({axis})(?![A-Za-z])',field,re.I)]
    units=[m[2] or m[4] for m in matches]
    shared=units[-1] if units[-1] and sum(bool(u) for u in units)==1 else None
    result={}
    for index,m in enumerate(matches):
        label=labels.get(str(m[3]).casefold()) or (declared[index] if len(declared)==len(parts) else '')
        if m[3] and len(declared)==len(parts) and labels[m[3].casefold()]!=declared[index]:
            raise ValueError('Dimension value axes conflict with the source field')
        unit=units[index] or shared
        if not label or not unit:return {}
        if label in result or _unit(unit)[0]!='length_mm' or _number_value(m[1])<=0:
            raise ValueError('Invalid/repeated product dimension axis')
        if m[2] and m[4] and _unit(m[2])!=_unit(m[4]):raise ValueError('Conflicting dimension units')
        result[label]=f'{m[1]} {_unit(unit)[2]}'
    return result


def us_measurement_text(value: Any, *, upper_bound: bool = False, length_unit: str = '') -> str:
    """Convert explicit metric quantities only; preserve source wording and axes."""
    text = normalize_text(value)
    metric = r"centimeters?|cm|millimeters?|mm|meters?|m|kilograms?|kg|grams?|g"
    if length_unit == 'in':
        metric += r"|feet|foot|ft"
    axis = r"(?:\s*(?:L|W|H|D|length|width|height|depth)\b)?"
    pattern = re.compile(rf"(?<![\w./])({_NUMBER_RE}{axis}(?:\s*(?:[x*]|to|-)\s*{_NUMBER_RE}{axis})*)\s*({metric})(?![A-Za-z])", re.I)
    bound = upper_bound or bool(re.search(r"\b(capacity|supports up to|holds up to|maximum load)\b", text, re.I))

    def convert(match: re.Match[str]) -> str:
        kind, factor, _ = _UNIT_ALIASES[match[2].casefold()]
        target, divisor = ('in', Decimal('25.4')) if kind == 'length_mm' else ('lb', Decimal('453.59237'))
        mode = ROUND_FLOOR if bound and kind == 'weight_g' else ROUND_HALF_UP
        def number(m: re.Match[str]) -> str:
            n = Decimal(str(_number_value(m[0]))) * Decimal(str(factor)) / divisor
            places = Decimal('0.01')
            while n and abs(n) < places:
                places /= 10
            return format(n.quantize(places, rounding=mode), 'f').rstrip('0').rstrip('.') if places < 1 else str(n)
        return re.sub(rf"(?<![\d/]){_NUMBER_RE}", number, match[1]) + ' ' + target

    return pattern.sub(convert, text)


def measurement_qualifiers(value: str) -> tuple[str, ...]:
    """Retain bounds and range meaning that numeric/OCR normalization discards."""
    text = normalize_text(value).casefold()
    relations = ((r'<=|\u2264|\b(?:at most|up to|no (?:more|greater) than|maximum|max)\b', 'upper_inclusive'),
                 (r'>=|\u2265|\b(?:at least|no less than|minimum|min)\b', 'lower_inclusive'),
                 (r'(?<![<>=])<(?![=])|\b(?:less than|under)\b', 'upper_exclusive'),
                 (r'(?<![<>=])>(?![=])|\b(?:more than|greater than|over)\b', 'lower_exclusive'),
                 (r'\b(?:recommended|recommendation)\b', 'recommended'),
                 (r'\b(?:approx(?:imately)?\.?|about)\b|[~\u2248]', 'approximate'))
    pattern = '|'.join(f'(?P<{label}>{pattern})' for pattern, label in relations)
    ranges = list(_RANGE_MEASURE_RE.finditer(text))
    found = [(m.start(), m.lastgroup) for m in re.finditer('(?:' + pattern + rf')(?=\s*:?\s*{_NUMBER_RE})', text)
             if m.group() != '~' or not any(r.start() < m.start() < r.end() for r in ranges)]
    found.extend((m.start(), 'range') for m in ranges)
    return tuple(label for _, label in sorted(found))


def measurement_values_match(source: str, candidate: str) -> bool:
    """Match physical values and qualifiers, including the approved US display."""
    if measurement_qualifiers(source) != measurement_qualifiers(candidate):
        return False
    original, actual = extract_measurements(source), extract_measurements(candidate)
    approved = extract_measurements(us_measurement_text(source))
    if not original or len(original) != len(actual) or len(approved) != len(actual):
        return False
    return all(a['canonical_pair'] in {s['canonical_pair'], d['canonical_pair']}
               for s, d, a in zip(original, approved, actual))


def has_measurement_text(value: Any) -> bool:
    return bool(extract_measurements(value))


def _append_measurement(
    results: list[dict[str, Any]],
    seen: set[tuple[str, str, str]],
    raw_number: str,
    unit_info: tuple[str, float, str],
    raw_text: str,
    *, allow_duplicate: bool = False, axis_hint: str = "",
) -> None:
    kind, multiplier, display_unit = unit_info
    number = _clean_number(raw_number)
    numeric = _number_value(raw_number)
    canonical_value = format(Decimal(str(numeric)) * Decimal(str(multiplier)), 'f')
    if '.' in canonical_value:
        canonical_value = canonical_value.rstrip('0').rstrip('.')
    key = (kind, canonical_value, number)
    if not allow_duplicate and key in seen:
        return
    seen.add(key)
    row = {
        "raw_text": normalize_text(raw_text),
        "text": f"{number} {display_unit}",
        "number": number,
        "unit": display_unit,
        "kind": kind,
        "canonical_value": canonical_value,
        "canonical_pair": f"{kind}:{canonical_value}",
        "confidence": "confirmed",
    }
    if axis_hint:
        row["axis_hint"] = axis_hint
    results.append(row)


def _unit(value: str) -> tuple[str, float, str] | None:
    return _UNIT_ALIASES.get(normalize_text(value).casefold())


def _quote_unit(number: str, quote: str) -> tuple[str, float, str] | None:
    return _unit(normalize_text(quote))


def _number_notation(value: str) -> str:
    return re.sub(r',(\d{1,2})$', r'.\1', normalize_text(value)).replace(',', '')


def _clean_number(value: str) -> str:
    text = _number_notation(value)
    if "/" in text and "." not in text:
        return text.lstrip("0") or "0"
    return text.rstrip("0").rstrip(".") if "." in text else (text.lstrip("0") or "0")


def _number_value(value: str) -> float:
    text = _number_notation(value)
    if re.fullmatch(r"[+-]?\d+\s+\d+/\d+", text):
        whole, fraction = text.split()
        return float((abs(int(whole)) + Fraction(fraction)) * (-1 if whole.startswith('-') else 1))
    if "/" in text and "." not in text:
        return float(Fraction(text))
    return float(text)

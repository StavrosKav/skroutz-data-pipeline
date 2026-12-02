"""
clean_smartwatches.py — smartwatches cleaner entry point.

Shared cleaning logic lives in clean_common.py.

Reads:  Smartwatches_skroutz/skroutz_Smartwatches_<today>.csv
Writes: Clean/Smartwatches_skroutz_clean/clean_<today>.csv
"""

import re
import unicodedata

from core.paths import CATEGORY_FOLDERS
from etl.clean_common import CleanerConfig, run_clean, clean_price as clean_price  # re-exported for tests


def _norm(s: str) -> str:
    nfd = unicodedata.normalize("NFD", s.lower())
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")


_PREFIX_STOPWORDS = frozenset({
    "smartwatch", "smartwatches", "smart-watch", "smart", "watch",
    "εξυπνο", "ρολοι", "χειρος", "αθλητικο", "αδιαβροχο", "παιδικο",
    "ανδρικο", "γυναικειο", "σετ", "κινητο",
    "unisex", "men's", "mens", "women's", "womens", "ladies", "kids",
    "bluetooth", "bt", "waterproof", "sport", "sports", "fitness",
    "luxury", "digital", "oem", "new", "original", "android", "gps", "4g",
})

_NON_BRAND_TOKENS = _PREFIX_STOPWORDS | frozenset({
    "μαυρο", "ασημι", "χρυσο", "ροζ", "μπλε", "λευκο", "πρασινο", "κοκκινο",
    "γκρι", "καφε", "μωβ", "πορτοκαλι", "κιτρινο", "μπεζ", "χακι", "χαλκινο",
    "black", "silver", "gold", "golden", "pink", "blue", "white", "green", "red",
    "grey", "gray", "brown", "purple", "orange", "yellow", "beige", "rose",
    "οθονη", "λουρακι", "κασα", "παλμογραφο", "ασυρματο", "δυο",
    "inch", "inches", "amoled", "ips", "oled", "hd", "nfc", "ip67", "ip68",
    "ultra", "pro", "max", "mini", "fit", "band", "bracelet", "ring", "hand",
    "style", "series", "edition", "model", "tracker", "square", "round",
})

_MULTIWORD_BRANDS = (("black", "shark"),)
_SIZE_OR_NUM_RE = re.compile(r'^\d+(?:[.,]\d+)?(?:mm|cm|in|"|\'\'|\')?$', re.I)
_MODEL_CODE_RE = re.compile(r'^(?:[a-z]{1,2}\d{1,4}[a-z]?|\d+[a-z]{1,2})$', re.I)


def parse_smartwatch_brand_model(product) -> tuple[str | None, str | None]:
    """Strip generic Greek/English prefix words and reject non-brand tokens."""
    if not isinstance(product, str) or not product.strip() or product.strip() == "N/A":
        return None, None
    tokens = product.strip().split()
    if len(tokens) < 2:
        return None, None
    i = 0
    while i < len(tokens) and _norm(tokens[i]) in _PREFIX_STOPWORDS:
        i += 1
    if i >= len(tokens):
        return None, None
    for mw in _MULTIWORD_BRANDS:
        if i + len(mw) <= len(tokens) and tuple(_norm(t) for t in tokens[i:i + len(mw)]) == mw:
            brand = " ".join(tokens[i:i + len(mw)])
            rest = " ".join(tokens[i + len(mw):]).strip() or None
            return brand, rest
    cand = tokens[i]
    cn = _norm(cand)
    if (
        cn in _NON_BRAND_TOKENS
        or _SIZE_OR_NUM_RE.match(cand)
        or _MODEL_CODE_RE.match(cand)
        or len(cand) == 1
    ):
        return None, " ".join(tokens[i:]) if i > 0 else product.strip()
    rest = " ".join(tokens[i + 1:]).strip() or None
    return cand, rest


def enrich(data):
    """Replace generic first-word split with prefix-stripped smartwatch Brand/Model."""
    if data.empty:
        return
    data['Brand'], data['Model'] = zip(*data['Product'].apply(parse_smartwatch_brand_model))


CONFIG = CleanerConfig(
    category="smartwatches",
    raw_folder=CATEGORY_FOLDERS["smartwatches"],
    raw_prefixes=("skroutz_Smartwatches",),
    clean_folder="Smartwatches_skroutz_clean",
    final_columns=(
        'date_added', 'Brand', 'Model', 'Product', 'Specs',
        'Price_EUR', 'Installments_per_month', 'Installments_in_total',
        'Rating', 'Reviews', 'Link',
    ),
    enrich=enrich,
)


if __name__ == "__main__":
    run_clean(CONFIG)

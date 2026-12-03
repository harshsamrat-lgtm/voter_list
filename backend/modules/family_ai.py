"""
Universal Local AI Multi-Hop Family & Locality Kinship Discovery Engine.
Finds a voter's entire family offline (<150 ms) across two cleanly separated scopes:
1. Same-Part Family Graph (समान भाग संख्या में प्रत्यक्ष रिश्ता, साझा पिता/पति, पुत्रवधू, संयुक्त परिवार व वास्तविक मकान नं०)।
2. Cross-Part Nagar / Gram Family Discovery (उसी नगर या ग्राम — जैसे 'बबराला' — के अन्य भाग संख्या में जुड़े परिजन, तथा क्रॉस-पार्ट पति/पत्नी का रिवर्स मिलान)।

Universal Rules Enforced:
- Unified Devanagari normalization including anusvara <-> half-nasal equivalence (मणिकांत == मणीकान्त, अरविंद == अरविन्द)
  and vowel tolerances (सौमित्र == सोमित्र).
- Clear distinction between genuine caste surnames (वार्ष्णेय, गुप्ता, अरोरा, शर्मा, आदि) vs compound first-name suffixes
  (कान्त, मित्र, सम्राट, वर्धन, नारायण, आदि) so multi-part given names never trigger false surname conflicts.
- Safe 1-token vs multi-token surname-drop matching within same booth/house or shared uncommon family surname,
  while still forbidding false 1-word collisions like 'मोहन' == 'मोहन लाल' and cross-surname leaks like 'माथुर' == 'अरोरा'.
- Contiguous same-house joint-family cohesion clustering (supports large joint families > 15 voters while strictly blocking
  mixed-tenant/mixed-community placeholder house numbers).
- Post-cross-part reverse same-house spouse/parent linking (connects wives/children in the anchor booth whose husband/father
  is registered in another booth of the same town/village).
- Community isolation (Muslim / Non-Muslim never cross-merged) & public privacy/caste redaction.
"""

import re
import sqlite3
import time
from collections import defaultdict, deque
from datetime import datetime
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Dict, Any, List, Optional, Set, Tuple

from ..config import DATA_DIR
from .ai_search import get_phonetic_key, normalize_devanagari, _phonetic_conjunct_variants
from .caste_detector import CASTE_PRESETS, AMBIGUOUS_MULTI_CASTE_SUFFIXES, extract_surname
from .community_detector import identify_voter_community
from .database import VoterDatabase
from .privacy_manager import PrivacyManager
from .local_caste_ai import (
    clean_and_normalize_name,
    normalize_house_key,
    is_generic_house_no,
    parse_serial_no,
)

# Institutional / generic words found in polling station names (must NOT be mistaken for Nagar/Gram)
POLLING_STATION_STOPWORDS = {
    "प्राथमिक", "प्रा", "वि", "प्रावि", "उच्च", "उ", "मा", "माध्यमिक", "विद्यालय", "स्कूल",
    "कम्पोजिट", "कंपोजिट", "इण्टर", "इंटर", "कालेज", "कॉलेज", "का", "इका", "कन्या", "बालक",
    "बालिका", "प्रथम", "द्वितीय", "तृतीय", "चतुर्थ", "पंचम", "कक्ष", "कमरा", "क", "न", "नं",
    "संख्या", "भाग", "भवन", "हॉल", "बरामदा", "नवीन", "नया", "पुराना", "पुरानी", "अतिरिक्त",
    "पूर्वी", "पश्चिमी", "उत्तरी", "दक्षिणी", "मध्य", "दाया", "बाया", "दायां", "बायां",
    "पंचायत", "घर", "सामुदायिक", "केंद्र", "केन्द्र", "मन्दिर", "मंदिर", "बाजार", "रोड",
    "मार्ग", "स्टेशन", "चौराहा", "नगला", "आंशिक", "ग्राम", "नगर", "वार्ड", "मोहल्ला", "मौहल्ला",
    "बाबूराम", "सरस्वती", "गांधी", "नेहरू", "अम्बेडकर", "आदर्श", "जनता", "सर्वोदय", "महाविद्यालय",
    "primary", "school", "composite", "inter", "college", "room", "part", "booth", "ward",
    "श्री", "श्रीमती", "डॉ", "पंडित", "चौधरी", "सिंह", "कुमार", "देवी", "राम", "लाल",
}

# Anusvara vs half-nasal cluster equivalence (e.g. मणिकांत == मणीकान्त, अरविन्द == अरविंद)
_NASAL_CLUSTER_RE = re.compile(r"(?:[\u0902]|(?:[नमङञ]\u094d)(?=[\u0915-\u0939]))")


_HONORIFIC_PREFIX_RE = re.compile(
    r"^(?:लेट|स्वर्गीय|स्व\s*[0०\.]?|श्री\s*मती|श्रीमती|श्री|कु\s*[0०\.]|डॉ\s*[0०\.]?)(?:\s+|(?<=[\.0०]))",
    flags=re.UNICODE,
)


_MULTI_WS_RE = re.compile(r"\s+")
_LOC_PREFIX_RE = re.compile(r"^\s*\d+\s*[-–:\.]+\s*")
_LOC_SECTION_PREFIX_RE = re.compile(r"^\s*\d+\s*[-–:\.]*\s*")
_LOC_ROOM_RE = re.compile(r"(?:(?<!\S)(?:क\s*[0\.०]\s*न[0\.०]?|क\.न\.?|कमरा\s*न[ं\.०]?|room\s*no\.?)\s*[-:\.]?\s*\d*).*$", flags=re.IGNORECASE)
_LOC_DOT_ABBR_RE = re.compile(r"[A-Za-z\u0900-\u097F]+[0०\.][A-Za-z\u0900-\u097F0०\.]*")
_LOC_PUNCT_NUM_RE = re.compile(r"[\d,\(\)\[\]\-–:/।॥०-९\.]+")


@lru_cache(maxsize=32768)
def _raw_rel_norm(text: Optional[str]) -> str:
    """Normalizes relation_name while PRESERVING honorific prefixes (e.g. 'श्री गोपाल' != 'गोपाल')."""
    if not text:
        return ""
    s = _MULTI_WS_RE.sub(" ", str(text).strip())
    s = normalize_devanagari(s)
    if not s:
        return ""
    return _NASAL_CLUSTER_RE.sub("\u0902", s)


def _has_honorific_prefix(raw_text: Optional[str]) -> bool:
    if not raw_text:
        return False
    return bool(_HONORIFIC_PREFIX_RE.match(str(raw_text).strip()))


@lru_cache(maxsize=32768)
def _fam_norm(text: Optional[str]) -> str:
    """Universal Devanagari normalization for kinship comparison (handles honorific prefixes, matras, nukta, sh/s, v/b, and nasal/anusvara)."""
    if not text:
        return ""
    cleaned = clean_and_normalize_name(text)
    if cleaned:
        cleaned = _HONORIFIC_PREFIX_RE.sub("", cleaned).strip()
    base = normalize_devanagari(cleaned)
    if not base:
        return ""
    return _NASAL_CLUSTER_RE.sub("\u0902", base)


# Common generic name endings too frequent across an entire town (never stripped as surnames)
_COMMON_GENERIC_TOKENS: Set[str] = {
    _fam_norm(t) for t in (
        "कुमार", "कमार", "लाल", "सिंह", "सिह", "सिंग", "प्रसाद", "बरसाद", "राम", "रम",
        "चन्द", "चंद", "चन्द्र", "चंद्र", "देवी", "देबी", "रानी", "राणी", "कुमारी", "शंकर", "बाबू", "किशोर", "राज",
        "प्रकाश", "नारायण", "नरायण", "दयाल", "सरन", "शरण", "दास", "सहाय", "गोपाल", "बिहारी",
    )
}

# Compound given-name second halves / middle honorifics that are PART of a first name, NOT a conflicting caste surname
_FIRSTNAME_SECOND_HALVES: Set[str] = {
    _fam_norm(t) for t in (
        "कान्त", "कांत", "वर्धन", "बर्धन", "सम्राट", "मित्र", "मित्रा", "प्रकाश", "प्रताप",
        "नारायण", "नरायण", "शरण", "सरन", "भूषण", "रंजन", "शेखर", "बिहारी", "विहारी",
        "मोहन", "गोपाल", "स्वरूप", "रतन", "दत्त", "मणि", "मणी", "रमन", "वल्लभ", "बल्लभ",
        "सागर", "निधि", "सेवक", "दीन", "बली", "दयाल", "औतार", "अवतार", "सहाय", "दास",
        "वीर", "देव", "भानु", "सेन", "जी", "अली", "उद्दीन", "उल्ला", "बख्श", "पाल",
        "शंकर", "किशोर", "राज", "कुमार", "लाल", "सिंह", "प्रसाद", "चन्द्र", "चंद",
    )
}

# Comprehensive set of true Indian family/caste surnames (from CASTE_PRESETS + extra pan-Indian surnames)
_EXTRA_RECOGNIZED_SURNAMES = (
    "अरोरा", "अरोड़ा", "कपूर", "खन्ना", "मल्होत्रा", "मेहता", "चोपड़ा", "भाटिया", "तनेजा",
    "सेठ", "सूद", "बजाज", "सचदेवा", "सरीन", "भल्ला", "कोहली", "गिल", "बत्रा", "अत्री",
    "वार्ष्णेय", "वाष्र्णेय", "गुप्ता", "गुप्त", "अग्रवाल", "गर्ग", "गोयल", "बंसल", "मित्तल",
    "जिंदल", "सिंघल", "कंसल", "तायल", "माहेश्वरी", "महाजन", "जैन", "सोनी", "रस्तोगी",
    "माथुर", "भटनागर", "श्रीवास्तव", "सक्सेना", "सक्सैना", "कुलश्रेष्ठ", "जौहरी", "कायस्थ",
    "शर्मा", "वर्मा", "मिश्रा", "तिवारी", "पांडे", "दुबे", "त्रिवेदी", "चतुर्वेदी", "शुक्ला",
    "दीक्षित", "पाठक", "उपाध्याय", "अग्निहोत्री", "अवस्थी", "वाजपेयी", "द्विवेदी", "त्रिपाठी",
    "गौतम", "कौशिक", "भारद्वाज", "वशिष्ठ", "पाराशर", "त्यागी", "चौहान", "राठौर", "तोमर",
    "सिसोदिया", "भदौरिया", "सेंगर", "परिहार", "पंवार", "जादौन", "पुंडीर", "सोलंकी", "राघव",
    "यादव", "अहीर", "चौधरी", "पटेल", "मौर्य", "कुशवाहा", "शाक्य", "सैनी", "प्रजापति",
    "विश्वकर्मा", "कश्यप", "लोधी", "बघेल", "गंगवार", "कनौजिया", "कोरी", "जाटव", "वाल्मीकि",
    "भारती", "साहू", "खान", "अंसारी", "कुरैशी", "सैफी", "मंसूरी", "सिद्दीकी", "पठान",
    "मलिक", "मिर्जा", "बेग", "अब्बासी", "सलमानी", "रंगरेज", "शेख", "सैयद",
)

_RECOGNIZED_SURNAMES: Set[str] = {_fam_norm(s) for s in _EXTRA_RECOGNIZED_SURNAMES if _fam_norm(s)}
for _pdata in CASTE_PRESETS.values():
    for _sw in _pdata.get("surnames", []):
        _nw = _fam_norm(_sw)
        if _nw and _nw not in _FIRSTNAME_SECOND_HALVES:
            _RECOGNIZED_SURNAMES.add(_nw)


def _house_stem(house_no: Optional[str]) -> str:
    """Extracts the primary base house number stem: '25अ' -> '25', '18/11' -> '18', '13क' -> '13'."""
    hk = normalize_house_key(house_no)
    if not hk:
        return ""
    m = re.match(r"^(\d+)", hk)
    if m:
        return m.group(1).lstrip("0") or "0"
    return hk


@lru_cache(maxsize=32768)
def _clean_surname_norm(person_name: Optional[str]) -> str:
    """Returns normalized TRUE surname only (never misclassifies 'कान्त', 'मित्र', 'सम्राट' as surname)."""
    norm = _fam_norm(person_name)
    if not norm:
        return ""
    toks = norm.split()
    if len(toks) < 2:
        return ""
    last = toks[-1]
    if last in _COMMON_GENERIC_TOKENS or last in _FIRSTNAME_SECOND_HALVES:
        return ""
    if last in _RECOGNIZED_SURNAMES:
        return last
    # Only fall back to extract_surname if not ambiguous and not a generic/first-name word
    sur = _fam_norm(extract_surname(clean_and_normalize_name(person_name)))
    if sur and sur not in _COMMON_GENERIC_TOKENS and sur not in _FIRSTNAME_SECOND_HALVES:
        if normalize_devanagari(extract_surname(person_name)) not in AMBIGUOUS_MULTI_CASTE_SUFFIXES:
            return sur
    return ""


# Cache (db_id, assembly) -> (timestamp, {part_no: polling_station})
_LOCALITY_PARTS_CACHE: Dict[Tuple[str, str], Tuple[float, Dict[str, str]]] = {}
_LOCALITY_CACHE_TTL = 300.0  # 5 minutes


@lru_cache(maxsize=8192)
def _extract_locality_cached(raw: str, sec_raw: str) -> Tuple[str, Tuple[str, ...]]:
    s = _LOC_PREFIX_RE.sub("", raw)
    # Strip trailing room label ONLY when delimited as an abbreviation (क.न. / क0न0 / कमरा नं.) — never split inside words like 'कन्या'
    s = _LOC_ROOM_RE.sub("", s)
    s = _LOC_DOT_ABBR_RE.sub(" ", s)
    s = _LOC_PUNCT_NUM_RE.sub(" ", s)

    candidates: List[str] = []
    for w in s.split():
        w = w.strip()
        if len(w) < 3:
            continue
        if w.lower() in POLLING_STATION_STOPWORDS or normalize_devanagari(w) in POLLING_STATION_STOPWORDS:
            continue
        candidates.append(w)

    if not candidates and sec_raw:
        sec = _LOC_SECTION_PREFIX_RE.sub("", sec_raw)
        sec = _LOC_PUNCT_NUM_RE.sub(" ", sec)
        for w in sec.split():
            w = w.strip()
            if len(w) >= 3 and w.lower() not in POLLING_STATION_STOPWORDS and normalize_devanagari(w) not in POLLING_STATION_STOPWORDS:
                candidates.append(w)

    return (candidates[-1] if candidates else ""), tuple(candidates)


def extract_locality_info(polling_station: Optional[str], section_no: Optional[str] = None) -> Dict[str, Any]:
    """Extracts the Nagar / Gram / Town locality token from polling_station (and fallback section_no)."""
    raw = str(polling_station or "").strip() or str(section_no or "").strip()
    if not raw:
        return {"primary_town": "", "tokens": []}
    sec_raw = str(section_no or "") if section_no else ""
    primary, toks = _extract_locality_cached(raw, sec_raw)
    return {
        "primary_town": primary,
        "tokens": list(toks),
    }


@lru_cache(maxsize=32768)
def _name_variants(name_str: Optional[str]) -> Tuple[str, str, int, bool]:
    """
    Returns (full_norm_nospace, core_without_true_surname_nospace, token_count, stripped_true_surname).
    Never strips generic multi-caste words ('कुमार', 'लाल', 'सिंह') or compound first-name halves ('कान्त', 'मित्र').
    """
    norm = _fam_norm(name_str)
    if not norm:
        return "", "", 0, False
    tokens = norm.split()
    full_ns = "".join(tokens)

    core_tokens = tokens
    stripped = False
    if len(tokens) >= 2:
        last_tok = tokens[-1]
        if last_tok not in _COMMON_GENERIC_TOKENS and last_tok not in _FIRSTNAME_SECOND_HALVES:
            if last_tok in _RECOGNIZED_SURNAMES or last_tok == _clean_surname_norm(name_str):
                core_tokens = tokens[:-1]
                stripped = True
    core_ns = "".join(core_tokens)
    return full_ns, core_ns, len(tokens), stripped


def _is_ordered_subseq(shorter: str, longer: str) -> bool:
    """True if every character of shorter appears in exact order within longer."""
    if not shorter or not longer or len(shorter) > len(longer):
        return False
    it = iter(longer)
    return all(ch in it for ch in shorter)


@lru_cache(maxsize=65536)
def _strict_names_match(
    name_a: Optional[str],
    name_b: Optional[str],
    allow_surname_drop: bool = True,
    allow_fuzzy_ocr: bool = True,
    allow_one_token_core: bool = False,
) -> Tuple[bool, int]:
    """
    Universal Devanagari kinship name matcher:
    - Handles anusvara/half-nasal ('मणिकांत' == 'मणीकान्त', 'अरविंद' == 'अरविन्द'),
      matras ('सौमित्र' == 'सोमित्र'), spaces ('राम सेवक' == 'रामसेवक').
    - Handles multi-word surname drop ('यादवेन्द्र कान्त' == 'यादवेंद्र कांत वार्ष्णेय') safely.
    - When allow_one_token_core=True (same part/house or shared family surname), matches
      1-word core against 2-word true-surname name ('मणीकान्त' == 'मणिकांत वार्ष्णेय') while
      STRICTLY forbidding 'मोहन' == 'मोहन लाल'.
    - Strictly blocks cross-surname leaks ('मोहित माथुर' != 'मोहित अरोरा') before any fuzzy check.
    """
    fa, ca, ta, sa_dropped = _name_variants(name_a)
    fb, cb, tb, sb_dropped = _name_variants(name_b)
    if not fa or not fb:
        return False, 0

    # Block distinct conflicting true surnames upfront (e.g. माथुर vs अरोरा)
    sa = _clean_surname_norm(name_a)
    sb = _clean_surname_norm(name_b)
    if sa and sb and sa != sb:
        return False, 0

    # 1. Exact / Devanagari-normalized / Space-collapsed match
    if fa == fb:
        return True, 10

    # 2. Multi-word surname drop (both >= 2 tokens, e.g. 'अरविन्द कान्त' == 'अरविंद कांत वार्ष्णेय')
    if allow_surname_drop and ta >= 2 and tb >= 2 and len(ca) >= 4 and len(cb) >= 4:
        if ca == fb or cb == fa or ca == cb:
            return True, 8

    # 3. 1-token vs multi-token core match ONLY when a true recognized surname was stripped
    #    (matches 'मणिकांत वार्ष्णेय' <-> 'मणीकान्त', NEVER 'मोहन लाल' <-> 'मोहन')
    if allow_surname_drop and allow_one_token_core and min(ta, tb) == 1 and max(ta, tb) >= 2:
        if (sa_dropped or sb_dropped) and len(ca) >= 4 and len(cb) >= 4 and ca == cb:
            return True, 7

    # 3b. Consonant-exact phonetic equivalence with trailing matra inflection (e.g. 'हरीशचंद्रा गुप्ता' == 'हरीश चन्द्र गुप्ता')
    if len(ca) >= 5 and len(cb) >= 5 and ca[0] == cb[0] and ((sa and sa == sb) or (ta >= 2 and tb >= 2)):
        pk_ca = get_phonetic_key(clean_and_normalize_name(" ".join(_fam_norm(name_a).split()[:-1]) if sa_dropped else name_a)).replace(" ", "")
        pk_cb = get_phonetic_key(clean_and_normalize_name(" ".join(_fam_norm(name_b).split()[:-1]) if sb_dropped else name_b)).replace(" ", "")
        if pk_ca and pk_ca == pk_cb and SequenceMatcher(None, ca, cb).ratio() >= 0.88:
            return True, 7

    # 4. Tight Devanagari OCR typo check (strict minimum length >= 4, same initial char, never crossing surnames)
    if allow_fuzzy_ocr and len(fa) >= 4 and len(fb) >= 4:
        if fa[0] == fb[0]:
            sim = SequenceMatcher(None, fa, fb).ratio()
            if sim >= 0.88:
                return True, 5
        if allow_surname_drop and len(ca) >= 4 and len(cb) >= 4 and ca[0] == cb[0]:
            both_multi = (ta >= 2 and tb >= 2)
            one_core_ok = allow_one_token_core and (sa_dropped or sb_dropped) and min(ta, tb) == 1
            if (both_multi or one_core_ok) and SequenceMatcher(None, ca, cb).ratio() >= 0.90:
                return True, 4

    return False, 0


def _prep_voter(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Precomputes normalized name, relation, house, serial, caste, and community keys once per voter (O(N))."""
    d = dict(rec)
    fn, cn, tc, sdrop = _name_variants(d.get("name"))
    fr, cr, rc, rdrop = _name_variants(d.get("relation_name"))
    d["_fn"] = fn
    d["_cn"] = cn
    d["_tc"] = tc
    d["_sdrop"] = sdrop
    d["_fr"] = fr
    d["_cr"] = cr
    d["_rc"] = rc
    d["_rdrop"] = rdrop
    d["_nf"] = _fam_norm(d.get("name"))
    d["_nr"] = _fam_norm(d.get("relation_name"))
    d["_fw"] = d["_nf"].split()[0] if d["_nf"] else ""
    d["_rfw"] = d["_nr"].split()[0] if d["_nr"] else ""
    d["_hk"] = normalize_house_key(d.get("house_no"))
    d["_hs"] = _house_stem(d.get("house_no"))
    d["_hg"] = is_generic_house_no(d.get("house_no"))
    d["_sur"] = _clean_surname_norm(d.get("name"))
    d["_rsur"] = _clean_surname_norm(d.get("relation_name"))
    d["_ck"] = str(d.get("caste_key") or "").strip().lower()
    d["_sn"] = parse_serial_no(d.get("serial_no"))
    d["_rt"] = str(d.get("relation_type") or "पिता").strip()
    is_m = d.get("is_muslim")
    d["_is_m"] = bool(is_m) if is_m is not None else identify_voter_community(
        d.get("name", ""), d.get("relation_name", ""), d["_rt"]
    )[0]
    try:
        d["_age"] = int(d["age"]) if d.get("age") else None
    except Exception:
        d["_age"] = None
    return d


def _caste_conflict(v1: Dict[str, Any], v2: Dict[str, Any]) -> bool:
    """True when both voters carry distinct explicit castes (e.g. 'kayastha' vs 'vaishya' vs 'yadav')."""
    ck1 = v1.get("_ck") or ""
    ck2 = v2.get("_ck") or ""
    return bool(ck1 and ck2 and ck1 != ck2)


@lru_cache(maxsize=32768)
def _distinctive_given_core(norm_str: Optional[str]) -> str:
    """Strips trailing generic tokens & surnames so generic 'कुमार'/'सिंह' never inflate fuzzy OCR ratios."""
    if not norm_str:
        return ""
    toks = norm_str.split()
    while len(toks) > 1 and (toks[-1] in _COMMON_GENERIC_TOKENS or toks[-1] in _RECOGNIZED_SURNAMES):
        toks.pop()
    return "".join(toks)


def _same_house_core_flex_match(name_a: Optional[str], name_b: Optional[str]) -> bool:
    """
    Matches same-house variants where one uses bare name or generic suffix ('अरविन्द', 'मुनीश कुमार')
    and the other uses a caste surname or different generic suffix ('अरविन्द कुमार', 'मुनीश श्रीवास्तव').
    """
    na = _fam_norm(name_a)
    nb = _fam_norm(name_b)
    if not na or not nb:
        return False
    sa = _clean_surname_norm(name_a)
    sb = _clean_surname_norm(name_b)
    if sa and sb and sa != sb:
        return False
    ca = _distinctive_given_core(na)
    cb = _distinctive_given_core(nb)
    if len(ca) < 4 or len(cb) < 4:
        return False
    return ca == cb or (ca[0] == cb[0] and SequenceMatcher(None, ca, cb).ratio() >= 0.90)


def _same_house_ocr_match(
    rel_core: str,
    target_core: str,
    rel_type: str,
    s_diff: int,
    age_rel_holder: Optional[int],
    age_target: Optional[int],
    rel_norm: str = "",
    target_norm: str = "",
) -> bool:
    """
    Universal OCR / clipped-syllable repair strictly scoped to residents of the SAME real house:
    - Strips generic tokens ('कुमार', 'लाल', 'सिंह') first so 'अरविन्द कुमार' never matches 'अवनी कुमार'.
    - Adjacent spouse/parent missing syllable (e.g. 'मिकान्त' for 'मणिकांत'): s_diff <= 5, len >= 4, ordered subseq >= 0.70.
    - Parent-child matra/spelling drift (e.g. 'सुमीत्रा' vs 'सोमीत्र'): s_diff <= 20, age_diff >= 14, ratio >= 0.80.
    """
    c_rel = _distinctive_given_core(rel_norm) if rel_norm else rel_core
    c_tgt = _distinctive_given_core(target_norm) if target_norm else target_core
    if not c_rel or not c_tgt or min(len(c_rel), len(c_tgt)) < 4:
        return False
    shorter, longer = (c_rel, c_tgt) if len(c_rel) <= len(c_tgt) else (c_tgt, c_rel)

    if "पति" in rel_type:
        if age_rel_holder and age_target and abs(age_rel_holder - age_target) > 22:
            return False
        if s_diff <= 5:
            if shorter[0] == longer[0] and _is_ordered_subseq(shorter, longer) and (len(shorter) / len(longer)) >= 0.70:
                return True
            if c_rel[0] == c_tgt[0] and SequenceMatcher(None, c_rel, c_tgt).ratio() >= 0.80:
                return True
        return False

    # Parent-child plausibility
    if age_rel_holder and age_target and (age_target - age_rel_holder) < 14:
        return False
    if s_diff <= 20 and c_rel[0] == c_tgt[0] and SequenceMatcher(None, c_rel, c_tgt).ratio() >= 0.80:
        return True
    if s_diff <= 5 and shorter[0] == longer[0] and _is_ordered_subseq(shorter, longer) and (len(shorter) / len(longer)) >= 0.72:
        return True
    return False


_RULE2_GENERIC_TOKENS: Set[str] = set(_COMMON_GENERIC_TOKENS) | {
    _fam_norm(t) for t in (
        "कुमारी", "कुमारि", "वावु", "रानी", "राणी", "पाल",
        "खां", "खान", "अली", "अहमद", "मोहम्मद", "महम्मद",
        "हुसैन", "बेगम", "खातून", "निशा", "निशां", "बानो", "वानो",
    )
}


@lru_cache(maxsize=32768)
def _middle_last_parts(name_str: Optional[str]) -> Optional[Tuple[str, str, str, str, str]]:
    """
    Extracts normalized & raw (mid_norm, last_norm, mid_pk, last_pk, raw_pair_label)
    strictly for 3+ token names (First + Middle + Last). Returns None if fewer than 3 tokens.
    """
    if not name_str:
        return None
    cleaned = clean_and_normalize_name(name_str)
    norm = _fam_norm(name_str)
    if not cleaned or not norm:
        return None
    norm_toks = norm.split()
    raw_toks = cleaned.split()
    if len(norm_toks) < 3 or len(raw_toks) < 3:
        return None

    mid_n, last_n = norm_toks[-2], norm_toks[-1]
    mid_r, last_r = raw_toks[-2], raw_toks[-1]
    if len(mid_n) < 2 or len(last_n) < 2:
        return None

    pk_mid = get_phonetic_key(mid_r) or get_phonetic_key(mid_n)
    pk_last = get_phonetic_key(last_r) or get_phonetic_key(last_n)
    return mid_n, last_n, pk_mid, pk_last, f"{mid_r} {last_r}"


@lru_cache(maxsize=32768)
def _distinctive_mid_last_tokens(name_str: Optional[str]) -> Tuple[Tuple[str, str, str], ...]:
    """
    Extracts non-generic middle and last name tokens (tokens[1:]) for 2+ token names
    so distinctive middle/last components (e.g. 'कान्त', 'वार्ष्णेय', 'गुप्ता') match phonetically.
    """
    if not name_str:
        return ()
    cleaned = clean_and_normalize_name(name_str)
    norm = _fam_norm(name_str)
    if not cleaned or not norm:
        return ()
    norm_toks = norm.split()
    raw_toks = cleaned.split()
    if len(norm_toks) < 2 or len(raw_toks) < 2:
        return ()

    out: List[Tuple[str, str, str]] = []
    for ntok, rtok in zip(norm_toks[1:], raw_toks[1:]):
        if len(ntok) < 3 or ntok in _RULE2_GENERIC_TOKENS:
            continue
        pk = get_phonetic_key(rtok) or get_phonetic_key(ntok)
        out.append((ntok, pk, rtok))
    return tuple(out)


@lru_cache(maxsize=65536)
def _middle_last_phonetic_detail(
    name_a: Optional[str],
    name_b: Optional[str],
    strict_pair_only: bool = False,
) -> Tuple[bool, str, bool]:
    """
    Rule 2 Matcher: Checks whether middle and/or last names match with high phonetic accuracy
    (never matching solely on a common generic word like 'कुमार'/'सिंह' or a single bare caste surname):
      1. 3+ token simultaneous (middle + last) pair phonetic match, OR
      2. (When strict_pair_only=False) matching distinctive non-surname middle/last token (e.g. 'कान्त', 'वर्धन').
    Returns (matched, display_label, is_full_pair_match).
    """
    sa = _clean_surname_norm(name_a)
    sb = _clean_surname_norm(name_b)
    if sa and sb and sa != sb and SequenceMatcher(None, sa, sb).ratio() < 0.85:
        return False, "", False

    pa = _middle_last_parts(name_a)
    pb = _middle_last_parts(name_b)
    if pa and pb:
        ma, la, pk_ma, pk_la, label_a = pa
        mb, lb, pk_mb, pk_lb, _ = pb

        mid_ok = (ma == mb) or (
            bool(pk_ma) and pk_ma == pk_mb and SequenceMatcher(None, ma, mb).ratio() >= 0.82
        )
        last_ok = (la == lb) or (
            bool(pk_la) and pk_la == pk_lb and SequenceMatcher(None, la, lb).ratio() >= 0.82
        )
        # Never treat "generic middle + common caste surname" (e.g. "कुमार गुप्ता") as a middle+last family signature
        is_generic_plus_caste = (ma in _RULE2_GENERIC_TOKENS and la in _RECOGNIZED_SURNAMES)
        if mid_ok and last_ok and not is_generic_plus_caste:
            return True, label_a, True

    if strict_pair_only:
        return False, "", False

    toks_a = _distinctive_mid_last_tokens(name_a)
    toks_b = _distinctive_mid_last_tokens(name_b)
    if toks_a and toks_b:
        for na, pk_a, ra in toks_a:
            # A bare recognized caste surname alone (गुप्ता, शर्मा, यादव...) is caste similarity, not middle+last
            if na in _RECOGNIZED_SURNAMES:
                continue
            for nb, pk_b, _ in toks_b:
                if nb in _RECOGNIZED_SURNAMES:
                    continue
                if na == nb or (pk_a and pk_a == pk_b and SequenceMatcher(None, na, nb).ratio() >= 0.84):
                    return True, ra, False

    return False, "", False


def _middle_last_phonetic_equal(
    name_a: Optional[str],
    name_b: Optional[str],
    strict_pair_only: bool = False,
) -> Tuple[bool, str]:
    ok, lbl, _ = _middle_last_phonetic_detail(name_a, name_b, strict_pair_only=strict_pair_only)
    return ok, lbl


def _has_same_house_middle_last_match(
    v1: Dict[str, Any],
    v2: Dict[str, Any],
    strict_pair_only: bool = False,
    use_exact_house: bool = True,
    house_is_crowded: bool = False,
) -> Tuple[bool, str]:
    """
    Rule 2: Within the SAME real house & community, checks whether ANY (name or relation_name)
    of v1 shares middle+last name (or distinctive non-surname middle token) with ANY (name or relation_name) of v2.
    """
    if v1["_is_m"] != v2["_is_m"]:
        return False, ""
    if _caste_conflict(v1, v2):
        return False, ""

    if use_exact_house:
        same_h = (not v1["_hg"]) and (not v2["_hg"]) and bool(v1["_hk"]) and (v1["_hk"] == v2["_hk"])
    else:
        same_h = (not v1["_hg"]) and (not v2["_hg"]) and bool(v1["_hs"]) and (v1["_hs"] == v2["_hs"])
    if not same_h:
        return False, ""

    s1_sn, s2_sn = v1["_sn"], v2["_sn"]
    s_diff = abs(s1_sn - s2_sn) if (s1_sn is not None and s2_sn is not None) else 9999
    if s_diff > 25:
        return False, ""
    if house_is_crowded and s_diff > 15:
        return False, ""
    effective_strict = strict_pair_only or house_is_crowded

    v1_fields = [("स्वयं", v1.get("name")), (v1["_rt"], v1.get("relation_name"))]
    v2_fields = [("स्वयं", v2.get("name")), (v2["_rt"], v2.get("relation_name"))]
    for tag1, s1 in v1_fields:
        if not s1:
            continue
        for tag2, s2 in v2_fields:
            if not s2:
                continue
            ok, matched_lbl, _ = _middle_last_phonetic_detail(s1, s2, strict_pair_only=effective_strict)
            if ok:
                desc = f"मध्यम व अंतिम नाम ध्वनि समानता ({matched_lbl})"
                if tag1 != "स्वयं" or tag2 != "स्वयं":
                    desc = f"सम्बन्धी ({tag1}/{tag2}) मध्यम व अंतिम नाम समानता ({matched_lbl})"
                return True, desc
    return False, ""


def _tokens_compatible_for_first_word(
    rel_norm: str,
    target_norm: str,
    allow_non_generic_spouse_ocr: bool = False,
) -> bool:
    """
    Allows 1st-word same-house fallback ONLY when one side drops trailing token(s)
    (e.g. 'अरविन्द' vs 'अरविन्द कुमार'), or (in small non-crowded same-house adjacent spouse cards)
    when the trailing token is an OCR artifact/non-generic middle component (e.g. 'ज्ञान वाघ्न' vs 'ज्ञान सम्राट').
    Never merges two distinct generic suffixes like 'देवेन्द्र सिंह' vs 'देवेंद्र कुमार'.
    """
    r_toks = rel_norm.split()
    t_toks = target_norm.split()
    if not r_toks or not t_toks or len(r_toks) > 2 or len(t_toks) > 2:
        return False
    if r_toks[0] != t_toks[0] or len(r_toks[0]) < 4:
        return False
    if r_toks[0] in _COMMON_GENERIC_TOKENS:
        return False
    if len(r_toks) >= 2 and len(t_toks) >= 2:
        if r_toks[1] == t_toks[1]:
            return True
        if allow_non_generic_spouse_ocr and not (
            r_toks[1] in _COMMON_GENERIC_TOKENS and t_toks[1] in _COMMON_GENERIC_TOKENS
        ):
            return True
        return False
    return True


def _kinship_pair(
    v1: Dict[str, Any],
    v2: Dict[str, Any],
    strict_cross_part: bool = False,
    cross_allow_one_core: bool = False,
    house_is_crowded: bool = False,
) -> Tuple[bool, str, int]:
    """Evaluates familial relationship between two prepped voter dicts in O(1)."""
    if v1["_is_m"] != v2["_is_m"]:
        return False, "cross_community", 0

    if strict_cross_part:
        # Across different parts (booths), house numbers are independent; never compare candidate's house_no with anchor's house_no
        same_house = False
        same_stem = False
        diff_real_house = False
    else:
        same_house = (not v1["_hg"]) and (not v2["_hg"]) and bool(v1["_hk"]) and (v1["_hk"] == v2["_hk"])
        same_stem = (not v1["_hg"]) and (not v2["_hg"]) and bool(v1["_hs"]) and (v1["_hs"] == v2["_hs"])
        diff_real_house = (not v1["_hg"]) and (not v2["_hg"]) and bool(v1["_hk"]) and bool(v2["_hk"]) and (v1["_hk"] != v2["_hk"])
    caste_conflict = _caste_conflict(v1, v2)
    s1, s2 = v1["_sn"], v2["_sn"]
    s_diff = abs(s1 - s2) if (s1 is not None and s2 is not None) else 9999

    # Never mix distinct explicit castes across different/unknown houses or crowded houses (unless direct exact-house spouse)
    if caste_conflict and not same_house:
        return False, "caste_conflict", 0

    # Distinct real house numbers (including distinct postfixes like 160क vs 160ण) + separated serials are separate households
    if not strict_cross_part and diff_real_house and ((not same_stem and s_diff > 15) or s_diff > 20):
        return False, "different_house", 0

    # Check conflicting distinct family surnames (e.g. शर्मा vs गुप्ता) for non-spouse links
    sur1 = v1["_sur"] or v1["_rsur"]
    sur2 = v2["_sur"] or v2["_rsur"]
    surname_conflict = bool(sur1 and sur2 and sur1 != sur2)

    near_in_crowded = (not house_is_crowded) or (s_diff <= 15)
    allow_sur_drop = (not strict_cross_part) or same_house or cross_allow_one_core
    allow_ocr = (same_house and not caste_conflict and near_in_crowded) or (not strict_cross_part and not caste_conflict and s_diff <= 15)
    allow_one_core = (same_house and not caste_conflict and near_in_crowded) or (not strict_cross_part and not caste_conflict and not house_is_crowded and s_diff <= 30) or cross_allow_one_core

    # Rule 1: v1 lists v2 as parent / spouse
    if v1["_fr"] and v2["_fn"]:
        ok, bonus = _strict_names_match(
            v1.get("relation_name"),
            v2.get("name"),
            allow_surname_drop=True,
            allow_fuzzy_ocr=allow_ocr,
            allow_one_token_core=allow_one_core,
        )
        if (
            not ok
            and same_house
            and near_in_crowded
            and (not strict_cross_part)
            and (not caste_conflict)
            and _tokens_compatible_for_first_word(
                v1["_nr"],
                v2["_nf"],
                allow_non_generic_spouse_ocr=(
                    "पति" in v1["_rt"]
                    and not house_is_crowded
                    and s_diff <= 10
                    and (not v1["_age"] or not v2["_age"] or abs(v1["_age"] - v2["_age"]) <= 20)
                ),
            )
        ):
            ok, bonus = True, 4
        if not ok and same_house and near_in_crowded and (not strict_cross_part) and (not caste_conflict) and _same_house_ocr_match(
            v1["_cr"] or v1["_fr"], v2["_cn"] or v2["_fn"], v1["_rt"], s_diff, v1["_age"], v2["_age"],
            rel_norm=v1["_nr"], target_norm=v2["_nf"],
        ):
            ok, bonus = True, 4
        if ok:
            rt1 = v1["_rt"]
            if "पति" in rt1:
                if (strict_cross_part or not same_house) and (surname_conflict or caste_conflict):
                    return False, "cross_spouse_surname_conflict", 0
                return True, "पति-पत्नी सम्बन्ध", 90 + min(6, bonus // 2)
            if v1["_age"] and v2["_age"] and (v2["_age"] - v1["_age"]) < 12:
                return False, "age_implausible", 0
            if (surname_conflict or caste_conflict) and (not same_house or house_is_crowded):
                return False, "surname_conflict", 0
            lbl = "माता-संतान सम्बन्ध" if "माता" in rt1 else "पिता-संतान सम्बन्ध"
            return True, lbl, 88 + min(8, bonus // 2)

    # Rule 2: v2 lists v1 as parent / spouse
    if v2["_fr"] and v1["_fn"]:
        ok, bonus = _strict_names_match(
            v2.get("relation_name"),
            v1.get("name"),
            allow_surname_drop=True,
            allow_fuzzy_ocr=allow_ocr,
            allow_one_token_core=allow_one_core,
        )
        if (
            not ok
            and same_house
            and near_in_crowded
            and (not strict_cross_part)
            and (not caste_conflict)
            and _tokens_compatible_for_first_word(
                v2["_nr"],
                v1["_nf"],
                allow_non_generic_spouse_ocr=(
                    "पति" in v2["_rt"]
                    and not house_is_crowded
                    and s_diff <= 10
                    and (not v1["_age"] or not v2["_age"] or abs(v1["_age"] - v2["_age"]) <= 20)
                ),
            )
        ):
            ok, bonus = True, 4
        if not ok and same_house and near_in_crowded and (not strict_cross_part) and (not caste_conflict) and _same_house_ocr_match(
            v2["_cr"] or v2["_fr"], v1["_cn"] or v1["_fn"], v2["_rt"], s_diff, v2["_age"], v1["_age"],
            rel_norm=v2["_nr"], target_norm=v1["_nf"],
        ):
            ok, bonus = True, 4
        if ok:
            rt2 = v2["_rt"]
            if "पति" in rt2:
                if (strict_cross_part or not same_house) and (surname_conflict or caste_conflict):
                    return False, "cross_spouse_surname_conflict", 0
                return True, "पति-पत्नी सम्बन्ध", 90 + min(6, bonus // 2)
            if v1["_age"] and v2["_age"] and (v1["_age"] - v2["_age"]) < 12:
                return False, "age_implausible", 0
            if (surname_conflict or caste_conflict) and (not same_house or house_is_crowded):
                return False, "surname_conflict", 0
            lbl = "माता-संतान सम्बन्ध" if "माता" in rt2 else "पिता-संतान सम्बन्ध"
            return True, lbl, 88 + min(8, bonus // 2)

    # Rule 3 & 4: Shared Relation Name (Mother-Child via Husband/Father OR Siblings via identical Father/Mother)
    if v1["_fr"] and v2["_fr"] and not caste_conflict:
        if (strict_cross_part or house_is_crowded) and min(v1["_rc"], v2["_rc"]) < 2 and (not same_house or house_is_crowded) and not cross_allow_one_core:
            return False, "cross_part_single_token_rel", 0
        ok, bonus = _strict_names_match(
            v1.get("relation_name"),
            v2.get("relation_name"),
            allow_surname_drop=True,
            allow_fuzzy_ocr=allow_ocr,
            allow_one_token_core=allow_one_core,
        )
        if ok:
            rt1, rt2 = v1["_rt"], v2["_rt"]
            if ("पति" in rt1 and "पिता" in rt2) or ("पिता" in rt1 and "पति" in rt2):
                mom = v1 if "पति" in rt1 else v2
                child = v2 if "पति" in rt1 else v1
                if mom["_age"] and child["_age"] and (mom["_age"] - child["_age"]) < 12:
                    return False, "mother_child_age_implausible", 0
                if surname_conflict and (not same_house or house_is_crowded):
                    return False, "surname_conflict", 0
                if strict_cross_part and not same_house and min(v1["_rc"], v2["_rc"]) < 2:
                    return False, "weak_cross_mother_child", 0
                if (not strict_cross_part) and (not same_house or house_is_crowded) and s_diff > (15 if house_is_crowded else 25):
                    rel_toks1 = v1["_nr"].split()
                    rel_has_sur = bool(v1["_rsur"] and v2["_rsur"] and v1["_rsur"] == v2["_rsur"])
                    if house_is_crowded or min(v1["_rc"], v2["_rc"]) < 2 or ((not rel_has_sur) and rel_toks1 and rel_toks1[-1] in _COMMON_GENERIC_TOKENS):
                        return False, "far_serial_generic_rel", 0
                return True, "माता-संतान (साझा पति/पिता)", 86 + min(8, bonus // 2)
            if "पिता" in rt1 and "पिता" in rt2:
                if surname_conflict and (not same_house or house_is_crowded):
                    return False, "surname_conflict", 0
                if (not strict_cross_part) and (not same_house or house_is_crowded) and s_diff > (15 if house_is_crowded else 25):
                    return False, "far_serial_sibling", 0
                return True, "सहोदर / एक ही पिता की संतान", 82 + min(8, bonus // 2)
            if "माता" in rt1 and "माता" in rt2:
                if (not strict_cross_part) and (not same_house or house_is_crowded) and s_diff > (15 if house_is_crowded else 20):
                    return False, "far_serial_sibling", 0
                return True, "सहोदर (समान माता)", 80 + min(6, bonus // 2)

    return False, "", 0


def _infer_role_badge(anchor: Dict[str, Any], member: Dict[str, Any], match_reason: str) -> str:
    if member["id"] == anchor["id"]:
        return "चयनित मतदाता"

    a_rt = anchor["_rt"]
    m_rt = member["_rt"]
    m_gen = str(member.get("gender") or "")
    same_h = (
        (not anchor["_hg"])
        and (not member["_hg"])
        and (str(anchor.get("part_no") or "").strip() == str(member.get("part_no") or "").strip())
        and bool(anchor["_hk"])
        and (anchor["_hk"] == member["_hk"])
    )

    if _strict_names_match(anchor.get("relation_name"), member.get("name"), True, True, allow_one_token_core=same_h)[0]:
        if "पति" in a_rt:
            return "पति"
        if "माता" in a_rt:
            return "माता"
        return "पिता"

    if _strict_names_match(member.get("relation_name"), anchor.get("name"), True, True, allow_one_token_core=True)[0] or (
        same_h and "पति-पत्नी" in match_reason and anchor.get("id") == anchor["id"]
        and _same_house_ocr_match(member["_cr"] or member["_fr"], anchor["_cn"] or anchor["_fn"], m_rt, 1, member["_age"], anchor["_age"])
    ):
        if "पति" in m_rt:
            return "पत्नी"
        return "पुत्री" if "महिला" in m_gen else "पुत्र"

    if _strict_names_match(anchor.get("relation_name"), member.get("relation_name"), True, True, allow_one_token_core=same_h)[0]:
        if "पति" in a_rt and "पिता" in m_rt:
            return "पुत्री" if "महिला" in m_gen else "पुत्र"
        if "पिता" in a_rt and "पति" in m_rt:
            return "माता"
        if "पिता" in a_rt and "पिता" in m_rt:
            return "बहन" if "महिला" in m_gen else "भाई"

    if "पुत्रवधू" in match_reason:
        return "पुत्रवधू"
    if "मकान" in match_reason or "संयुक्त परिवार" in match_reason:
        return "परिजन (समान मकान)"
    return "पारिवारिक सदस्य"


def _is_blocked_by_privacy(rec: Dict[str, Any], restrictions: Dict[str, Any]) -> bool:
    if not restrictions or not restrictions.get("enabled"):
        return False
    if restrictions.get("block_muslim") and rec.get("is_muslim") == 1:
        return True
    if rec.get("caste_key") in set(restrictions.get("blocked_caste_keys", [])):
        return True
    blocked_surnames = set(restrictions.get("blocked_surnames", []))
    if rec.get("voter_surname") in blocked_surnames or rec.get("rel_surname") in blocked_surnames:
        return True
    return False


def _sanitize_voter(rec: Dict[str, Any], redact_caste: bool) -> Dict[str, Any]:
    out = {k: v for k, v in rec.items() if not k.startswith("_")}
    out["is_deleted"] = bool(out.get("is_deleted", 0))
    if redact_caste:
        for k in ("caste_key", "caste_source", "caste_reason", "is_muslim", "muslim_reason", "voter_surname", "rel_surname", "name_phonetic", "rel_phonetic"):
            out.pop(k, None)
    return out


class LocalFamilyAI:
    """Universal O(N) Local AI Family Finder across Same-Part + Same Nagar/Gram Cross-Parts."""

    @classmethod
    def _get_assembly_parts_map(cls, conn, db_id: Optional[str], assembly: str) -> Dict[str, str]:
        cache_key = (db_id or "default", assembly)
        now = time.time()
        cached = _LOCALITY_PARTS_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _LOCALITY_CACHE_TTL:
            return cached[1]

        cur = conn.cursor()
        if assembly:
            cur.execute("SELECT DISTINCT part_no, polling_station FROM voters WHERE assembly = ?;", (assembly,))
        else:
            cur.execute("SELECT DISTINCT part_no, polling_station FROM voters;")
        parts_map: Dict[str, str] = {}
        for row in cur.fetchall():
            pno = str(row["part_no"] or "").strip()
            pst = str(row["polling_station"] or "").strip()
            if pno and (pno not in parts_map or len(pst) > len(parts_map[pno])):
                parts_map[pno] = pst
        _LOCALITY_PARTS_CACHE[cache_key] = (now, parts_map)
        return parts_map

    @classmethod
    def _expand_same_part_bfs(
        cls,
        queue: deque,
        visited: Dict[int, Dict[str, Any]],
        same_part_candidates: List[Dict[str, Any]],
        anchor_rec: Dict[str, Any],
        by_house: Dict[str, List[Dict[str, Any]]],
        by_first_word: Dict[str, List[Dict[str, Any]]],
        by_rel_first_word: Dict[str, List[Dict[str, Any]]],
        max_same_part: int,
        excluded_ids: Optional[Set[int]] = None,
        learned_neg_sigs: Optional[Set[Tuple[str, str, str]]] = None,
        crowded_houses: Optional[Set[str]] = None,
        learned_pos: Optional[Dict[str, Any]] = None,
    ):
        excl = excluded_ids or set()
        neg_sigs = learned_neg_sigs or set()
        crowded_set = crowded_houses or set()
        pos_ctx = learned_pos or {}
        house_links: Set[Tuple[str, str, str, str]] = pos_ctx.get("house_links") or set()
        name_aliases: Set[Tuple[str, str, str]] = pos_ctx.get("name_aliases") or set()
        surname_bridges: Set[Tuple[str, str, str]] = pos_ctx.get("surname_bridges") or set()
        guardian_house_bridges: Set[Tuple[str, str, str, str, str]] = pos_ctx.get("guardian_house_bridges") or set()
        rare_guardian_links: Set[Tuple[str, str, str]] = pos_ctx.get("rare_guardian_links") or set()
        rejected_rare_guardians: Set[Tuple[str, str, str]] = pos_ctx.get("rejected_rare_guardians") or set()
        part_str = str(anchor_rec.get("part_no") or "").strip()

        # Precompute empirically rare distinctive guardians inside this booth (पिता/माता only, <=3 houses, <=6 voters)
        # Includes (1) honorific-preserved rare names like 'श्री गोपाल' and (2) non-generic multi-word names like 'संजीव वार्ष्णेय'
        rare_raw_buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
        rare_norm_buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
        for c in same_part_candidates:
            if "पिता" not in c["_rt"] and "माता" not in c["_rt"]:
                continue
            comm = "m" if c["_is_m"] else "g"
            rr = _raw_rel_norm(c.get("relation_name"))
            if rr and _has_honorific_prefix(c.get("relation_name")) and len(rr.split()) >= 2:
                rare_raw_buckets[(comm, rr)].append(c)
            rn = c["_nr"]
            rtoks = rn.split()
            if len(rtoks) >= 2 and (_fam_norm(rtoks[-1]) not in _COMMON_GENERIC_TOKENS):
                rare_norm_buckets[(comm, rn)].append(c)

        eligible_rare_raw: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for rk, lst in rare_raw_buckets.items():
            if rk in {(cm, g) for (pt, cm, g) in rejected_rare_guardians if pt == part_str}:
                continue
            houses_r = {x["_hk"] for x in lst if (not x["_hg"]) and x["_hk"]}
            if 2 <= len(houses_r) <= 3 and len(lst) <= 6:
                eligible_rare_raw[rk] = lst

        eligible_rare_norm: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for rk, lst in rare_norm_buckets.items():
            if rk in {(cm, g) for (pt, cm, g) in rejected_rare_guardians if pt == part_str}:
                continue
            houses_r = {x["_hk"] for x in lst if (not x["_hg"]) and x["_hk"]}
            if 2 <= len(houses_r) <= 3 and len(lst) <= 6:
                eligible_rare_norm[rk] = lst

        while queue and len(visited) < max_same_part:
            curr, hop = queue.popleft()
            if hop >= 4:
                continue

            curr_via_mid_last = bool(visited[curr["id"]].get("via_mid_last"))
            shortlist_ids: Set[int] = set()
            local_cands: List[Dict[str, Any]] = []

            def _add_cand(obj: Dict[str, Any]):
                oid = obj["id"]
                if oid not in visited and oid not in excl and oid not in shortlist_ids:
                    shortlist_ids.add(oid)
                    local_cands.append(obj)

            if not curr["_hg"] and curr["_hk"] and len(by_house[curr["_hk"]]) <= 80:
                for obj in by_house[curr["_hk"]]:
                    _add_cand(obj)
            if not curr["_hg"] and curr["_hk"]:
                curr_comm = "m" if curr["_is_m"] else "g"
                for hl_part, hl_comm, hl_a, hl_b in house_links:
                    if hl_part == part_str and hl_comm == curr_comm:
                        other_hk = hl_b if curr["_hk"] == hl_a else (hl_a if curr["_hk"] == hl_b else "")
                        if other_hk and len(by_house.get(other_hk, [])) <= 80:
                            for obj in by_house.get(other_hk, []):
                                _add_cand(obj)

            if curr["_fw"]:
                for obj in by_rel_first_word.get(curr["_fw"], []):
                    _add_cand(obj)
            if curr["_rfw"]:
                for obj in by_first_word.get(curr["_rfw"], []):
                    _add_cand(obj)
                for obj in by_rel_first_word.get(curr["_rfw"], []):
                    _add_cand(obj)

            curr_sn = curr["_sn"]
            if curr_sn is not None:
                for obj in same_part_candidates:
                    osn = obj["_sn"]
                    if osn is not None and abs(osn - curr_sn) <= 30:
                        _add_cand(obj)

            # Pull same-part candidates matching rare distinctive guardians or AI-learned guardian/house bridges
            if "पिता" in curr["_rt"] or "माता" in curr["_rt"]:
                c_comm = "m" if curr["_is_m"] else "g"
                c_rr = _raw_rel_norm(curr.get("relation_name"))
                c_rn = curr["_nr"]
                for obj in eligible_rare_raw.get((c_comm, c_rr), []):
                    _add_cand(obj)
                for obj in eligible_rare_norm.get((c_comm, c_rn), []):
                    _add_cand(obj)
                if guardian_house_bridges or rare_guardian_links:
                    for obj in same_part_candidates:
                        if obj["_is_m"] != curr["_is_m"]:
                            continue
                        if "पिता" not in obj["_rt"] and "माता" not in obj["_rt"]:
                            continue
                        o_rr = _raw_rel_norm(obj.get("relation_name"))
                        if c_rr and o_rr == c_rr and (part_str, c_comm, c_rr) in rare_guardian_links:
                            _add_cand(obj)
                        elif c_rr and o_rr == c_rr and (not curr["_hg"]) and (not obj["_hg"]) and curr["_hk"] and obj["_hk"]:
                            hk_lo, hk_hi = sorted((curr["_hk"], obj["_hk"]))
                            if (part_str, c_comm, c_rr, hk_lo, hk_hi) in guardian_house_bridges:
                                _add_cand(obj)

            known_real_houses = {
                v["voter"]["_hk"] for v in visited.values()
                if (not v["voter"]["_hg"]) and v["voter"]["_hk"] and v["hop"] <= 1
            }
            established_castes = {
                v["voter"]["_ck"] for v in visited.values()
                if v["voter"].get("_ck") and not v.get("via_mid_last")
            }

            for cand in local_cands:
                cid = cand["id"]
                if cid in visited or len(visited) >= max_same_part:
                    continue

                curr_core = curr["_cn"] or curr["_fn"]
                cand_core = cand["_cn"] or cand["_fn"]
                cand_rel_core = cand["_cr"] or cand["_fr"]
                curr_rel_core = curr["_cr"] or curr["_fr"]
                if (curr_core, cand_core, cand_rel_core) in neg_sigs or (cand_core, curr_core, curr_rel_core) in neg_sigs:
                    continue

                same_h = (not curr["_hg"]) and (not cand["_hg"]) and bool(curr["_hk"]) and (curr["_hk"] == cand["_hk"])
                curr_comm = "m" if curr["_is_m"] else "g"
                linked_h = False
                if (not same_h) and (not curr["_hg"]) and (not cand["_hg"]) and curr["_hk"] and cand["_hk"] and (curr["_is_m"] == cand["_is_m"]):
                    hk_lo, hk_hi = sorted((curr["_hk"], cand["_hk"]))
                    linked_h = (part_str, curr_comm, hk_lo, hk_hi) in house_links
                effective_same_h = same_h or linked_h
                pair_crowded = (curr["_hk"] in crowded_set) or (cand["_hk"] in crowded_set)
                related, reason, conf = _kinship_pair(
                    curr, cand, strict_cross_part=False, house_is_crowded=pair_crowded
                )
                is_mid_last_match = False

                # Adaptive Local AI check: apply trained house-links, guardian bridges, name-aliases, and surname bridges safely
                s_diff_pre = abs(curr_sn - cand["_sn"]) if (curr_sn is not None and cand["_sn"] is not None) else 9999
                rare_guardian_matched = False
                if not related and curr["_is_m"] == cand["_is_m"] and not _caste_conflict(curr, cand):
                    curr_sur_k = curr["_sur"] or curr["_rsur"]
                    cand_sur_k = cand["_sur"] or cand["_rsur"]
                    sur_ok = not (curr_sur_k and cand_sur_k and curr_sur_k != cand_sur_k)
                    age_ok_sib = (not curr["_age"] or not cand["_age"] or abs(curr["_age"] - cand["_age"]) <= 30)
                    both_child_rel = ("पिता" in curr["_rt"] and "पिता" in cand["_rt"]) or ("माता" in curr["_rt"] and "माता" in cand["_rt"])

                    if both_child_rel and sur_ok and age_ok_sib:
                        c_rr = _raw_rel_norm(curr.get("relation_name"))
                        o_rr = _raw_rel_norm(cand.get("relation_name"))
                        if c_rr and o_rr == c_rr and (
                            (curr_comm, c_rr) in eligible_rare_raw
                            or (part_str, curr_comm, c_rr) in rare_guardian_links
                        ) and (part_str, curr_comm, c_rr) not in rejected_rare_guardians:
                            related = True
                            rare_guardian_matched = True
                            reason = f"✨ विशेष दुर्लभ अभिभावक मिलान ({curr.get('relation_name')}) • मकान {cand.get('house_no')}"
                            conf = 90
                        elif curr["_nr"] and cand["_nr"] == curr["_nr"] and (
                            (curr_comm, curr["_nr"]) in eligible_rare_norm
                        ) and (part_str, curr_comm, curr["_nr"]) not in rejected_rare_guardians:
                            related = True
                            rare_guardian_matched = True
                            reason = f"✨ विशेष दुर्लभ अभिभावक मिलान ({curr.get('relation_name')}) • मकान {cand.get('house_no')}"
                            conf = 89
                        elif c_rr and o_rr == c_rr and (not curr["_hg"]) and (not cand["_hg"]) and curr["_hk"] and cand["_hk"]:
                            hk_lo, hk_hi = sorted((curr["_hk"], cand["_hk"]))
                            if (part_str, curr_comm, c_rr, hk_lo, hk_hi) in guardian_house_bridges:
                                related = True
                                rare_guardian_matched = True
                                reason = f"🤖 AI प्रशिक्षित अभिभावक-मकान सेतु ({curr.get('relation_name')} • {curr.get('house_no')}↔{cand.get('house_no')})"
                                conf = 93

                    if not related and linked_h and reason in ("different_house", "caste_conflict", ""):
                        # Re-evaluate ignoring house mismatch if AI learned these two sub-houses belong together
                        temp_cand = dict(cand, _hk=curr["_hk"], _hs=curr["_hs"])
                        related, reason, conf = _kinship_pair(
                            curr, temp_cand, strict_cross_part=False, house_is_crowded=pair_crowded
                        )
                        if related:
                            reason = f"🤖 AI मकान-संबंध ({curr.get('house_no')}↔{cand.get('house_no')}) • {reason}"
                            conf = min(94, conf)
                    if not related and reason == "surname_conflict" and (effective_same_h or s_diff_pre <= 20):
                        sur_a = curr["_sur"] or curr["_rsur"]
                        sur_b = cand["_sur"] or cand["_rsur"]
                        if sur_a and sur_b:
                            sa_lo, sa_hi = sorted((sur_a, sur_b))
                            if (curr_comm, sa_lo, sa_hi) in surname_bridges:
                                related = True
                                reason = f"🤖 AI उपनाम-संबंध ({sur_a}↔{sur_b})"
                                conf = 85
                    if not related and name_aliases and (effective_same_h or s_diff_pre <= 20):
                        alias_pairs = [
                            (curr["_nr"], cand["_nr"], "साझा अभिभावक मिलान"),
                            (curr["_nr"], cand["_nf"], "प्रत्यक्ष अभिभावक मिलान"),
                            (curr["_nf"], cand["_nr"], "प्रत्यक्ष संतान मिलान"),
                        ]
                        for str_a, str_b, desc_txt in alias_pairs:
                            if str_a and str_b and str_a != str_b:
                                al_lo, al_hi = sorted((str_a, str_b))
                                if (curr_comm, al_lo, al_hi) in name_aliases:
                                    related = True
                                    reason = f"🤖 AI प्रशिक्षित वर्तनी मिलान ({desc_txt})"
                                    conf = 86
                                    break

                # Rule 2: Even if no explicit relation exists inside the exact same house,
                # match when middle + last name of voter or their relative (father/husband) match with max phonetic accuracy.
                # Strictly forbid Rule-2-to-Rule-2 chaining across members.
                if not related and same_h and not curr_via_mid_last:
                    ml_ok, ml_desc = _has_same_house_middle_last_match(
                        curr, cand, use_exact_house=True, house_is_crowded=(curr["_hk"] in crowded_set)
                    )
                    if ml_ok:
                        related = True
                        reason = ml_desc
                        conf = 84
                        is_mid_last_match = True

                if not related:
                    continue

                # Global family caste isolation: prevent intermediate unlabelled links or Rule 2
                # from bridging conflicting explicit castes (allow only hop-0 direct exact-house spouse)
                if established_castes and cand["_ck"] and cand["_ck"] not in established_castes:
                    is_direct_exact_spouse = (hop == 0 and same_h and ("पति-पत्नी" in reason) and not is_mid_last_match)
                    if not is_direct_exact_spouse:
                        continue

                s_diff = s_diff_pre

                # Prevent multi-hop jumping across distinct exact real house numbers (unless AI linked or rare-guardian verified)
                if (not cand["_hg"]) and cand["_hk"] and not linked_h and not rare_guardian_matched:
                    if (not anchor_rec["_hg"]) and anchor_rec["_hk"] and cand["_hk"] != anchor_rec["_hk"] and s_diff > 15:
                        continue
                    if hop >= 1 and known_real_houses and cand["_hk"] not in known_real_houses and s_diff > 15:
                        continue

                # Prevent anchor with missing house_no from jumping across unrelated houses on weak surname-drop matches
                exact_direct = (
                    _strict_names_match(curr.get("relation_name"), cand.get("name"), False, False)[0]
                    or _strict_names_match(cand.get("relation_name"), curr.get("name"), False, False)[0]
                )
                if anchor_rec["_hg"] and (not cand["_hg"]) and s_diff > 30 and not exact_direct and not rare_guardian_matched:
                    if anchor_rec["_sur"] and not (cand["_sur"] == anchor_rec["_sur"] or cand["_rsur"] == anchor_rec["_sur"]):
                        continue

                if (not curr["_hg"]) and (not cand["_hg"]) and not same_h and s_diff > 15 and not rare_guardian_matched:
                    if min(curr["_tc"], cand["_tc"]) == 1 and curr["_fn"] != cand["_fr"]:
                        continue

                if same_h:
                    conf = min(100, conf + 4) if not is_mid_last_match else conf
                    reason = f"{reason} • समान मकान नं० {cand.get('house_no')}"
                elif s_diff <= 10:
                    conf = min(99, conf + 2)

                if is_mid_last_match:
                    role = "परिजन (मध्यम व अंतिम नाम)"
                elif hop >= 1 and visited[curr["id"]]["role_badge"] == "पुत्र" and "पति-पत्नी" in reason:
                    role = "पुत्रवधू"
                    reason = f"पुत्र ({curr.get('name')}) की पत्नी • {reason}"
                elif hop >= 1 and visited[curr["id"]]["role_badge"] == "पुत्र" and "पिता-संतान" in reason:
                    role = "पौत्री" if "महिला" in str(cand.get("gender") or "") else "पौत्र"
                    reason = f"पुत्र ({curr.get('name')}) की संतान • {reason}"
                else:
                    role = _infer_role_badge(anchor_rec, cand, reason)

                visited[cid] = {
                    "voter": cand,
                    "hop": hop + 1,
                    "confidence": conf,
                    "match_reason": reason,
                    "role_badge": role,
                    "via_mid_last": is_mid_last_match,
                }
                if cand["_ck"] and not is_mid_last_match:
                    established_castes.add(cand["_ck"])
                if hop + 1 < 4 and len(visited) < max_same_part:
                    queue.append((cand, hop + 1))

    @classmethod
    def _contiguous_house_cluster(
        cls,
        house_list: List[Dict[str, Any]],
        anchor_rec: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """Extracts the contiguous serial block around anchor within a house (breaks at serial gaps > 6)."""
        ordered = sorted(house_list, key=lambda x: x["_sn"] if x["_sn"] is not None else 999999)
        idx = next((i for i, x in enumerate(ordered) if x["id"] == anchor_rec["id"]), -1)
        if idx < 0:
            return []

        lo, hi = idx, idx
        while lo > 0:
            s_prev = ordered[lo - 1]["_sn"]
            s_curr = ordered[lo]["_sn"]
            if s_prev is not None and s_curr is not None and (s_curr - s_prev) <= 6:
                lo -= 1
            else:
                break
        while hi < len(ordered) - 1:
            s_curr = ordered[hi]["_sn"]
            s_next = ordered[hi + 1]["_sn"]
            if s_curr is not None and s_next is not None and (s_next - s_curr) <= 6:
                hi += 1
            else:
                break
        return ordered[lo:hi + 1]

    @classmethod
    def _passes_cross_part_house_eligibility(
        cls,
        cand: Dict[str, Any],
        house_voters: List[Dict[str, Any]],
        family_pool: Optional[List[Dict[str, Any]]] = None,
        unique_parent_ids: Optional[Set[int]] = None,
    ) -> bool:
        """
        Rule 3 (Cross-Part Eligibility):
        A candidate from another part P living in house H (postfix-insensitive stem _hs) is eligible ONLY IF:
          Case A: They have NO kinship relationship with anyone else in (P, H), OR
          Direct-Parent Exception: The connected group in (P, H) consists ONLY of the anchor family's direct
                                   parent(s) / parent-couple, OR cand is an unambiguous unique direct parent
                                   (or their spouse/child in P, H) verified across the entire Nagar/Gram, OR
          Case B: If they have relationship(s) in (P, H), ALL connected relatives share the EXACT SAME
                  father/husband/mother/guardian AND that relative has NO relationship with anyone else in (P, H).
        """
        if cand["_hg"] or not cand["_hs"] or not house_voters:
            return True

        by_id = {v["id"]: v for v in house_voters}
        if cand["id"] not in by_id:
            by_id[cand["id"]] = cand
        group = list(by_id.values())
        if len(group) <= 1:
            return True

        # Build connected component of cand inside (P, _hs) using explicit kinship + strict Rule 2 mid/last pair match
        cc_ids: Set[int] = {cand["id"]}
        bfs_q = deque([cand])
        while bfs_q:
            cur = bfs_q.popleft()
            for other in group:
                oid = other["id"]
                if oid in cc_ids or other["_is_m"] != cur["_is_m"]:
                    continue
                is_kin = _kinship_pair(cur, other, strict_cross_part=False)[0]
                if not is_kin:
                    is_kin = _has_same_house_middle_last_match(
                        cur, other, strict_pair_only=True, use_exact_house=False
                    )[0]
                if is_kin:
                    cc_ids.add(oid)
                    bfs_q.append(other)

        # Case A: Candidate has NO relationship with anyone in that house
        if len(cc_ids) <= 1:
            return True

        # Direct-Parent / Parent-Couple Exception: allow father + mother in (P, H) whose children are in the anchor family,
        # OR allow unambiguous unique direct parent (verified town-wide) + their spouse/children in (P, H).
        if family_pool:
            parent_ids: Set[int] = set()
            for mid in cc_ids:
                m = by_id[mid]
                if any(
                    fm.get("relation_name")
                    and any(k in fm["_rt"] for k in ("पिता", "माता", "अन्य"))
                    and _strict_names_match(fm.get("relation_name"), m.get("name"), True, True, True)[0]
                    and (not fm["_age"] or not m["_age"] or (m["_age"] - fm["_age"]) >= 12)
                    for fm in family_pool
                ):
                    parent_ids.add(mid)
            if parent_ids:
                parent_couple_ids: Set[int] = set(parent_ids)
                for mid in cc_ids:
                    m = by_id[mid]
                    if "पति" in m["_rt"] and m.get("relation_name"):
                        if any(
                            _strict_names_match(m.get("relation_name"), by_id[pid].get("name"), True, True, True)[0]
                            for pid in parent_ids
                        ):
                            parent_couple_ids.add(mid)
                if cand["id"] in parent_couple_ids and cc_ids.issubset(parent_couple_ids):
                    return True

                up_in_cc = (unique_parent_ids & cc_ids) if unique_parent_ids else set()
                if up_in_cc:
                    if cand["id"] in up_in_cc:
                        return True
                    if "पति" in cand["_rt"] and cand.get("relation_name") and any(
                        _strict_names_match(cand.get("relation_name"), by_id[pid].get("name"), True, True, True)[0]
                        for pid in up_in_cc
                    ):
                        return True
                    if any(k in cand["_rt"] for k in ("पिता", "माता")) and cand.get("relation_name") and any(
                        _strict_names_match(cand.get("relation_name"), by_id[pid].get("name"), True, True, True)[0]
                        and (not cand["_age"] or not by_id[pid]["_age"] or (by_id[pid]["_age"] - cand["_age"]) >= 12)
                        for pid in up_in_cc
                    ):
                        return True

        # Case B: Related group must ALL share the exact same relative (पिता/पति/माता/अन्य),
        # and that relative must have NO other relation in that house.
        ref_rt = cand["_rt"]
        ref_rel = cand.get("relation_name")
        if not ref_rel or not any(k in ref_rt for k in ("पिता", "पति", "माता", "अन्य")):
            return False

        for mid in cc_ids:
            m = by_id[mid]
            m_rt = m["_rt"]
            m_rel = m.get("relation_name")
            if not m_rel or not any(k in m_rt for k in ("पिता", "पति", "माता", "अन्य")):
                return False
            if not _strict_names_match(ref_rel, m_rel, True, True, allow_one_token_core=True)[0]:
                return False
            # The shared relative must not be one of the house members
            if _strict_names_match(ref_rel, m.get("name"), True, True, allow_one_token_core=True)[0]:
                return False

        # Verify no voter outside cc_ids in that house matches ref_rel (as voter or relative)
        for other in group:
            if other["id"] in cc_ids:
                continue
            if _strict_names_match(ref_rel, other.get("name"), True, True, allow_one_token_core=True)[0]:
                return False
            if other.get("relation_name") and _strict_names_match(ref_rel, other.get("relation_name"), True, True, allow_one_token_core=True)[0]:
                return False

        return True

    @classmethod
    def _build_family_tree(
        cls,
        same_part_entries: List[Dict[str, Any]],
        cross_part_entries: List[Dict[str, Any]],
        anchor_id: int,
        redact_caste: bool = False,
    ) -> Dict[str, Any]:
        """
        Builds a clean generational Pedigree Tree + Table representation for Admin inspection
        without exposing caste or community fields when redacted.
        """
        combined = []
        seen_ids: Set[int] = set()
        for scope, entries in (("same_part", same_part_entries), ("cross_part", cross_part_entries)):
            for e in entries:
                v = e["voter"]
                vid = v["id"]
                if vid in seen_ids:
                    continue
                seen_ids.add(vid)
                combined.append((scope, e, v))

        if not combined:
            return {"virtual_ancestors": [], "tree_units": [], "table_rows": [], "max_generation": 0}

        voters_list = [v for _, _, v in combined]
        entry_by_id = {v["id"]: (scope, e, v) for scope, e, v in combined}

        # 1. Pair spouses cleanly (wife whose 'पति' matches husband in family)
        spouse_of: Dict[int, int] = {}
        wife_candidates = [v for v in voters_list if "पति" in v["_rt"] and v.get("relation_name")]
        for w in wife_candidates:
            if w["id"] in spouse_of:
                continue
            best_h = None
            best_score = -1
            for h in voters_list:
                if h["id"] == w["id"] or h["id"] in spouse_of:
                    continue
                if "महिला" in str(h.get("gender") or "") and "पति" in h["_rt"]:
                    continue
                if _caste_conflict(w, h) and not (w["_hk"] and h["_hk"] and w["_hk"] == h["_hk"] and str(w.get("part_no") or "") == str(h.get("part_no") or "")):
                    continue
                same_part_house = (
                    (not w["_hg"]) and (not h["_hg"]) and bool(w["_hk"]) and (w["_hk"] == h["_hk"])
                    and str(w.get("part_no") or "") == str(h.get("part_no") or "")
                )
                s_diff_sp = abs((w["_sn"] or 0) - (h["_sn"] or 0)) if (w["_sn"] is not None and h["_sn"] is not None) else 999
                ok, bonus = _strict_names_match(w.get("relation_name"), h.get("name"), True, True, allow_one_token_core=True)
                if not ok and same_part_house:
                    if _same_house_core_flex_match(w.get("relation_name"), h.get("name")):
                        ok, bonus = True, 5
                    elif _same_house_ocr_match(
                        w["_cr"] or w["_fr"], h["_cn"] or h["_fn"], w["_rt"], s_diff_sp, w["_age"], h["_age"],
                        rel_norm=w["_nr"], target_norm=h["_nf"],
                    ):
                        ok, bonus = True, 4
                    elif _tokens_compatible_for_first_word(
                        w["_nr"],
                        h["_nf"],
                        allow_non_generic_spouse_ocr=(
                            s_diff_sp <= 10 and (not w["_age"] or not h["_age"] or abs(w["_age"] - h["_age"]) <= 20)
                        ),
                    ):
                        ok, bonus = True, 3
                if not ok:
                    continue
                sc = bonus
                if str(w.get("part_no") or "") == str(h.get("part_no") or ""):
                    sc += 5
                if same_part_house:
                    sc += 3
                if w["_age"] and h["_age"]:
                    diff = abs(w["_age"] - h["_age"])
                    if diff > 25:
                        continue
                    sc += max(0, 5 - diff // 4)
                if sc > best_score:
                    best_score = sc
                    best_h = h
            if best_h:
                spouse_of[w["id"]] = best_h["id"]
                spouse_of[best_h["id"]] = w["id"]

        # Canonical primary representative for each couple unit (prefer husband / non-'पति' partner)
        unit_primary_of: Dict[int, int] = {}
        for _, _, v in combined:
            vid = v["id"]
            sid = spouse_of.get(vid)
            if not sid:
                unit_primary_of[vid] = vid
            else:
                sv = entry_by_id[sid][2]
                if "पति" in v["_rt"] and "पति" not in sv["_rt"]:
                    unit_primary_of[vid] = sid
                elif "पति" in sv["_rt"] and "पति" not in v["_rt"]:
                    unit_primary_of[vid] = vid
                else:
                    unit_primary_of[vid] = min(vid, sid)

        unique_unit_ids: List[int] = []
        seen_u: Set[int] = set()
        for _, _, v in combined:
            uid = unit_primary_of[v["id"]]
            if uid not in seen_u:
                seen_u.add(uid)
                unique_unit_ids.append(uid)

        # 2. Resolve parent unit for each unit primary
        parent_unit_of: Dict[int, Optional[int]] = {}
        virtual_parent_of: Dict[int, str] = {}
        for uid in unique_unit_ids:
            u_voter = entry_by_id[uid][2]
            rel_name = (u_voter.get("relation_name") or "").strip()
            rt = u_voter["_rt"]
            if not rel_name:
                parent_unit_of[uid] = None
                continue

            best_parent_uid = None
            best_p_score = -1
            best_exact_age_relaxed_uid = None
            best_relaxed_score = -1
            for cand_p in voters_list:
                cid = cand_p["id"]
                if unit_primary_of[cid] == uid:
                    continue
                same_part_house = (
                    (not u_voter["_hg"]) and (not cand_p["_hg"]) and bool(u_voter["_hs"]) and (u_voter["_hs"] == cand_p["_hs"])
                    and str(u_voter.get("part_no") or "") == str(cand_p.get("part_no") or "")
                )
                s_diff_p = abs((u_voter["_sn"] or 0) - (cand_p["_sn"] or 0)) if (u_voter["_sn"] is not None and cand_p["_sn"] is not None) else 999
                ok, bonus = _strict_names_match(rel_name, cand_p.get("name"), True, True, allow_one_token_core=True)
                if not ok and same_part_house:
                    if _same_house_core_flex_match(rel_name, cand_p.get("name")):
                        ok, bonus = True, 5
                    elif _same_house_ocr_match(
                        u_voter["_cr"] or u_voter["_fr"], cand_p["_cn"] or cand_p["_fn"], rt, min(s_diff_p, 10),
                        u_voter["_age"], cand_p["_age"], rel_norm=u_voter["_nr"], target_norm=cand_p["_nf"],
                    ):
                        ok, bonus = True, 4
                if not ok:
                    continue
                sc = bonus
                if "माता" not in rt and "महिला" not in str(cand_p.get("gender") or ""):
                    sc += 4
                if str(u_voter.get("part_no") or "") == str(cand_p.get("part_no") or ""):
                    sc += 3
                if u_voter["_age"] and cand_p["_age"] and (cand_p["_age"] - u_voter["_age"]) < 12:
                    # Handle minor electoral roll age typos when the named parent is literally in the family (e.g. age 41 vs 40)
                    if bonus >= 8 and (cand_p["_age"] + 5) >= u_voter["_age"] and sc > best_relaxed_score:
                        best_relaxed_score = sc
                        best_exact_age_relaxed_uid = unit_primary_of[cid]
                    continue
                if sc > best_p_score:
                    best_p_score = sc
                    best_parent_uid = unit_primary_of[cid]

            if best_parent_uid is None and best_exact_age_relaxed_uid is not None:
                best_parent_uid = best_exact_age_relaxed_uid

            # Fallback: widowed/sole mother whose 'पति' matches relation_name
            if best_parent_uid is None and "पति" not in rt:
                for mom in voters_list:
                    mid = mom["id"]
                    if unit_primary_of[mid] == uid or "पति" not in mom["_rt"] or not mom.get("relation_name"):
                        continue
                    mom_ok = _strict_names_match(rel_name, mom.get("relation_name"), True, True, allow_one_token_core=True)[0]
                    if not mom_ok and u_voter["_hs"] and mom["_hs"] and u_voter["_hs"] == mom["_hs"]:
                        mom_ok = _same_house_core_flex_match(rel_name, mom.get("relation_name"))
                    if mom_ok:
                        if u_voter["_age"] and mom["_age"] and (mom["_age"] - u_voter["_age"]) < 10:
                            continue
                        best_parent_uid = unit_primary_of[mid]
                        break

            parent_unit_of[uid] = best_parent_uid
            if best_parent_uid is None:
                virtual_parent_of[uid] = rel_name

        # Break any cycle defensively
        for uid in unique_unit_ids:
            seen_chain: Set[int] = {uid}
            cur = parent_unit_of.get(uid)
            while cur is not None:
                if cur in seen_chain:
                    parent_unit_of[uid] = None
                    break
                seen_chain.add(cur)
                cur = parent_unit_of.get(cur)

        # 3. Cluster root units by shared Virtual Ancestor name (e.g. 'हरी प्रसाद गुप्त' == 'हरी प्रसाद'),
        #    then integrate secondary/Rule-2 branches directly into the Main Tree by matching Generation!
        root_uids = [u for u in unique_unit_ids if parent_unit_of.get(u) is None]
        raw_clusters: List[Dict[str, Any]] = []
        for uid in root_uids:
            vname = virtual_parent_of.get(uid, "").strip()
            matched_vc = None
            if vname:
                for vc in raw_clusters:
                    if vc["name"] and _strict_names_match(vc["name"], vname, True, True, allow_one_token_core=True)[0]:
                        if len(vname) > len(vc["name"]):
                            vc["name"] = vname
                        matched_vc = vc
                        break
            if not matched_vc:
                matched_vc = {
                    "name": vname,
                    "role": "मूल पूर्वज / अभिभावक (सूची से बाहर)",
                    "child_unit_ids": [],
                }
                raw_clusters.append(matched_vc)
            matched_vc["child_unit_ids"].append(uid)

        # Measure subtree size per unit to pick the primary family backbone deterministically
        raw_children_map: Dict[Optional[int], List[int]] = defaultdict(list)
        for uid in unique_unit_ids:
            raw_children_map[parent_unit_of.get(uid)].append(uid)

        def _subtree_nodes(start_uid: int) -> List[int]:
            out_nodes: List[int] = []
            stk = [start_uid]
            while stk:
                cur_u = stk.pop()
                out_nodes.append(cur_u)
                stk.extend(raw_children_map.get(cur_u, []))
            return out_nodes

        def _unit_eff_age(uid: int) -> Optional[int]:
            uv = entry_by_id[uid][2]
            sid = spouse_of.get(uid)
            ages = [a for a in (uv.get("_age"), entry_by_id[sid][2].get("_age") if (sid and sid in entry_by_id) else None) if a]
            return max(ages) if ages else None

        def _cluster_score(vc: Dict[str, Any]) -> Tuple[int, int, int]:
            sub_cnt = sum(len(_subtree_nodes(ru)) for ru in vc["child_unit_ids"])
            has_anchor = 1 if any(
                anchor_id == u or spouse_of.get(u) == anchor_id
                for ru in vc["child_unit_ids"]
                for u in _subtree_nodes(ru)
            ) else 0
            oldest = max((_unit_eff_age(ru) or 0) for ru in vc["child_unit_ids"])
            return (sub_cnt, has_anchor, oldest)

        main_vc: Optional[Dict[str, Any]] = None
        secondary_clusters: List[Dict[str, Any]] = []
        if raw_clusters:
            best_idx = max(range(len(raw_clusters)), key=lambda i: _cluster_score(raw_clusters[i]))
            main_vc = raw_clusters[best_idx]
            secondary_clusters = [c for idx, c in enumerate(raw_clusters) if idx != best_idx]

        # Compute baseline generation depths & average ages on the main backbone
        main_gen_of: Dict[int, int] = {}
        def _calc_main_gen(u: int) -> int:
            if u in main_gen_of:
                return main_gen_of[u]
            p = parent_unit_of.get(u)
            g = 1 if p is None else (_calc_main_gen(p) + 1)
            main_gen_of[u] = g
            return g

        main_unit_ids: List[int] = []
        if main_vc:
            for ru in main_vc["child_unit_ids"]:
                main_unit_ids.extend(_subtree_nodes(ru))
        for mu in main_unit_ids:
            _calc_main_gen(mu)

        gen_ages_bucket: Dict[int, List[int]] = defaultdict(list)
        units_by_main_gen: Dict[int, List[int]] = defaultdict(list)
        for mu in main_unit_ids:
            g = main_gen_of[mu]
            units_by_main_gen[g].append(mu)
            ea = _unit_eff_age(mu)
            if ea:
                gen_ages_bucket[g].append(ea)

        main_max_gen = max(main_gen_of.values(), default=1)
        gen_avg_age: Dict[int, float] = {
            g: (sum(vals) / len(vals)) for g, vals in gen_ages_bucket.items() if vals
        }

        def _estimate_target_gen(sec_ages: List[int]) -> int:
            if not sec_ages or not gen_avg_age:
                return 1
            avg_sec = sum(sec_ages) / len(sec_ages)
            if main_max_gen == 1 and 1 in gen_avg_age:
                return 2 if (gen_avg_age[1] - avg_sec) >= 15 else 1
            if main_max_gen in gen_avg_age and (gen_avg_age[main_max_gen] - avg_sec) >= 15:
                return main_max_gen + 1
            best_g = 1
            best_diff = 10**9
            for g, ga in gen_avg_age.items():
                d = abs(avg_sec - ga)
                if d < best_diff:
                    best_diff = d
                    best_g = g
            return best_g

        virtual_branch_nodes: Dict[int, Dict[str, Any]] = {}
        virt_clusters: List[Dict[str, Any]] = []
        virt_by_unit: Dict[int, str] = {}

        if main_vc:
            if main_vc["name"]:
                top_vc = {
                    "id": "virt_1",
                    "name": main_vc["name"],
                    "role": main_vc["role"],
                    "child_unit_ids": list(main_vc["child_unit_ids"]),
                }
                virt_clusters.append(top_vc)
                for ru in main_vc["child_unit_ids"]:
                    virt_by_unit[ru] = "virt_1"
            else:
                top_vc = None

            # Integrate each secondary / Rule-2 cluster into main tree by generation
            for sc in secondary_clusters:
                sec_roots = sc["child_unit_ids"]
                sec_ages = [ea for ea in (_unit_eff_age(ru) for ru in sec_roots) if ea]
                target_gen = _estimate_target_gen(sec_ages)
                sec_vname = sc["name"].strip()

                if target_gen <= 1:
                    for ru in sec_roots:
                        parent_unit_of[ru] = None
                        if top_vc is not None:
                            top_vc["child_unit_ids"].append(ru)
                            virt_by_unit[ru] = top_vc["id"]
                else:
                    # Target gen >= 2: place shared virtual guardian (or attach unit directly) at target_gen - 1
                    attach_gen_parent = target_gen - 2
                    chosen_parent_uid: Optional[int] = None
                    if attach_gen_parent >= 1:
                        cands_at_gen = units_by_main_gen.get(attach_gen_parent) or units_by_main_gen.get(1, [])
                        if cands_at_gen:
                            # Prefer ancestor unit that shares surname / highest age in that generation
                            chosen_parent_uid = max(
                                cands_at_gen,
                                key=lambda cu: (_unit_eff_age(cu) or 0),
                            )

                    if sec_vname:
                        v_uid = -(len(virtual_branch_nodes) + 1)
                        avg_age_int = int(round(sum(sec_ages) / len(sec_ages))) if sec_ages else 40
                        virtual_branch_nodes[v_uid] = {
                            "id": v_uid,
                            "name": sec_vname,
                            "family_role": "शाखा अभिभावक (नियम 2 • सूची से बाहर)",
                            "family_scope": "same_part",
                            "is_anchor": False,
                            "is_deleted": False,
                            "is_virtual_node": True,
                            "generation": max(1, target_gen - 1),
                            "_age": avg_age_int + 24,
                            "_sn": 999990 - v_uid,
                        }
                        unique_unit_ids.append(v_uid)
                        parent_unit_of[v_uid] = chosen_parent_uid
                        if chosen_parent_uid is None and top_vc is not None:
                            top_vc["child_unit_ids"].append(v_uid)
                            virt_by_unit[v_uid] = top_vc["id"]
                        for ru in sec_roots:
                            parent_unit_of[ru] = v_uid
                    else:
                        parent_cands = units_by_main_gen.get(target_gen - 1) or units_by_main_gen.get(1, [])
                        fallback_p = max(parent_cands, key=lambda cu: (_unit_eff_age(cu) or 0)) if parent_cands else None
                        for ru in sec_roots:
                            parent_unit_of[ru] = fallback_p
                            if fallback_p is None and top_vc is not None:
                                top_vc["child_unit_ids"].append(ru)
                                virt_by_unit[ru] = top_vc["id"]

        root_uids = [u for u in unique_unit_ids if parent_unit_of.get(u) is None]

        # 4. Compute final generation depths across the unified tree
        gen_of_unit: Dict[int, int] = {}
        def _calc_gen(u: int) -> int:
            if u in gen_of_unit:
                return gen_of_unit[u]
            p = parent_unit_of.get(u)
            g = 1 if p is None else (_calc_gen(p) + 1)
            gen_of_unit[u] = g
            return g

        for uid in unique_unit_ids:
            _calc_gen(uid)

        # Build recursive unit tree nodes
        children_map: Dict[Optional[int], List[int]] = defaultdict(list)
        for uid in unique_unit_ids:
            children_map[parent_unit_of.get(uid)].append(uid)

        def _sort_unit_key(uid: int):
            if uid in virtual_branch_nodes:
                vn = virtual_branch_nodes[uid]
                return (0, -(vn.get("_age") or 0), vn.get("_sn") or 999999)
            scope, _, uv = entry_by_id[uid]
            age_sort = -(uv["_age"] or 0)
            sn_sort = uv["_sn"] if uv["_sn"] is not None else 999999
            return (0 if scope == "same_part" else 1, age_sort, sn_sort)

        def _fmt_node(v: Dict[str, Any]) -> Dict[str, Any]:
            scope, e, _ = entry_by_id[v["id"]]
            item = _sanitize_voter(v, redact_caste=redact_caste)
            item["family_role"] = e["role_badge"]
            item["family_scope"] = scope
            item["is_anchor"] = (v["id"] == anchor_id)
            return item

        def _build_unit_obj(uid: int) -> Dict[str, Any]:
            kids = sorted(children_map.get(uid, []), key=_sort_unit_key)
            if uid in virtual_branch_nodes:
                vn = virtual_branch_nodes[uid]
                primary_obj = {k: v for k, v in vn.items() if not k.startswith("_")}
                return {
                    "unit_id": uid,
                    "generation": gen_of_unit.get(uid, 1),
                    "virtual_ancestor_id": virt_by_unit.get(uid),
                    "primary": primary_obj,
                    "spouse": None,
                    "children": [_build_unit_obj(kid) for kid in kids],
                }
            _, _, pv = entry_by_id[uid]
            sid = spouse_of.get(uid)
            sv = entry_by_id[sid][2] if (sid and sid in entry_by_id and sid != uid) else None
            return {
                "unit_id": uid,
                "generation": gen_of_unit.get(uid, 1),
                "virtual_ancestor_id": virt_by_unit.get(uid),
                "primary": _fmt_node(pv),
                "spouse": _fmt_node(sv) if sv else None,
                "children": [_build_unit_obj(kid) for kid in kids],
            }

        sorted_roots = sorted(root_uids, key=_sort_unit_key)
        tree_units = [_build_unit_obj(ru) for ru in sorted_roots]

        # Build structured Generation Table rows (real voters only)
        virt_name_map = {vc["id"]: vc["name"] for vc in virt_clusters}
        table_rows: List[Dict[str, Any]] = []
        for scope, e, v in combined:
            vid = v["id"]
            uid = unit_primary_of[vid]
            sid = spouse_of.get(vid)
            sv = entry_by_id[sid][2] if (sid and sid in entry_by_id) else None
            puid = parent_unit_of.get(uid)
            if vid == uid and puid is not None:
                if puid in virtual_branch_nodes:
                    parent_disp = virtual_branch_nodes[puid].get("name", "--")
                else:
                    pv = entry_by_id[puid][2]
                    ps = spouse_of.get(puid)
                    parent_disp = pv.get("name", "--")
                    if ps and ps in entry_by_id:
                        parent_disp = f"{pv.get('name', '')} / {entry_by_id[ps][2].get('name', '')}"
            else:
                v_id = virt_by_unit.get(uid)
                parent_disp = v.get("relation_name") or (virt_name_map.get(v_id, "--") if v_id else "--")

            row_obj = _fmt_node(v)
            row_obj["generation"] = gen_of_unit.get(uid, 1)
            row_obj["unit_id"] = uid
            row_obj["spouse_name"] = sv.get("name") if sv else ""
            row_obj["parent_display"] = parent_disp
            row_obj["has_anchor_branch"] = (uid == unit_primary_of.get(anchor_id))
            table_rows.append(row_obj)

        table_rows.sort(
            key=lambda x: (
                x["generation"],
                0 if x["family_scope"] == "same_part" else 1,
                -(int(x["age"]) if x.get("age") else 0),
                x.get("serial_no") or 999999,
            )
        )

        # Keep only virtual ancestors shared by >= 1 root unit
        return {
            "virtual_ancestors": virt_clusters,
            "tree_units": tree_units,
            "table_rows": table_rows,
            "max_generation": max(gen_of_unit.values(), default=1),
        }

    @classmethod
    def find_voter_family(
        cls,
        voter_id: int,
        db_id: Optional[str] = None,
        is_public: bool = False,
        redact_caste: bool = False,
        max_same_part: int = 40,
        max_cross_part: int = 25,
        include_cross_part: bool = True,
        include_tree: bool = False,
    ) -> Optional[Dict[str, Any]]:
        anchor_raw = VoterDatabase.get_voter_by_id(voter_id, is_public=is_public, db_id=db_id)
        if not anchor_raw:
            return None

        restrictions = PrivacyManager.get_active_restrictions() if is_public else {"enabled": False}
        anchor_assembly = (anchor_raw.get("assembly") or "").strip()
        anchor_part = str(anchor_raw.get("part_no") or "").strip()
        locality_info = extract_locality_info(anchor_raw.get("polling_station"), anchor_raw.get("section_no"))
        primary_town = locality_info.get("primary_town", "")

        same_part_candidates: List[Dict[str, Any]] = []
        other_town_parts: List[str] = []
        cross_part_entries: List[Dict[str, Any]] = []

        select_cols = """
            id, serial_no, name, relation_type, relation_name,
            house_no, age, gender, epic_no, assembly, part_no,
            polling_station, section_no, is_deleted, deleted_reason,
            is_muslim, voter_surname, rel_surname, caste_key
        """
        where_asm = "assembly = ? AND " if anchor_assembly else ""

        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cursor = conn.cursor()
            params_sp: List[Any] = [anchor_assembly, anchor_part] if anchor_assembly else [anchor_part]
            cursor.execute(f"""
                SELECT {select_cols}
                FROM voters
                WHERE {where_asm} part_no = ?
                ORDER BY serial_no ASC;
            """, params_sp)

            for r in cursor.fetchall():
                d = dict(r)
                if is_public and _is_blocked_by_privacy(d, restrictions):
                    continue
                same_part_candidates.append(_prep_voter(d))

            cand_by_id = {c["id"]: c for c in same_part_candidates}
            if anchor_raw["id"] not in cand_by_id:
                cand_by_id[anchor_raw["id"]] = _prep_voter(anchor_raw)
                same_part_candidates.append(cand_by_id[anchor_raw["id"]])

            anchor_rec = cand_by_id[anchor_raw["id"]]

            # Build O(1) inverted indexes within this part for fast BFS neighborhood lookup
            by_house: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            by_first_word: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            by_rel_first_word: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

            for c in same_part_candidates:
                if not c["_hg"] and c["_hk"]:
                    by_house[c["_hk"]].append(c)
                if len(c["_fw"]) >= 2:
                    by_first_word[c["_fw"]].append(c)
                if len(c["_rfw"]) >= 2:
                    by_rel_first_word[c["_rfw"]].append(c)

            crowded_houses: Set[str] = {
                hk for hk, lst in by_house.items()
                if len(lst) >= 25 or len({x["_ck"] for x in lst if x.get("_ck")}) >= 2
            }

            visited: Dict[int, Dict[str, Any]] = {
                anchor_rec["id"]: {
                    "voter": anchor_rec,
                    "hop": 0,
                    "confidence": 100,
                    "match_reason": "चयनित मुख्य मतदाता",
                    "role_badge": "चयनित मतदाता",
                    "via_mid_last": False,
                }
            }

            # Step 0: Load persistent user/searcher exclusions, inclusions & learned AI patterns
            direct_excluded_ids, learned_neg_sigs = cls._get_exclusion_context(db_id, anchor_raw["id"])
            learned_pos_ctx = cls._get_learned_positive_context(db_id)

            # Step 1 & Rule 1/2: Primary Same-Part Multi-Hop Kinship Graph
            # Includes ONLY genuine relatives + Rule 2 exact-house middle+last phonetic matches (no blanket house merging!).
            queue = deque([(anchor_rec, 0)])
            cls._expand_same_part_bfs(
                queue, visited, same_part_candidates, anchor_rec,
                by_house, by_first_word, by_rel_first_word, max_same_part,
                excluded_ids=direct_excluded_ids,
                learned_neg_sigs=learned_neg_sigs,
                crowded_houses=crowded_houses,
                learned_pos=learned_pos_ctx,
            )

            # Propagate exclusions from verified family members
            house_excluded_ids = cls._get_group_excluded_ids(db_id, list(visited.keys()))
            effective_excluded_ids = direct_excluded_ids | house_excluded_ids
            if effective_excluded_ids - direct_excluded_ids:
                for ex_id in list(visited.keys()):
                    if ex_id != anchor_rec["id"] and ex_id in effective_excluded_ids:
                        visited.pop(ex_id, None)

            # Apply manually added / AI-remembered family inclusions (direct + hop<=1 family propagation)
            seed_member_ids = [anchor_raw["id"]] + [
                vid for vid, ent in visited.items()
                if vid != anchor_raw["id"] and ent.get("hop", 99) <= 1
            ]
            manual_inclusions = cls._get_inclusion_records(db_id, seed_member_ids)
            manual_cross_rows: List[Dict[str, Any]] = []
            manual_same_hubs: List[Dict[str, Any]] = []
            for inc in manual_inclusions:
                tid = int(inc["target_voter_id"])
                if tid == anchor_raw["id"] or tid in effective_excluded_ids:
                    continue
                if tid in visited:
                    continue
                t_pre = cand_by_id.get(tid)
                if t_pre is None:
                    t_raw = VoterDatabase.get_voter_by_id(tid, is_public=is_public, db_id=db_id)
                    if not t_raw:
                        continue
                    t_pre = _prep_voter(t_raw)
                    if t_pre["_is_m"] != anchor_rec["_is_m"]:
                        continue
                    if anchor_assembly and (t_pre.get("assembly") or "").strip() and (t_pre.get("assembly") or "").strip() != anchor_assembly:
                        continue
                rel_hint = (inc.get("relation_hint") or "").strip()
                r_txt = inc.get("match_reason") or f"👤 यूज़र द्वारा जोड़ा गया ({rel_hint or 'परिजन'}) • लोकल AI प्रशिक्षित"
                if str(t_pre.get("part_no") or "").strip() == anchor_part:
                    if len(visited) < max_same_part:
                        cand_by_id[tid] = t_pre
                        visited[tid] = {
                            "voter": t_pre,
                            "hop": 1,
                            "confidence": 100,
                            "match_reason": r_txt,
                            "role_badge": rel_hint or _infer_role_badge(anchor_rec, t_pre, r_txt) or "जोड़ा गया परिजन",
                            "via_mid_last": False,
                            "is_manual_added": True,
                        }
                        manual_same_hubs.append(t_pre)
                else:
                    manual_cross_rows.append({
                        "voter": t_pre,
                        "confidence": 100,
                        "match_reason": r_txt,
                        "role_badge": rel_hint or _infer_role_badge(anchor_rec, t_pre, r_txt) or "जोड़ा गया परिजन",
                        "is_manual_added": True,
                    })

            if manual_same_hubs:
                cls._expand_same_part_bfs(
                    deque([(obj, 1) for obj in manual_same_hubs]),
                    visited, same_part_candidates, anchor_rec,
                    by_house, by_first_word, by_rel_first_word, max_same_part,
                    excluded_ids=effective_excluded_ids,
                    learned_neg_sigs=learned_neg_sigs,
                    crowded_houses=crowded_houses,
                    learned_pos=learned_pos_ctx,
                )

            # ------------------------------------------------------------------
            # Step 3: CROSS-PART NAGAR / GRAM FAMILY DISCOVERY + Rule 3 Gate
            # ------------------------------------------------------------------
            cross_entries_cands: List[Dict[str, Any]] = []
            cross_seen: Set[int] = set(visited.keys()) | effective_excluded_ids
            unique_cross_parents: List[Dict[str, Any]] = []

            if manual_cross_rows and include_cross_part:
                for mrow in manual_cross_rows:
                    mv = mrow["voter"]
                    if mv["id"] not in cross_seen:
                        cross_seen.add(mv["id"])
                        cross_part_entries.append(mrow)
                        cross_entries_cands.append(mv)

            if include_cross_part and primary_town:
                parts_map = cls._get_assembly_parts_map(conn, db_id, anchor_assembly)
                town_norm = normalize_devanagari(primary_town)
                for pno, pst in parts_map.items():
                    if pno == anchor_part:
                        continue
                    if town_norm and town_norm in normalize_devanagari(pst):
                        other_town_parts.append(pno)

            def _run_cross_part_round(pool_hubs: List[Dict[str, Any]]):
                if not (include_cross_part and primary_town and other_town_parts and len(other_town_parts) <= 60 and pool_hubs):
                    return
                if len(cross_part_entries) >= max_cross_part:
                    return

                cross_seen.update(visited.keys())
                cur_same_entries = sorted(
                    visited.values(),
                    key=lambda x: (x["hop"], x["voter"]["_sn"] if x["voter"]["_sn"] is not None else 999999),
                )
                round_surnames: Set[str] = {
                    e["voter"]["_sur"] for e in cur_same_entries if e["voter"]["_sur"]
                } | {
                    e["voter"]["_rsur"] for e in cur_same_entries if e["voter"]["_rsur"]
                } | {
                    c["_sur"] for c in cross_entries_cands if c.get("_sur")
                } | {
                    c["_rsur"] for c in cross_entries_cands if c.get("_rsur")
                }
                round_fathers: Dict[str, List[str]] = defaultdict(list)
                for ev in [e["voter"] for e in cur_same_entries] + cross_entries_cands:
                    if ("पिता" in ev["_rt"] or "अन्य" in ev["_rt"]) and ev.get("relation_name"):
                        if ev["_cn"]:
                            round_fathers[ev["_cn"]].append(ev["relation_name"])
                        if ev["_fn"] and ev["_fn"] != ev["_cn"]:
                            round_fathers[ev["_fn"]].append(ev["relation_name"])

                all_known_voters = [e["voter"] for e in cur_same_entries] + cross_entries_cands
                paired_spouses: Set[int] = set()
                for sw in all_known_voters:
                    if "पति" not in sw["_rt"] or not sw.get("relation_name"):
                        continue
                    for sh in all_known_voters:
                        if sh["id"] == sw["id"] or ("महिला" in str(sh.get("gender") or "") and "पति" in sh["_rt"]):
                            continue
                        if _strict_names_match(sw.get("relation_name"), sh.get("name"), True, True, allow_one_token_core=True)[0]:
                            paired_spouses.add(sw["id"])
                            paired_spouses.add(sh["id"])
                            break

                sur_pks: Set[str] = {get_phonetic_key(s) for s in round_surnames if s}
                query_keys_ordered: List[str] = []
                seen_qk: Set[str] = set()

                def _push_qk(k: Optional[str]):
                    if not k:
                        return
                    for vk in _phonetic_conjunct_variants(k):
                        if vk and vk not in seen_qk:
                            seen_qk.add(vk)
                            query_keys_ordered.append(vk)

                for m in pool_hubs:
                    for rv in (m.get("name", ""), m.get("relation_name", "")):
                        if not rv:
                            continue
                        _push_qk(get_phonetic_key(clean_and_normalize_name(rv)))

                for m in pool_hubs:
                    for rv in (m.get("name", ""), m.get("relation_name", "")):
                        if not rv:
                            continue
                        norm_rv = _fam_norm(rv)
                        toks_rv = norm_rv.split()
                        if not toks_rv:
                            continue
                        if len(toks_rv) >= 2 and _clean_surname_norm(rv):
                            pk_core = get_phonetic_key(" ".join(toks_rv[:-1]))
                            _push_qk(pk_core)
                        else:
                            pk_core = get_phonetic_key(clean_and_normalize_name(rv))

                        is_generic_hub = (len(toks_rv) == 1 and toks_rv[0] in _COMMON_GENERIC_TOKENS)
                        if pk_core and not is_generic_hub:
                            for spk in sorted(sur_pks):
                                if spk and not pk_core.endswith(" " + spk):
                                    _push_qk(f"{pk_core} {spk}")

                all_keys = query_keys_ordered[:220]
                if not all_keys:
                    return

                part_ph = ",".join("?" for _ in other_town_parts)
                key_ph = ",".join("?" for _ in all_keys)
                c_params: List[Any] = []
                if anchor_assembly:
                    c_params.append(anchor_assembly)
                c_params.extend(other_town_parts)
                c_params.extend(all_keys)
                c_params.extend(all_keys)

                sql_cross = f"""
                    SELECT {select_cols}
                    FROM voters
                    WHERE {where_asm} part_no IN ({part_ph})
                      AND (rel_phonetic IN ({key_ph}) OR name_phonetic IN ({key_ph}))
                    ORDER BY CAST(part_no AS INTEGER) ASC, serial_no ASC
                    LIMIT 500;
                """
                cursor.execute(sql_cross, c_params)
                prelim_cross: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
                round_castes: Set[str] = {
                    v["voter"]["_ck"] for v in visited.values() if v["voter"].get("_ck") and not v.get("via_mid_last")
                }

                for r in cursor.fetchall():
                    raw_c = dict(r)
                    cid = raw_c["id"]
                    if cid in cross_seen:
                        continue
                    if is_public and _is_blocked_by_privacy(raw_c, restrictions):
                        continue
                    cand = _prep_voter(raw_c)
                    if round_castes and cand["_ck"] and cand["_ck"] not in round_castes:
                        continue
                    cand_sur = cand["_sur"] or cand["_rsur"]
                    cand_has_family_sur = bool(cand_sur and cand_sur in round_surnames)

                    if ("पिता" in cand["_rt"] or "अन्य" in cand["_rt"]) and cand.get("relation_name"):
                        prev_fathers = round_fathers.get(cand["_cn"]) or round_fathers.get(cand["_fn"])
                        if prev_fathers and not any(
                            _strict_names_match(pf, cand.get("relation_name"), True, True, True)[0]
                            for pf in prev_fathers
                        ):
                            continue

                    if not round_surnames and cand_sur and (cand_sur != anchor_rec["_sur"]):
                        continue

                    best_match = None
                    for hub in pool_hubs:
                        h_core = hub["_cn"] or hub["_fn"]
                        c_core = cand["_cn"] or cand["_fn"]
                        cr_core = cand["_cr"] or cand["_fr"]
                        if (h_core, c_core, cr_core) in learned_neg_sigs or (c_core, h_core, hub["_cr"] or hub["_fr"]) in learned_neg_sigs:
                            continue

                        hub_spouse_named_sur = ("पति" in hub["_rt"] and bool(hub["_rsur"]) and not cand_sur and cand["_tc"] == 1 and len(cand["_fn"]) >= 4)
                        allow_cross_one_core = bool((cand_has_family_sur and len(cand_sur or "") >= 4) or hub_spouse_named_sur)
                        related, reason, conf = _kinship_pair(
                            hub, cand, strict_cross_part=True, cross_allow_one_core=allow_cross_one_core
                        )
                        if not related:
                            continue

                        is_spouse_edge = ("पति-पत्नी" in reason)
                        if is_spouse_edge and hub["id"] in paired_spouses:
                            continue

                        hub_name_matches_cand_rel = _strict_names_match(
                            cand.get("relation_name"), hub.get("name"), True, True, allow_one_token_core=allow_cross_one_core
                        )[0]
                        cand_name_matches_hub_rel = _strict_names_match(
                            hub.get("relation_name"), cand.get("name"), True, True, allow_one_token_core=allow_cross_one_core
                        )[0]
                        if hub_name_matches_cand_rel:
                            core_words_a = hub["_nf"].split()
                            core_words_b = cand["_nr"].split()
                        elif cand_name_matches_hub_rel:
                            core_words_a = cand["_nf"].split()
                            core_words_b = hub["_nr"].split()
                        else:
                            core_words_a = hub["_nr"].split()
                            core_words_b = cand["_nr"].split()

                        def _is_weak_link(wlist: List[str]) -> bool:
                            if not wlist:
                                return True
                            non_sur = wlist[:-1] if (len(wlist) >= 2 and _fam_norm(wlist[-1]) in _RECOGNIZED_SURNAMES) else wlist
                            if not non_sur:
                                return True
                            if len(non_sur) == 1 and non_sur[0] in _COMMON_GENERIC_TOKENS:
                                return True
                            if len(non_sur) >= 2 and non_sur[-1] in _COMMON_GENERIC_TOKENS and not cand_has_family_sur:
                                return True
                            return len(non_sur) < 2 and len(non_sur[0]) < 4

                        explicit_spouse_single_ok = (is_spouse_edge and hub_spouse_named_sur and not _is_weak_link(core_words_a) and cand["_fn"] not in _COMMON_GENERIC_TOKENS)
                        link_is_generic = _is_weak_link(core_words_a) or _is_weak_link(core_words_b)
                        if link_is_generic and not cand_has_family_sur and not explicit_spouse_single_ok:
                            continue
                        if (len(core_words_a) < 2 or len(core_words_b) < 2) and not cand_has_family_sur and not explicit_spouse_single_ok:
                            continue

                        if round_surnames and not cand_has_family_sur and cand_sur:
                            continue

                        if cand_has_family_sur:
                            conf = min(96, conf + 3)

                        is_direct_parent = bool(
                            cand_name_matches_hub_rel
                            and any(k in hub["_rt"] for k in ("पिता", "माता", "अन्य"))
                            and (not hub["_age"] or not cand["_age"] or (cand["_age"] - hub["_age"]) >= 12)
                            and not _is_weak_link(hub["_nr"].split())
                        )

                        role_txt = _infer_role_badge(anchor_rec, cand, reason) if hub["id"] == anchor_rec["id"] else (
                            _infer_role_badge(anchor_rec, cand, reason)
                            if (hub["id"] in {c["id"] for c in cross_entries_cands} and is_direct_parent)
                            else f"{hub.get('name')} से सम्बंधित"
                        )
                        if not best_match or conf > best_match["confidence"]:
                            best_match = {
                                "voter": cand,
                                "confidence": conf,
                                "match_reason": f"भाग {cand.get('part_no')} ({primary_town}) • {reason}",
                                "role_badge": role_txt,
                                "_hub_id": hub["id"],
                                "_is_spouse_edge": is_spouse_edge,
                                "_parent_hub_id": (hub["id"] if is_direct_parent else None),
                            }

                    if best_match:
                        cross_seen.add(cid)
                        prelim_cross.append((cand, best_match))

                # Disambiguate competing cross-part spouse matches for the same family member
                spouse_groups_by_hub: Dict[int, List[Tuple[Dict[str, Any], Dict[str, Any]]]] = defaultdict(list)
                parent_groups_by_hub: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
                for cand_obj, bm in prelim_cross:
                    if bm.get("_is_spouse_edge"):
                        spouse_groups_by_hub[bm["_hub_id"]].append((cand_obj, bm))
                    if bm.get("_parent_hub_id") is not None:
                        parent_groups_by_hub[bm["_parent_hub_id"]].append(cand_obj)

                ambiguous_spouse_cids: Set[int] = set()
                for hid, grp in spouse_groups_by_hub.items():
                    distinct_identities = {
                        (c["_fn"] or c["_cn"], c["_fr"] or c["_cr"])
                        for c, _ in grp
                    }
                    if len(distinct_identities) > 1 or len(grp) > 1:
                        for c, _ in grp:
                            ambiguous_spouse_cids.add(c["id"])
                if ambiguous_spouse_cids:
                    prelim_cross = [(c, bm) for c, bm in prelim_cross if c["id"] not in ambiguous_spouse_cids]

                unique_parent_ids: Set[int] = set()
                for hid, plist in parent_groups_by_hub.items():
                    valid_plist = [c for c in plist if c["id"] not in ambiguous_spouse_cids]
                    distinct_p = {(c["_fn"] or c["_cn"], c["_sur"]) for c in valid_plist}
                    if len(distinct_p) == 1 and len(valid_plist) == 1:
                        unique_parent_ids.add(valid_plist[0]["id"])

                # Rule 3: Batch-load target houses in cross parts & enforce house-relatives eligibility
                target_part_stems: Dict[str, Set[str]] = defaultdict(set)
                for cand_obj, _ in prelim_cross:
                    if (not cand_obj["_hg"]) and cand_obj["_hs"]:
                        p_str = str(cand_obj.get("part_no") or "").strip()
                        if p_str:
                            target_part_stems[p_str].add(cand_obj["_hs"])

                part_house_buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
                if target_part_stems:
                    p_list = sorted(target_part_stems.keys())
                    p_ph = ",".join("?" for _ in p_list)
                    hp_params: List[Any] = [anchor_assembly] + p_list if anchor_assembly else p_list
                    cursor.execute(f"""
                        SELECT {select_cols}
                        FROM voters
                        WHERE {where_asm} part_no IN ({p_ph})
                        ORDER BY serial_no ASC;
                    """, hp_params)
                    for hr in cursor.fetchall():
                        h_dict = dict(hr)
                        hp_no = str(h_dict.get("part_no") or "").strip()
                        wanted_stems = target_part_stems.get(hp_no)
                        if not wanted_stems:
                            continue
                        h_stem = _house_stem(h_dict.get("house_no"))
                        if h_stem and (not is_generic_house_no(h_dict.get("house_no"))) and h_stem in wanted_stems:
                            part_house_buckets[(hp_no, h_stem)].append(_prep_voter(h_dict))

                for cand_obj, best_match in prelim_cross:
                    p_str = str(cand_obj.get("part_no") or "").strip()
                    h_list = part_house_buckets.get((p_str, cand_obj["_hs"]), []) if (not cand_obj["_hg"] and cand_obj["_hs"]) else []
                    if not cls._passes_cross_part_house_eligibility(
                        cand_obj, h_list, family_pool=pool_hubs, unique_parent_ids=unique_parent_ids
                    ):
                        continue
                    cross_part_entries.append(best_match)
                    cross_entries_cands.append(cand_obj)
                    if cand_obj["id"] in unique_parent_ids or any(
                        "पति" in cand_obj["_rt"] and pid in unique_parent_ids
                        for pid in (bm.get("_parent_hub_id") for _, bm in prelim_cross) if pid is not None
                    ):
                        unique_cross_parents.append(cand_obj)
                    if len(cross_part_entries) >= max_cross_part:
                        break

            pre_entries = sorted(
                visited.values(),
                key=lambda x: (x["hop"], x["voter"]["_sn"] if x["voter"]["_sn"] is not None else 999999),
            )
            anchor_pool = [e["voter"] for e in pre_entries if e["hop"] <= 2][:22]
            _run_cross_part_round(anchor_pool)

            # Step 3b: Reverse Kinship Link from Cross-Part Members back into Anchor Part Family Houses
            # (Does NOT require cross-part member xcand's house_no to match the anchor voter's house_no)
            anchor_houses = [
                hk for hk in {
                    e["voter"]["_hk"] for e in visited.values()
                    if (not e["voter"]["_hg"]) and e["voter"]["_hk"]
                }
                if hk in by_house
            ]
            newly_linked_all: List[Dict[str, Any]] = []
            if cross_entries_cands and anchor_houses:
                rev_castes = {
                    v["voter"]["_ck"] for v in visited.values()
                    if v["voter"].get("_ck") and not v.get("via_mid_last")
                }
                for xcand in cross_entries_cands:
                    for hk in anchor_houses:
                        rev_crowded = (hk in crowded_houses)
                        for local_obj in by_house[hk]:
                            lid = local_obj["id"]
                            if lid in visited or lid in effective_excluded_ids or len(visited) >= max_same_part:
                                continue
                            if rev_castes and local_obj["_ck"] and local_obj["_ck"] not in rev_castes:
                                continue
                            ok_rev, rev_reason, rev_conf = _kinship_pair(
                                xcand, local_obj, strict_cross_part=True, cross_allow_one_core=True, house_is_crowded=rev_crowded
                            )
                            if ok_rev and rev_crowded and not ("पति-पत्नी" in rev_reason or "संतान" in rev_reason):
                                continue
                            if ok_rev:
                                role = "पुत्रवधू" if "पति" in local_obj["_rt"] else _infer_role_badge(anchor_rec, local_obj, rev_reason)
                                visited[lid] = {
                                    "voter": local_obj,
                                    "hop": 2,
                                    "confidence": min(96, rev_conf),
                                    "match_reason": f"{rev_reason} ({xcand.get('name')}, भाग {xcand.get('part_no')}) • मकान नं० {local_obj.get('house_no')}",
                                    "role_badge": role,
                                    "via_mid_last": False,
                                }
                                if local_obj["_ck"]:
                                    rev_castes.add(local_obj["_ck"])
                                newly_linked_all.append(local_obj)
                if newly_linked_all:
                    pre_ids_3b = set(visited.keys())
                    cls._expand_same_part_bfs(
                        deque([(obj, 2) for obj in newly_linked_all]),
                        visited, same_part_candidates, anchor_rec,
                        by_house, by_first_word, by_rel_first_word, max_same_part,
                        excluded_ids=effective_excluded_ids,
                        learned_neg_sigs=learned_neg_sigs,
                        crowded_houses=crowded_houses,
                        learned_pos=learned_pos_ctx,
                    )
                    newly_linked_all = [visited[k]["voter"] for k in (set(visited.keys()) - pre_ids_3b) | {x["id"] for x in newly_linked_all}]

            # Step 3c: 2nd-pass Cross-Part Discovery from newly expanded same-part members + verified cross parents
            round2_hubs: List[Dict[str, Any]] = []
            seen_r2: Set[int] = set()
            for obj in newly_linked_all + unique_cross_parents:
                if obj["id"] not in seen_r2:
                    seen_r2.add(obj["id"])
                    round2_hubs.append(obj)
            if round2_hubs and len(cross_part_entries) < max_cross_part:
                _run_cross_part_round(round2_hubs[:16])

            # Fetch directly excluded members for this anchor so user can undo if needed
            excluded_members: List[Dict[str, Any]] = []
            if direct_excluded_ids:
                ex_list = list(direct_excluded_ids)[:25]
                ex_ph = ",".join("?" for _ in ex_list)
                cursor.execute(f"SELECT {select_cols} FROM voters WHERE id IN ({ex_ph}) ORDER BY serial_no ASC;", ex_list)
                for er in cursor.fetchall():
                    ed = dict(er)
                    if is_public and _is_blocked_by_privacy(ed, restrictions):
                        continue
                    item = _sanitize_voter(ed, redact_caste=redact_caste)
                    item["is_excluded"] = True
                    excluded_members.append(item)

            same_part_entries = sorted(
                visited.values(),
                key=lambda x: (
                    0 if x["voter"]["id"] == anchor_rec["id"] else 1,
                    x["voter"]["_sn"] if x["voter"]["_sn"] is not None else 999999,
                ),
            )

        formatted_same = []
        for entry in same_part_entries:
            item = _sanitize_voter(entry["voter"], redact_caste=redact_caste)
            item["family_role"] = entry["role_badge"]
            item["family_confidence"] = entry["confidence"]
            item["family_reason"] = entry["match_reason"]
            item["is_anchor"] = (entry["voter"]["id"] == anchor_raw["id"])
            item["family_scope"] = "same_part"
            item["is_manual_added"] = bool(entry.get("is_manual_added"))
            formatted_same.append(item)

        formatted_cross = []
        for entry in cross_part_entries:
            item = _sanitize_voter(entry["voter"], redact_caste=redact_caste)
            item["family_role"] = entry["role_badge"]
            item["family_confidence"] = entry["confidence"]
            item["family_reason"] = entry["match_reason"]
            item["is_anchor"] = False
            item["family_scope"] = "cross_part"
            item["is_manual_added"] = bool(entry.get("is_manual_added"))
            formatted_cross.append(item)

        result: Dict[str, Any] = {
            "success": True,
            "anchor_voter": _sanitize_voter(anchor_raw, redact_caste=redact_caste),
            "locality_name": primary_town,
            "other_locality_parts_count": len(other_town_parts),
            "same_part_count": len(formatted_same),
            "cross_part_count": len(formatted_cross),
            "excluded_count": len(excluded_members),
            "same_part_members": formatted_same,
            "cross_part_members": formatted_cross,
            "excluded_members": excluded_members,
        }
        if include_tree:
            result["family_tree"] = cls._build_family_tree(
                same_part_entries, cross_part_entries, anchor_raw["id"], redact_caste=redact_caste
            )
        return result

    # --------------------------------------------------------------------------
    # ADAPTIVE FAMILY EXCLUSION & LEARNING STORAGE (family_feedback.db)
    # --------------------------------------------------------------------------
    _FEEDBACK_DB_PATH = DATA_DIR / "family_feedback.db"
    _FEEDBACK_DB_READY = False
    _FEEDBACK_CONN: Optional[sqlite3.Connection] = None   # persistent connection cache

    @classmethod
    def _get_feedback_conn(cls) -> sqlite3.Connection:
        """Returns a cached, persistent connection to family_feedback.db.

        Opening a new sqlite3.connect() on every call costs ~8 ms on Windows due to
        file-system path resolution.  We keep a single module-level connection (WAL
        mode allows concurrent readers) and only re-open it if the connection is
        closed or broken.
        """
        cls._FEEDBACK_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Re-use the cached connection when available
        if cls._FEEDBACK_CONN is not None:
            try:
                cls._FEEDBACK_CONN.execute("SELECT 1;")   # quick ping
                return cls._FEEDBACK_CONN
            except Exception:
                try:
                    cls._FEEDBACK_CONN.close()
                except Exception:
                    pass
                cls._FEEDBACK_CONN = None

        conn = sqlite3.connect(str(cls._FEEDBACK_DB_PATH), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        if not cls._FEEDBACK_DB_READY:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS family_exclusions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    db_id TEXT NOT NULL,
                    anchor_voter_id INTEGER NOT NULL,
                    target_voter_id INTEGER NOT NULL,
                    scope TEXT DEFAULT '',
                    match_reason TEXT DEFAULT '',
                    hub_core TEXT DEFAULT '',
                    target_core TEXT DEFAULT '',
                    target_rel_core TEXT DEFAULT '',
                    reporter_mode TEXT DEFAULT 'user',
                    created_at TEXT NOT NULL,
                    UNIQUE(db_id, anchor_voter_id, target_voter_id)
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_fex_anchor ON family_exclusions(db_id, anchor_voter_id);")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS learned_negative_pairs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    db_id TEXT NOT NULL,
                    hub_core TEXT NOT NULL,
                    target_core TEXT NOT NULL,
                    target_rel_core TEXT NOT NULL,
                    scope TEXT DEFAULT '',
                    reject_count INTEGER DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    UNIQUE(db_id, hub_core, target_core, target_rel_core, scope)
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS family_inclusions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    db_id TEXT NOT NULL,
                    anchor_voter_id INTEGER NOT NULL,
                    target_voter_id INTEGER NOT NULL,
                    scope TEXT DEFAULT 'same_part',
                    relation_hint TEXT DEFAULT '',
                    match_reason TEXT DEFAULT '',
                    hub_core TEXT DEFAULT '',
                    target_core TEXT DEFAULT '',
                    target_rel_core TEXT DEFAULT '',
                    reporter_mode TEXT DEFAULT 'user',
                    added_by TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(db_id, anchor_voter_id, target_voter_id)
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_fin_anchor ON family_inclusions(db_id, anchor_voter_id);")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS learned_positive_patterns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    db_id TEXT NOT NULL,
                    pattern_type TEXT NOT NULL,
                    key_a TEXT NOT NULL,
                    key_b TEXT NOT NULL,
                    extra_ctx TEXT DEFAULT '',
                    confirm_count INTEGER DEFAULT 1,
                    reject_count INTEGER DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    UNIQUE(db_id, pattern_type, key_a, key_b, extra_ctx)
                );
                """
            )
            conn.commit()
            cls._FEEDBACK_DB_READY = True
        cls._FEEDBACK_CONN = conn
        return conn

    @classmethod
    def _resolve_db_key(cls, db_id: Optional[str]) -> str:
        """Resolves db_id=None and explicit db_id to the same canonical SQLite filename."""
        try:
            from pathlib import Path
            from .db_manager import DatabaseManager
            return Path(DatabaseManager.get_search_db_path(db_id)).name.lower()
        except Exception:
            return (db_id or "default").strip().lower()

    @classmethod
    def _get_exclusion_context(cls, db_id: Optional[str], anchor_voter_id: int) -> Tuple[Set[int], Set[Tuple[str, str, str]]]:
        db_key = cls._resolve_db_key(db_id)
        try:
            with cls._get_feedback_conn() as conn:
                rows = conn.execute(
                    "SELECT target_voter_id FROM family_exclusions WHERE db_id = ? AND anchor_voter_id = ?;",
                    (db_key, int(anchor_voter_id)),
                ).fetchall()
                direct_ids = {int(r["target_voter_id"]) for r in rows}

                neg_rows = conn.execute(
                    "SELECT hub_core, target_core, target_rel_core FROM learned_negative_pairs WHERE db_id = ? AND reject_count >= 2;",
                    (db_key,),
                ).fetchall()
                neg_sigs = {(r["hub_core"], r["target_core"], r["target_rel_core"]) for r in neg_rows}
                return direct_ids, neg_sigs
        except Exception:
            return set(), set()

    @classmethod
    def _get_group_excluded_ids(cls, db_id: Optional[str], member_ids: List[int]) -> Set[int]:
        if not member_ids:
            return set()
        db_key = cls._resolve_db_key(db_id)
        try:
            ph = ",".join("?" for _ in member_ids)
            with cls._get_feedback_conn() as conn:
                rows = conn.execute(
                    f"SELECT target_voter_id FROM family_exclusions WHERE db_id = ? AND anchor_voter_id IN ({ph});",
                    [db_key, *[int(m) for m in member_ids]],
                ).fetchall()
                return {int(r["target_voter_id"]) for r in rows}
        except Exception:
            return set()

    @classmethod
    def _extract_learning_patterns(
        cls,
        a_pre: Dict[str, Any],
        t_pre: Dict[str, Any],
        db_id: Optional[str] = None,
    ) -> Tuple[List[Tuple[str, str, str, str]], List[str]]:
        """Extracts generalizable safe AI learning patterns (house links, rare guardian bridges, spelling aliases, surname bridges) from a user link."""
        patterns: List[Tuple[str, str, str, str]] = []
        insights: List[str] = []
        if a_pre["_is_m"] != t_pre["_is_m"]:
            return patterns, insights

        comm_flag = "m" if a_pre["_is_m"] else "g"
        part_a = str(a_pre.get("part_no") or "").strip()
        part_t = str(t_pre.get("part_no") or "").strip()

        # 1. Same-part sub-house / adjacent-house link (e.g. 160क <-> 160ख)
        if part_a and part_a == part_t and (not a_pre["_hg"]) and (not t_pre["_hg"]) and a_pre["_hk"] and t_pre["_hk"]:
            if a_pre["_hk"] != t_pre["_hk"]:
                sa, st = a_pre["_sn"], t_pre["_sn"]
                if (sa is None or st is None or abs(sa - st) <= 80) or (a_pre["_hs"] and a_pre["_hs"] == t_pre["_hs"]):
                    ka, kb = sorted((a_pre["_hk"], t_pre["_hk"]))
                    patterns.append(("house_link", ka, kb, f"{part_a}|{comm_flag}"))
                    insights.append(f"मकान '{a_pre.get('house_no')}' ↔ '{t_pre.get('house_no')}' पारिवारिक जुड़ाव")

        # 1b. Guardian-Scoped House Bridge + Rare Guardian Rule (e.g. 'श्री गोपाल' across houses 65 <-> 76ब even when s_diff > 80)
        if (
            part_a
            and part_a == part_t
            and (not a_pre["_hg"])
            and (not t_pre["_hg"])
            and a_pre["_hk"]
            and t_pre["_hk"]
            and a_pre["_hk"] != t_pre["_hk"]
            and not _caste_conflict(a_pre, t_pre)
        ):
            rr_a = _raw_rel_norm(a_pre.get("relation_name"))
            rr_t = _raw_rel_norm(t_pre.get("relation_name"))
            both_parent_rel = ("पिता" in a_pre["_rt"] and "पिता" in t_pre["_rt"]) or ("माता" in a_pre["_rt"] and "माता" in t_pre["_rt"])
            if both_parent_rel and rr_a and rr_a == rr_t:
                hk_lo, hk_hi = sorted((a_pre["_hk"], t_pre["_hk"]))
                patterns.append(("guardian_house_bridge", rr_a, f"{hk_lo}|{hk_hi}", f"{part_a}|{comm_flag}"))
                insights.append(f"अभिभावक '{a_pre.get('relation_name')}' हेतु मकान '{a_pre.get('house_no')}' ↔ '{t_pre.get('house_no')}' सेतु")

                # Check empirical rarity in this booth before promoting to rare_guardian_link
                is_distinctive_token = bool(
                    (_has_honorific_prefix(a_pre.get("relation_name")) and len(rr_a.split()) >= 2)
                    or (len(a_pre["_nr"].split()) >= 2 and _fam_norm(a_pre["_nr"].split()[-1]) not in _COMMON_GENERIC_TOKENS)
                )
                if is_distinctive_token:
                    is_rare_in_part = True
                    try:
                        a_asm = (a_pre.get("assembly") or "").strip()
                        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as vconn:
                            q_sql = "SELECT relation_name, house_no, is_muslim, voter_surname, name FROM voters WHERE " + ("assembly = ? AND " if a_asm else "") + "part_no = ?;"
                            q_p = [a_asm, part_a] if a_asm else [part_a]
                            p_rows = vconn.execute(q_sql, q_p).fetchall()
                            matched_houses: Set[str] = set()
                            matched_cnt = 0
                            for pr in p_rows:
                                if _raw_rel_norm(pr["relation_name"]) == rr_a:
                                    matched_cnt += 1
                                    phk = normalize_house_key(pr["house_no"])
                                    if phk:
                                        matched_houses.add(phk)
                            if matched_cnt > 6 or len(matched_houses) > 3:
                                is_rare_in_part = False
                    except Exception:
                        pass
                    if is_rare_in_part:
                        patterns.append(("rare_guardian_link", rr_a, part_a, comm_flag))
                        insights.append(f"विशेष दुर्लभ नाम '{a_pre.get('relation_name')}' नियम सक्रिय")

        # 2. OCR / spelling equivalence on name or guardian name
        seen_alias: Set[Tuple[str, str]] = set()
        alias_cands = [
            (a_pre["_nr"], t_pre["_nr"]),
            (a_pre["_nr"], t_pre["_nf"]),
            (t_pre["_nr"], a_pre["_nf"]),
        ]
        for s1, s2 in alias_cands:
            if not s1 or not s2 or s1 == s2 or min(len(s1), len(s2)) < 3:
                continue
            ka, kb = sorted((s1, s2))
            if (ka, kb) in seen_alias:
                continue
            w1, w2 = s1.split(), s2.split()
            ratio = SequenceMatcher(None, s1, s2).ratio()
            first_match = bool(w1 and w2 and (w1[0] == w2[0] or SequenceMatcher(None, w1[0], w2[0]).ratio() >= 0.72))
            if ratio >= 0.58 or first_match:
                seen_alias.add((ka, kb))
                patterns.append(("name_alias", ka, kb, comm_flag))
                insights.append(f"वर्तनी समानता '{s1}' ↔ '{s2}'")

        # 3. Surname bridge (when same house or close guardian match across differing surnames)
        sur_a = a_pre["_sur"] or a_pre["_rsur"]
        sur_t = t_pre["_sur"] or t_pre["_rsur"]
        if sur_a and sur_t and sur_a != sur_t:
            same_h = (part_a == part_t and (not a_pre["_hg"]) and a_pre["_hk"] == t_pre["_hk"])
            rel_sim = SequenceMatcher(None, a_pre["_nr"], t_pre["_nr"]).ratio() if (a_pre["_nr"] and t_pre["_nr"]) else 0.0
            if same_h or rel_sim >= 0.72:
                sa, sb = sorted((sur_a, sur_t))
                patterns.append(("surname_bridge", sa, sb, comm_flag))
                insights.append(f"उपनाम सेतु '{sur_a}' ↔ '{sur_t}'")

        return patterns, insights

    @classmethod
    def _get_learned_positive_context(cls, db_id: Optional[str]) -> Dict[str, Any]:
        db_key = cls._resolve_db_key(db_id)
        house_links: Set[Tuple[str, str, str, str]] = set()
        name_aliases: Set[Tuple[str, str, str]] = set()
        surname_bridges: Set[Tuple[str, str, str]] = set()
        guardian_house_bridges: Set[Tuple[str, str, str, str, str]] = set()
        rare_guardian_links: Set[Tuple[str, str, str]] = set()
        rejected_rare_guardians: Set[Tuple[str, str, str]] = set()
        try:
            with cls._get_feedback_conn() as conn:
                rows = conn.execute(
                    """
                    SELECT pattern_type, key_a, key_b, extra_ctx, confirm_count, reject_count
                    FROM learned_positive_patterns
                    WHERE db_id = ?;
                    """,
                    (db_key,),
                ).fetchall()
                for r in rows:
                    ptype = r["pattern_type"]
                    ka, kb, ctx = r["key_a"], r["key_b"], r["extra_ctx"] or ""
                    conf = int(r["confirm_count"] or 0)
                    rej = int(r["reject_count"] or 0)
                    if ptype == "rare_guardian_link":
                        if rej >= conf:
                            rejected_rare_guardians.add((kb, ctx, ka))
                        else:
                            rare_guardian_links.add((kb, ctx, ka))
                        continue
                    if conf <= rej:
                        continue
                    if ptype == "house_link" and "|" in ctx:
                        part_no, comm = ctx.split("|", 1)
                        house_links.add((part_no, comm, ka, kb))
                    elif ptype == "guardian_house_bridge" and "|" in ctx and "|" in kb:
                        part_no, comm = ctx.split("|", 1)
                        hk_lo, hk_hi = kb.split("|", 1)
                        guardian_house_bridges.add((part_no, comm, ka, hk_lo, hk_hi))
                    elif ptype == "name_alias":
                        name_aliases.add((ctx, ka, kb))
                    elif ptype == "surname_bridge" and (conf - rej) >= 2:
                        surname_bridges.add((ctx, ka, kb))
        except Exception:
            pass
        return {
            "house_links": house_links,
            "name_aliases": name_aliases,
            "surname_bridges": surname_bridges,
            "guardian_house_bridges": guardian_house_bridges,
            "rare_guardian_links": rare_guardian_links,
            "rejected_rare_guardians": rejected_rare_guardians,
        }

    @classmethod
    def _get_inclusion_records(cls, db_id: Optional[str], anchor_ids: List[int]) -> List[Dict[str, Any]]:
        if not anchor_ids:
            return []
        db_key = cls._resolve_db_key(db_id)
        try:
            ph = ",".join("?" for _ in anchor_ids)
            with cls._get_feedback_conn() as conn:
                rows = conn.execute(
                    f"""
                    SELECT target_voter_id, scope, relation_hint, match_reason
                    FROM family_inclusions
                    WHERE db_id = ? AND anchor_voter_id IN ({ph})
                    ORDER BY id ASC;
                    """,
                    [db_key, *[int(x) for x in anchor_ids]],
                ).fetchall()
                seen_t: Set[int] = set()
                out: List[Dict[str, Any]] = []
                for r in rows:
                    tid = int(r["target_voter_id"])
                    if tid not in seen_t:
                        seen_t.add(tid)
                        out.append(dict(r))
                return out
        except Exception:
            return []

    @classmethod
    def add_family_member(
        cls,
        anchor_voter_id: int,
        target_voter_id: int,
        db_id: Optional[str] = None,
        relation_hint: str = "",
        reporter_mode: str = "user",
        added_by: str = "",
        is_public: bool = False,
    ) -> Dict[str, Any]:
        """Safely links a missed voter into a family and trains Local AI positive patterns."""
        if int(anchor_voter_id) == int(target_voter_id):
            raise ValueError("मुख्य मतदाता पहले से ही इस परिवार में शामिल है।")

        db_key = cls._resolve_db_key(db_id)
        anchor_raw = VoterDatabase.get_voter_by_id(int(anchor_voter_id), is_public=is_public, db_id=db_id)
        target_raw = VoterDatabase.get_voter_by_id(int(target_voter_id), is_public=is_public, db_id=db_id)
        if not anchor_raw or not target_raw:
            raise ValueError("मतदाता रिकॉर्ड डेटाबेस में उपलब्ध नहीं है अथवा गोपनीयता प्रतिबंधों के अधीन है।")

        if is_public:
            restrictions = PrivacyManager.get_active_restrictions()
            if _is_blocked_by_privacy(target_raw, restrictions):
                raise ValueError("यह मतदाता गोपनीयता प्रतिबंधों के अधीन है।")

        a_asm = (anchor_raw.get("assembly") or "").strip()
        t_asm = (target_raw.get("assembly") or "").strip()
        if a_asm and t_asm and a_asm != t_asm:
            raise ValueError("सुरक्षा जाँच: अलग-अलग विधानसभा क्षेत्र के मतदाताओं को एक परिवार में नहीं जोड़ा जा सकता।")

        a_pre = _prep_voter(anchor_raw)
        t_pre = _prep_voter(target_raw)
        if a_pre["_is_m"] != t_pre["_is_m"]:
            raise ValueError("सुरक्षा जाँच: दोनों मतदाताओं का समुदाय मेल नहीं खा रहा है, इसलिए इन्हें जोड़ा नहीं जा सकता।")

        a_part = str(anchor_raw.get("part_no") or "").strip()
        t_part = str(target_raw.get("part_no") or "").strip()
        scope = "same_part" if (a_part == t_part) else "cross_part"

        clean_hint = (relation_hint or "").strip()
        reason_txt = (
            f"👤 यूज़र द्वारा जोड़ा गया ({clean_hint or 'परिजन'}) • लोकल AI प्रशिक्षित"
            if scope == "same_part"
            else f"भाग {t_part} • 👤 यूज़र द्वारा जोड़ा गया ({clean_hint or 'परिजन'}) • लोकल AI प्रशिक्षित"
        )

        h_core = a_pre["_cn"] or a_pre["_fn"]
        t_core = t_pre["_cn"] or t_pre["_fn"]
        tr_core = t_pre["_cr"] or t_pre["_fr"]
        ar_core = a_pre["_cr"] or a_pre["_fr"]
        now_iso = datetime.now().isoformat()

        patterns, insights = cls._extract_learning_patterns(a_pre, t_pre, db_id=db_id)

        with cls._get_feedback_conn() as conn:
            # 1. Remove any prior exclusion for this pair
            conn.execute(
                "DELETE FROM family_exclusions WHERE db_id = ? AND ((anchor_voter_id = ? AND target_voter_id = ?) OR (anchor_voter_id = ? AND target_voter_id = ?));",
                (db_key, int(anchor_voter_id), int(target_voter_id), int(target_voter_id), int(anchor_voter_id)),
            )
            # 2. Soften prior negative generalization if any
            if h_core and t_core:
                conn.execute(
                    "UPDATE learned_negative_pairs SET reject_count = MAX(0, reject_count - 1), updated_at = ? WHERE db_id = ? AND ((hub_core = ? AND target_core = ?) OR (hub_core = ? AND target_core = ?));",
                    (now_iso, db_key, h_core, t_core, t_core, h_core),
                )
            # 3. Insert symmetric persistent inclusions
            conn.execute(
                """
                INSERT INTO family_inclusions
                    (db_id, anchor_voter_id, target_voter_id, scope, relation_hint, match_reason, hub_core, target_core, target_rel_core, reporter_mode, added_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(db_id, anchor_voter_id, target_voter_id) DO UPDATE SET
                    scope = excluded.scope,
                    relation_hint = excluded.relation_hint,
                    match_reason = excluded.match_reason,
                    reporter_mode = excluded.reporter_mode,
                    added_by = excluded.added_by,
                    created_at = excluded.created_at;
                """,
                (db_key, int(anchor_voter_id), int(target_voter_id), scope, clean_hint, reason_txt, h_core, t_core, tr_core, reporter_mode, added_by, now_iso),
            )
            conn.execute(
                """
                INSERT INTO family_inclusions
                    (db_id, anchor_voter_id, target_voter_id, scope, relation_hint, match_reason, hub_core, target_core, target_rel_core, reporter_mode, added_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(db_id, anchor_voter_id, target_voter_id) DO NOTHING;
                """,
                (db_key, int(target_voter_id), int(anchor_voter_id), scope, "जोड़ा गया परिजन", f"👤 {anchor_raw.get('name', '')} के परिवार से जुड़ा • लोकल AI प्रशिक्षित", t_core, h_core, ar_core, reporter_mode, added_by, now_iso),
            )
            # 4. Train learned positive patterns for future automatic matching
            for ptype, ka, kb, ctx in patterns:
                conn.execute(
                    """
                    INSERT INTO learned_positive_patterns
                        (db_id, pattern_type, key_a, key_b, extra_ctx, confirm_count, reject_count, updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, 0, ?)
                    ON CONFLICT(db_id, pattern_type, key_a, key_b, extra_ctx) DO UPDATE SET
                        confirm_count = learned_positive_patterns.confirm_count + 1,
                        updated_at = excluded.updated_at;
                    """,
                    (db_key, ptype, ka, kb, ctx, now_iso),
                )
            conn.commit()

        ai_msg = (
            f"🤖 लोकल AI ने सीखा: {' व '.join(insights[:2])} — भविष्य के मिलान हेतु प्रशिक्षित!"
            if insights
            else f"🤖 लोकल AI ने '{target_raw.get('name', '')}' का जुड़ाव याद कर लिया है — भविष्य की खोजों में स्वतः जुड़ेगा!"
        )
        return {
            "success": True,
            "anchor_voter_id": int(anchor_voter_id),
            "target_voter_id": int(target_voter_id),
            "target_name": target_raw.get("name", ""),
            "scope": scope,
            "patterns_learned": len(patterns),
            "ai_insight": ai_msg,
        }

    @classmethod
    def search_family_candidates(
        cls,
        anchor_voter_id: int,
        name_query: str = "",
        relation_query: str = "",
        relation_hint: str = "",
        query: str = "",
        db_id: Optional[str] = None,
        is_public: bool = False,
        limit: int = 15,
    ) -> Dict[str, Any]:
        """
        Safely searches eligible same-assembly & same-community voters who can be added to a family.
        Supports dual search (name + relation_name), and when relation_name is left blank,
        proactively probes each existing family member's first name one-by-one using practical relation & age rules.
        """
        clean_name = (name_query or query or "").strip()
        clean_rel = (relation_query or "").strip()
        clean_hint = (relation_hint or "").strip()
        if not clean_name and not clean_rel:
            return {"candidates": [], "searched_first_names": [], "mode": "empty"}

        anchor_raw = VoterDatabase.get_voter_by_id(int(anchor_voter_id), is_public=is_public, db_id=db_id)
        if not anchor_raw:
            return {"candidates": [], "searched_first_names": [], "mode": "not_found"}

        restrictions = PrivacyManager.get_active_restrictions() if is_public else {"enabled": False}
        a_pre = _prep_voter(anchor_raw)
        a_asm = (anchor_raw.get("assembly") or "").strip()
        a_part = str(anchor_raw.get("part_no") or "").strip()
        loc_town = extract_locality_info(anchor_raw.get("polling_station"), anchor_raw.get("section_no")).get("primary_town", "")
        town_norm = normalize_devanagari(loc_town) if loc_town else ""

        existing_fam = cls.find_voter_family(
            voter_id=int(anchor_voter_id),
            db_id=db_id,
            is_public=is_public,
            redact_caste=is_public,
            include_cross_part=True,
            include_tree=False,
        ) or {}
        already_ids: Set[int] = {int(anchor_voter_id)}
        family_pre_list: List[Dict[str, Any]] = [a_pre]
        for grp in ("same_part_members", "cross_part_members"):
            for m in existing_fam.get(grp) or []:
                mid = int(m["id"])
                if mid not in already_ids:
                    already_ids.add(mid)
                    family_pre_list.append(_prep_voter(m))

        # Collect ordered unique first names & guardian first names from family for blank-guardian probing
        searched_first_names: List[str] = []
        seen_fn: Set[str] = set()

        def _push_fn(raw_tok: str, display_tok: str = ""):
            if raw_tok and len(raw_tok) >= 2 and raw_tok not in seen_fn:
                seen_fn.add(raw_tok)
                searched_first_names.append(display_tok or raw_tok)

        if not clean_rel:
            for fm in family_pre_list:
                raw_name_tok = (clean_and_normalize_name(fm.get("name")) or "").split()
                raw_rel_tok = (clean_and_normalize_name(fm.get("relation_name")) or "").split()
                if clean_hint in ("भाई / बहन", "पिता / माता"):
                    if fm.get("_rfw"):
                        _push_fn(fm["_rfw"], raw_rel_tok[0] if raw_rel_tok else fm["_rfw"])
                    if fm.get("_fw"):
                        _push_fn(fm["_fw"], raw_name_tok[0] if raw_name_tok else fm["_fw"])
                else:
                    if fm.get("_fw"):
                        _push_fn(fm["_fw"], raw_name_tok[0] if raw_name_tok else fm["_fw"])
                    if fm.get("_rfw"):
                        _push_fn(fm["_rfw"], raw_rel_tok[0] if raw_rel_tok else fm["_rfw"])

        n_norm = normalize_devanagari(clean_and_normalize_name(clean_name) or clean_name) if clean_name else ""
        n_pk = get_phonetic_key(clean_and_normalize_name(clean_name) or clean_name) if clean_name else ""
        n_upper = clean_name.upper() if clean_name else ""
        n_digits = clean_name if clean_name.isdigit() else ""

        r_norm = normalize_devanagari(clean_and_normalize_name(clean_rel) or clean_rel) if clean_rel else ""
        r_pk = get_phonetic_key(clean_and_normalize_name(clean_rel) or clean_rel) if clean_rel else ""

        select_cols = """
            id, serial_no, name, relation_type, relation_name,
            house_no, age, gender, epic_no, assembly, part_no,
            polling_station, section_no, is_deleted, is_muslim
        """
        sql_where: List[str] = []
        params: List[Any] = []

        if clean_name:
            clause = "(name LIKE ? OR epic_no LIKE ? OR name_phonetic LIKE ?"
            params.extend([f"%{clean_name}%", f"%{n_upper}%", f"%{n_pk}%"])
            if n_digits:
                clause += " OR serial_no = ?"
                params.append(int(n_digits))
            clause += ")"
            sql_where.append(clause)

        if clean_rel:
            sql_where.append("(relation_name LIKE ? OR rel_phonetic LIKE ?)")
            params.extend([f"%{clean_rel}%", f"%{r_pk}%"])

        if a_asm:
            sql_where.append("assembly = ?")
            params.append(a_asm)

        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                SELECT {select_cols}
                FROM voters
                WHERE {" AND ".join(sql_where)}
                ORDER BY CASE WHEN part_no = ? THEN 0 ELSE 1 END, serial_no ASC
                LIMIT 220;
                """,
                [*params, a_part],
            )
            raw_rows = [dict(r) for r in cur.fetchall()]
            seen_r = {r["id"] for r in raw_rows}

            # Fallback scan in same part using normalized Devanagari so matra/spelling variants never miss
            if len(raw_rows) < 30 and (n_norm or r_norm):
                part_sql = "SELECT " + select_cols + " FROM voters WHERE " + ("assembly = ? AND " if a_asm else "") + "part_no = ? ORDER BY serial_no ASC;"
                part_params = [a_asm, a_part] if a_asm else [a_part]
                cur.execute(part_sql, part_params)
                for r in cur.fetchall():
                    rd = dict(r)
                    if rd["id"] in seen_r:
                        continue
                    rn = normalize_devanagari(clean_and_normalize_name(rd.get("name")) or "")
                    rr = normalize_devanagari(clean_and_normalize_name(rd.get("relation_name")) or "")
                    ok_n = (not n_norm) or (n_norm in rn)
                    ok_r = (not r_norm) or (r_norm in rr)
                    if ok_n and ok_r:
                        raw_rows.append(rd)
                        seen_r.add(rd["id"])

            # When relation_name is blank, also pull assembly-wide candidates pairing name + each family first name!
            if (not clean_rel) and clean_name and searched_first_names:
                probe_pks = []
                for fn_tok in seen_fn:
                    fpk = get_phonetic_key(fn_tok)
                    if fpk and len(fpk) >= 2:
                        probe_pks.append(fpk)
                if probe_pks:
                    or_parts = []
                    ex_params: List[Any] = [f"%{clean_name}%", f"%{n_pk}%"]
                    for fn_tok in list(seen_fn)[:10]:
                        or_parts.append("relation_name LIKE ? OR rel_phonetic LIKE ?")
                        ex_params.extend([f"%{fn_tok}%", f"%{get_phonetic_key(fn_tok)}%"])
                    if or_parts:
                        asm_sql = ("assembly = ? AND " if a_asm else "")
                        q_ex = f"""
                            SELECT {select_cols}
                            FROM voters
                            WHERE {asm_sql} (name LIKE ? OR name_phonetic LIKE ?)
                              AND ({" OR ".join(or_parts)})
                            ORDER BY CASE WHEN part_no = ? THEN 0 ELSE 1 END, serial_no ASC
                            LIMIT 120;
                        """
                        p_ex = ([a_asm] if a_asm else []) + ex_params + [a_part]
                        cur.execute(q_ex, p_ex)
                        for r in cur.fetchall():
                            rd = dict(r)
                            if rd["id"] not in seen_r:
                                raw_rows.append(rd)
                                seen_r.add(rd["id"])

        n_fam = _fam_norm(clean_name) if clean_name else ""
        n_fam_toks = n_fam.split()
        r_fam = _fam_norm(clean_rel) if clean_rel else ""
        r_fam_toks = r_fam.split()

        def _query_matches_field(q_fam_str: str, q_toks: List[str], field_fam: str) -> bool:
            if not q_fam_str:
                return True
            if not field_fam:
                return False
            if q_fam_str in field_fam:
                return True
            f_toks = field_fam.split()
            for qt in q_toks:
                q_pk = get_phonetic_key(qt)
                tok_ok = False
                for ft in f_toks:
                    if qt == ft or (len(qt) >= 3 and (ft.startswith(qt) or qt.startswith(ft))):
                        tok_ok = True
                        break
                    if q_pk and len(q_pk) >= 2 and get_phonetic_key(ft) == q_pk:
                        tok_ok = True
                        break
                    if min(len(qt), len(ft)) >= 3 and SequenceMatcher(None, qt, ft).ratio() >= 0.78:
                        tok_ok = True
                        break
                if not tok_ok:
                    return False
            return True

        def _first_match(a_tok: str, b_tok: str) -> bool:
            if not a_tok or not b_tok or min(len(a_tok), len(b_tok)) < 2:
                return False
            if a_tok == b_tok:
                return True
            if a_tok.startswith(b_tok) or b_tok.startswith(a_tok):
                return min(len(a_tok), len(b_tok)) >= 3
            return SequenceMatcher(None, a_tok, b_tok).ratio() >= 0.78

        scored_matched: List[Tuple[int, Dict[str, Any]]] = []
        scored_fallback: List[Tuple[int, Dict[str, Any]]] = []
        for rd in raw_rows:
            if int(rd["id"]) in already_ids:
                continue
            if is_public and _is_blocked_by_privacy(rd, restrictions):
                continue
            cand_pre = _prep_voter(rd)
            if cand_pre["_is_m"] != a_pre["_is_m"]:
                continue

            is_serial_hit = bool(n_digits and str(rd.get("serial_no") or "") == n_digits)
            is_epic_hit = bool(n_upper and len(n_upper) >= 4 and n_upper in str(rd.get("epic_no") or "").strip().upper())

            # Strict candidate name check (prevents 'TL' substring from returning 'शीतल'/'शकुन्तला'/'अतुल'/'दिलीप' for 'डोली')
            if clean_name and not is_serial_hit and not is_epic_hit:
                if not _query_matches_field(n_fam, n_fam_toks, cand_pre["_nf"]):
                    continue
            if clean_rel:
                if not _query_matches_field(r_fam, r_fam_toks, cand_pre["_nr"]):
                    continue

            c_rn = normalize_devanagari(clean_and_normalize_name(rd.get("name")) or "")
            c_rr = normalize_devanagari(clean_and_normalize_name(rd.get("relation_name")) or "")
            c_part = str(rd.get("part_no") or "").strip()
            same_part = (c_part == a_part)
            same_town = bool(town_norm and town_norm in normalize_devanagari(rd.get("polling_station") or ""))
            scope_lbl = "समान भाग" if same_part else ("समान नगर/ग्राम" if same_town else "अन्य भाग")
            same_real_house = (not a_pre["_hg"]) and (not cand_pre["_hg"]) and bool(a_pre["_hk"]) and (cand_pre["_hk"] == a_pre["_hk"]) and same_part

            score = 300 if same_part else (160 if same_town else 30)
            if same_real_house:
                score += 80
            if is_serial_hit and same_part:
                score += 180
            if is_epic_hit:
                score += 240
            if n_norm and n_norm in c_rn:
                score += 90 if c_rn.startswith(n_norm) else 45

            match_hint = ""
            matched_family_probe = False
            if clean_rel:
                matched_family_probe = True
                if r_norm and r_norm in c_rr:
                    score += 180
                    match_hint = f"✓ नाम व अभिभावक '{rd.get('relation_name')}' सटीक मिलान"
                else:
                    score += 150
                    match_hint = f"✓ अभिभावक '{rd.get('relation_name')}' मिलान"
            else:
                # Practical Relation & Age + Family Member First-Name matching one-by-one!
                c_age = cand_pre["_age"]
                c_gen = str(rd.get("gender") or "")
                c_rt = cand_pre["_rt"]
                best_rel_bonus = -999
                best_rel_txt = ""

                for fm in family_pre_list:
                    m_age = fm["_age"]
                    m_gen = str(fm.get("gender") or "")
                    m_fw = fm["_fw"]
                    m_rfw = fm["_rfw"]
                    m_name = fm.get("name") or ""

                    # 1. Spouse check: cand lists family member's first name as पति/पत्नी
                    if _first_match(cand_pre["_rfw"], m_fw) and ("पति" in c_rt or not c_rt):
                        opp_gen = (not c_gen or not m_gen or c_gen != m_gen)
                        age_gap = abs(c_age - m_age) if (c_age and m_age) else 5
                        if opp_gen and age_gap <= 18:
                            pts = 260 + (120 if clean_hint in ("पति-पत्नी", "पुत्रवधू") else 0) - age_gap
                            if clean_hint == "पुत्रवधू" and c_gen == "महिला" and m_age and c_age and (m_age >= c_age - 5):
                                pts += 40
                            if pts > best_rel_bonus:
                                best_rel_bonus = pts
                                best_rel_txt = f"💑 '{m_name}' (प्रथम नाम, आयु {m_age or '--'}) से जीवनसाथी मिलान"

                    # 2. Child check: cand lists family member's first name as पिता/माता and is 14..55 yrs younger
                    if _first_match(cand_pre["_rfw"], m_fw) and ("पिता" in c_rt or "माता" in c_rt or "अन्य" in c_rt):
                        gap = (m_age - c_age) if (c_age and m_age) else 24
                        if 14 <= gap <= 55:
                            pts = 245 + (120 if clean_hint == "पुत्र / पुत्री" else 0)
                            if pts > best_rel_bonus:
                                best_rel_bonus = pts
                                best_rel_txt = f"👶 '{m_name}' (प्रथम नाम, आयु {m_age or '--'}) की संतान संभावित"

                    # 3. Parent check: cand's OWN first name matches family member's guardian first name and is 14..55 yrs older
                    if _first_match(cand_pre["_fw"], m_rfw) and ("पिता" in fm["_rt"] or "माता" in fm["_rt"] or "अन्य" in fm["_rt"]):
                        gap = (c_age - m_age) if (c_age and m_age) else 25
                        if 14 <= gap <= 55:
                            pts = 245 + (120 if clean_hint == "पिता / माता" else 0)
                            if pts > best_rel_bonus:
                                best_rel_bonus = pts
                                best_rel_txt = f"👴 '{m_name}' के अभिभावक ('{m_rfw}') व आयु से माता/पिता संभावित"

                    # 4. Sibling check: cand's guardian first name matches family member's guardian first name & age within 28 yrs
                    if _first_match(cand_pre["_rfw"], m_rfw) and (("पिता" in c_rt and "पिता" in fm["_rt"]) or ("माता" in c_rt and "माता" in fm["_rt"])):
                        age_gap = abs(c_age - m_age) if (c_age and m_age) else 5
                        if age_gap <= 28:
                            pts = 225 + (120 if clean_hint == "भाई / बहन" else 0) - age_gap
                            if pts > best_rel_bonus:
                                best_rel_bonus = pts
                                best_rel_txt = f"👥 '{m_name}' के अभिभावक ('{m_rfw}') के प्रथम नाम से सहोदर मिलान"

                if best_rel_bonus > 0:
                    score += best_rel_bonus
                    match_hint = best_rel_txt
                    matched_family_probe = True
                elif same_real_house or is_serial_hit or is_epic_hit:
                    matched_family_probe = True
                    if same_real_house:
                        match_hint = f"🏠 समान मकान नं० {rd.get('house_no')} में नाम मिलान"
                elif clean_hint:
                    if clean_hint == "पुत्रवधू" and c_gen and "महिला" not in c_gen:
                        score -= 220
                    elif clean_hint == "पुत्र / पुत्री" and a_pre["_age"] and c_age and (c_age - a_pre["_age"]) > 5:
                        score -= 120
                    elif clean_hint == "पिता / माता" and a_pre["_age"] and c_age and (a_pre["_age"] - c_age) > 5:
                        score -= 120

            cand_obj = {
                "id": int(rd["id"]),
                "serial_no": rd.get("serial_no"),
                "name": rd.get("name") or "",
                "relation_type": rd.get("relation_type") or "पिता",
                "relation_name": rd.get("relation_name") or "",
                "house_no": rd.get("house_no") or "",
                "age": rd.get("age"),
                "gender": rd.get("gender") or "",
                "epic_no": rd.get("epic_no") or "",
                "part_no": c_part,
                "assembly": rd.get("assembly") or "",
                "polling_station": rd.get("polling_station") or "",
                "is_deleted": bool(rd.get("is_deleted", 0)),
                "scope_label": scope_lbl,
                "match_hint": match_hint,
            }
            if matched_family_probe:
                scored_matched.append((score, cand_obj))
            elif same_part:
                cand_obj["match_hint"] = "⚠️ केवल नाम मिलान (पिता/पति का नाम दर्ज कर पुष्टि करें)"
                scored_fallback.append((score, cand_obj))

        if scored_matched:
            scored_matched.sort(key=lambda x: (-x[0], x[1].get("serial_no") or 999999))
            final_list = [item for _, item in scored_matched[:max(1, min(30, int(limit or 15)))]]
        else:
            scored_fallback.sort(key=lambda x: (-x[0], x[1].get("serial_no") or 999999))
            final_list = [item for _, item in scored_fallback[:min(5, max(1, int(limit or 15)))]]

        return {
            "candidates": final_list,
            "searched_first_names": searched_first_names[:10],
            "mode": "name_plus_rel" if clean_rel else "auto_relation_age_first_name",
        }

    @classmethod
    def record_family_feedback(
        cls,
        anchor_voter_id: int,
        target_voter_id: int,
        is_excluded: bool = True,
        db_id: Optional[str] = None,
        scope: str = "",
        reason: str = "",
        reporter_mode: str = "user",
    ) -> Dict[str, Any]:
        if int(anchor_voter_id) == int(target_voter_id):
            raise ValueError("मुख्य मतदाता को स्वयं की परिवार सूची से हटाया नहीं जा सकता।")

        db_key = cls._resolve_db_key(db_id)
        anchor_raw = VoterDatabase.get_voter_by_id(int(anchor_voter_id), is_public=False, db_id=db_id)
        target_raw = VoterDatabase.get_voter_by_id(int(target_voter_id), is_public=False, db_id=db_id)
        if not anchor_raw or not target_raw:
            raise ValueError("मतदाता रिकॉर्ड उपलब्ध नहीं है।")

        a_pre = _prep_voter(anchor_raw)
        t_pre = _prep_voter(target_raw)
        h_core = a_pre["_cn"] or a_pre["_fn"]
        t_core = t_pre["_cn"] or t_pre["_fn"]
        tr_core = t_pre["_cr"] or t_pre["_fr"]
        now_iso = datetime.now().isoformat()
        patterns, _ = cls._extract_learning_patterns(a_pre, t_pre, db_id=db_id)

        with cls._get_feedback_conn() as conn:
            if is_excluded:
                # Remove from manual inclusions if it was manually added earlier
                conn.execute(
                    "DELETE FROM family_inclusions WHERE db_id = ? AND ((anchor_voter_id = ? AND target_voter_id = ?) OR (anchor_voter_id = ? AND target_voter_id = ?));",
                    (db_key, int(anchor_voter_id), int(target_voter_id), int(target_voter_id), int(anchor_voter_id)),
                )
                conn.execute(
                    """
                    INSERT INTO family_exclusions
                        (db_id, anchor_voter_id, target_voter_id, scope, match_reason, hub_core, target_core, target_rel_core, reporter_mode, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(db_id, anchor_voter_id, target_voter_id) DO UPDATE SET
                        scope = excluded.scope,
                        match_reason = excluded.match_reason,
                        reporter_mode = excluded.reporter_mode,
                        created_at = excluded.created_at;
                    """,
                    (db_key, int(anchor_voter_id), int(target_voter_id), scope or "", reason or "", h_core, t_core, tr_core, reporter_mode, now_iso),
                )
                # Symmetric exclusion so viewing from target side does not re-link this pair
                conn.execute(
                    """
                    INSERT INTO family_exclusions
                        (db_id, anchor_voter_id, target_voter_id, scope, match_reason, hub_core, target_core, target_rel_core, reporter_mode, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(db_id, anchor_voter_id, target_voter_id) DO NOTHING;
                    """,
                    (db_key, int(target_voter_id), int(anchor_voter_id), scope or "", reason or "", t_core, h_core, a_pre["_cr"] or a_pre["_fr"], reporter_mode, now_iso),
                )
                if h_core and t_core:
                    conn.execute(
                        """
                        INSERT INTO learned_negative_pairs
                            (db_id, hub_core, target_core, target_rel_core, scope, reject_count, updated_at)
                        VALUES (?, ?, ?, ?, ?, 1, ?)
                        ON CONFLICT(db_id, hub_core, target_core, target_rel_core, scope) DO UPDATE SET
                            reject_count = learned_negative_pairs.reject_count + 1,
                            updated_at = excluded.updated_at;
                        """,
                        (db_key, h_core, t_core, tr_core, scope or "", now_iso),
                    )
                for ptype, ka, kb, ctx in patterns:
                    conn.execute(
                        """
                        UPDATE learned_positive_patterns
                        SET reject_count = reject_count + 1, updated_at = ?
                        WHERE db_id = ? AND pattern_type = ? AND key_a = ? AND key_b = ? AND extra_ctx = ?;
                        """,
                        (now_iso, db_key, ptype, ka, kb, ctx),
                    )
            else:
                conn.execute(
                    "DELETE FROM family_exclusions WHERE db_id = ? AND ((anchor_voter_id = ? AND target_voter_id = ?) OR (anchor_voter_id = ? AND target_voter_id = ?));",
                    (db_key, int(anchor_voter_id), int(target_voter_id), int(target_voter_id), int(anchor_voter_id)),
                )
                if h_core and t_core:
                    conn.execute(
                        "UPDATE learned_negative_pairs SET reject_count = MAX(0, reject_count - 1), updated_at = ? WHERE db_id = ? AND hub_core = ? AND target_core = ? AND target_rel_core = ? AND scope = ?;",
                        (now_iso, db_key, h_core, t_core, tr_core, scope or ""),
                    )
                for ptype, ka, kb, ctx in patterns:
                    conn.execute(
                        """
                        UPDATE learned_positive_patterns
                        SET confirm_count = confirm_count + 1, updated_at = ?
                        WHERE db_id = ? AND pattern_type = ? AND key_a = ? AND key_b = ? AND extra_ctx = ?;
                        """,
                        (now_iso, db_key, ptype, ka, kb, ctx),
                    )
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM family_exclusions WHERE db_id = ? AND anchor_voter_id = ?;",
                (db_key, int(anchor_voter_id)),
            ).fetchone()
            conn.commit()

        ai_msg = (
            f"🤖 लोकल AI प्रशिक्षित: '{target_raw.get('name', '')}' को परिवार से अलग किया गया और भविष्य के मिलान पैटर्न अपडेट कर दिए गए।"
            if is_excluded
            else f"🤖 लोकल AI प्रशिक्षित: '{target_raw.get('name', '')}' को पुनः परिवार में जोड़ा गया।"
        )
        return {
            "success": True,
            "anchor_voter_id": int(anchor_voter_id),
            "target_voter_id": int(target_voter_id),
            "is_excluded": bool(is_excluded),
            "total_excluded_for_anchor": int(cnt_row["cnt"]) if cnt_row else 0,
            "ai_insight": ai_msg,
        }

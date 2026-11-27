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
from typing import Dict, Any, List, Optional, Set, Tuple

from ..config import DATA_DIR
from .ai_search import get_phonetic_key, normalize_devanagari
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


def _fam_norm(text: Optional[str]) -> str:
    """Universal Devanagari normalization for kinship comparison (handles matras, nukta, sh/s, v/b, and nasal/anusvara)."""
    if not text:
        return ""
    base = normalize_devanagari(clean_and_normalize_name(text))
    if not base:
        return ""
    return _NASAL_CLUSTER_RE.sub("\u0902", base)


# Common generic name endings too frequent across an entire town (never stripped as surnames)
_COMMON_GENERIC_TOKENS: Set[str] = {
    _fam_norm(t) for t in (
        "कुमार", "कमार", "लाल", "सिंह", "सिह", "सिंग", "प्रसाद", "बरसाद", "राम", "रम",
        "चन्द", "चंद", "चन्द्र", "चंद्र", "देवी", "देबी", "शंकर", "बाबू", "किशोर", "राज",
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


def extract_locality_info(polling_station: Optional[str], section_no: Optional[str] = None) -> Dict[str, Any]:
    """Extracts the Nagar / Gram / Town locality token from polling_station (and fallback section_no)."""
    raw = str(polling_station or "").strip() or str(section_no or "").strip()
    if not raw:
        return {"primary_town": "", "tokens": []}

    s = re.sub(r"^\s*\d+\s*[-–:\.]+\s*", "", raw)
    s = re.sub(r"(?:क\s*[0\.०]?\s*न[0\.०]?|कमरा\s*न[ं\.०]?|room\s*no\.?)\s*[-:\.]?\s*\d*.*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[A-Za-z\u0900-\u097F]+[0०\.][A-Za-z\u0900-\u097F0०\.]*", " ", s)
    s = re.sub(r"[\d,\(\)\[\]\-–:/।॥०-९\.]+", " ", s)

    candidates: List[str] = []
    for w in s.split():
        w = w.strip()
        if len(w) < 3:
            continue
        if w.lower() in POLLING_STATION_STOPWORDS or normalize_devanagari(w) in POLLING_STATION_STOPWORDS:
            continue
        candidates.append(w)

    if not candidates and section_no:
        sec = re.sub(r"^\s*\d+\s*[-–:\.]*\s*", "", str(section_no))
        sec = re.sub(r"[\d,\(\)\[\]\-–:/।॥०-९\.]+", " ", sec)
        for w in sec.split():
            w = w.strip()
            if len(w) >= 3 and w.lower() not in POLLING_STATION_STOPWORDS and normalize_devanagari(w) not in POLLING_STATION_STOPWORDS:
                candidates.append(w)

    return {
        "primary_town": candidates[-1] if candidates else "",
        "tokens": candidates,
    }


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


def _same_house_ocr_match(
    rel_core: str,
    target_core: str,
    rel_type: str,
    s_diff: int,
    age_rel_holder: Optional[int],
    age_target: Optional[int],
) -> bool:
    """
    Universal OCR / clipped-syllable repair strictly scoped to residents of the SAME real house:
    - Adjacent spouse/parent missing syllable (e.g. 'मिकान्त' for 'मणिकांत'): s_diff <= 5, len >= 4, ordered subseq >= 0.70.
    - Parent-child matra/spelling drift (e.g. 'सुमीत्रा' vs 'सोमीत्र'): s_diff <= 20, age_diff >= 14, ratio >= 0.80.
    """
    if not rel_core or not target_core or min(len(rel_core), len(target_core)) < 4:
        return False
    shorter, longer = (rel_core, target_core) if len(rel_core) <= len(target_core) else (target_core, rel_core)

    if "पति" in rel_type:
        if age_rel_holder and age_target and abs(age_rel_holder - age_target) > 22:
            return False
        if s_diff <= 5:
            if shorter[0] == longer[0] and _is_ordered_subseq(shorter, longer) and (len(shorter) / len(longer)) >= 0.68:
                return True
            if SequenceMatcher(None, rel_core, target_core).ratio() >= 0.76:
                return True
        return False

    # Parent-child plausibility
    if age_rel_holder and age_target and (age_target - age_rel_holder) < 14:
        return False
    if s_diff <= 20 and SequenceMatcher(None, rel_core, target_core).ratio() >= 0.80:
        return True
    if s_diff <= 5 and shorter[0] == longer[0] and _is_ordered_subseq(shorter, longer) and (len(shorter) / len(longer)) >= 0.72:
        return True
    return False


def _kinship_pair(
    v1: Dict[str, Any],
    v2: Dict[str, Any],
    strict_cross_part: bool = False,
    cross_allow_one_core: bool = False,
) -> Tuple[bool, str, int]:
    """Evaluates familial relationship between two prepped voter dicts in O(1)."""
    if v1["_is_m"] != v2["_is_m"]:
        return False, "cross_community", 0

    same_house = (not v1["_hg"]) and (not v2["_hg"]) and bool(v1["_hs"]) and (v1["_hs"] == v2["_hs"])
    diff_real_house = (not v1["_hg"]) and (not v2["_hg"]) and bool(v1["_hs"]) and bool(v2["_hs"]) and (v1["_hs"] != v2["_hs"])
    s1, s2 = v1["_sn"], v2["_sn"]
    s_diff = abs(s1 - s2) if (s1 is not None and s2 is not None) else 9999

    # Distinct real house numbers + far serials indicate separate families even with identical common names
    if not strict_cross_part and diff_real_house and s_diff > 15:
        return False, "different_house", 0

    # Check conflicting distinct family surnames (e.g. शर्मा vs गुप्ता) for non-spouse links
    sur1 = v1["_sur"] or v1["_rsur"]
    sur2 = v2["_sur"] or v2["_rsur"]
    surname_conflict = bool(sur1 and sur2 and sur1 != sur2)

    allow_sur_drop = (not strict_cross_part) or same_house or cross_allow_one_core
    allow_ocr = same_house or (not strict_cross_part and s_diff <= 15)
    allow_one_core = same_house or (not strict_cross_part and s_diff <= 30) or cross_allow_one_core

    # Rule 1: v1 lists v2 as parent / spouse
    if v1["_fr"] and v2["_fn"]:
        ok, bonus = _strict_names_match(
            v1.get("relation_name"),
            v2.get("name"),
            allow_surname_drop=True,
            allow_fuzzy_ocr=allow_ocr,
            allow_one_token_core=allow_one_core,
        )
        if not ok and same_house and (not strict_cross_part) and v1["_rfw"] and v2["_fw"]:
            if len(v1["_rfw"]) >= 4 and v1["_rfw"] == v2["_fw"] and v1["_rc"] <= 2 and v2["_tc"] <= 2:
                ok, bonus = True, 4
        if not ok and same_house and (not strict_cross_part) and _same_house_ocr_match(
            v1["_cr"] or v1["_fr"], v2["_cn"] or v2["_fn"], v1["_rt"], s_diff, v1["_age"], v2["_age"]
        ):
            ok, bonus = True, 4
        if ok:
            rt1 = v1["_rt"]
            if "पति" in rt1:
                if strict_cross_part and surname_conflict and not same_house:
                    return False, "cross_spouse_surname_conflict", 0
                return True, "पति-पत्नी सम्बन्ध", 90 + min(6, bonus // 2)
            if v1["_age"] and v2["_age"] and (v2["_age"] - v1["_age"]) < 12:
                return False, "age_implausible", 0
            if surname_conflict and not same_house:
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
        if not ok and same_house and (not strict_cross_part) and v1["_fw"] and v2["_rfw"]:
            if len(v1["_fw"]) >= 4 and v1["_fw"] == v2["_rfw"] and v1["_tc"] <= 2 and v2["_rc"] <= 2:
                ok, bonus = True, 4
        if not ok and same_house and (not strict_cross_part) and _same_house_ocr_match(
            v2["_cr"] or v2["_fr"], v1["_cn"] or v1["_fn"], v2["_rt"], s_diff, v2["_age"], v1["_age"]
        ):
            ok, bonus = True, 4
        if ok:
            rt2 = v2["_rt"]
            if "पति" in rt2:
                if strict_cross_part and surname_conflict and not same_house:
                    return False, "cross_spouse_surname_conflict", 0
                return True, "पति-पत्नी सम्बन्ध", 90 + min(6, bonus // 2)
            if v1["_age"] and v2["_age"] and (v1["_age"] - v2["_age"]) < 12:
                return False, "age_implausible", 0
            if surname_conflict and not same_house:
                return False, "surname_conflict", 0
            lbl = "माता-संतान सम्बन्ध" if "माता" in rt2 else "पिता-संतान सम्बन्ध"
            return True, lbl, 88 + min(8, bonus // 2)

    # Rule 3 & 4: Shared Relation Name (Mother-Child via Husband/Father OR Siblings via identical Father/Mother)
    if v1["_fr"] and v2["_fr"]:
        if strict_cross_part and min(v1["_rc"], v2["_rc"]) < 2 and not same_house and not cross_allow_one_core:
            return False, "cross_part_single_token_rel", 0
        ok, bonus = _strict_names_match(
            v1.get("relation_name"),
            v2.get("relation_name"),
            allow_surname_drop=allow_sur_drop,
            allow_fuzzy_ocr=allow_ocr,
            allow_one_token_core=allow_one_core,
        )
        if ok:
            rt1, rt2 = v1["_rt"], v2["_rt"]
            if ("पति" in rt1 and "पिता" in rt2) or ("पिता" in rt1 and "पति" in rt2):
                if surname_conflict and not same_house:
                    return False, "surname_conflict", 0
                if strict_cross_part and not same_house and min(v1["_rc"], v2["_rc"]) < 2:
                    return False, "weak_cross_mother_child", 0
                if not same_house and s_diff > 25 and min(v1["_rc"], v2["_rc"]) < 2:
                    return False, "far_serial_single_token", 0
                return True, "माता-संतान (साझा पति/पिता)", 86 + min(8, bonus // 2)
            if "पिता" in rt1 and "पिता" in rt2:
                if surname_conflict and not same_house:
                    return False, "surname_conflict", 0
                if not same_house and s_diff > 25:
                    return False, "far_serial_sibling", 0
                return True, "सहोदर / एक ही पिता की संतान", 82 + min(8, bonus // 2)
            if "माता" in rt1 and "माता" in rt2:
                if not same_house and s_diff > 20:
                    return False, "far_serial_sibling", 0
                return True, "सहोदर (समान माता)", 80 + min(6, bonus // 2)

    return False, "", 0


def _infer_role_badge(anchor: Dict[str, Any], member: Dict[str, Any], match_reason: str) -> str:
    if member["id"] == anchor["id"]:
        return "चयनित मतदाता"

    a_rt = anchor["_rt"]
    m_rt = member["_rt"]
    m_gen = str(member.get("gender") or "")
    same_h = (not anchor["_hg"]) and (not member["_hg"]) and anchor["_hs"] == member["_hs"]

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
    ):
        excl = excluded_ids or set()
        while queue and len(visited) < max_same_part:
            curr, hop = queue.popleft()
            if hop >= 4:
                continue

            shortlist_ids: Set[int] = set()
            local_cands: List[Dict[str, Any]] = []

            def _add_cand(obj: Dict[str, Any]):
                oid = obj["id"]
                if oid not in visited and oid not in excl and oid not in shortlist_ids:
                    shortlist_ids.add(oid)
                    local_cands.append(obj)

            if not curr["_hg"] and curr["_hs"] and len(by_house[curr["_hs"]]) <= 45:
                for obj in by_house[curr["_hs"]]:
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

            known_real_stems = {
                v["voter"]["_hs"] for v in visited.values()
                if (not v["voter"]["_hg"]) and v["voter"]["_hs"] and v["hop"] <= 1
            }

            for cand in local_cands:
                cid = cand["id"]
                if cid in visited or len(visited) >= max_same_part:
                    continue

                related, reason, conf = _kinship_pair(curr, cand, strict_cross_part=False)
                if not related:
                    continue

                same_h = (not curr["_hg"]) and (not cand["_hg"]) and curr["_hs"] == cand["_hs"]
                s_diff = abs(curr_sn - cand["_sn"]) if (curr_sn is not None and cand["_sn"] is not None) else 9999

                # Prevent multi-hop jumping across distinct real house stems
                if (not cand["_hg"]) and cand["_hs"]:
                    if (not anchor_rec["_hg"]) and anchor_rec["_hs"] and cand["_hs"] != anchor_rec["_hs"] and s_diff > 15:
                        continue
                    if hop >= 1 and known_real_stems and cand["_hs"] not in known_real_stems and s_diff > 15:
                        continue

                # Prevent anchor with missing house_no from jumping across unrelated houses on weak surname-drop matches
                exact_direct = (
                    _strict_names_match(curr.get("relation_name"), cand.get("name"), False, False)[0]
                    or _strict_names_match(cand.get("relation_name"), curr.get("name"), False, False)[0]
                )
                if anchor_rec["_hg"] and (not cand["_hg"]) and s_diff > 30 and not exact_direct:
                    if anchor_rec["_sur"] and not (cand["_sur"] == anchor_rec["_sur"] or cand["_rsur"] == anchor_rec["_sur"]):
                        continue

                if (not curr["_hg"]) and (not cand["_hg"]) and not same_h and s_diff > 15:
                    if min(curr["_tc"], cand["_tc"]) == 1 and curr["_fn"] != cand["_fr"]:
                        continue

                if same_h:
                    conf = min(100, conf + 4)
                    reason = f"{reason} • समान मकान नं० {cand.get('house_no')}"
                elif s_diff <= 10:
                    conf = min(99, conf + 2)

                if hop >= 1 and visited[curr["id"]]["role_badge"] == "पुत्र" and "पति-पत्नी" in reason:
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
                }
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
    def find_voter_family(
        cls,
        voter_id: int,
        db_id: Optional[str] = None,
        is_public: bool = False,
        redact_caste: bool = False,
        max_same_part: int = 40,
        max_cross_part: int = 25,
        include_cross_part: bool = True,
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
                if not c["_hg"] and c["_hs"]:
                    by_house[c["_hs"]].append(c)
                if len(c["_fw"]) >= 2:
                    by_first_word[c["_fw"]].append(c)
                if len(c["_rfw"]) >= 2:
                    by_rel_first_word[c["_rfw"]].append(c)

            visited: Dict[int, Dict[str, Any]] = {
                anchor_rec["id"]: {
                    "voter": anchor_rec,
                    "hop": 0,
                    "confidence": 100,
                    "match_reason": "चयनित मुख्य मतदाता",
                    "role_badge": "चयनित मतदाता",
                }
            }

            # Step 0: Load persistent user/searcher exclusions & learned negative AI patterns
            direct_excluded_ids, learned_neg_sigs = cls._get_exclusion_context(db_id, anchor_raw["id"])

            # Step 1: Primary Same-Part Multi-Hop Kinship Graph
            queue = deque([(anchor_rec, 0)])
            cls._expand_same_part_bfs(
                queue, visited, same_part_candidates, anchor_rec,
                by_house, by_first_word, by_rel_first_word, max_same_part,
                excluded_ids=direct_excluded_ids,
            )

            # Propagate exclusions from verified household members (e.g., if brother excluded someone, respect across family)
            house_excluded_ids = cls._get_group_excluded_ids(db_id, list(visited.keys()))
            effective_excluded_ids = direct_excluded_ids | house_excluded_ids

            # ------------------------------------------------------------------
            # Step 2: Universal Same-House Contiguous Joint-Family Cohesion Pass
            # (Catches joint family branches > 15 voters whose bridging ancestor is absent
            #  from the electoral roll, while NEVER merging mixed-tenant/mixed-caste houses.)
            # ------------------------------------------------------------------
            if not anchor_rec["_hg"] and anchor_rec["_hs"] and len(by_house[anchor_rec["_hs"]]) <= 45:
                cluster = cls._contiguous_house_cluster(by_house[anchor_rec["_hs"]], anchor_rec)
                has_mixed_comm = any(c["_is_m"] != anchor_rec["_is_m"] for c in cluster)
                compat_cluster = [c for c in cluster if c["_is_m"] == anchor_rec["_is_m"] and c["id"] not in effective_excluded_ids]
                verified_in_cluster = [c for c in compat_cluster if c["id"] in visited]

                anchor_castes: Set[str] = {
                    e["voter"].get("caste_key")
                    for e in visited.values()
                    if e["voter"].get("caste_key")
                }
                all_cluster_castes: Set[str] = {
                    c.get("caste_key") for c in compat_cluster if c.get("caste_key")
                }
                family_surs: Set[str] = {
                    e["voter"]["_sur"] for e in visited.values() if e["voter"]["_sur"]
                } | {
                    e["voter"]["_rsur"] for e in visited.values() if e["voter"]["_rsur"]
                }

                coverage = len(verified_in_cluster) / max(1, len(compat_cluster))
                strong_joint_house = (len(verified_in_cluster) >= 2 and coverage >= 0.50)

                # Homogeneous joint block: single community, zero conflicting castes across entire block,
                # and significant caste/surname density across the block (>= 3 tagged & >= 25% of block)
                tagged_same_caste = sum(1 for c in compat_cluster if c.get("caste_key") and c.get("caste_key") in anchor_castes)
                is_homogeneous_joint = (
                    (not has_mixed_comm)
                    and len(compat_cluster) >= 3
                    and bool(anchor_castes)
                    and len(all_cluster_castes) == 1
                    and anchor_castes == all_cluster_castes
                    and tagged_same_caste >= 3
                    and (tagged_same_caste / max(1, len(compat_cluster))) >= 0.25
                )

                co_resident_added: List[Dict[str, Any]] = []
                for cand in compat_cluster:
                    cid = cand["id"]
                    if cid in visited or cid in effective_excluded_ids or len(visited) >= max_same_part:
                        continue

                    cand_ck = cand.get("caste_key")
                    cand_sur = cand["_sur"] or cand["_rsur"]
                    caste_conflict = bool(anchor_castes and cand_ck and cand_ck not in anchor_castes)
                    sur_conflict = bool(
                        family_surs and cand_sur and cand_sur not in family_surs
                        and "पति" not in cand["_rt"]
                        and caste_conflict
                    )
                    if caste_conflict or sur_conflict:
                        continue

                    cand_matches_fam = bool(
                        (cand_ck and cand_ck in anchor_castes)
                        or (cand_sur and cand_sur in family_surs)
                    )
                    if strong_joint_house or is_homogeneous_joint or (len(compat_cluster) <= 8 and cand_matches_fam):
                        visited[cid] = {
                            "voter": cand,
                            "hop": 2,
                            "confidence": 85 if cand_matches_fam else 80,
                            "match_reason": f"संयुक्त परिवार • समान मकान नं० ({cand.get('house_no')}) व निकट क्रमांक",
                            "role_badge": "परिजन (समान मकान)",
                        }
                        co_resident_added.append(cand)
                    elif len(compat_cluster) <= 12 and not caste_conflict:
                        s_diff = abs((anchor_rec["_sn"] or 0) - (cand["_sn"] or 0)) if (anchor_rec["_sn"] and cand["_sn"]) else 999
                        if s_diff <= 10 and cand_matches_fam:
                            visited[cid] = {
                                "voter": cand,
                                "hop": 2,
                                "confidence": 78,
                                "match_reason": f"समान मकान नं० ({cand.get('house_no')}) व निकट क्रमांक",
                                "role_badge": "परिजन (समान मकान)",
                            }
                            co_resident_added.append(cand)

                if co_resident_added:
                    cls._expand_same_part_bfs(
                        deque([(c, 2) for c in co_resident_added]),
                        visited, same_part_candidates, anchor_rec,
                        by_house, by_first_word, by_rel_first_word, max_same_part,
                        excluded_ids=effective_excluded_ids,
                    )

            # ------------------------------------------------------------------
            # Step 3: CROSS-PART NAGAR / GRAM FAMILY DISCOVERY
            # ------------------------------------------------------------------
            cross_entries_cands: List[Dict[str, Any]] = []
            if include_cross_part and primary_town:
                parts_map = cls._get_assembly_parts_map(conn, db_id, anchor_assembly)
                town_norm = normalize_devanagari(primary_town)
                for pno, pst in parts_map.items():
                    if pno == anchor_part:
                        continue
                    if town_norm and town_norm in normalize_devanagari(pst):
                        other_town_parts.append(pno)

                if other_town_parts and len(other_town_parts) <= 60:
                    pre_entries = sorted(
                        visited.values(),
                        key=lambda x: (x["hop"], x["voter"]["_sn"] if x["voter"]["_sn"] is not None else 999999),
                    )
                    anchor_pool = [e["voter"] for e in pre_entries if e["hop"] <= 2][:22]

                    family_surnames: Set[str] = {
                        e["voter"]["_sur"] for e in pre_entries if e["voter"]["_sur"]
                    } | {
                        e["voter"]["_rsur"] for e in pre_entries if e["voter"]["_rsur"]
                    }
                    family_house_keys: Set[str] = {
                        e["voter"]["_hk"] for e in pre_entries if (not e["voter"]["_hg"]) and e["voter"]["_hk"]
                    }
                    # Map already-known male/person names -> father names in same_part to block homonym collisions
                    known_fathers_by_person: Dict[str, List[str]] = defaultdict(list)
                    for e in pre_entries:
                        ev = e["voter"]
                        if "पिता" in ev["_rt"] and ev.get("relation_name"):
                            if ev["_cn"]:
                                known_fathers_by_person[ev["_cn"]].append(ev["relation_name"])
                            if ev["_fn"] and ev["_fn"] != ev["_cn"]:
                                known_fathers_by_person[ev["_fn"]].append(ev["relation_name"])

                    sur_pks: Set[str] = {get_phonetic_key(s) for s in family_surnames if s}

                    query_keys_ordered: List[str] = []
                    seen_qk: Set[str] = set()

                    def _push_qk(k: Optional[str]):
                        if k and k not in seen_qk:
                            seen_qk.add(k)
                            query_keys_ordered.append(k)

                    for m in anchor_pool:
                        for rv in (m.get("name", ""), m.get("relation_name", "")):
                            if not rv:
                                continue
                            clean_rv = clean_and_normalize_name(rv)
                            _push_qk(get_phonetic_key(clean_rv))

                    for m in anchor_pool:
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

                            is_generic_hub = (toks_rv[-1] in _COMMON_GENERIC_TOKENS)
                            if pk_core and not is_generic_hub:
                                for spk in sorted(sur_pks):
                                    if spk and not pk_core.endswith(" " + spk):
                                        _push_qk(f"{pk_core} {spk}")

                    all_keys = query_keys_ordered[:120]
                    if all_keys:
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
                        cross_seen: Set[int] = set(visited.keys()) | effective_excluded_ids

                        for r in cursor.fetchall():
                            raw_c = dict(r)
                            cid = raw_c["id"]
                            if cid in cross_seen:
                                continue
                            if is_public and _is_blocked_by_privacy(raw_c, restrictions):
                                continue
                            cand = _prep_voter(raw_c)
                            cand_sur = cand["_sur"] or cand["_rsur"]
                            cand_has_family_sur = bool(cand_sur and cand_sur in family_surnames)
                            same_h_cross = (not cand["_hg"]) and bool(cand["_hk"]) and (cand["_hk"] in family_house_keys)

                            # Homonym Guard: if candidate shares name with a verified same-part person
                            # who already has a DIFFERENT father in the list, reject homonym collision!
                            if "पिता" in cand["_rt"] and cand.get("relation_name"):
                                prev_fathers = known_fathers_by_person.get(cand["_cn"]) or known_fathers_by_person.get(cand["_fn"])
                                if prev_fathers and not any(
                                    _strict_names_match(pf, cand.get("relation_name"), True, True, True)[0]
                                    for pf in prev_fathers
                                ):
                                    continue

                            # Also block cross-part match if anchor family has no surnames and candidate has an unrelated surname without same house
                            if not family_surnames and cand_sur and not same_h_cross:
                                continue

                            best_match = None
                            for hub in anchor_pool:
                                # Learned negative feedback pattern guard
                                h_core = hub["_cn"] or hub["_fn"]
                                c_core = cand["_cn"] or cand["_fn"]
                                cr_core = cand["_cr"] or cand["_fr"]
                                if (h_core, c_core, cr_core) in learned_neg_sigs or (c_core, h_core, hub["_cr"] or hub["_fr"]) in learned_neg_sigs:
                                    continue

                                allow_cross_one_core = same_h_cross or (
                                    cand_has_family_sur and len(cand_sur or "") >= 4
                                )
                                related, reason, conf = _kinship_pair(
                                    hub, cand, strict_cross_part=True, cross_allow_one_core=allow_cross_one_core
                                )
                                if not related:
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
                                    if len(non_sur) >= 2 and non_sur[-1] in _COMMON_GENERIC_TOKENS and not cand_has_family_sur and not same_h_cross:
                                        return True
                                    return len(non_sur) < 2 and len(non_sur[0]) < 5

                                link_is_generic = _is_weak_link(core_words_a) or _is_weak_link(core_words_b)
                                if link_is_generic and not same_h_cross and not cand_has_family_sur:
                                    continue
                                if (len(core_words_a) < 2 or len(core_words_b) < 2) and not same_h_cross and not cand_has_family_sur:
                                    continue

                                if family_surnames and not cand_has_family_sur and not same_h_cross and cand_sur:
                                    continue

                                if same_h_cross:
                                    conf = min(98, conf + 6)
                                    reason = f"{reason} • समान मकान नं० {cand.get('house_no')}"
                                elif cand_has_family_sur:
                                    conf = min(96, conf + 3)

                                role_txt = _infer_role_badge(anchor_rec, cand, reason) if hub["id"] == anchor_rec["id"] else f"{hub.get('name')} से सम्बंधित"
                                if not best_match or conf > best_match["confidence"]:
                                    best_match = {
                                        "voter": cand,
                                        "confidence": conf,
                                        "match_reason": f"भाग {cand.get('part_no')} ({primary_town}) • {reason}",
                                        "role_badge": role_txt,
                                    }

                            if best_match:
                                cross_seen.add(cid)
                                cross_part_entries.append(best_match)
                                cross_entries_cands.append(cand)
                                if len(cross_part_entries) >= max_cross_part:
                                    break

            # Step 3b: Reverse Same-House Link from Cross-Part Members back into Anchor Part
            if cross_entries_cands and not anchor_rec["_hg"] and anchor_rec["_hs"] in by_house:
                newly_linked: List[Dict[str, Any]] = []
                for xcand in cross_entries_cands:
                    if xcand["_hg"] or xcand["_hs"] != anchor_rec["_hs"]:
                        continue
                    for local_obj in by_house[anchor_rec["_hs"]]:
                        lid = local_obj["id"]
                        if lid in visited or lid in effective_excluded_ids or len(visited) >= max_same_part:
                            continue
                        ok_rev, rev_reason, rev_conf = _kinship_pair(
                            xcand, local_obj, strict_cross_part=False, cross_allow_one_core=True
                        )
                        if ok_rev:
                            role = "पुत्रवधू" if "पति" in local_obj["_rt"] else "परिजन (समान मकान)"
                            visited[lid] = {
                                "voter": local_obj,
                                "hop": 2,
                                "confidence": min(96, rev_conf),
                                "match_reason": f"{rev_reason} ({xcand.get('name')}, भाग {xcand.get('part_no')}) • समान मकान नं० {local_obj.get('house_no')}",
                                "role_badge": role,
                            }
                            newly_linked.append(local_obj)
                if newly_linked:
                    cls._expand_same_part_bfs(
                        deque([(obj, 2) for obj in newly_linked]),
                        visited, same_part_candidates, anchor_rec,
                        by_house, by_first_word, by_rel_first_word, max_same_part,
                        excluded_ids=effective_excluded_ids,
                    )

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
            formatted_same.append(item)

        formatted_cross = []
        for entry in cross_part_entries:
            item = _sanitize_voter(entry["voter"], redact_caste=redact_caste)
            item["family_role"] = entry["role_badge"]
            item["family_confidence"] = entry["confidence"]
            item["family_reason"] = entry["match_reason"]
            item["is_anchor"] = False
            item["family_scope"] = "cross_part"
            formatted_cross.append(item)

        return {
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

    # --------------------------------------------------------------------------
    # ADAPTIVE FAMILY EXCLUSION & LEARNING STORAGE (family_feedback.db)
    # --------------------------------------------------------------------------
    _FEEDBACK_DB_PATH = DATA_DIR / "family_feedback.db"
    _FEEDBACK_DB_READY = False

    @classmethod
    def _get_feedback_conn(cls) -> sqlite3.Connection:
        cls._FEEDBACK_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(cls._FEEDBACK_DB_PATH), timeout=15.0)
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
            conn.commit()
            cls._FEEDBACK_DB_READY = True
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

        with cls._get_feedback_conn() as conn:
            if is_excluded:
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
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM family_exclusions WHERE db_id = ? AND anchor_voter_id = ?;",
                (db_key, int(anchor_voter_id)),
            ).fetchone()
            conn.commit()

        return {
            "success": True,
            "anchor_voter_id": int(anchor_voter_id),
            "target_voter_id": int(target_voter_id),
            "is_excluded": bool(is_excluded),
            "total_excluded_for_anchor": int(cnt_row["cnt"]) if cnt_row else 0,
        }

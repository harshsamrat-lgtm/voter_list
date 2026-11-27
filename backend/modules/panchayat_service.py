"""
Panchayat & Nikay Voter Comparison Engine (पंचायत एवं निकाय वोटर स्कैनर व तुलना).

Provides dedicated workflows for:
1. Scanning and persisting Gram Panchayat & Nagar Panchayat electoral rolls in a separate database table (`panchayat_voters`).
2. Detecting intra-list duplicates (खुद की लिस्ट में डुप्लीकेट छांटना) by EPIC, Name+Relative, and Local AI Soundex + Age Proximity.
3. Cross-comparing against Nagar Panchayat Master Data (`voters` table) to identify Dual/Duplicate Voters (दोहरी मतदाता पहचान).
4. Generating professional Excel and PDF comparison reports.
"""

import os
import re
import time
import unicodedata
from difflib import SequenceMatcher
from datetime import datetime
from collections import defaultdict
from typing import List, Dict, Any, Optional, Tuple
import sqlite3
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from .database import VoterDatabase
from .ai_search import normalize_devanagari, get_phonetic_key
from .validator import clean_house_no, clean_hindi_text, normalize_relation_type
from ..models.voter import VoterRecord

HONORIFIC_PREFIXES = {'श्री', 'श्रीमती', 'कु०', 'कु0', 'कुमारी', 'मो०', 'मो0', 'मोहम्मद', 'डॉ०', 'डा०', 'डा0', 'डॉ0', 'स्व०', 'स्व0', 'ला०', 'ला0', 'मु०', 'मु0', 'मो', 'मु', 'एम०', 'एम0'}

COMMON_SURNAMES = {
    'वार्ष्णेय', 'वाष्णेय', 'गुप्ता', 'गुप्त', 'शर्मा', 'वर्मा', 'सिंह', 'सींह',
    'कुमार', 'कुमारी', 'देवी', 'यादव', 'पाल', 'लाल', 'प्रसाद', 'प्रकाश',
    'चौधरी', 'त्यागी', 'सैनी', 'कश्यप', 'मौर्य', 'जाटव', 'अग्रवाल', 'अग्रवाल',
    'गोयल', 'राठौर', 'ठाकुर', 'चौहान', 'लोधी', 'कुशवाहा', 'मिश्रा', 'तिवारी', 'पांडेय',
    'खान', 'अंसारी', 'अली', 'अहमद', 'शेख', 'मलिक', 'सैफ़ी', 'सैफी', 'सर्मा', 'वर्मा'
}

INITIAL_EQUIV_GROUPS = [
    {'स', 'श', 'ष'},
    {'ब', 'व'},
    {'क', 'ख'},
    {'ग', 'घ'},
    {'ज', 'ज़', 'झ'},
    {'ट', 'ठ'},
    {'ड', 'ड़', 'ढ'},
    {'त', 'थ'},
    {'द', 'ध'},
    {'प', 'फ'},
    {'न', 'ण'},
    {'र', 'ड़'},
    {'अ', 'आ', 'इ', 'ई', 'उ', 'ऊ', 'ए', 'ऐ', 'ओ', 'औ'},
]


def _are_initial_chars_compatible(c1: str, c2: str) -> bool:
    if not c1 or not c2:
        return False
    if c1 == c2:
        return True
    for grp in INITIAL_EQUIV_GROUPS:
        if c1 in grp and c2 in grp:
            return True
    return False


def _get_initial_consonant(word: str) -> str:
    w = _clean_ocr_text(word).replace(' ', '')
    for ch in w:
        if '\u0900' <= ch <= '\u0939':
            return ch
    return ""


def _strip_nasals_and_halants(s: str) -> str:
    s = s.replace('ं', 'न').replace('ँ', 'न').replace('ण', 'न')
    s = re.sub(r'न्([क-ह])', r'न\1', s)
    s = s.replace('्', '')
    return s


def _normalize_name_aliases(text: str) -> str:
    """Replaces well-known name variations/nicknames (e.g. किशन -> कृष्ण)."""
    if not text:
        return ""
    t = text
    t = re.sub(r'किशन(?!पाल)', 'कृष्ण', t)
    t = t.replace('किशनपाल', 'कृष्णपाल')
    t = t.replace('किसनपाल', 'कृष्णपाल')
    t = t.replace('किसन', 'कृष्ण')
    return t


def _clean_hn(h: Any) -> str:
    """Normalizes house number by removing OCR noise symbols and converting Devanagari numerals."""
    if not h:
        return ""
    h_str = str(h).strip()
    h_str = re.sub(r'[^\w\/\-]', '', h_str)
    deva_digits = '०१२३४५६७८९'
    for i, d in enumerate(deva_digits):
        h_str = h_str.replace(d, str(i))
    return h_str.lower()


def _clean_ocr_text(text: Any) -> str:
    r"""
    Robust Devanagari OCR Cleaner:
    1. Removes OCR noise symbols like #, $, %, *, +, =, ~, _, |, \, /, ^, @, !, ?
    2. Strips embedded digits (e.g. Devanagari '८' which visually mimics 'ृ' or half letters, like 'क #ष८्णपाल' -> 'कृष्णपाल')
    3. Handles OCR visarga / colon / broken ligatures: 'क ःशन्त' -> 'कान्त', 'क ःन्त' -> 'कान्त', 'क शशन्त' -> 'कान्त'
    4. Collapses split spaces before matras/halant (e.g. 'आयुि श' -> 'आयुिश', 'क ृष्ण' -> 'कृष्ण')
    5. Restores broken 'कृष्ण' variations (e.g. 'कष्ण' -> 'कृष्ण')
    6. Collapses single isolated Devanagari consonant splits
    """
    if not text:
        return ""
    t = unicodedata.normalize("NFC", str(text).strip())
    t = t.replace('\u093c', '').replace('\u200c', '').replace('\u200d', '').replace('\ufeff', '')
    # 1. Remove OCR noise symbols
    t = re.sub(r'[\#\$\%\*\+\=\~\_\|\/\\\^\@\!\?]', '', t)
    # 2. Strip embedded digits (both Devanagari ०-९ and English 0-9) that sit between Devanagari letters
    t = re.sub(r'(?<=[\u0900-\u097F])[0-9\u0966-\u096F]+(?=[\u0900-\u097F])', '', t)
    # 3. OCR visarga / colon / broken ligatures: 'क ःशन्त' -> 'कान्त', 'क ःन्त' -> 'कान्त', 'क शशन्त' -> 'कान्त'
    t = re.sub(r'([क-ह])\s*[:ः]\s*श?न्त\b', r'\1ान्त', t)
    t = re.sub(r'([क-ह])\s*शशन्त\b', r'\1ान्त', t)
    # 4. Collapse split spaces before matras/halant
    t = re.sub(r'\s+([\u093e-\u094f\u0902\u0901])', r'\1', t)
    # 5. Fix common broken 'कृष्ण' -> 'कष्ण' or 'क ष्ण'
    t = re.sub(r'\bक\s*ष्ण', 'कृष्ण', t)
    # 6. Collapse isolated 1-character Devanagari consonant splits
    t = re.sub(r'(^|\s)([\u0915-\u0939])\s+([\u0915-\u0939])', r'\1\2\3', t)
    return re.sub(r'\s+', ' ', t).strip()


def _extract_core_first_name(name_str: str) -> str:
    """Extracts the primary given first name, skipping honorifics."""
    if not name_str:
        return ""
    tokens = [t for t in name_str.strip().split() if t not in HONORIFIC_PREFIXES]
    return tokens[0] if tokens else ""


def _strip_joined_suffix(w: str) -> str:
    """Strips joined compound honorific and common suffixes like -रानी, -देवी, -कुमारी, -कुमार, -पाल, -प्रसाद, -प्रकाश, -चन्द, -लाल, -सिंह, -राम."""
    if not w:
        return ""
    for sfx in ['रानी', 'देवी', 'कुमारी', 'कुमार', 'पाल', 'प्रसाद', 'प्रकाश', 'चन्द', 'लाल', 'सिंह', 'राम']:
        if len(w) > len(sfx) + 2 and w.endswith(sfx):
            return w[:-len(sfx)]
    return w


def _are_first_names_matching(n1_raw: str, n2_raw: str, norm1: str, norm2: str, phon1: str, phon2: str) -> Tuple[bool, str]:
    """
    Validates first-name integrity to strictly avoid false duplicate positives
    between brothers, sisters, or distinct persons (e.g. Genda vs Kunti, Madhu vs Mamta).
    """
    fn1 = _extract_core_first_name(norm1 or n1_raw)
    fn2 = _extract_core_first_name(norm2 or n2_raw)
    if not fn1 or not fn2:
        return False, "रिक्त प्रथम नाम"

    cfn1 = _normalize_name_aliases(_clean_ocr_text(fn1).replace(' ', ''))
    cfn2 = _normalize_name_aliases(_clean_ocr_text(fn2).replace(' ', ''))
    if not cfn1 or not cfn2:
        return False, "रिक्त प्रथम नाम"

    if cfn1 == cfn2:
        return True, "सटीक प्रथम नाम"

    # Check if one has joined suffix (e.g. ममतारानी vs ममता, सरोजदेवी vs सरोज)
    b1 = _strip_joined_suffix(cfn1)
    b2 = _strip_joined_suffix(cfn2)
    if b1 == b2 or b1 == cfn2 or b2 == cfn1:
        return True, "सटीक मूल नाम (प्रत्यय विभेद)"

    # Enforce initial consonant compatibility
    init1 = _get_initial_consonant(cfn1)
    init2 = _get_initial_consonant(cfn2)
    if not _are_initial_chars_compatible(init1, init2):
        return False, f"असंगत आरंभिक अक्षर ({init1} vs {init2})"

    # Nasal and halant normalization (e.g. सन्दीप vs संदीप, हेमन्त vs हेमंत)
    if _strip_nasals_and_halants(cfn1) == _strip_nasals_and_halants(cfn2):
        return True, "समान प्रथम नाम (ध्वन्यात्मक)"
    if _strip_nasals_and_halants(b1) == _strip_nasals_and_halants(b2):
        return True, "समान मूल नाम (ध्वन्यात्मक)"

    sim_fn = SequenceMatcher(None, cfn1, cfn2).ratio()
    if sim_fn >= 0.70:
        return True, f"प्रथम नाम साम्य ({int(sim_fn * 100)}%)"

    sim_b = SequenceMatcher(None, b1, b2).ratio()
    if sim_b >= 0.70:
        return True, f"मूल नाम साम्य ({int(sim_b * 100)}%)"

    p_fn1 = get_phonetic_key(cfn1)
    p_fn2 = get_phonetic_key(cfn2)
    if p_fn1 and p_fn2 and p_fn1 == p_fn2 and sim_fn >= 0.60:
        return True, f"ध्वनि प्रथम नाम ({int(sim_fn * 100)}%)"

    return False, f"भिन्न प्रथम नाम ({int(sim_fn * 100)}%)"


def _are_rel_names_matching(r1_raw: str, r2_raw: str, r1_norm: str, r2_norm: str, r1_phon: str, r2_phon: str) -> Tuple[bool, str]:
    """
    High-precision relative name matcher.
    Strictly forbids false positive relative matching across different fathers/husbands
    (e.g., Harpal vs Mahavir, Munshiram vs Nathuram, Rampal vs Ram, Satish vs Suresh).
    """
    if not r1_raw and not r1_norm and not r2_raw and not r2_norm:
        return True, "रिक्त सम्बन्धी दोनों"
    if (not r1_raw and not r1_norm) or (not r2_raw and not r2_norm):
        return False, "एक रिक्त सम्बन्धी"

    c1 = _normalize_name_aliases(_clean_ocr_text(r1_norm or r1_raw))
    c2 = _normalize_name_aliases(_clean_ocr_text(r2_norm or r2_raw))

    # 1. Exact or normalized space-collapsed match
    c1_nospace = normalize_devanagari(c1).replace(' ', '')
    c2_nospace = normalize_devanagari(c2).replace(' ', '')
    if c1_nospace == c2_nospace:
        return True, "सटीक सम्बन्धी"

    # 2. Initial consonant check
    init1 = _get_initial_consonant(c1)
    init2 = _get_initial_consonant(c2)
    if not _are_initial_chars_compatible(init1, init2):
        return False, f"असंगत सम्बन्धी आरंभ ({init1} vs {init2})"

    # 3. Nasal and halant normalization (e.g. मुंशी लाल vs मुन्शीलाल)
    if _strip_nasals_and_halants(c1_nospace) == _strip_nasals_and_halants(c2_nospace):
        return True, "सटीक सम्बन्धी (ध्वन्यात्मक)"

    # 4. OCR noise / typo where whole string has high similarity with length difference <= 1
    sim_nospace = SequenceMatcher(None, c1_nospace, c2_nospace).ratio()
    if sim_nospace >= 0.88 and abs(len(c1_nospace) - len(c2_nospace)) <= 2:
        return True, f"सम्बन्धी उच्च साम्य ({int(sim_nospace * 100)}%)"

    # 5. Token-based analysis
    t1 = [t for t in c1.split() if t not in HONORIFIC_PREFIXES]
    t2 = [t for t in c2.split() if t not in HONORIFIC_PREFIXES]
    if not t1 or not t2:
        return False, "रिक्त टोकन"

    s1, s2 = set(t1), set(t2)
    if s1.issubset(s2) or s2.issubset(s1):
        common = s1.intersection(s2)
        generic = {'सिंह', 'सींह', 'कुमार', 'देवी', 'शर्मा', 'वर्मा', 'प्रसाद', 'लाल', 'पाल', 'खान', 'अंसारी', 'अली'}
        substantive = [w for w in common if w not in generic]
        if substantive:
            return True, f"सम्बन्धी नाम उपसमूह ({', '.join(substantive)})"

    # 6. Primary given name of the relative MUST match
    fn1 = t1[0]
    fn2 = t2[0]
    fn_ok, fn_reason = _are_first_names_matching(fn1, fn2, fn1, fn2, "", "")
    if fn_ok:
        if len(t1) == 1 or len(t2) == 1:
            return True, f"सम्बन्धी प्रथम नाम मिलान ({fn_reason})"
        sim_all = SequenceMatcher(None, c1, c2).ratio()
        if sim_all >= 0.70:
            return True, f"सम्बन्धी समग्र साम्य ({int(sim_all * 100)}%)"
        return True, f"सम्बन्धी प्रथम नाम मान्य ({fn_reason})"

    # 7. Reversed family surname / title (e.g. 'अहमद' vs 'अबरार अहमद')
    if len(t1) == 1 and t1[0] in t2 and t1[0] not in {'सिंह', 'सींह', 'कुमार', 'लाल', 'पाल'}:
        return True, f"सम्बन्धी उपनाम मिलान ({t1[0]})"
    if len(t2) == 1 and t2[0] in t1 and t2[0] not in {'सिंह', 'सींह', 'कुमार', 'लाल', 'पाल'}:
        return True, f"सम्बन्धी उपनाम मिलान ({t2[0]})"

    return False, f"भिन्न सम्बन्धी ({fn1} vs {fn2})"


def _are_voter_names_matching(n1_raw: str, n2_raw: str, n1_norm: str, n2_norm: str, n1_phon: str, n2_phon: str) -> Tuple[bool, str]:
    """Validates full voter names with first-name preservation, compound suffix handling, and surname tolerance."""
    c1_raw = _normalize_name_aliases(_clean_ocr_text(n1_norm or n1_raw))
    c2_raw = _normalize_name_aliases(_clean_ocr_text(n2_norm or n2_raw))

    # 1. Exact or space-collapsed match (e.g. ममतारानी vs ममता रानी, सरोजदेवी vs सरोज देवी)
    if c1_raw.replace(' ', '') == c2_raw.replace(' ', ''):
        return True, "सटीक नाम"

    # 2. First name integrity
    fn_match, fn_reason = _are_first_names_matching(n1_raw, n2_raw, n1_norm, n2_norm, n1_phon, n2_phon)
    if not fn_match:
        return False, fn_reason

    # 3. Overall string similarity (e.g. दुष्यंत वार्ष्णेय vs दुष्यन्त वार्ष्णेय)
    c1 = c1_raw.replace(' ', '')
    c2 = c2_raw.replace(' ', '')
    sim_c = SequenceMatcher(None, c1, c2).ratio()
    if sim_c >= 0.70:
        return True, f"नाम साम्य ({int(sim_c * 100)}%)"

    # 4. Surname addition / omission (e.g. अभिषेक vs अभिषेक वार्ष्णेय, हेमन्त vs हेमंत वार्ष्णेय)
    t1 = [t for t in c1_raw.split() if t not in HONORIFIC_PREFIXES]
    t2 = [t for t in c2_raw.split() if t not in HONORIFIC_PREFIXES]
    if len(t1) == 1 or len(t2) == 1:
        return True, f"नाम उपसमूह (उपनाम सहित) ({fn_reason})"

    # 5. Maiden / community surname variation (e.g. कविता वार्ष्णेय vs कविता गुप्ता)
    sfx1 = t1[-1] if len(t1) > 1 else ""
    sfx2 = t2[-1] if len(t2) > 1 else ""
    if sfx1 in COMMON_SURNAMES or sfx2 in COMMON_SURNAMES:
        return True, f"उपनाम भिन्नता ({sfx1} vs {sfx2})"

    return False, "भिन्न नाम"


class _DisjointSetUnion:
    """Disjoint Set Union (Union-Find) for cohesive transitive duplicate clustering."""
    def __init__(self):
        self.parent = {}

    def find(self, i: Any) -> Any:
        if self.parent.setdefault(i, i) != i:
            self.parent[i] = self.find(self.parent[i])
        return self.parent[i]

    def union(self, i: Any, j: Any):
        root_i = self.find(i)
        root_j = self.find(j)
        if root_i != root_j:
            self.parent[root_i] = root_j


class PanchayatService:
    """Handles storage, internal deduplication, and cross-body comparison for Panchayat & Nikay voters."""

    @classmethod
    def ensure_table(cls, conn: sqlite3.Connection):
        """Ensures the panchayat_voters table and performance indexes exist."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS panchayat_voters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                body_type TEXT DEFAULT 'gram_panchayat',
                body_name TEXT,
                ward_no TEXT,
                ward_name TEXT,
                part_no TEXT,
                polling_booth TEXT,
                mohalla TEXT,
                serial_no INTEGER,
                name TEXT NOT NULL,
                relation_type TEXT DEFAULT 'पिता',
                relation_name TEXT,
                house_no TEXT,
                age INTEGER,
                gender TEXT DEFAULT 'पुरुष',
                epic_no TEXT,
                polling_station TEXT,
                section_no TEXT,
                page_no INTEGER,
                source_file TEXT,
                created_at TEXT,
                updated_at TEXT,
                name_normalized TEXT,
                name_phonetic TEXT,
                rel_normalized TEXT,
                rel_phonetic TEXT,
                is_deleted INTEGER DEFAULT 0,
                deleted_reason TEXT
            );
        """)

        # Migration columns if table already existed without them
        try:
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(panchayat_voters);")
            cols = {row[1] for row in cursor.fetchall()}
            if "part_no" not in cols:
                cursor.execute("ALTER TABLE panchayat_voters ADD COLUMN part_no TEXT;")
            if "polling_booth" not in cols:
                cursor.execute("ALTER TABLE panchayat_voters ADD COLUMN polling_booth TEXT;")
            if "mohalla" not in cols:
                cursor.execute("ALTER TABLE panchayat_voters ADD COLUMN mohalla TEXT;")
        except Exception:
            pass

        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_name ON panchayat_voters(name);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_rel_name ON panchayat_voters(relation_name);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_epic ON panchayat_voters(epic_no);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_body_ward ON panchayat_voters(body_name, ward_no);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_part_no ON panchayat_voters(part_no);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_name_norm ON panchayat_voters(name_normalized);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_name_phon ON panchayat_voters(name_phonetic);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_rel_norm ON panchayat_voters(rel_normalized);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pv_rel_phon ON panchayat_voters(rel_phonetic);")
        conn.commit()

    @classmethod
    def save_voters(
        cls,
        records: List[Any],
        body_type: str = "gram_panchayat",
        body_name: str = "",
        ward_no: str = "",
        ward_name: str = "",
        part_no: str = "",
        polling_station: str = "",
        polling_booth: str = "",
        mohalla: str = "",
        source_file: str = "",
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Saves voter records into the dedicated `panchayat_voters` table.
        Computes AI Devanagari normalized variants and phonetic Soundex keys.
        """
        if not records:
            return {"inserted": 0, "total_in_panchayat_db": cls.get_total_count(db_id=db_id)}

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        inserted = 0

        clean_body_type = "gram_panchayat" if "gram" in str(body_type).lower() or "ग्राम" in str(body_type) else "nagar_panchayat"
        clean_body_name = (body_name or "").strip() or ("ग्राम पंचायत" if clean_body_type == "gram_panchayat" else "नगर पंचायत")
        clean_ward_no = str(ward_no or "").strip()
        clean_ward_name = str(ward_name or "").strip()
        clean_part_no = str(part_no or "").strip()
        # Enforce that every voter list must have a part_no (fallback to ward_no if not specified)
        if not clean_part_no:
            clean_part_no = clean_ward_no or "1"
        clean_ps = str(polling_station or "").strip()
        clean_pb = str(polling_booth or "").strip()
        clean_moh = str(mohalla or "").strip()

        with VoterDatabase.get_connection(db_id=db_id, purpose="write") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            for r in records:
                if isinstance(r, dict):
                    r_serial = r.get("serial_no")
                    r_name = str(r.get("name") or "").strip()
                    r_rel_type = str(r.get("relation_type") or "पिता").strip()
                    r_rel_name = str(r.get("relation_name") or r.get("father_name") or "").strip()
                    r_house = str(r.get("house_no") or "").strip()
                    r_age = r.get("age")
                    r_gender = str(r.get("gender") or "पुरुष").strip()
                    r_epic = str(r.get("epic_no") or "").strip().upper()
                    r_ps = str(r.get("polling_station") or clean_ps).strip()
                    r_pb = str(r.get("polling_booth") or clean_pb).strip()
                    r_part = str(r.get("part_no") or clean_part_no).strip()
                    r_moh = str(r.get("mohalla") or clean_moh).strip()
                    r_ward_no = str(r.get("ward_no") or clean_ward_no).strip()
                    r_ward_name = str(r.get("ward_name") or clean_ward_name).strip()
                    r_sec = str(r.get("section_no") or "").strip()
                    r_page = r.get("page_no") or 1
                else:
                    r_serial = getattr(r, "serial_no", None)
                    r_name = str(getattr(r, "name", "") or "").strip()
                    r_rel_type = str(getattr(r, "relation_type", "पिता") or "पिता").strip()
                    r_rel_name = str(getattr(r, "relation_name", "") or "").strip()
                    r_house = str(getattr(r, "house_no", "") or "").strip()
                    r_age = getattr(r, "age", None)
                    r_gender = str(getattr(r, "gender", "पुरुष") or "पुरुष").strip()
                    r_epic = str(getattr(r, "epic_no", "") or "").strip().upper()
                    r_ps = str(getattr(r, "polling_station", "") or clean_ps).strip()
                    r_pb = str(getattr(r, "polling_booth", "") or clean_pb).strip()
                    r_part = str(getattr(r, "part_no", "") or clean_part_no).strip()
                    r_moh = str(getattr(r, "mohalla", "") or clean_moh).strip()
                    r_ward_no = str(getattr(r, "ward_no", "") or clean_ward_no).strip()
                    r_ward_name = str(getattr(r, "ward_name", "") or clean_ward_name).strip()
                    r_sec = str(getattr(r, "section_no", "") or "").strip()
                    r_page = getattr(r, "page_no", 1) or 1

                if not r_name:
                    continue

                try:
                    r_age_val = int(r_age) if r_age else None
                except (ValueError, TypeError):
                    r_age_val = None

                try:
                    r_serial_val = int(r_serial) if r_serial else None
                except (ValueError, TypeError):
                    r_serial_val = None

                norm_m = normalize_devanagari(r_name)
                phon_m = get_phonetic_key(r_name)
                norm_r = normalize_devanagari(r_rel_name)
                phon_r = get_phonetic_key(r_rel_name)

                cursor.execute("""
                    INSERT INTO panchayat_voters (
                        body_type, body_name, ward_no, ward_name, part_no, polling_booth, mohalla, serial_no,
                        name, relation_type, relation_name, house_no, age, gender, epic_no,
                        polling_station, section_no, page_no, source_file,
                        created_at, updated_at,
                        name_normalized, name_phonetic, rel_normalized, rel_phonetic
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """, (
                    clean_body_type,
                    clean_body_name,
                    r_ward_no or clean_ward_no,
                    r_ward_name or clean_ward_name,
                    r_part or clean_part_no,
                    r_pb or clean_pb,
                    r_moh or clean_moh,
                    r_serial_val,
                    r_name,
                    r_rel_type,
                    r_rel_name,
                    r_house,
                    r_age_val,
                    r_gender,
                    r_epic,
                    r_ps or clean_ps,
                    r_sec,
                    r_page,
                    source_file,
                    now_str,
                    now_str,
                    norm_m,
                    phon_m,
                    norm_r,
                    phon_r
                ))
                inserted += 1

            conn.commit()

        return {
            "success": True,
            "inserted": inserted,
            "body_type": clean_body_type,
            "body_name": clean_body_name,
            "ward_no": clean_ward_no,
            "total_in_panchayat_db": cls.get_total_count(db_id=db_id)
        }

    @classmethod
    def get_total_count(cls, db_id: Optional[str] = None) -> int:
        """Returns total records in panchayat_voters."""
        try:
            with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
                cls.ensure_table(conn)
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM panchayat_voters WHERE is_deleted = 0 OR is_deleted IS NULL;")
                row = cursor.fetchone()
                return row[0] if row else 0
        except Exception:
            return 0

    @classmethod
    def get_voters(
        cls,
        search: Optional[str] = None,
        body_type: Optional[str] = None,
        body_name: Optional[str] = None,
        ward_no: Optional[str] = None,
        part_no: Optional[str] = None,
        gender: Optional[str] = None,
        sort_by: Optional[str] = "part_serial",
        sort_order: Optional[str] = "asc",
        page: int = 1,
        limit: int = 50,
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Returns paginated voters from `panchayat_voters` sorted and filtered by part_no and serial_no."""
        page_val = max(1, page)
        limit_val = max(1, min(limit, 500))
        offset = (page_val - 1) * limit_val

        where = ["(is_deleted = 0 OR is_deleted IS NULL)"]
        params: List[Any] = []

        if search and search.strip():
            s = search.strip()
            where.append("(name LIKE ? OR relation_name LIKE ? OR UPPER(epic_no) LIKE ? OR house_no LIKE ? OR part_no LIKE ?)")
            params.extend([f"%{s}%", f"%{s}%", f"%{s.upper()}%", f"%{s}%", f"%{s}%"])

        if body_type and body_type.strip() and body_type.lower() != "all":
            where.append("body_type = ?")
            params.append(body_type.strip())

        if body_name and body_name.strip() and body_name.lower() != "all":
            where.append("body_name = ?")
            params.append(body_name.strip())

        if ward_no and ward_no.strip() and ward_no.lower() != "all":
            where.append("ward_no = ?")
            params.append(ward_no.strip())

        if part_no and part_no.strip() and part_no.lower() != "all":
            where.append("part_no = ?")
            params.append(part_no.strip())

        if gender and gender.strip() and gender.lower() != "all":
            where.append("gender = ?")
            params.append(gender.strip())

        where_str = " AND ".join(where)

        # Dynamic sorting supporting part_no and serial_no
        order_dir = "DESC" if str(sort_order or "").lower() == "desc" else "ASC"
        sort_key = str(sort_by or "part_serial").lower()
        if sort_key == "part_serial":
            order_clause = f"CAST(part_no AS INTEGER) {order_dir}, CAST(serial_no AS INTEGER) {order_dir}, id ASC"
        elif sort_key == "serial_no":
            order_clause = f"CAST(serial_no AS INTEGER) {order_dir}, id ASC"
        elif sort_key == "name":
            order_clause = f"name_normalized {order_dir}, CAST(serial_no AS INTEGER) ASC"
        elif sort_key == "house_no":
            order_clause = f"CAST(house_no AS INTEGER) {order_dir}, house_no {order_dir}, CAST(serial_no AS INTEGER) ASC"
        elif sort_key == "age":
            order_clause = f"age {order_dir}, CAST(serial_no AS INTEGER) ASC"
        else:
            order_clause = f"body_name ASC, CAST(ward_no AS INTEGER) ASC, CAST(part_no AS INTEGER) {order_dir}, CAST(serial_no AS INTEGER) {order_dir}, id ASC"

        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            # Total matching count
            cursor.execute(f"SELECT COUNT(*) FROM panchayat_voters WHERE {where_str};", params)
            total = cursor.fetchone()[0]

            # Fetch rows
            sql = f"""
                SELECT id, body_type, body_name, ward_no, ward_name, part_no, polling_booth, mohalla, serial_no,
                       name, relation_type, relation_name, house_no, age, gender, epic_no,
                       polling_station, page_no, source_file, created_at
                FROM panchayat_voters
                WHERE {where_str}
                ORDER BY {order_clause}
                LIMIT ? OFFSET ?;
            """
            cursor.execute(sql, params + [limit_val, offset])
            voters = [dict(r) for r in cursor.fetchall()]

        total_pages = (total + limit_val - 1) // limit_val if limit_val > 0 else 1

        return {
            "success": True,
            "total": total,
            "page": page_val,
            "limit": limit_val,
            "total_pages": total_pages,
            "voters": voters
        }

    @classmethod
    def get_stats(cls, db_id: Optional[str] = None) -> Dict[str, Any]:
        """Returns demographic and geographical statistics for panchayat_voters including distinct parts."""
        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            cursor.execute("SELECT COUNT(*) FROM panchayat_voters WHERE is_deleted = 0 OR is_deleted IS NULL;")
            total_voters = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM panchayat_voters WHERE gender = 'पुरुष' AND (is_deleted = 0 OR is_deleted IS NULL);")
            male_voters = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM panchayat_voters WHERE gender = 'महिला' AND (is_deleted = 0 OR is_deleted IS NULL);")
            female_voters = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM panchayat_voters WHERE epic_no IS NOT NULL AND epic_no != '' AND (is_deleted = 0 OR is_deleted IS NULL);")
            with_epic = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(DISTINCT part_no) FROM panchayat_voters WHERE part_no IS NOT NULL AND part_no != '' AND (is_deleted = 0 OR is_deleted IS NULL);")
            total_parts = cursor.fetchone()[0]

            # Distinct bodies with counts
            cursor.execute("""
                SELECT body_name, body_type, COUNT(*) as voter_count
                FROM panchayat_voters
                WHERE is_deleted = 0 OR is_deleted IS NULL
                GROUP BY body_name, body_type
                ORDER BY voter_count DESC;
            """)
            bodies = [dict(r) for r in cursor.fetchall()]

            # Distinct wards with counts
            cursor.execute("""
                SELECT ward_no, COUNT(*) as voter_count
                FROM panchayat_voters
                WHERE (is_deleted = 0 OR is_deleted IS NULL) AND ward_no IS NOT NULL AND ward_no != ''
                GROUP BY ward_no
                ORDER BY CAST(ward_no AS INTEGER) ASC;
            """)
            wards = [dict(r) for r in cursor.fetchall()]

            # Distinct parts with counts
            cursor.execute("""
                SELECT part_no, COUNT(*) as voter_count
                FROM panchayat_voters
                WHERE (is_deleted = 0 OR is_deleted IS NULL) AND part_no IS NOT NULL AND part_no != ''
                GROUP BY part_no
                ORDER BY CAST(part_no AS INTEGER) ASC;
            """)
            parts = [dict(r) for r in cursor.fetchall()]
            distinct_parts = [str(p["part_no"]) for p in parts if p.get("part_no")]

            # Source files
            cursor.execute("""
                SELECT source_file, COUNT(*) as voter_count
                FROM panchayat_voters
                WHERE is_deleted = 0 OR is_deleted IS NULL
                GROUP BY source_file
                ORDER BY created_at DESC;
            """)
            source_files = [dict(r) for r in cursor.fetchall()]

        return {
            "success": True,
            "total_voters": total_voters,
            "male_voters": male_voters,
            "female_voters": female_voters,
            "total_parts": total_parts,
            "with_epic": with_epic,
            "missing_epic": total_voters - with_epic,
            "bodies": bodies,
            "wards": wards,
            "parts": parts,
            "distinct_parts": distinct_parts,
            "source_files": source_files
        }

    # =========================================================================
    # INTRA-LIST DUPLICATE DETECTION (खुद की लिस्ट में डुप्लीकेट छांटना)
    # =========================================================================

    @classmethod
    def find_internal_duplicates(
        cls,
        body_name: Optional[str] = None,
        ward_no: Optional[str] = None,
        part_no: Optional[str] = None,
        match_tier: Optional[str] = "all",
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        High-Precision Multi-Tier Local AI Intra-List Deduplication Engine.
        Identifies duplicate voters within the same part, ward, or entire body:
        Tier 1: 100% Exact EPIC Identification Card Duplicate.
        Tier 2: Same House (मकान सं०) + Local AI Name & Relation Fuzzy/Subset Matching.
                (With strict first-name integrity to prevent sibling false positives).
        Tier 3: Exact Normalized Name + Relative Match across houses/parts.
        Tier 4: Local AI Phonetic Soundex + Age Proximity (±3 yrs).
        Groups all connected voter records into cohesive clusters using Disjoint Set Union (DSU).
        """
        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            where_clauses = ["(p.is_deleted = 0 OR p.is_deleted IS NULL)"]
            params: List[Any] = []

            if body_name and body_name.strip() and body_name.lower() != "all":
                where_clauses.append("p.body_name = ?")
                params.append(body_name.strip())

            if ward_no and ward_no.strip() and ward_no.lower() != "all":
                where_clauses.append("p.ward_no = ?")
                params.append(ward_no.strip())

            if part_no and part_no.strip() and part_no.lower() != "all":
                where_clauses.append("p.part_no = ?")
                params.append(part_no.strip())

            w_sql = " AND ".join(where_clauses)

            query = f"""
                SELECT p.id, p.body_type, p.body_name, p.ward_no, p.ward_name, p.part_no, p.polling_booth, p.mohalla, p.serial_no,
                       p.name, p.relation_type, p.relation_name, p.house_no, p.age, p.gender, p.epic_no,
                       p.polling_station, p.source_file, p.created_at,
                       p.name_normalized, p.rel_normalized, p.name_phonetic, p.rel_phonetic
                FROM panchayat_voters p
                WHERE {w_sql}
                ORDER BY CAST(p.part_no AS INTEGER) ASC, CAST(p.serial_no AS INTEGER) ASC, p.id ASC;
            """
            cursor.execute(query, params)
            voters = [dict(r) for r in cursor.fetchall()]

        if not voters or len(voters) < 2:
            return {
                "success": True,
                "total_clusters": 0,
                "total_duplicate_voters": 0,
                "epic_duplicates": 0,
                "house_ai_duplicates": 0,
                "name_rel_duplicates": 0,
                "ai_phonetic_duplicates": 0,
                "clusters": []
            }

        dsu = _DisjointSetUnion()
        edge_info: Dict[Tuple[int, int], Dict[str, Any]] = {}

        # -------------------------------------------------------------
        # Tier 1: Exact EPIC No Match (100% Certainty)
        # -------------------------------------------------------------
        epic_groups = defaultdict(list)
        for v in voters:
            ep = (v.get("epic_no") or "").strip().upper()
            if ep and len(ep) >= 5:
                epic_groups[ep].append(v)

        for ep, members in epic_groups.items():
            if len(members) > 1:
                for i in range(len(members) - 1):
                    dsu.union(members[i]["id"], members[i + 1]["id"])
                    edge_info[(members[i]["id"], members[i + 1]["id"])] = {
                        "tier": "epic",
                        "reason": f"🎯 समान पहचान पत्र (EPIC: {ep})",
                        "confidence": 100
                    }

        # -------------------------------------------------------------
        # Tier 2: Same House No + Local AI Name & Relation Matching (98% Certainty)
        # -------------------------------------------------------------
        house_groups = defaultdict(list)
        for v in voters:
            hn = _clean_hn(v.get("house_no"))
            if hn and hn not in ("0", "00", "-", "na"):
                b_name = v.get("body_name") or ""
                part_key = str(v.get("part_no") or v.get("ward_no") or "")
                house_groups[(b_name, part_key, hn)].append(v)

        for (b_name, p_key, hn), h_voters in house_groups.items():
            if len(h_voters) < 2:
                continue
            n = len(h_voters)
            for i in range(n):
                for j in range(i + 1, n):
                    v1, v2 = h_voters[i], h_voters[j]

                    # Gender match
                    g1 = (v1.get("gender") or "").strip()
                    g2 = (v2.get("gender") or "").strip()
                    if g1 and g2 and g1 != g2:
                        continue

                    # Age proximity (within ±4 years)
                    a1 = v1.get("age") or 0
                    a2 = v2.get("age") or 0
                    if a1 > 0 and a2 > 0 and abs(a1 - a2) > 4:
                        continue

                    nm_ok, nm_msg = _are_voter_names_matching(
                        v1["name"], v2["name"],
                        v1.get("name_normalized") or "", v2.get("name_normalized") or "",
                        v1.get("name_phonetic") or "", v2.get("name_phonetic") or ""
                    )
                    if not nm_ok:
                        continue

                    rl_ok, rl_msg = _are_rel_names_matching(
                        v1["relation_name"], v2["relation_name"],
                        v1.get("rel_normalized") or "", v2.get("rel_normalized") or "",
                        v1.get("rel_phonetic") or "", v2.get("rel_phonetic") or ""
                    )
                    if not rl_ok:
                        continue

                    dsu.union(v1["id"], v2["id"])
                    edge_info[(v1["id"], v2["id"])] = {
                        "tier": "house_ai",
                        "reason": f"🏠 समान मकान ({hn}) + {nm_msg} + {rl_msg}",
                        "confidence": 98
                    }

        # -------------------------------------------------------------
        # Tier 3: Exact Normalized Name + Relative Match Across Houses/Parts (95% Certainty)
        # -------------------------------------------------------------
        name_rel_groups = defaultdict(list)
        for v in voters:
            nm = v.get("name_normalized") or ""
            rl = v.get("rel_normalized") or ""
            if nm and rl and len(rl) >= 2:
                name_rel_groups[(v.get("body_name") or "", nm, rl)].append(v)

        for (b_name, nm, rl), nr_voters in name_rel_groups.items():
            if len(nr_voters) < 2:
                continue
            n = len(nr_voters)
            for i in range(n):
                for j in range(i + 1, n):
                    v1, v2 = nr_voters[i], nr_voters[j]
                    g1 = (v1.get("gender") or "").strip()
                    g2 = (v2.get("gender") or "").strip()
                    if g1 and g2 and g1 != g2:
                        continue
                    a1 = v1.get("age") or 0
                    a2 = v2.get("age") or 0
                    if a1 > 0 and a2 > 0 and abs(a1 - a2) > 4:
                        continue

                    fn_ok, _ = _are_first_names_matching(v1["name"], v2["name"], nm, nm, "", "")
                    if not fn_ok:
                        continue

                    dsu.union(v1["id"], v2["id"])
                    edge_info[(v1["id"], v2["id"])] = {
                        "tier": "name_rel",
                        "reason": f"✨ सटीक नाम व सम्बन्धी ({v1['name']} / {v1['relation_name']})",
                        "confidence": 95
                    }

        # -------------------------------------------------------------
        # Tier 4: Phonetic Soundex + Proximity Across Houses (88% Certainty)
        # -------------------------------------------------------------
        phon_groups = defaultdict(list)
        for v in voters:
            np = v.get("name_phonetic") or ""
            rp = v.get("rel_phonetic") or ""
            if np and rp and len(rp) >= 2:
                phon_groups[(v.get("body_name") or "", np, rp)].append(v)

        for (b_name, np, rp), p_voters in phon_groups.items():
            if len(p_voters) < 2:
                continue
            n = len(p_voters)
            for i in range(n):
                for j in range(i + 1, n):
                    v1, v2 = p_voters[i], p_voters[j]
                    g1 = (v1.get("gender") or "").strip()
                    g2 = (v2.get("gender") or "").strip()
                    if g1 and g2 and g1 != g2:
                        continue
                    a1 = v1.get("age") or 0
                    a2 = v2.get("age") or 0
                    if a1 > 0 and a2 > 0 and abs(a1 - a2) > 3:
                        continue

                    fn_ok, _ = _are_first_names_matching(
                        v1["name"], v2["name"],
                        v1.get("name_normalized") or "", v2.get("name_normalized") or "",
                        np, np
                    )
                    if not fn_ok:
                        continue

                    dsu.union(v1["id"], v2["id"])
                    edge_info[(v1["id"], v2["id"])] = {
                        "tier": "ai_phonetic",
                        "reason": f"🤖 AI ध्वन्यात्मक (Soundex) + आयु साम्य ({v1['name']})",
                        "confidence": 88
                    }

        # Assemble and sort clusters
        clusters_map = defaultdict(list)
        for v in voters:
            root = dsu.find(v["id"])
            clusters_map[root].append(v)

        raw_clusters = []
        epic_cnt = 0
        house_cnt = 0
        name_cnt = 0
        ai_cnt = 0

        tier_priority = {"epic": 4, "house_ai": 3, "name_rel": 2, "ai_phonetic": 1}

        for root, members in clusters_map.items():
            if len(members) > 1:
                # Sort members by part_no ASC, then serial_no ASC, then id ASC
                members.sort(key=lambda x: (
                    int(x["part_no"]) if str(x.get("part_no") or "").isdigit() else 0,
                    int(x["serial_no"]) if str(x.get("serial_no") or "").isdigit() else 0,
                    x.get("id") or 0
                ))

                best_tier = "ai_phonetic"
                best_reason = "डुप्लीकेट मतदाता"
                best_conf = 85
                max_p = 0

                for (id1, id2), info in edge_info.items():
                    if dsu.find(id1) == root:
                        p = tier_priority.get(info["tier"], 0)
                        if p > max_p:
                            max_p = p
                            best_tier = info["tier"]
                            best_reason = info["reason"]
                            best_conf = info["confidence"]

                if best_tier == "epic":
                    epic_cnt += 1
                    b_color, b_bg, b_icon = "#DC2626", "#FEE2E2", "🔴"
                elif best_tier == "house_ai":
                    house_cnt += 1
                    b_color, b_bg, b_icon = "#059669", "#D1FAE5", "🏠"
                elif best_tier == "name_rel":
                    name_cnt += 1
                    b_color, b_bg, b_icon = "#EA580C", "#FFEDD5", "🟠"
                else:
                    ai_cnt += 1
                    b_color, b_bg, b_icon = "#D97706", "#FEF3C7", "🟡"

                raw_clusters.append({
                    "cluster_id": f"cluster_{root}",
                    "match_tier": best_tier,
                    "match_type": best_reason,
                    "match_label": best_reason,
                    "confidence": best_conf,
                    "badge_color": b_color,
                    "badge_bg": b_bg,
                    "badge_icon": b_icon,
                    "match_criterion": f"{members[0]['name']} (सम्बन्धी: {members[0]['relation_name']})",
                    "match_key": f"{members[0]['name']} (भाग {members[0].get('part_no') or '-'} | मकान {members[0].get('house_no') or '-'})",
                    "voters_count": len(members),
                    "voters": members
                })

        raw_clusters.sort(key=lambda c: (-c["voters_count"], int(c["voters"][0].get("part_no") or 0) if str(c["voters"][0].get("part_no") or "").isdigit() else 0, int(c["voters"][0].get("serial_no") or 0) if str(c["voters"][0].get("serial_no") or "").isdigit() else 0))

        filtered_clusters = raw_clusters
        if match_tier and match_tier != "all":
            filtered_clusters = [c for c in raw_clusters if c["match_tier"] == match_tier]

        total_dups = sum(c["voters_count"] for c in filtered_clusters)

        return {
            "success": True,
            "duplicate_clusters_count": len(filtered_clusters),
            "total_clusters": len(filtered_clusters),
            "total_duplicate_voters": total_dups,
            "epic_duplicates": epic_cnt,
            "house_ai_duplicates": house_cnt,
            "name_rel_duplicates": name_cnt,
            "ai_phonetic_duplicates": ai_cnt,
            "clusters": filtered_clusters
        }

    # =========================================================================
    # CROSS-BODY COMPARISON (नगर पंचायत मास्टर डेटा से तुलना व दोहरी मतदाता पहचान)
    # =========================================================================

    @classmethod
    def compare_with_nagar_panchayat(
        cls,
        body_name: Optional[str] = None,
        ward_no: Optional[str] = None,
        rule_filter: Optional[str] = None,
        page: int = 1,
        limit: int = 50,
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Cross-compares `panchayat_voters` against the Nagar Panchayat Master database (`voters` table).
        Identifies Dual/Duplicate Voters (दोहरी मतदाता) across 3 tiers:
        1. 🎯 सटीक EPIC No मिलान (Exact EPIC ID Match)
        2. ✨ सटीक नाम + पिता/पति का नाम मिलान (Exact Name + Relative)
        3. 🤖 लोकल AI ध्वन्यात्मक (Soundex) + आयु समानता (±4 वर्ष)
        """
        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            # Check counts
            cursor.execute("SELECT COUNT(*) FROM panchayat_voters WHERE is_deleted = 0 OR is_deleted IS NULL;")
            total_panchayat = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM voters WHERE is_deleted = 0 OR is_deleted IS NULL;")
            total_nagar = cursor.fetchone()[0]

            if total_panchayat == 0 or total_nagar == 0:
                return {
                    "success": True,
                    "total_panchayat_voters": total_panchayat,
                    "total_nagar_voters": total_nagar,
                    "total_dual_voters": 0,
                    "dual_percentage": 0.0,
                    "matches": [],
                    "page": page,
                    "limit": limit,
                    "total_pages": 1,
                    "message": "पंचायत अथवा नगर पंचायत डेटाबेस रिक्त है।"
                }

            p_where = ["(p.is_deleted = 0 OR p.is_deleted IS NULL)"]
            p_params: List[Any] = []
            if body_name and body_name.strip() and body_name.lower() != "all":
                p_where.append("p.body_name = ?")
                p_params.append(body_name.strip())
            if ward_no and ward_no.strip() and ward_no.lower() != "all":
                p_where.append("p.ward_no = ?")
                p_params.append(ward_no.strip())
            p_where_str = " AND ".join(p_where)

            matched_panchayat_ids = set()
            all_matches: List[Dict[str, Any]] = []

            # -------------------------------------------------------------
            # PASS 1: Exact EPIC Match
            # -------------------------------------------------------------
            sql_epic = f"""
                SELECT
                    p.id as p_id, p.body_type as p_body_type, p.body_name as p_body_name,
                    p.ward_no as p_ward_no, p.serial_no as p_serial_no, p.name as p_name,
                    p.relation_type as p_rel_type, p.relation_name as p_rel_name,
                    p.house_no as p_house_no, p.age as p_age, p.gender as p_gender,
                    p.epic_no as p_epic_no, p.source_file as p_source_file,
                    v.id as v_id, v.part_no as v_part_no, v.serial_no as v_serial_no,
                    v.name as v_name, v.relation_type as v_rel_type, v.relation_name as v_rel_name,
                    v.house_no as v_house_no, v.age as v_age, v.gender as v_gender,
                    v.epic_no as v_epic_no, v.polling_station as v_ps
                FROM panchayat_voters p
                JOIN voters v ON UPPER(p.epic_no) = UPPER(v.epic_no)
                WHERE {p_where_str}
                  AND (v.is_deleted = 0 OR v.is_deleted IS NULL)
                  AND p.epic_no IS NOT NULL AND TRIM(p.epic_no) != ''
                  AND LENGTH(TRIM(p.epic_no)) >= 5
                ORDER BY p.body_name, CAST(p.ward_no AS INTEGER), CAST(p.serial_no AS INTEGER);
            """
            cursor.execute(sql_epic, p_params)
            for r in cursor.fetchall():
                row = dict(r)
                p_id = row["p_id"]
                if p_id in matched_panchayat_ids:
                    continue
                matched_panchayat_ids.add(p_id)
                all_matches.append({
                    "panchayat": {
                        "id": row["p_id"],
                        "body_type": row["p_body_type"],
                        "body_name": row["p_body_name"],
                        "ward_no": row["p_ward_no"],
                        "serial_no": row["p_serial_no"],
                        "name": row["p_name"],
                        "relation_type": row["p_rel_type"],
                        "relation_name": row["p_rel_name"],
                        "house_no": row["p_house_no"],
                        "age": row["p_age"],
                        "gender": row["p_gender"],
                        "epic_no": row["p_epic_no"],
                        "source_file": row["p_source_file"]
                    },
                    "nagar_panchayat": {
                        "id": row["v_id"],
                        "part_no": row["v_part_no"],
                        "serial_no": row["v_serial_no"],
                        "name": row["v_name"],
                        "relation_type": row["v_rel_type"],
                        "relation_name": row["v_rel_name"],
                        "house_no": row["v_house_no"],
                        "age": row["v_age"],
                        "gender": row["v_gender"],
                        "epic_no": row["v_epic_no"],
                        "polling_station": row["v_ps"]
                    },
                    "match_type": "🎯 सटीक EPIC मिलान (Exact EPIC Match)",
                    "match_tag_short": "🎯 सटीक EPIC",
                    "badge_color": "#065F46",
                    "badge_bg": "#D1FAE5",
                    "match_score": 100,
                    "confidence": "सटीक (100%)"
                })

            # -------------------------------------------------------------
            # PASS 2: Exact Normalized Name + Relative Match
            # -------------------------------------------------------------
            sql_name = f"""
                SELECT
                    p.id as p_id, p.body_type as p_body_type, p.body_name as p_body_name,
                    p.ward_no as p_ward_no, p.serial_no as p_serial_no, p.name as p_name,
                    p.relation_type as p_rel_type, p.relation_name as p_rel_name,
                    p.house_no as p_house_no, p.age as p_age, p.gender as p_gender,
                    p.epic_no as p_epic_no, p.source_file as p_source_file,
                    v.id as v_id, v.part_no as v_part_no, v.serial_no as v_serial_no,
                    v.name as v_name, v.relation_type as v_rel_type, v.relation_name as v_rel_name,
                    v.house_no as v_house_no, v.age as v_age, v.gender as v_gender,
                    v.epic_no as v_epic_no, v.polling_station as v_ps
                FROM panchayat_voters p
                JOIN voters v ON p.name_normalized = v.name_normalized
                             AND p.rel_normalized = v.rel_normalized
                WHERE {p_where_str}
                  AND (v.is_deleted = 0 OR v.is_deleted IS NULL)
                  AND p.name_normalized IS NOT NULL AND p.rel_normalized IS NOT NULL
                  AND LENGTH(TRIM(p.rel_normalized)) >= 3
                ORDER BY p.body_name, CAST(p.ward_no AS INTEGER), CAST(p.serial_no AS INTEGER);
            """
            cursor.execute(sql_name, p_params)
            for r in cursor.fetchall():
                row = dict(r)
                p_id = row["p_id"]
                if p_id in matched_panchayat_ids:
                    continue
                matched_panchayat_ids.add(p_id)
                all_matches.append({
                    "panchayat": {
                        "id": row["p_id"],
                        "body_type": row["p_body_type"],
                        "body_name": row["p_body_name"],
                        "ward_no": row["p_ward_no"],
                        "serial_no": row["p_serial_no"],
                        "name": row["p_name"],
                        "relation_type": row["p_rel_type"],
                        "relation_name": row["p_rel_name"],
                        "house_no": row["p_house_no"],
                        "age": row["p_age"],
                        "gender": row["p_gender"],
                        "epic_no": row["p_epic_no"],
                        "source_file": row["p_source_file"]
                    },
                    "nagar_panchayat": {
                        "id": row["v_id"],
                        "part_no": row["v_part_no"],
                        "serial_no": row["v_serial_no"],
                        "name": row["v_name"],
                        "relation_type": row["v_rel_type"],
                        "relation_name": row["v_rel_name"],
                        "house_no": row["v_house_no"],
                        "age": row["v_age"],
                        "gender": row["v_gender"],
                        "epic_no": row["v_epic_no"],
                        "polling_station": row["v_ps"]
                    },
                    "match_type": "✨ सटीक नाम व सम्बन्धी मिलान (Exact Name + Relation)",
                    "match_tag_short": "✨ सटीक नाम व सम्बन्धी",
                    "badge_color": "#1E40AF",
                    "badge_bg": "#DBEAFE",
                    "match_score": 95,
                    "confidence": "अति उच्च (95%)"
                })

            # -------------------------------------------------------------
            # PASS 3: Local AI Phonetic (Soundex) + Age Proximity (±4 years)
            # -------------------------------------------------------------
            sql_phon = f"""
                SELECT
                    p.id as p_id, p.body_type as p_body_type, p.body_name as p_body_name,
                    p.ward_no as p_ward_no, p.serial_no as p_serial_no, p.name as p_name,
                    p.relation_type as p_rel_type, p.relation_name as p_rel_name,
                    p.house_no as p_house_no, p.age as p_age, p.gender as p_gender,
                    p.epic_no as p_epic_no, p.source_file as p_source_file,
                    v.id as v_id, v.part_no as v_part_no, v.serial_no as v_serial_no,
                    v.name as v_name, v.relation_type as v_rel_type, v.relation_name as v_rel_name,
                    v.house_no as v_house_no, v.age as v_age, v.gender as v_gender,
                    v.epic_no as v_epic_no, v.polling_station as v_ps
                FROM panchayat_voters p
                JOIN voters v ON p.name_phonetic = v.name_phonetic
                             AND p.rel_phonetic = v.rel_phonetic
                WHERE {p_where_str}
                  AND (v.is_deleted = 0 OR v.is_deleted IS NULL)
                  AND p.name_phonetic IS NOT NULL AND p.rel_phonetic IS NOT NULL
                  AND LENGTH(TRIM(p.rel_phonetic)) >= 3
                  AND p.age > 0 AND v.age > 0
                  AND ABS(p.age - v.age) <= 4
                ORDER BY p.body_name, CAST(p.ward_no AS INTEGER), CAST(p.serial_no AS INTEGER);
            """
            cursor.execute(sql_phon, p_params)
            for r in cursor.fetchall():
                row = dict(r)
                p_id = row["p_id"]
                if p_id in matched_panchayat_ids:
                    continue
                matched_panchayat_ids.add(p_id)
                all_matches.append({
                    "panchayat": {
                        "id": row["p_id"],
                        "body_type": row["p_body_type"],
                        "body_name": row["p_body_name"],
                        "ward_no": row["p_ward_no"],
                        "serial_no": row["p_serial_no"],
                        "name": row["p_name"],
                        "relation_type": row["p_rel_type"],
                        "relation_name": row["p_rel_name"],
                        "house_no": row["p_house_no"],
                        "age": row["p_age"],
                        "gender": row["p_gender"],
                        "epic_no": row["p_epic_no"],
                        "source_file": row["p_source_file"]
                    },
                    "nagar_panchayat": {
                        "id": row["v_id"],
                        "part_no": row["v_part_no"],
                        "serial_no": row["v_serial_no"],
                        "name": row["v_name"],
                        "relation_type": row["v_rel_type"],
                        "relation_name": row["v_rel_name"],
                        "house_no": row["v_house_no"],
                        "age": row["v_age"],
                        "gender": row["v_gender"],
                        "epic_no": row["v_epic_no"],
                        "polling_station": row["v_ps"]
                    },
                    "match_type": "🤖 लोकल AI ध्वन्यात्मक (Soundex) + आयु समानता (±4 वर्ष)",
                    "match_tag_short": "🤖 AI Soundex + आयु",
                    "badge_color": "#9A3412",
                    "badge_bg": "#FFEDD5",
                    "match_score": 85,
                    "confidence": "AI संभावित (85%)"
                })

        # Apply rule filter if specified
        if rule_filter and rule_filter != "all":
            if rule_filter == "epic":
                filtered_matches = [m for m in all_matches if "EPIC" in m["match_type"]]
            elif rule_filter == "name":
                filtered_matches = [m for m in all_matches if "सटीक नाम" in m["match_type"]]
            elif rule_filter == "ai_soundex":
                filtered_matches = [m for m in all_matches if "Soundex" in m["match_type"]]
            else:
                filtered_matches = all_matches
        else:
            filtered_matches = all_matches

        total_dual = len(filtered_matches)
        dual_pct = round((total_dual / total_panchayat * 100), 1) if total_panchayat > 0 else 0.0

        # Pagination
        page_val = max(1, page)
        limit_val = max(1, min(limit, 200))
        start_idx = (page_val - 1) * limit_val
        end_idx = start_idx + limit_val
        paginated_matches = filtered_matches[start_idx:end_idx]
        total_pages = (total_dual + limit_val - 1) // limit_val if limit_val > 0 else 1

        epic_cnt = sum(1 for m in all_matches if "EPIC" in m["match_type"])
        name_cnt = sum(1 for m in all_matches if "सटीक नाम" in m["match_type"])
        ai_cnt = sum(1 for m in all_matches if "Soundex" in m["match_type"])

        return {
            "success": True,
            "total_panchayat_voters": total_panchayat,
            "total_nagar_voters": total_nagar,
            "total_dual_voters": total_dual,
            "dual_percentage": dual_pct,
            "epic_matches_count": epic_cnt,
            "name_matches_count": name_cnt,
            "ai_matches_count": ai_cnt,
            "page": page_val,
            "limit": limit_val,
            "total_pages": total_pages,
            "matches": paginated_matches
        }

    # =========================================================================
    # EXCEL EXPORT GENERATORS
    # =========================================================================

    @classmethod
    def generate_dual_voters_excel(
        cls,
        output_path: str,
        body_name: Optional[str] = None,
        ward_no: Optional[str] = None,
        db_id: Optional[str] = None
    ) -> str:
        """
        Generates a professionally styled Excel report comparing Panchayat vs Nagar Panchayat Dual Voters.
        Side-by-side presentation of matched voter credentials.
        """
        res = cls.compare_with_nagar_panchayat(body_name=body_name, ward_no=ward_no, page=1, limit=50000, db_id=db_id)
        matches = res.get("matches", [])

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "दोहरा मतदाता तुलना"
        ws.views.sheetView[0].showGridLines = True

        # Styles
        header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
        panchayat_hdr_fill = PatternFill(start_color="065F46", end_color="065F46", fill_type="solid")
        nagar_hdr_fill = PatternFill(start_color="1D4ED8", end_color="1D4ED8", fill_type="solid")
        summary_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
        zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
        epic_tag_fill = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")
        name_tag_fill = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")
        ai_tag_fill = PatternFill(start_color="FFEDD5", end_color="FFEDD5", fill_type="solid")

        white_font_bold = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        title_font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
        sub_font = Font(name="Calibri", size=9, italic=True, color="E2E8F0")
        cell_font = Font(name="Calibri", size=10)
        bold_cell_font = Font(name="Calibri", size=10, bold=True)
        center_align = Alignment(horizontal="center", vertical="center")
        left_align = Alignment(horizontal="left", vertical="center")
        thin_border = Border(
            left=Side(style='thin', color="CBD5E1"),
            right=Side(style='thin', color="CBD5E1"),
            top=Side(style='thin', color="CBD5E1"),
            bottom=Side(style='thin', color="CBD5E1")
        )

        # Title Banner (Row 1-2)
        ws.merge_cells("A1:Q1")
        top_cell = ws["A1"]
        top_cell.value = "⚖️ पंचायत एवं नगर पंचायत दोहरी मतदाता मिलान रिपोर्ट (Dual Voters Comparison Register)"
        top_cell.font = title_font
        top_cell.fill = header_fill
        top_cell.alignment = center_align
        ws.row_dimensions[1].height = 36

        ws.merge_cells("A2:Q2")
        meta_cell = ws["A2"]
        date_str = datetime.now().strftime("%d-%m-%Y %H:%M")
        meta_cell.value = f"विश्लेषण तिथि: {date_str} | कुल पंचायत मतदाता: {res.get('total_panchayat_voters', 0)} | दोहरी मतदाता: {len(matches)} ({res.get('dual_percentage', 0)}%) | ECI व राज्य निर्वाचन आयोग डेटा संरेखण"
        meta_cell.font = sub_font
        meta_cell.fill = header_fill
        meta_cell.alignment = center_align
        ws.row_dimensions[2].height = 20

        # Sub-header Grouping Banner (Row 3)
        ws["A3"].value = ""
        ws["A3"].fill = header_fill

        ws.merge_cells("B3:I3")
        ws["B3"].value = "🏛️ ग्राम / नगर पंचायत रिकॉर्ड (Panchayat Electoral Roll)"
        ws["B3"].fill = panchayat_hdr_fill
        ws["B3"].font = white_font_bold
        ws["B3"].alignment = center_align

        ws.merge_cells("J3:P3")
        ws["J3"].value = "🏢 नगर पंचायत मास्टर रिकॉर्ड (Nagar Panchayat ECI Master Database)"
        ws["J3"].fill = nagar_hdr_fill
        ws["J3"].font = white_font_bold
        ws["J3"].alignment = center_align

        ws["Q3"].value = ""
        ws["Q3"].fill = header_fill
        ws.row_dimensions[3].height = 26

        # Detailed Column Headers (Row 4)
        col_headers = [
            ("A", "क्र०"),
            ("B", "पंचायत / निकाय"),
            ("C", "वार्ड नं०"),
            ("D", "क्र० #"),
            ("E", "मतदाता का नाम"),
            ("F", "पिता / पति का नाम"),
            ("G", "आयु/लिंग"),
            ("H", "मकान नं०"),
            ("I", "पहचान पत्र (EPIC)"),
            ("J", "भाग नं०"),
            ("K", "क्र० #"),
            ("L", "मतदाता का नाम"),
            ("M", "संबंधी का नाम"),
            ("N", "आयु/लिंग"),
            ("O", "मकान नं०"),
            ("P", "पहचान पत्र (EPIC)"),
            ("Q", "मिलान प्रकार")
        ]

        ws.row_dimensions[4].height = 24
        for col_letter, header_txt in col_headers:
            cell = ws[f"{col_letter}4"]
            cell.value = header_txt
            cell.font = white_font_bold
            cell.alignment = center_align
            if col_letter in ("B", "C", "D", "E", "F", "G", "H", "I"):
                cell.fill = panchayat_hdr_fill
            elif col_letter in ("J", "K", "L", "M", "N", "O", "P"):
                cell.fill = nagar_hdr_fill
            else:
                cell.fill = header_fill

        # Data Rows
        row_idx = 5
        for idx, m in enumerate(matches, start=1):
            p = m.get("panchayat", {})
            v = m.get("nagar_panchayat", {})
            is_zebra = (idx % 2 == 0)

            ws.row_dimensions[row_idx].height = 22

            row_data = [
                (idx, center_align, bold_cell_font),
                (p.get("body_name") or "-", left_align, cell_font),
                (p.get("ward_no") or "-", center_align, cell_font),
                (p.get("serial_no") or "-", center_align, bold_cell_font),
                (p.get("name") or "", left_align, bold_cell_font),
                (f"({p.get('relation_type') or 'पिता'}) {p.get('relation_name') or '-'}", left_align, cell_font),
                (f"{p.get('age') or '-'} ({p.get('gender') or '-'})", center_align, cell_font),
                (p.get("house_no") or "-", center_align, cell_font),
                (p.get("epic_no") or "N/A", center_align, bold_cell_font),
                (f"भाग {v.get('part_no') or '-'}", center_align, cell_font),
                (f"#{v.get('serial_no') or '-'}", center_align, bold_cell_font),
                (v.get("name") or "", left_align, bold_cell_font),
                (f"({v.get('relation_type') or 'पिता'}) {v.get('relation_name') or '-'}", left_align, cell_font),
                (f"{v.get('age') or '-'} ({v.get('gender') or '-'})", center_align, cell_font),
                (v.get("house_no") or "-", center_align, cell_font),
                (v.get("epic_no") or "N/A", center_align, bold_cell_font),
                (m.get("match_tag_short") or m.get("match_type") or "-", center_align, bold_cell_font)
            ]

            for c_idx, (val, align, font_style) in enumerate(row_data, start=1):
                col_chr = get_column_letter(c_idx)
                c = ws[f"{col_chr}{row_idx}"]
                c.value = val
                c.alignment = align
                c.font = font_style
                c.border = thin_border
                if c_idx == 17:
                    # Tag Fill
                    if "EPIC" in str(val):
                        c.fill = epic_tag_fill
                    elif "सटीक" in str(val):
                        c.fill = name_tag_fill
                    else:
                        c.fill = ai_tag_fill
                elif is_zebra:
                    c.fill = zebra_fill

            row_idx += 1

        # Auto-fit columns
        for col in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col[0].column)
            for cell in col:
                val_str = str(cell.value or "")
                if cell.row in (1, 2, 3):
                    continue
                max_len = max(max_len, len(val_str))
            ws.column_dimensions[col_letter].width = max(max_len + 3, 11)

        ws.column_dimensions["A"].width = 6
        ws.column_dimensions["B"].width = 18
        ws.column_dimensions["E"].width = 20
        ws.column_dimensions["F"].width = 22
        ws.column_dimensions["L"].width = 20
        ws.column_dimensions["M"].width = 22
        ws.column_dimensions["Q"].width = 22

        out_dir = os.path.dirname(output_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        wb.save(output_path)
        return output_path

    @classmethod
    def delete_voter(cls, voter_id: int, db_id: Optional[str] = None) -> bool:
        """Deletes a specific voter from panchayat_voters."""
        try:
            with VoterDatabase.get_connection(db_id=db_id, purpose="write") as conn:
                cls.ensure_table(conn)
                cursor = conn.cursor()
                cursor.execute("DELETE FROM panchayat_voters WHERE id = ?;", (voter_id,))
                conn.commit()
                return cursor.rowcount > 0
        except Exception:
            return False

    @classmethod
    def delete_body(cls, body_name: str, db_id: Optional[str] = None) -> int:
        """Deletes all voters belonging to a specific body name."""
        try:
            with VoterDatabase.get_connection(db_id=db_id, purpose="write") as conn:
                cls.ensure_table(conn)
                cursor = conn.cursor()
                cursor.execute("DELETE FROM panchayat_voters WHERE body_name = ?;", (body_name,))
                conn.commit()
                return cursor.rowcount
        except Exception:
            return 0

    @classmethod
    def delete_by_source_file(cls, source_file: str, db_id: Optional[str] = None) -> int:
        """Deletes all voters belonging to a specific source file."""
        try:
            with VoterDatabase.get_connection(db_id=db_id, purpose="write") as conn:
                cls.ensure_table(conn)
                cursor = conn.cursor()
                cursor.execute("DELETE FROM panchayat_voters WHERE source_file = ?;", (source_file,))
                conn.commit()
                return cursor.rowcount
        except Exception:
            return 0

    @classmethod
    def delete_all_voters(cls, db_id: Optional[str] = None) -> int:
        """Deletes all records from panchayat_voters table."""
        try:
            with VoterDatabase.get_connection(db_id=db_id, purpose="write") as conn:
                cls.ensure_table(conn)
                cursor = conn.cursor()
                cursor.execute("DELETE FROM panchayat_voters;")
                conn.commit()
                return cursor.rowcount
        except Exception:
            return 0

    @classmethod
    def delete_filtered_voters(
        cls,
        search: Optional[str] = None,
        body_type: Optional[str] = None,
        body_name: Optional[str] = None,
        ward_no: Optional[str] = None,
        part_no: Optional[str] = None,
        gender: Optional[str] = None,
        db_id: Optional[str] = None
    ) -> int:
        """Deletes all voters in panchayat_voters matching the specified filter criteria."""
        where = ["(is_deleted = 0 OR is_deleted IS NULL)"]
        params: List[Any] = []

        if search and search.strip():
            s = search.strip()
            where.append("(name LIKE ? OR relation_name LIKE ? OR UPPER(epic_no) LIKE ? OR house_no LIKE ? OR part_no LIKE ?)")
            params.extend([f"%{s}%", f"%{s}%", f"%{s.upper()}%", f"%{s}%", f"%{s}%"])

        if body_type and body_type.strip() and body_type.lower() != "all":
            where.append("body_type = ?")
            params.append(body_type.strip())

        if body_name and body_name.strip() and body_name.lower() != "all":
            where.append("body_name = ?")
            params.append(body_name.strip())

        if ward_no and ward_no.strip() and ward_no.lower() != "all":
            where.append("ward_no = ?")
            params.append(ward_no.strip())

        if part_no and part_no.strip() and part_no.lower() != "all":
            where.append("part_no = ?")
            params.append(part_no.strip())

        if gender and gender.strip() and gender.lower() != "all":
            where.append("gender = ?")
            params.append(gender.strip())

        where_str = " AND ".join(where)

        try:
            with VoterDatabase.get_connection(db_id=db_id, purpose="write") as conn:
                cls.ensure_table(conn)
                cursor = conn.cursor()
                cursor.execute(f"DELETE FROM panchayat_voters WHERE {where_str};", params)
                conn.commit()
                return cursor.rowcount
        except Exception as e:
            print(f"[ERROR] delete_filtered_voters failed: {e}")
            return 0

    @classmethod
    def search_voters(
        cls,
        query: Optional[str] = None,
        name: Optional[str] = None,
        relation_name: Optional[str] = None,
        epic_no: Optional[str] = None,
        house_no: Optional[str] = None,
        body_name: Optional[str] = None,
        ward_no: Optional[str] = None,
        part_no: Optional[str] = None,
        mohalla: Optional[str] = None,
        polling_station: Optional[str] = None,
        gender: Optional[str] = None,
        min_age: Optional[int] = None,
        max_age: Optional[int] = None,
        page: int = 1,
        limit: int = 30,
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Fast online public search across Panchayat / Nikay voters table.
        Supports universal query string and multi-field advanced filters.
        """
        page_val = max(1, page)
        limit_val = max(1, min(limit, 200))
        offset = (page_val - 1) * limit_val

        where = ["(is_deleted = 0 OR is_deleted IS NULL)"]
        params: List[Any] = []

        if query and query.strip():
            q = query.strip()
            where.append("""(
                name LIKE ? OR relation_name LIKE ? OR UPPER(epic_no) LIKE ? OR house_no LIKE ?
                OR ward_name LIKE ? OR polling_station LIKE ? OR polling_booth LIKE ? OR mohalla LIKE ?
            )""")
            like_q = f"%{q}%"
            params.extend([like_q, like_q, f"%{q.upper()}%", like_q, like_q, like_q, like_q, like_q])

        if name and name.strip():
            where.append("name LIKE ?")
            params.append(f"%{name.strip()}%")

        if relation_name and relation_name.strip():
            where.append("relation_name LIKE ?")
            params.append(f"%{relation_name.strip()}%")

        if epic_no and epic_no.strip():
            where.append("UPPER(epic_no) LIKE ?")
            params.append(f"%{epic_no.strip().upper()}%")

        if house_no and house_no.strip():
            where.append("house_no LIKE ?")
            params.append(f"%{house_no.strip()}%")

        if body_name and body_name.strip() and body_name.lower() != "all":
            where.append("body_name = ?")
            params.append(body_name.strip())

        if ward_no and ward_no.strip() and ward_no.lower() != "all":
            where.append("ward_no = ?")
            params.append(ward_no.strip())

        if part_no and part_no.strip() and part_no.lower() != "all":
            where.append("part_no = ?")
            params.append(part_no.strip())

        if mohalla and mohalla.strip():
            where.append("mohalla LIKE ?")
            params.append(f"%{mohalla.strip()}%")

        if polling_station and polling_station.strip() and polling_station.lower() != "all":
            where.append("polling_station LIKE ?")
            params.append(f"%{polling_station.strip()}%")

        if gender and gender.strip() and gender.lower() != "all":
            clean_g = "पुरुष" if "पु" in gender or gender == "M" else ("महिला" if "म" in gender or gender == "F" else gender)
            where.append("(gender = ? OR gender = ?)")
            params.extend([clean_g, "M" if clean_g == "पुरुष" else "F"])

        if min_age is not None:
            where.append("age >= ?")
            params.append(int(min_age))

        if max_age is not None:
            where.append("age <= ?")
            params.append(int(max_age))

        where_str = " AND ".join(where)

        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            cursor.execute(f"SELECT COUNT(*) FROM panchayat_voters WHERE {where_str};", params)
            total = cursor.fetchone()[0]

            sql = f"""
                SELECT id, body_type, body_name, ward_no, ward_name, part_no, polling_booth, mohalla, serial_no,
                       name, relation_type, relation_name, house_no, age, gender, epic_no,
                       polling_station, source_file, created_at
                FROM panchayat_voters
                WHERE {where_str}
                ORDER BY body_name ASC, CAST(ward_no AS INTEGER) ASC, CAST(part_no AS INTEGER) ASC, CAST(serial_no AS INTEGER) ASC, id ASC
                LIMIT ? OFFSET ?;
            """
            cursor.execute(sql, params + [limit_val, offset])
            voters = [dict(r) for r in cursor.fetchall()]

        total_pages = (total + limit_val - 1) // limit_val if limit_val > 0 else 1

        return {
            "success": True,
            "total": total,
            "page": page_val,
            "limit": limit_val,
            "total_pages": total_pages,
            "records": voters,
            "voters": voters
        }

    @classmethod
    def get_search_filter_options(cls, db_id: Optional[str] = None) -> Dict[str, Any]:
        """Returns distinct filter options for the Panchayat online search portal."""
        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            cursor.execute("SELECT DISTINCT body_name FROM panchayat_voters WHERE (is_deleted = 0 OR is_deleted IS NULL) AND body_name IS NOT NULL AND body_name != '' ORDER BY body_name ASC;")
            bodies = [r[0] for r in cursor.fetchall()]

            cursor.execute("SELECT DISTINCT ward_no, ward_name, body_name FROM panchayat_voters WHERE (is_deleted = 0 OR is_deleted IS NULL) AND ward_no IS NOT NULL AND ward_no != '' ORDER BY CAST(ward_no AS INTEGER) ASC;")
            wards = [{"ward_no": r[0], "ward_name": r[1] or "", "body_name": r[2] or ""} for r in cursor.fetchall()]

            cursor.execute("SELECT DISTINCT part_no FROM panchayat_voters WHERE (is_deleted = 0 OR is_deleted IS NULL) AND part_no IS NOT NULL AND part_no != '' ORDER BY CAST(part_no AS INTEGER) ASC;")
            parts = [r[0] for r in cursor.fetchall()]

            cursor.execute("SELECT DISTINCT polling_station FROM panchayat_voters WHERE (is_deleted = 0 OR is_deleted IS NULL) AND polling_station IS NOT NULL AND polling_station != '' ORDER BY polling_station ASC;")
            stations = [r[0] for r in cursor.fetchall()]

            cursor.execute("SELECT COUNT(*) FROM panchayat_voters WHERE is_deleted = 0 OR is_deleted IS NULL;")
            total_voters = cursor.fetchone()[0]

            return {
                "success": True,
                "total_voters": total_voters,
                "bodies": bodies,
                "wards": wards,
                "parts": parts,
                "polling_stations": stations
            }

    @classmethod
    def generate_search_excel(
        cls,
        output_path: str,
        query: Optional[str] = None,
        body_name: Optional[str] = None,
        ward_no: Optional[str] = None,
        part_no: Optional[str] = None,
        db_id: Optional[str] = None
    ) -> str:
        """Exports matching panchayat voters to styled Excel file."""
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter

        search_res = cls.search_voters(
            query=query,
            body_name=body_name,
            ward_no=ward_no,
            part_no=part_no,
            page=1,
            limit=5000,
            db_id=db_id
        )
        voters = search_res.get("voters", [])

        wb = Workbook()
        ws = wb.active
        ws.title = "पंचायत मतदाता सूची"
        ws.views.sheetView[0].showGridLines = True

        title_font = Font(name="Calibri", size=15, bold=True, color="FFFFFF")
        title_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
        header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="3B82F6", end_color="3B82F6", fill_type="solid")
        data_font = Font(name="Calibri", size=10)
        zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

        thin_side = Side(style="thin", color="CBD5E1")
        border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

        ws.merge_cells("A1:M1")
        t_cell = ws["A1"]
        t_cell.value = f"पंचायत एवं नगरीय निकाय मतदाता खोज रिपोर्ट (कुल {len(voters)} मतदाता)"
        t_cell.font = title_font
        t_cell.fill = title_fill
        t_cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 36

        headers = [
            "क्र०सं०", "निकाय / पंचायत", "वार्ड सं०", "वार्ड का नाम", "भाग संख्या", "सीरियल",
            "मतदाता का नाम", "संबंध", "संबंधी का नाम", "मकान सं०", "आयु / लिंग",
            "मतदान केंद्र व स्थल", "संबद्ध मोहल्ला"
        ]

        for col_idx, h in enumerate(headers, 1):
            cell = ws.cell(row=2, column=col_idx, value=h)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = border
        ws.row_dimensions[2].height = 24

        for row_idx, v in enumerate(voters, 3):
            is_zebra = (row_idx % 2 == 0)
            g_str = f"{v.get('age') or '-'} / {v.get('gender') or '-'}"
            loc_str = v.get("polling_booth") or v.get("polling_station") or ""
            row_data = [
                row_idx - 2,
                v.get("body_name") or "",
                v.get("ward_no") or "",
                v.get("ward_name") or "",
                v.get("part_no") or "",
                v.get("serial_no") or "",
                v.get("name") or "",
                v.get("relation_type") or "पिता",
                v.get("relation_name") or "",
                v.get("house_no") or "",
                g_str,
                loc_str,
                v.get("mohalla") or ""
            ]
            for c_idx, val in enumerate(row_data, 1):
                c = ws.cell(row=row_idx, column=c_idx, value=val)
                c.font = data_font
                c.border = border
                if is_zebra:
                    c.fill = zebra_fill
                if c_idx in (1, 3, 5, 6, 11):
                    c.alignment = Alignment(horizontal="center")

        for col in ws.columns:
            max_len = max(len(str(cell.value or "")) for cell in col if cell.row > 1)
            col_letter = get_column_letter(col[0].column)
            ws.column_dimensions[col_letter].width = max(max_len + 3, 11)

        out_dir = os.path.dirname(output_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        wb.save(output_path)
        return output_path

    @classmethod
    def enhance_with_local_ai(
        cls,
        body_name: Optional[str] = None,
        uploads_dir: str = "uploads",
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Safe Non-Destructive Local AI Audit & Correction across `panchayat_voters`:
        1. NEVER deletes/re-inserts rows (preserves part_no, polling_booth, ward_no, mohalla, and manual user edits).
        2. Evaluates every record first: if already clean/valid ("पहले वाला ही ठीक है"), leaves text 100% untouched.
        3. Only applies `ULBExtractor.decode_sec_up_font` when legacy SEC UP font glyphs are genuinely present
           (never runs legacy pre-matra flipping or compound-splitting on clean Unicode names).
        4. Uses `DevanagariLinguisticAI`, `DualPassErrorCorrector`, and targeted `AI Auto-Fill` PDF crop rescan
           ONLY on defective rows, and saves changes ONLY when quality strictly improves or resolves a concrete defect.
        """
        from .ulb_extractor import ULBExtractor
        from .error_corrector import DualPassErrorCorrector, LocalScanQualityAI, DevanagariLinguisticAI
        from .ai_search import normalize_devanagari, get_phonetic_key

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        total_checked = 0
        repaired_count = 0
        already_clean_count = 0
        sources_processed = []
        pending_updates = []

        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            query = """
                SELECT id, source_file, name, relation_type, relation_name, house_no, age, gender, epic_no,
                       name_normalized, name_phonetic, rel_normalized, rel_phonetic
                FROM panchayat_voters
                WHERE (is_deleted = 0 OR is_deleted IS NULL)
            """
            params = []
            if body_name and body_name.strip() and body_name.lower() != "all":
                query += " AND body_name = ?"
                params.append(body_name.strip())

            cursor.execute(query, params)
            rows = cursor.fetchall()

        per_source_repaired = defaultdict(int)
        per_source_total = defaultdict(int)

        for row in rows:
            (v_id, src_file, r_name, r_rel_type, r_rel_name, r_house, r_age, r_gender, r_epic,
             old_nm, old_pm, old_nr, old_pr) = row
            total_checked += 1
            src_label = src_file or "अज्ञात फ़ाइल"
            per_source_total[src_label] += 1

            orig_name = (r_name or "").strip()
            orig_rel = (r_rel_name or "").strip()
            orig_house = (r_house or "").strip()
            orig_rel_type = (r_rel_type or "पिता").strip()
            orig_gender = (r_gender or "पुरुष").strip()

            has_legacy_n = ULBExtractor.has_legacy_sec_glyphs(orig_name)
            has_legacy_r = ULBExtractor.has_legacy_sec_glyphs(orig_rel)
            has_legacy_h = ULBExtractor.has_legacy_sec_glyphs(orig_house)

            pre_n_score, _ = DevanagariLinguisticAI.score_devanagari_quality(orig_name)
            pre_r_score, _ = DevanagariLinguisticAI.score_devanagari_quality(orig_rel) if orig_rel else (1.0, [])
            repaired_n_preview = DevanagariLinguisticAI.clean_and_repair_hindi_name(orig_name)
            repaired_r_preview = DevanagariLinguisticAI.clean_and_repair_hindi_name(orig_rel) if orig_rel else ""
            has_linguistic_fix = bool(
                (repaired_n_preview and repaired_n_preview != orig_name)
                or (repaired_r_preview and repaired_r_preview != orig_rel)
            )

            rec_dict = {
                "name": orig_name,
                "relation_type": orig_rel_type,
                "relation_name": orig_rel,
                "house_no": orig_house,
                "age": r_age,
                "gender": orig_gender,
                "epic_no": r_epic or ""
            }
            eval_res = LocalScanQualityAI.evaluate_record_quality(rec_dict)
            is_already_clean = (
                eval_res.get("is_perfect", False)
                and not has_legacy_n
                and not has_legacy_r
                and not has_legacy_h
                and not has_linguistic_fix
                and pre_n_score >= 0.85
                and pre_r_score >= 0.85
            )

            cand_name = orig_name
            cand_rel = orig_rel
            cand_house = orig_house
            cand_rel_type = orig_rel_type
            cand_age = r_age
            cand_gender = orig_gender

            if is_already_clean:
                already_clean_count += 1
            else:
                # Step 1: Decode legacy SEC glyphs ONLY if genuinely present
                if has_legacy_n:
                    cand_name = ULBExtractor.decode_sec_up_font(orig_name)
                if has_legacy_r:
                    cand_rel = ULBExtractor.decode_sec_up_font(orig_rel)
                if has_legacy_h:
                    cand_house = clean_house_no(cls._convert_devanagari_digits(ULBExtractor.decode_sec_up_font(orig_house)))

                # Step 2: DevanagariLinguisticAI + DualPassErrorCorrector (safe non-inverting repairs)
                work_dict = {
                    "name": cand_name,
                    "relation_type": cand_rel_type,
                    "relation_name": cand_rel,
                    "house_no": cand_house,
                    "age": cand_age,
                    "gender": cand_gender,
                    "epic_no": r_epic or ""
                }
                work_eval = LocalScanQualityAI.evaluate_record_quality(work_dict)
                corrected_rec, _ = DualPassErrorCorrector.apply_intelligent_corrections(work_dict, work_eval)

                # Step 3: If still defective (low Devanagari score or broken legacy text) and PDF exists,
                # run high-precision AI Auto-Fill crop rescan ONLY on this defective voter!
                post_n_score, _ = DevanagariLinguisticAI.score_devanagari_quality(corrected_rec.get("name", ""))
                post_r_score, _ = DevanagariLinguisticAI.score_devanagari_quality(corrected_rec.get("relation_name", "")) if corrected_rec.get("relation_name") else (1.0, [])

                if (post_n_score < 0.82 or post_r_score < 0.82 or has_legacy_n or has_legacy_r) and src_file:
                    try:
                        rescan_res = cls.get_voter_crop_and_rescan(
                            voter_id=v_id,
                            rescan=True,
                            uploads_dir=uploads_dir,
                            db_id=db_id
                        )
                        rsc = (rescan_res or {}).get("rescanned")
                        if rsc:
                            rn = (rsc.get("name") or "").strip()
                            rr = (rsc.get("relation_name") or "").strip()
                            rn_score, _ = DevanagariLinguisticAI.score_devanagari_quality(rn)
                            rr_score, _ = DevanagariLinguisticAI.score_devanagari_quality(rr) if rr else (0.0, [])
                            if rn and len(rn) >= 2 and rn_score > post_n_score:
                                corrected_rec["name"] = rn
                                post_n_score = rn_score
                            if rr and len(rr) >= 2 and rr_score > post_r_score:
                                corrected_rec["relation_name"] = rr
                                post_r_score = rr_score
                            if not corrected_rec.get("house_no") and rsc.get("house_no"):
                                corrected_rec["house_no"] = rsc["house_no"]
                            if (corrected_rec.get("age") is None or corrected_rec.get("age", 0) < 18) and rsc.get("age"):
                                corrected_rec["age"] = rsc["age"]
                    except Exception:
                        pass

                # Commit field changes ONLY if quality did not regress
                final_n = corrected_rec.get("name") or orig_name
                final_r = corrected_rec.get("relation_name") if corrected_rec.get("relation_name") is not None else orig_rel
                final_n_score, _ = DevanagariLinguisticAI.score_devanagari_quality(final_n)
                final_r_score, _ = DevanagariLinguisticAI.score_devanagari_quality(final_r) if final_r else (1.0, [])

                cand_name = final_n if (final_n_score >= pre_n_score or has_legacy_n) else orig_name
                cand_rel = final_r if (final_r_score >= pre_r_score or has_legacy_r) else orig_rel
                cand_house = corrected_rec.get("house_no") if corrected_rec.get("house_no") is not None else orig_house
                cand_rel_type = corrected_rec.get("relation_type") or orig_rel_type
                cand_age = corrected_rec.get("age") if corrected_rec.get("age") is not None else r_age
                cand_gender = corrected_rec.get("gender") or orig_gender

            norm_m = normalize_devanagari(cand_name)
            phon_m = get_phonetic_key(cand_name)
            norm_r = normalize_devanagari(cand_rel)
            phon_r = get_phonetic_key(cand_rel)

            text_changed = (
                cand_name != orig_name or
                cand_rel != orig_rel or
                cand_house != orig_house or
                cand_rel_type != orig_rel_type or
                cand_age != r_age or
                cand_gender != orig_gender
            )
            index_changed = (
                norm_m != (old_nm or "") or
                phon_m != (old_pm or "") or
                norm_r != (old_nr or "") or
                phon_r != (old_pr or "")
            )

            if text_changed or index_changed:
                if text_changed:
                    repaired_count += 1
                    per_source_repaired[src_label] += 1
                pending_updates.append((
                    cand_name, cand_rel_type, cand_rel, cand_house, cand_age, cand_gender,
                    now_str, norm_m, phon_m, norm_r, phon_r, v_id
                ))

        if pending_updates:
            with VoterDatabase.get_connection(db_id=db_id, purpose="write") as wconn:
                wcur = wconn.cursor()
                wcur.executemany("""
                    UPDATE panchayat_voters
                    SET name = ?, relation_type = ?, relation_name = ?, house_no = ?,
                        age = ?, gender = ?, updated_at = ?,
                        name_normalized = ?, name_phonetic = ?, rel_normalized = ?, rel_phonetic = ?
                    WHERE id = ?;
                """, pending_updates)
                wconn.commit()

        for src_label, tot in per_source_total.items():
            rep = per_source_repaired.get(src_label, 0)
            sources_processed.append(f"{src_label} (जाँचे गए: {tot}, सुधारे गए: {rep})")

        return {
            "success": True,
            "enhanced_count": repaired_count,
            "checked_count": total_checked,
            "already_clean_count": already_clean_count,
            "sources_processed": sources_processed,
            "message": f"लोकल AI सुरक्षित जाँच पूर्ण: कुल {total_checked} रिकॉर्ड्स में से {already_clean_count} पहले से शुद्ध थे और {repaired_count} त्रुटिपूर्ण रिकॉर्ड्स बिना किसी डेटा हानि के सुधारे गए।"
        }

    @classmethod
    def bulk_update_voters(
        cls,
        filter_params: Dict[str, Any],
        update_values: Dict[str, Any],
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Bulk updates administrative fields (ward_no, ward_name, part_no, body_name,
        polling_station, polling_booth, mohalla) across voters matching the filter.
        """
        allowed_updates = {
            "ward_no", "ward_name", "part_no", "body_name", "body_type",
            "polling_station", "polling_booth", "mohalla"
        }
        updates = {k: str(v).strip() for k, v in update_values.items() if k in allowed_updates and v is not None}
        if not updates:
            return {"success": False, "updated_count": 0, "message": "कोई अपडेट मान प्रदान नहीं किया गया।"}

        # Enforce that part_no is never blank if part_no is being updated
        if "part_no" in updates and not updates["part_no"]:
            updates["part_no"] = updates.get("ward_no") or "1"

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        updates["updated_at"] = now_str

        with VoterDatabase.get_connection(db_id=db_id, purpose="write") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            where_clauses = ["is_deleted = 0"]
            where_vals = []

            if filter_params.get("voter_ids"):
                ids = filter_params["voter_ids"]
                placeholders = ",".join("?" for _ in ids)
                where_clauses.append(f"id IN ({placeholders})")
                where_vals.extend(ids)
            else:
                if filter_params.get("body_name"):
                    where_clauses.append("body_name = ?")
                    where_vals.append(filter_params["body_name"].strip())
                if filter_params.get("ward_no"):
                    where_clauses.append("ward_no = ?")
                    where_vals.append(str(filter_params["ward_no"]).strip())
                if filter_params.get("part_no"):
                    where_clauses.append("part_no = ?")
                    where_vals.append(str(filter_params["part_no"]).strip())
                if filter_params.get("source_file"):
                    where_clauses.append("source_file = ?")
                    where_vals.append(filter_params["source_file"].strip())

            set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
            query = f"UPDATE panchayat_voters SET {set_clause} WHERE {' AND '.join(where_clauses)};"
            params = list(updates.values()) + where_vals

            cursor.execute(query, params)
            updated_count = cursor.rowcount
            conn.commit()

        return {
            "success": True,
            "updated_count": updated_count,
            "message": f"सफलतापूर्वक {updated_count} मतदाताओं के विवरण अपडेट किए गए।"
        }

    @classmethod
    def get_voter(cls, voter_id: int, db_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Retrieves a single voter from `panchayat_voters` table."""
        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM panchayat_voters WHERE id = ?;", (voter_id,))
            row = cursor.fetchone()
            if not row:
                return None
            return dict(row)

    @classmethod
    def update_voter(
        cls,
        voter_id: int,
        updates: Dict[str, Any],
        db_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Updates an individual voter's attributes in `panchayat_voters`.
        Re-computes Devanagari normalized variants and Soundex keys if name or relation is updated.
        """
        allowed_fields = {
            "name", "relation_type", "relation_name", "house_no", "age", "gender",
            "serial_no", "ward_no", "ward_name", "part_no", "polling_booth",
            "polling_station", "mohalla", "section_no"
        }
        filtered_updates = {k: v for k, v in updates.items() if k in allowed_fields}
        if not filtered_updates:
            return cls.get_voter(voter_id, db_id=db_id)

        # Name normalization & phonetics if name modified
        if "name" in filtered_updates and filtered_updates["name"]:
            try:
                from .error_corrector import DevanagariLinguisticAI
                filtered_updates["name"] = DevanagariLinguisticAI.clean_and_repair_hindi_name(filtered_updates["name"])
            except Exception:
                pass
            norm_m = normalize_devanagari(filtered_updates["name"])
            phon_m = get_phonetic_key(filtered_updates["name"])
            filtered_updates["name_normalized"] = norm_m
            filtered_updates["name_phonetic"] = phon_m

        if "relation_name" in filtered_updates:
            try:
                from .error_corrector import DevanagariLinguisticAI
                if filtered_updates["relation_name"]:
                    filtered_updates["relation_name"] = DevanagariLinguisticAI.clean_and_repair_hindi_name(filtered_updates["relation_name"])
            except Exception:
                pass
            rel_val = filtered_updates["relation_name"] or ""
            norm_r = normalize_devanagari(rel_val)
            phon_r = get_phonetic_key(rel_val)
            filtered_updates["rel_normalized"] = norm_r
            filtered_updates["rel_phonetic"] = phon_r

        if "age" in filtered_updates and filtered_updates["age"] is not None:
            try:
                filtered_updates["age"] = int(filtered_updates["age"])
            except (ValueError, TypeError):
                filtered_updates["age"] = None

        if "serial_no" in filtered_updates and filtered_updates["serial_no"] is not None:
            try:
                filtered_updates["serial_no"] = int(filtered_updates["serial_no"])
            except (ValueError, TypeError):
                pass

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        filtered_updates["updated_at"] = now_str

        with VoterDatabase.get_connection(db_id=db_id, purpose="write") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()
            set_clauses = [f"{k} = ?" for k in filtered_updates.keys()]
            vals = list(filtered_updates.values()) + [voter_id]
            cursor.execute(f"UPDATE panchayat_voters SET {', '.join(set_clauses)} WHERE id = ?;", vals)
            conn.commit()

        return cls.get_voter(voter_id, db_id=db_id)

    @classmethod
    def _locate_pdf(cls, source_file: str, uploads_dir: Optional[str] = None) -> Optional[str]:
        """Locates the source PDF file across potential upload and data directories."""
        if not source_file:
            return None
        from pathlib import Path
        candidate_dirs = []
        if uploads_dir:
            candidate_dirs.append(Path(uploads_dir))
        candidate_dirs.extend([
            Path("uploads"),
            Path("backend/uploads"),
            Path("data"),
            Path(".")
        ])
        
        target_name = os.path.basename(source_file).strip()
        for cdir in candidate_dirs:
            if not cdir.exists():
                continue
            exact = cdir / target_name
            if exact.exists():
                return str(exact)
            for f in cdir.glob("*.pdf"):
                if f.name == target_name or target_name in f.name:
                    return str(f)
        return None

    @staticmethod
    def _convert_devanagari_digits(text: str) -> str:
        """Converts Devanagari numerals to standard ASCII digits."""
        dev_map = {
            '०': '0', '१': '1', '२': '2', '३': '3', '४': '4',
            '५': '5', '६': '6', '७': '7', '८': '8', '९': '9'
        }
        return "".join(dev_map.get(ch, ch) for ch in text)

    @classmethod
    def get_voter_crop_and_rescan(
        cls,
        voter_id: int,
        rescan: bool = False,
        uploads_dir: Optional[str] = None,
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Extracts high-resolution crop of the target voter from the original PDF electoral roll.
        The crop includes context of 2 voters above and 2 voters below, with the target voter highlighted.
        If rescan is True, performs a high-precision targeted OCR / font extraction on that card and returns structured fields.
        """
        import io
        import base64
        import pymupdf as fitz
        from PIL import Image, ImageDraw, ImageOps, ImageEnhance
        from .ocr_extractor import OCRExtractor
        from .ulb_extractor import ULBExtractor

        voter = cls.get_voter(voter_id, db_id=db_id)
        if not voter:
            return {"success": False, "error": "मतदाता रिकॉर्ड नहीं मिला।"}

        source_file = voter.get("source_file") or ""
        pdf_path = cls._locate_pdf(source_file, uploads_dir=uploads_dir)

        if not pdf_path or not os.path.exists(pdf_path):
            return {
                "success": True,
                "voter": voter,
                "has_pdf": False,
                "crop_image_base64": None,
                "rescanned": None,
                "source_file": source_file,
                "page_no": voter.get("page_no") or 1,
                "message": "मूल पीडीएफ फाइल सर्वर पर नहीं मिली। केवल मैनुअल संपादन उपलब्ध है।"
            }

        try:
            doc = fitz.open(pdf_path)
            page_no = voter.get("page_no") or 1
            page_idx = max(0, min(page_no - 1, len(doc) - 1))
            page = doc[page_idx]

            # High-fidelity 300 DPI rendering for crystal clarity
            zoom = 300.0 / 72.0
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)

            words = page.get_text("words")
            page_rect_w = page.rect.width
            page_rect_h = page.rect.height
            doc.close()

            target_serial = voter.get("serial_no")
            target_row_info = None
            target_col_info = None

            # Layout Analysis: SEC UP 2-Column rolls vs 30-card grid
            table_words = [w for w in words if 115 <= w[1] <= 800]
            col_ranges = [
                (1, 0, 298, 30, 62, 155, 250, 275, 298),
                (2, 298, 595, 325, 357, 449.5, 545, 570, 595)
            ]

            is_two_col = len(words) >= 10 and any(w[0] < 298 and 115 <= w[1] <= 800 for w in words) and any(w[0] >= 298 and 115 <= w[1] <= 800 for w in words)

            if is_two_col:
                for col_idx, x_min, x_max, s_lim, h_lim, n_lim, r_lim, g_lim, a_lim in col_ranges:
                    col_w = [w for w in table_words if x_min <= w[0] < x_max]
                    if not col_w:
                        continue
                    sorted_w = sorted(col_w, key=lambda w: (w[1], w[0]))
                    rows = []
                    curr_row = []
                    curr_y = -1.0
                    for w in sorted_w:
                        if curr_y < 0 or abs(w[1] - curr_y) < 5.0:
                            curr_row.append(w)
                            curr_y = (curr_y + w[1]) / 2.0 if curr_y >= 0 else w[1]
                        else:
                            rows.append(curr_row)
                            curr_row = [w]
                            curr_y = w[1]
                    if curr_row:
                        rows.append(curr_row)

                    for r_i, r in enumerate(rows):
                        by_x = sorted(r, key=lambda w: w[0])
                        s_tokens = [w[4] for w in by_x if x_min <= w[0] < s_lim]
                        if s_tokens and s_tokens[0].isdigit() and target_serial is not None and int(s_tokens[0]) == int(target_serial):
                            target_row_info = (r_i, rows, x_min, x_max, s_lim, h_lim, n_lim, r_lim, g_lim, a_lim)
                            target_col_info = (col_idx, x_min, x_max)
                            break
                    if target_row_info:
                        break

            digital_row_tokens = None
            if target_row_info:
                r_i, rows, x_min, x_max, s_lim, h_lim, n_lim, r_lim, g_lim, a_lim = target_row_info
                digital_row_tokens = rows[r_i]
                above_idx = max(0, r_i - 2)
                below_idx = min(len(rows) - 1, r_i + 2)

                y0_pt = max(0, min(w[1] for w in rows[above_idx]) - 4)
                y1_pt = min(page_rect_h, max(w[3] for w in rows[below_idx]) + 4)
                target_y0_pt = min(w[1] for w in rows[r_i]) - 1
                target_y1_pt = max(w[3] for w in rows[r_i]) + 1

                # If at top of column, show header context
                if r_i <= 1:
                    y0_pt = max(0, y0_pt - 18)
            elif is_two_col:
                # Proportional row in 2-column
                col_idx = 1 if (target_serial or 1) <= 49 else 2
                x_min, x_max = (0, 295) if col_idx == 1 else (295, 595)
                rel_row = ((target_serial or 1) - 1) % 49
                h_row = (page_rect_h * 0.85) / 49.0
                t_y = 115.0 + rel_row * h_row
                target_y0_pt = t_y
                target_y1_pt = t_y + h_row
                y0_pt = max(0, t_y - 2.2 * h_row)
                y1_pt = min(page_rect_h, t_y + 3.2 * h_row)
            else:
                # 3-Column x 10-Row Grid (Standard ECI / Gram Panchayat format)
                col_w = (page_rect_w * 0.94) / 3.0
                card_h = (page_rect_h * 0.88) / 10.0
                card_idx = ((target_serial or 1) - 1) % 30
                grid_row = card_idx // 3
                grid_col = card_idx % 3
                
                left_margin = page_rect_w * 0.03
                top_margin = page_rect_h * 0.08
                
                x_min = left_margin + grid_col * col_w
                x_max = left_margin + (grid_col + 1) * col_w
                
                above_row = max(0, grid_row - 2)
                below_row = min(9, grid_row + 2)
                
                y0_pt = top_margin + above_row * card_h
                y1_pt = top_margin + (below_row + 1) * card_h
                target_y0_pt = top_margin + grid_row * card_h
                target_y1_pt = top_margin + (grid_row + 1) * card_h

            px_x0 = max(0, int(x_min * zoom))
            px_x1 = min(img.width, int(x_max * zoom))
            px_y0 = max(0, int(y0_pt * zoom))
            px_y1 = min(img.height, int(y1_pt * zoom))

            crop = img.crop((px_x0, px_y0, px_x1, px_y1))

            # Highlight target voter with red outline
            t_y0 = max(2, int((target_y0_pt - y0_pt) * zoom))
            t_y1 = min(crop.height - 3, int((target_y1_pt - y0_pt) * zoom))

            draw = ImageDraw.Draw(crop)
            draw.rectangle([2, t_y0, crop.width - 3, t_y1], outline=(239, 68, 68), width=3)

            buf = io.BytesIO()
            crop.save(buf, format="PNG", optimize=True)
            crop_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

            rescanned = None
            if rescan:
                # Target card crop at 300 DPI
                t_card_y0 = max(0, int(target_y0_pt * zoom))
                t_card_y1 = min(img.height, int(target_y1_pt * zoom))
                target_card_crop = img.crop((px_x0, t_card_y0, px_x1, t_card_y1))
                cw, ch = target_card_crop.size

                if is_two_col:
                    # SEC UP 2-Column: Calibrated micro-cell slices + Vidhan Sabha Super-Resolution + Otsu Retry
                    from PIL import ImageOps
                    from .error_corrector import DualPassErrorCorrector, DevanagariLinguisticAI

                    def _rescan_micro(crop_box, lang_code="hin", wl=None):
                        sub = ImageOps.expand(
                            DualPassErrorCorrector.enhance_card_image(target_card_crop.crop(crop_box)),
                            border=14,
                            fill=255
                        )
                        txt1 = OCRExtractor._ocr_image(sub, lang=lang_code, psm=7, whitelist=wl).strip()
                        if lang_code == "hin":
                            c1 = DevanagariLinguisticAI.clean_and_repair_hindi_name(txt1)
                            s1, _ = DevanagariLinguisticAI.score_devanagari_quality(c1)
                            if s1 < 0.85 or not c1 or len(c1) < 2:
                                try:
                                    import numpy as np
                                    import cv2
                                    _, otsu = cv2.threshold(np.array(sub), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
                                    txt2 = OCRExtractor._ocr_image(Image.fromarray(otsu), lang="hin", psm=7).strip()
                                    c2 = DevanagariLinguisticAI.clean_and_repair_hindi_name(txt2)
                                    s2, _ = DevanagariLinguisticAI.score_devanagari_quality(c2)
                                    if c2 and len(c2) >= 2 and (s2 > s1 or not c1):
                                        return c2
                                except Exception:
                                    pass
                            return c1
                        return txt1

                    clean_name = _rescan_micro((int(0.205 * cw), 0, int(0.525 * cw), ch), "hin") or voter.get("name", "")
                    clean_rel = _rescan_micro((int(0.515 * cw), 0, int(0.845 * cw), ch), "hin") or voter.get("relation_name", "")
                    ocr_house = _rescan_micro((int(0.10 * cw), 0, int(0.215 * cw), ch), "hin+eng")
                    ocr_gender = _rescan_micro((int(0.835 * cw), 0, int(0.92 * cw), ch), "hin")
                    ocr_age = _rescan_micro((int(0.905 * cw), 0, cw, ch), "eng", "0123456789")
                    clean_g = None

                    # House number: convert Devanagari numerals
                    h_dev = cls._convert_devanagari_digits(ocr_house)
                    clean_h = clean_house_no(h_dev) or voter.get("house_no", "")

                    # If digital tokens exist, arbitrate safely: keep Super-Res OCR if strong (>= 0.70), use digital only as fallback
                    if digital_row_tokens:
                        by_x = sorted(digital_row_tokens, key=lambda w: w[0])
                        _s_lim, _h_lim, _n_lim, _r_lim, _g_lim, _a_lim = (
                            (s_lim, h_lim, n_lim, r_lim, g_lim, a_lim)
                            if target_row_info
                            else ((30, 62, 155, 250, 275, 298) if x_min == 0 else (325, 357, 449.5, 545, 570, 595))
                        )

                        # 1. House Number
                        d_h_tokens = [w[4] for w in by_x if _s_lim <= w[0] < _h_lim]
                        if d_h_tokens and not clean_h:
                            d_h = ULBExtractor.decode_sec_up_font("".join(d_h_tokens)).strip()
                            d_h_clean = clean_house_no(cls._convert_devanagari_digits(d_h))
                            if d_h_clean:
                                clean_h = d_h_clean

                        # 2. Voter Name (prefer Super-Res OCR whenever o_score >= 0.70)
                        d_n_tokens = [w[4] for w in by_x if _h_lim <= w[0] < _n_lim]
                        if d_n_tokens:
                            from .error_corrector import DevanagariLinguisticAI
                            d_name = DevanagariLinguisticAI.clean_and_repair_hindi_name(
                                ULBExtractor.decode_sec_up_font(" ".join(d_n_tokens))
                            )
                            o_score, _ = DevanagariLinguisticAI.score_devanagari_quality(clean_name)
                            d_score, _ = DevanagariLinguisticAI.score_devanagari_quality(d_name)
                            if (o_score < 0.70 or not clean_name or len(clean_name) < 2) and d_name and len(d_name) >= 2 and d_score > o_score:
                                clean_name = d_name

                        # 3. Relative Name (prefer Super-Res OCR whenever o_r_score >= 0.70)
                        d_r_tokens = [w[4] for w in by_x if _n_lim <= w[0] < _r_lim]
                        if d_r_tokens:
                            from .error_corrector import DevanagariLinguisticAI
                            d_rel = DevanagariLinguisticAI.clean_and_repair_hindi_name(
                                ULBExtractor.decode_sec_up_font(" ".join(d_r_tokens))
                            )
                            o_r_score, _ = DevanagariLinguisticAI.score_devanagari_quality(clean_rel)
                            d_r_score, _ = DevanagariLinguisticAI.score_devanagari_quality(d_rel)
                            if (o_r_score < 0.70 or not clean_rel or len(clean_rel) < 2) and d_rel and len(d_rel) >= 2 and d_r_score > o_r_score:
                                clean_rel = d_rel

                        # 4. Gender
                        d_g_tokens = [w[4] for w in by_x if _r_lim <= w[0] < _g_lim]
                        if d_g_tokens:
                            g_str = "".join(d_g_tokens)
                            if "म" in g_str:
                                clean_g = "महिला"
                            elif "पु" in g_str:
                                clean_g = "पुरुष"

                        # 5. Age
                        d_a_tokens = [w[4] for w in by_x if _g_lim <= w[0] <= _a_lim]
                        if d_a_tokens:
                            for at in d_a_tokens:
                                digits = re.findall(r'\d{2,3}', at)
                                if digits:
                                    try:
                                        a_val = int(digits[0])
                                        if 18 <= a_val <= 120:
                                            clean_a = a_val
                                            break
                                    except ValueError:
                                        pass

                    # Gender
                    if not clean_g:
                        if "म" in ocr_gender or "स्त्री" in ocr_gender:
                            clean_g = "महिला"
                        elif "पु" in ocr_gender or "प" in ocr_gender:
                            clean_g = "पुरुष"
                        else:
                            clean_g = voter.get("gender", "पुरुष")

                    # Final Devanagari Linguistic Healing
                    clean_name = DevanagariLinguisticAI.clean_and_repair_hindi_name(clean_name)
                    clean_rel = DevanagariLinguisticAI.clean_and_repair_hindi_name(clean_rel)

                    # Age
                    try:
                        clean_a = int(ocr_age) if ocr_age else voter.get("age")
                    except Exception:
                        clean_a = voter.get("age")

                    # Relation Type
                    r_type = voter.get("relation_type") or "पिता"
                    if clean_g == "महिला":
                        if r_type == "पति":
                            pass
                        elif any(m in clean_name for m in ["देवी", "श्रीमती", "बेगम", "खातून"]):
                            r_type = "पति"

                    rescanned = {
                        "name": clean_name,
                        "relation_type": r_type,
                        "relation_name": clean_rel,
                        "house_no": clean_h,
                        "age": clean_a,
                        "gender": clean_g
                    }
                else:
                    # 30-Card Standard Box Extractor
                    text_crop = target_card_crop.crop((0, 0, int(cw * 0.74), ch))
                    rescan_hin = OCRExtractor._ocr_image(text_crop, lang="hin", psm=6)
                    rescan_eng = OCRExtractor._ocr_image(text_crop, lang="eng", psm=6)
                    from .field_parser import UPFieldParser
                    parsed = UPFieldParser.parse_single_voter_box(
                        box_text=f"{rescan_hin}\n{rescan_eng}",
                        default_serial=target_serial or 1,
                        page_no=page_no,
                        box_eng=rescan_eng
                    )
                    if parsed:
                        rescanned = {
                            "name": clean_hindi_text(parsed.name) or voter.get("name", ""),
                            "relation_type": parsed.relation_type or voter.get("relation_type", "पिता"),
                            "relation_name": clean_hindi_text(parsed.relation_name) or voter.get("relation_name", ""),
                            "house_no": clean_house_no(parsed.house_no) or voter.get("house_no", ""),
                            "age": parsed.age or voter.get("age"),
                            "gender": parsed.gender or voter.get("gender", "पुरुष")
                        }
                    else:
                        rescanned = {
                            "name": voter.get("name", ""),
                            "relation_type": voter.get("relation_type", "पिता"),
                            "relation_name": voter.get("relation_name", ""),
                            "house_no": voter.get("house_no", ""),
                            "age": voter.get("age"),
                            "gender": voter.get("gender", "पुरुष")
                        }

                # Apply Devanagari Linguistic AI and DualPassErrorCorrector to rescanned result
                if rescanned:
                    try:
                        from .error_corrector import DevanagariLinguisticAI, LocalScanQualityAI, DualPassErrorCorrector
                        rescanned["name"] = DevanagariLinguisticAI.clean_and_repair_hindi_name(rescanned.get("name", ""))
                        rescanned["relation_name"] = DevanagariLinguisticAI.clean_and_repair_hindi_name(rescanned.get("relation_name", ""))
                        eval_res = LocalScanQualityAI.evaluate_record_quality(rescanned)
                        rescanned_corr, _ = DualPassErrorCorrector.apply_intelligent_corrections(rescanned, eval_res)
                        rescanned = rescanned_corr
                    except Exception as e:
                        print(f"[WARN] Failed to apply linguistic AI to rescanned voter: {e}")

            return {
                "success": True,
                "voter": voter,
                "has_pdf": True,
                "source_file": source_file,
                "page_no": page_no,
                "crop_image_base64": f"data:image/png;base64,{crop_b64}",
                "rescanned": rescanned,
                "message": "उच्च क्वालिटी से पुनः स्कैन संपन्न हुआ।" if rescan else "क्रॉप सफलतापूर्वक लोड हुआ।"
            }

        except Exception as e:
            return {
                "success": True,
                "voter": voter,
                "has_pdf": False,
                "crop_image_base64": None,
                "rescanned": None,
                "source_file": source_file,
                "page_no": voter.get("page_no") or 1,
                "message": f"क्रॉप लोड करने में त्रुटि: {str(e)}"
            }

    # =========================================================================
    # NIKAY PART VS VIDHAN SABHA MATCHED REGISTER (निकाय भाग अनुसार वि०स० मिलान व रजिस्टर)
    # =========================================================================

    @classmethod
    def get_distinct_nikay_parts(cls, db_id: Optional[str] = None) -> Dict[str, Any]:
        """Returns distinct body names, wards, and parts with voter counts for register selection."""
        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()
            cursor.execute("""
                SELECT body_name, ward_no, ward_name, part_no, polling_booth, COUNT(*) as voter_count
                FROM panchayat_voters
                WHERE (is_deleted = 0 OR is_deleted IS NULL) AND part_no IS NOT NULL AND part_no != ''
                GROUP BY body_name, ward_no, part_no
                ORDER BY body_name, CAST(ward_no AS INTEGER) ASC, CAST(part_no AS INTEGER) ASC;
            """)
            parts = [dict(r) for r in cursor.fetchall()]

            cursor.execute("""
                SELECT DISTINCT body_name FROM panchayat_voters 
                WHERE (is_deleted = 0 OR is_deleted IS NULL) AND body_name IS NOT NULL AND body_name != ''
                ORDER BY body_name ASC;
            """)
            bodies = [r[0] for r in cursor.fetchall() if r[0]]

            return {
                "success": True,
                "parts": parts,
                "bodies": bodies
            }

    @classmethod
    def get_nikay_part_matched_register(
        cls,
        part_no: str,
        body_name: Optional[str] = None,
        ward_no: Optional[str] = None,
        filter_status: Optional[str] = "all",
        search: Optional[str] = None,
        db_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        High-Precision Local AI Register Generator:
        Matches all Nagar Nikay voters of a specific Part against the Master Vidhan Sabha roll (`voters`).
        
        Key Rules:
        1. Age tolerance: |Age_Nikay - Age_Vidhan| <= 5 years.
        2. Intra-Nikay duplicate phonetic clustering: identifies duplicate voters within Nikay
           using phonetic soundex + relative match + age difference <= 5 years.
        3. Identity Consistency: If a person has duplicate records in Nikay, ALL duplicate instances
           receive the exact same Vidhan Sabha match.
        4. Vidhan Sabha 1-to-1 locking: Once a Vidhan Sabha voter matches an individual, they are locked
           to prevent distinct individuals from claiming the same vote.
        5. Zero-download Local AI engine using Devanagari normalization, phonetic soundex, and token subsets.
        """
        with VoterDatabase.get_connection(db_id=db_id, purpose="read") as conn:
            cls.ensure_table(conn)
            cursor = conn.cursor()

            # 1. Fetch Nikay voters for this part
            where_clauses = ["(is_deleted = 0 OR is_deleted IS NULL)"]
            params: List[Any] = []

            if part_no and part_no.strip() and part_no.lower() != "all":
                where_clauses.append("part_no = ?")
                params.append(str(part_no).strip())

            if body_name and body_name.strip() and body_name.lower() != "all":
                where_clauses.append("body_name = ?")
                params.append(body_name.strip())

            if ward_no and ward_no.strip() and ward_no.lower() != "all":
                where_clauses.append("ward_no = ?")
                params.append(str(ward_no).strip())

            cursor.execute(f"""
                SELECT id, body_type, body_name, ward_no, ward_name, part_no, polling_booth, mohalla, serial_no,
                       name, relation_type, relation_name, house_no, age, gender, epic_no, polling_station,
                       name_normalized, name_phonetic, rel_normalized, rel_phonetic
                FROM panchayat_voters
                WHERE {' AND '.join(where_clauses)}
                ORDER BY CAST(serial_no AS INTEGER) ASC, id ASC;
            """, params)
            nikay_voters = [dict(r) for r in cursor.fetchall()]

            if not nikay_voters:
                return {
                    "success": True,
                    "metadata": {
                        "body_name": body_name or "",
                        "ward_no": ward_no or "",
                        "part_no": part_no or "",
                        "polling_booth": "",
                        "total_nikay_voters": 0,
                        "matched_count": 0,
                        "matched_pct": 0.0,
                        "unmatched_count": 0,
                        "duplicate_voters_count": 0,
                        "duplicate_clusters_count": 0
                    },
                    "records": []
                }

            # 2. Intra-Nikay duplicate phonetic clustering (age_diff <= 5)
            dsu = _DisjointSetUnion()
            for idx in range(len(nikay_voters)):
                dsu.find(idx)

            by_norm = defaultdict(list)
            by_phon = defaultdict(list)

            for idx, nv in enumerate(nikay_voters):
                g = nv.get("gender") or ""
                n_norm = nv.get("name_normalized") or ""
                n_phon = nv.get("name_phonetic") or ""
                by_norm[(n_norm, g)].append(idx)
                by_phon[(n_phon, g)].append(idx)

            # Pass A: Exact Normalized Name + Relative Match
            for key, indices in by_norm.items():
                if len(indices) > 1:
                    for i in range(len(indices)):
                        for j in range(i + 1, len(indices)):
                            idx1, idx2 = indices[i], indices[j]
                            v1, v2 = nikay_voters[idx1], nikay_voters[idx2]
                            r_match, _ = _are_rel_names_matching(
                                v1.get("relation_name", ""), v2.get("relation_name", ""),
                                v1.get("rel_normalized", ""), v2.get("rel_normalized", ""),
                                v1.get("rel_phonetic", ""), v2.get("rel_phonetic", "")
                            )
                            if r_match:
                                a1, a2 = v1.get("age") or 0, v2.get("age") or 0
                                if a1 == 0 or a2 == 0 or abs(a1 - a2) <= 5:
                                    dsu.union(idx1, idx2)

            # Pass B: Phonetic Soundex Name + Strict First Name + Relative Match
            for key, indices in by_phon.items():
                if len(indices) > 1:
                    for i in range(len(indices)):
                        for j in range(i + 1, len(indices)):
                            idx1, idx2 = indices[i], indices[j]
                            if dsu.find(idx1) == dsu.find(idx2):
                                continue
                            v1, v2 = nikay_voters[idx1], nikay_voters[idx2]
                            fn_match, _ = _are_first_names_matching(
                                v1.get("name", ""), v2.get("name", ""),
                                v1.get("name_normalized", ""), v2.get("name_normalized", ""),
                                v1.get("name_phonetic", ""), v2.get("name_phonetic", "")
                            )
                            if fn_match:
                                r_match, _ = _are_rel_names_matching(
                                    v1.get("relation_name", ""), v2.get("relation_name", ""),
                                    v1.get("rel_normalized", ""), v2.get("rel_normalized", ""),
                                    v1.get("rel_phonetic", ""), v2.get("rel_phonetic", "")
                                )
                                if r_match:
                                    a1, a2 = v1.get("age") or 0, v2.get("age") or 0
                                    if a1 == 0 or a2 == 0 or abs(a1 - a2) <= 5:
                                        dsu.union(idx1, idx2)

            clusters = defaultdict(list)
            for idx in range(len(nikay_voters)):
                clusters[dsu.find(idx)].append(idx)

            # 3. Fetch Vidhan Sabha voters and build in-memory inverted indexes
            cursor.execute("""
                SELECT id, part_no, serial_no, name, relation_type, relation_name, house_no, age, gender,
                       epic_no, polling_station, name_normalized, name_phonetic, rel_normalized, rel_phonetic
                FROM voters
                WHERE is_deleted = 0 OR is_deleted IS NULL;
            """)
            vs_voters = [dict(r) for r in cursor.fetchall()]

            vs_by_norm = defaultdict(list)
            vs_by_phon = defaultdict(list)
            vs_by_compact_phon = defaultdict(list)
            vs_by_fn_phon = defaultdict(list)
            vs_by_core_fn = defaultdict(list)
            vs_by_init = defaultdict(list)

            for v in vs_voters:
                g = v.get("gender") or ""
                norm = v.get("name_normalized") or ""
                phon = v.get("name_phonetic") or ""
                vs_by_norm[(norm, g)].append(v)
                vs_by_phon[(phon, g)].append(v)
                compact = phon.replace(" ", "")
                if compact:
                    vs_by_compact_phon[(compact, g)].append(v)
                tokens = phon.split()
                if tokens:
                    vs_by_fn_phon[(tokens[0], g)].append(v)
                fn = _extract_core_first_name(v.get("name") or "")
                if fn:
                    fn_base = _strip_joined_suffix(_normalize_name_aliases(_clean_ocr_text(fn).replace(' ', '')))
                    if fn_base:
                        vs_by_core_fn[(fn_base, g)].append(v)
                    init = _get_initial_consonant(fn)
                    if init:
                        vs_by_init[(init, g)].append(v)

            # 4. Multi-tier Local AI Matching with 1-to-1 Vidhan Sabha vote locking
            locked_vs = set()
            cluster_match: Dict[int, Dict[str, Any]] = {}

            for root, member_indices in clusters.items():
                matched_cand = None
                matched_tier = None
                matched_score = 0
                matched_age_diff = None

                # Test each member of the cluster to ensure slight OCR noise in one record doesn't prevent matching
                for m_idx in member_indices:
                    rep = nikay_voters[m_idx]
                    g = rep.get("gender") or ""
                    norm = rep.get("name_normalized") or ""
                    phon = rep.get("name_phonetic") or ""
                    age = rep.get("age") or 0
                    rel_norm = rep.get("rel_normalized") or ""
                    rel_phon = rep.get("rel_phonetic") or ""
                    hn = _clean_hn(rep.get("house_no"))

                    # Tier 1: 100% Exact Name + Exact Relation + Gender + Age diff <= 5
                    if (norm, g) in vs_by_norm:
                        candidates = [cand for cand in vs_by_norm[(norm, g)] if cand["id"] not in locked_vs]
                        valid = []
                        for cand in candidates:
                            c_age = cand.get("age") or 0
                            if age > 0 and c_age > 0 and abs(age - c_age) > 5:
                                continue
                            if cand.get("rel_normalized") == rel_norm:
                                c_hn = _clean_hn(cand.get("house_no"))
                                hn_bonus = 20 if (hn and c_hn and hn == c_hn) else 0
                                a_diff = abs(age - c_age) if (age > 0 and c_age > 0) else 0
                                valid.append((100 + hn_bonus - a_diff, a_diff, cand))
                        if valid:
                            valid.sort(key=lambda x: -x[0])
                            matched_cand = valid[0][2]
                            matched_tier = "सटीक नाम व सम्बन्धी"
                            matched_score = 100
                            matched_age_diff = valid[0][1]
                            break

                    # Tier 2: Exact Name + Fuzzy/Phonetic Relation + Gender + Age diff <= 5
                    if not matched_cand and (norm, g) in vs_by_norm:
                        candidates = [cand for cand in vs_by_norm[(norm, g)] if cand["id"] not in locked_vs]
                        valid = []
                        for cand in candidates:
                            c_age = cand.get("age") or 0
                            if age > 0 and c_age > 0 and abs(age - c_age) > 5:
                                continue
                            r_ok, _ = _are_rel_names_matching(
                                rep.get("relation_name", ""), cand.get("relation_name", ""),
                                rel_norm, cand.get("rel_normalized", ""),
                                rel_phon, cand.get("rel_phonetic", "")
                            )
                            if r_ok:
                                c_hn = _clean_hn(cand.get("house_no"))
                                hn_bonus = 20 if (hn and c_hn and hn == c_hn) else 0
                                a_diff = abs(age - c_age) if (age > 0 and c_age > 0) else 0
                                valid.append((90 + hn_bonus - a_diff, a_diff, cand))
                        if valid:
                            valid.sort(key=lambda x: -x[0])
                            matched_cand = valid[0][2]
                            matched_tier = "सटीक नाम + सम्बन्धी साम्य"
                            matched_score = 95
                            matched_age_diff = valid[0][1]
                            break

                    # Tier 3: Phonetic Soundex Name + Strict First Name + Fuzzy/Phonetic Relation + Age Tolerance
                    c_phon_compact = phon.replace(" ", "") if phon else ""
                    phon_candidates = []
                    if (phon, g) in vs_by_phon:
                        phon_candidates.extend(vs_by_phon[(phon, g)])
                    if c_phon_compact and (c_phon_compact, g) in vs_by_compact_phon:
                        for cand in vs_by_compact_phon[(c_phon_compact, g)]:
                            if cand not in phon_candidates:
                                phon_candidates.append(cand)

                    if not matched_cand and phon_candidates:
                        candidates = [cand for cand in phon_candidates if cand["id"] not in locked_vs]
                        valid = []
                        for cand in candidates:
                            c_age = cand.get("age") or 0
                            a_diff = abs(age - c_age) if (age > 0 and c_age > 0) else 0

                            fn_ok, _ = _are_first_names_matching(
                                rep.get("name", ""), cand.get("name", ""),
                                norm, cand.get("name_normalized", ""),
                                phon, cand.get("name_phonetic", "")
                            )
                            if fn_ok:
                                r_ok, r_reason = _are_rel_names_matching(
                                    rep.get("relation_name", ""), cand.get("relation_name", ""),
                                    rel_norm, cand.get("rel_normalized", ""),
                                    rel_phon, cand.get("rel_phonetic", "")
                                )
                                if r_ok:
                                    max_age_diff = 8 if (("सटीक" in r_reason) or ("उच्च" in r_reason) or ("उपसमूह" in r_reason)) else 5
                                    if age > 0 and c_age > 0 and a_diff > max_age_diff:
                                        continue
                                    c_hn = _clean_hn(cand.get("house_no"))
                                    hn_bonus = 20 if (hn and c_hn and hn == c_hn) else 0
                                    valid.append((85 + hn_bonus - a_diff, a_diff, cand))
                        if valid:
                            valid.sort(key=lambda x: -x[0])
                            matched_cand = valid[0][2]
                            matched_tier = "AI ध्वन्यात्मक (Soundex - OCR Noise Resilient)"
                            matched_score = 90
                            matched_age_diff = valid[0][1]
                            break

                    # Tier 4: Core First Name / Token Subset Name + Strict Relation match + Age Tolerance
                    if not matched_cand:
                        cand_pool = []
                        rep_fn = _extract_core_first_name(rep.get("name") or "")
                        rep_fn_base = _strip_joined_suffix(_normalize_name_aliases(_clean_ocr_text(rep_fn).replace(' ', '')))
                        if rep_fn_base and (rep_fn_base, g) in vs_by_core_fn:
                            cand_pool.extend(vs_by_core_fn[(rep_fn_base, g)])

                        fn_tokens = phon.split()
                        if fn_tokens and (fn_tokens[0], g) in vs_by_fn_phon:
                            for c in vs_by_fn_phon[(fn_tokens[0], g)]:
                                if c not in cand_pool:
                                    cand_pool.append(c)

                        rep_init = _get_initial_consonant(rep_fn)
                        if rep_init and (rep_init, g) in vs_by_init:
                            rel_first_token = rel_phon.split()[0] if rel_phon.split() else ""
                            for c in vs_by_init[(rep_init, g)]:
                                if c not in cand_pool:
                                    c_r_phon = c.get("rel_phonetic") or ""
                                    if not rel_first_token or rel_first_token in c_r_phon:
                                        cand_pool.append(c)

                        if cand_pool:
                            candidates = [cand for cand in cand_pool if cand["id"] not in locked_vs]
                            valid = []
                            for cand in candidates:
                                c_age = cand.get("age") or 0
                                a_diff = abs(age - c_age) if (age > 0 and c_age > 0) else 0

                                v_ok, _ = _are_voter_names_matching(
                                    rep.get("name", ""), cand.get("name", ""),
                                    norm, cand.get("name_normalized", ""),
                                    phon, cand.get("name_phonetic", "")
                                )
                                if not v_ok:
                                    continue

                                r_ok, r_reason = _are_rel_names_matching(
                                    rep.get("relation_name", ""), cand.get("relation_name", ""),
                                    rel_norm, cand.get("rel_normalized", ""),
                                    rel_phon, cand.get("rel_phonetic", "")
                                )
                                if not r_ok:
                                    continue

                                max_age_diff = 8 if (("सटीक" in r_reason) or ("उच्च" in r_reason) or ("उपसमूह" in r_reason)) else 5
                                if age > 0 and c_age > 0 and a_diff > max_age_diff:
                                    continue

                                c_hn = _clean_hn(cand.get("house_no"))
                                hn_bonus = 20 if (hn and c_hn and hn == c_hn) else 0
                                valid.append((80 + hn_bonus - a_diff, a_diff, cand))
                            if valid:
                                valid.sort(key=lambda x: -x[0])
                                matched_cand = valid[0][2]
                                matched_tier = "नाम उपसमूह (Surname Variant)"
                                matched_score = 85
                                matched_age_diff = valid[0][1]
                                break

                    if matched_cand:
                        break

                if matched_cand:
                    locked_vs.add(matched_cand["id"])
                    cluster_match[root] = {
                        "cand": matched_cand,
                        "tier": matched_tier,
                        "score": matched_score,
                        "age_diff": matched_age_diff
                    }

            # 5. Build final records list
            # Pre-calculate duplicate serials for each cluster
            cluster_serials = {}
            for root, member_indices in clusters.items():
                serials = [nikay_voters[idx].get("serial_no") for idx in member_indices if nikay_voters[idx].get("serial_no") is not None]
                cluster_serials[root] = serials

            all_records = []
            duplicate_voters_count = 0
            duplicate_clusters_count = 0
            matched_voters_count = 0

            for idx, nv in enumerate(nikay_voters):
                root = dsu.find(idx)
                members = clusters[root]
                is_dup = len(members) > 1
                dup_serials = cluster_serials.get(root, [])

                if is_dup:
                    duplicate_voters_count += 1

                m_info = cluster_match.get(root)
                is_matched = m_info is not None
                if is_matched:
                    matched_voters_count += 1

                vs_voter_data = None
                if is_matched and m_info:
                    c = m_info["cand"]
                    vs_voter_data = {
                        "id": c["id"],
                        "part_no": c.get("part_no") or "",
                        "serial_no": c.get("serial_no"),
                        "name": c.get("name") or "",
                        "relation_type": c.get("relation_type") or "पिता",
                        "relation_name": c.get("relation_name") or "",
                        "house_no": c.get("house_no") or "",
                        "age": c.get("age"),
                        "gender": c.get("gender") or "पुरुष",
                        "epic_no": c.get("epic_no") or "",
                        "polling_station": c.get("polling_station") or ""
                    }

                clean_n = _clean_ocr_text(nv.get("name") or "")
                clean_r = _clean_ocr_text(nv.get("relation_name") or "")
                name_was_purified = bool(clean_n and clean_n != (nv.get("name") or "").strip())
                rel_was_purified = bool(clean_r and clean_r != (nv.get("relation_name") or "").strip())
                is_purified = name_was_purified or rel_was_purified

                rec = {
                    "nikay_id": nv["id"],
                    "nikay_serial_no": nv.get("serial_no"),
                    "nikay_name": nv.get("name") or "",
                    "nikay_name_clean": clean_n,
                    "nikay_relation_type": nv.get("relation_type") or "पिता",
                    "nikay_relation_name": nv.get("relation_name") or "",
                    "nikay_relation_name_clean": clean_r,
                    "is_devanagari_purified": is_purified,
                    "nikay_house_no": nv.get("house_no") or "",
                    "nikay_age": nv.get("age"),
                    "nikay_gender": nv.get("gender") or "पुरुष",
                    "nikay_part_no": nv.get("part_no") or "",
                    "nikay_ward_no": nv.get("ward_no") or "",
                    "nikay_ward_name": nv.get("ward_name") or "",
                    "nikay_body_name": nv.get("body_name") or "",
                    "is_nikay_duplicate": is_dup,
                    "duplicate_group_id": root,
                    "duplicate_count": len(members),
                    "duplicate_serials": dup_serials,
                    "is_matched": is_matched,
                    "match_tier": m_info["tier"] if m_info else None,
                    "match_score": m_info["score"] if m_info else 0,
                    "age_diff": m_info["age_diff"] if m_info else None,
                    "vs_voter": vs_voter_data
                }
                all_records.append(rec)

            duplicate_clusters_count = sum(1 for c in clusters.values() if len(c) > 1)
            total_nikay = len(nikay_voters)
            matched_pct = round((matched_voters_count / total_nikay * 100), 1) if total_nikay > 0 else 0.0

            # 6. Apply filter_status if requested
            filtered_records = all_records
            if filter_status == "matched":
                filtered_records = [r for r in all_records if r["is_matched"]]
            elif filter_status == "unmatched":
                filtered_records = [r for r in all_records if not r["is_matched"]]
            elif filter_status == "duplicate":
                filtered_records = [r for r in all_records if r["is_nikay_duplicate"]]

            # 7. Apply live voter search if provided (supporting text + phonetic soundex)
            if search and search.strip():
                s_raw = search.strip()
                s_clean = _clean_ocr_text(s_raw)
                s_norm = normalize_devanagari(s_clean).lower()
                s_phon = get_phonetic_key(s_clean).replace(" ", "")

                def matches_search(rec: Dict[str, Any]) -> bool:
                    # S.No or House No
                    if s_raw == str(rec.get("nikay_serial_no") or ""):
                        return True
                    if s_raw in str(rec.get("nikay_house_no") or ""):
                        return True
                    # Text & Normalized in Nikay Name / Rel
                    n_raw = rec.get("nikay_name") or ""
                    r_raw = rec.get("nikay_relation_name") or ""
                    if s_raw.lower() in n_raw.lower() or s_raw.lower() in r_raw.lower():
                        return True
                    n_clean = _clean_ocr_text(n_raw)
                    r_clean = _clean_ocr_text(r_raw)
                    if s_norm and (s_norm in normalize_devanagari(n_clean) or s_norm in normalize_devanagari(r_clean)):
                        return True
                    # Phonetic match (soundex)
                    if s_phon:
                        n_phon = get_phonetic_key(n_clean).replace(" ", "")
                        r_phon = get_phonetic_key(r_clean).replace(" ", "")
                        if s_phon in n_phon or s_phon in r_phon:
                            return True
                    # Vidhan Sabha fields
                    vs = rec.get("vs_voter") or {}
                    if vs:
                        if s_raw == str(vs.get("serial_no") or "") or s_raw == str(vs.get("part_no") or ""):
                            return True
                        if s_raw.upper() in (vs.get("epic_no") or "").upper():
                            return True
                        vs_n = vs.get("name") or ""
                        vs_r = vs.get("relation_name") or ""
                        if s_raw.lower() in vs_n.lower() or s_raw.lower() in vs_r.lower():
                            return True
                        vs_n_clean = _clean_ocr_text(vs_n)
                        vs_r_clean = _clean_ocr_text(vs_r)
                        if s_norm and (s_norm in normalize_devanagari(vs_n_clean) or s_norm in normalize_devanagari(vs_r_clean)):
                            return True
                        if s_phon:
                            vs_n_phon = get_phonetic_key(vs_n_clean).replace(" ", "")
                            vs_r_phon = get_phonetic_key(vs_r_clean).replace(" ", "")
                            if s_phon in vs_n_phon or s_phon in vs_r_phon:
                                return True
                    return False

                filtered_records = [r for r in filtered_records if matches_search(r)]

            polling_booth = nikay_voters[0].get("polling_booth") or ""
            purified_devanagari_count = sum(1 for r in all_records if r.get("is_devanagari_purified"))
            purified_samples = []
            for r in all_records:
                if r.get("is_devanagari_purified"):
                    purified_samples.append({
                        "serial_no": r.get("nikay_serial_no"),
                        "raw_name": r.get("nikay_name"),
                        "clean_name": r.get("nikay_name_clean"),
                        "raw_rel": r.get("nikay_relation_name"),
                        "clean_rel": r.get("nikay_relation_name_clean")
                    })
                    if len(purified_samples) >= 20:
                        break

            return {
                "success": True,
                "metadata": {
                    "body_name": body_name or (nikay_voters[0].get("body_name") if nikay_voters else ""),
                    "ward_no": ward_no or (nikay_voters[0].get("ward_no") if nikay_voters else ""),
                    "part_no": part_no or (nikay_voters[0].get("part_no") if nikay_voters else ""),
                    "polling_booth": polling_booth,
                    "total_nikay_voters": total_nikay,
                    "matched_count": matched_voters_count,
                    "matched_pct": matched_pct,
                    "unmatched_count": total_nikay - matched_voters_count,
                    "duplicate_voters_count": duplicate_voters_count,
                    "duplicate_clusters_count": duplicate_clusters_count,
                    "purified_devanagari_count": purified_devanagari_count,
                    "purified_samples": purified_samples
                },
                "total_records": len(all_records),
                "filtered_count": len(filtered_records),
                "records": filtered_records
            }

    @classmethod
    def generate_part_comparison_excel(
        cls,
        output_path: str,
        part_no: str,
        body_name: Optional[str] = None,
        ward_no: Optional[str] = None,
        filter_status: Optional[str] = "all",
        db_id: Optional[str] = None
    ) -> str:
        """
        Generates a professionally styled Excel report of the Nikay Part vs Vidhan Sabha comparison register.
        Side-by-side presentation of Nikay voter details and matched Vidhan Sabha voter details.
        """
        data = cls.get_nikay_part_matched_register(
            part_no=part_no,
            body_name=body_name,
            ward_no=ward_no,
            filter_status=filter_status,
            db_id=db_id
        )
        records = data.get("records", [])
        meta = data.get("metadata", {})

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = f"भाग_{part_no}_मिलान_रजिस्टर"
        ws.views.sheetView[0].showGridLines = True

        # Styles
        title_fill = PatternFill(start_color="1E1B4B", end_color="1E1B4B", fill_type="solid")
        meta_fill = PatternFill(start_color="EEF2FF", end_color="EEF2FF", fill_type="solid")
        nikay_grp_fill = PatternFill(start_color="312E81", end_color="312E81", fill_type="solid")
        vs_grp_fill = PatternFill(start_color="065F46", end_color="065F46", fill_type="solid")
        nikay_hdr_fill = PatternFill(start_color="4338CA", end_color="4338CA", fill_type="solid")
        vs_hdr_fill = PatternFill(start_color="047857", end_color="047857", fill_type="solid")
        status_hdr_fill = PatternFill(start_color="B45309", end_color="B45309", fill_type="solid")

        white_bold_12 = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
        white_bold_10 = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        dark_bold_10 = Font(name="Calibri", size=10, bold=True, color="1E1B4B")
        cell_font = Font(name="Calibri", size=10)
        bold_cell_font = Font(name="Calibri", size=10, bold=True)
        unmatched_font = Font(name="Calibri", size=10, italic=True, color="94A3B8")
        dup_font = Font(name="Calibri", size=9, bold=True, color="DC2626")

        matched_row_fill = PatternFill(start_color="F0FDF4", end_color="F0FDF4", fill_type="solid")
        unmatched_row_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
        dup_badge_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")

        center_align = Alignment(horizontal="center", vertical="center")
        left_align = Alignment(horizontal="left", vertical="center")
        center_wrap = Alignment(horizontal="center", vertical="center", wrap_text=True)

        thin_border = Border(
            left=Side(style='thin', color="CBD5E1"),
            right=Side(style='thin', color="CBD5E1"),
            top=Side(style='thin', color="CBD5E1"),
            bottom=Side(style='thin', color="CBD5E1")
        )

        # Row 1: Title Banner
        ws.merge_cells("A1:P1")
        ws["A1"] = f"🗳️ नगर निकाय मतदाता सूची - विधान सभा मिलान रजिस्टर (Nikay Part vs Assembly Roll)"
        ws["A1"].font = white_bold_12
        ws["A1"].fill = title_fill
        ws["A1"].alignment = center_align
        ws.row_dimensions[1].height = 28

        # Row 2: Metadata Banner
        ws.merge_cells("A2:P2")
        meta_text = (
            f"निकाय: {meta.get('body_name') or '-'} | "
            f"वार्ड: {meta.get('ward_no') or '-'} | "
            f"भाग सं०: {meta.get('part_no') or '-'} | "
            f"मतदान स्थल: {meta.get('polling_booth') or '-'} | "
            f"कुल निकाय वोट: {meta.get('total_nikay_voters', 0):,} | "
            f"वि०स० में मिले: {meta.get('matched_count', 0):,} ({meta.get('matched_pct', 0)}%) | "
            f"निकाय में डुप्लीकेट: {meta.get('duplicate_voters_count', 0):,}"
        )
        ws["A2"] = meta_text
        ws["A2"].font = dark_bold_10
        ws["A2"].fill = meta_fill
        ws["A2"].alignment = center_align
        ws.row_dimensions[2].height = 22

        # Row 3: Super Group Headers
        ws.merge_cells("A3:G3")
        ws["A3"] = "🏛️ नगर निकाय मतदाता विवरण (SEC UP Electoral Roll)"
        ws["A3"].font = white_bold_10
        ws["A3"].fill = nikay_grp_fill
        ws["A3"].alignment = center_align

        ws.merge_cells("H3:N3")
        ws["H3"] = "🇮🇳 विधान सभा मतदाता विवरण (Assembly Master Roll)"
        ws["H3"].font = white_bold_10
        ws["H3"].fill = vs_grp_fill
        ws["H3"].alignment = center_align

        ws.merge_cells("O3:P3")
        ws["O3"] = "🔍 मिलान व स्थिति"
        ws["O3"].font = white_bold_10
        ws["O3"].fill = status_hdr_fill
        ws["O3"].alignment = center_align
        ws.row_dimensions[3].height = 22

        # Row 4: Column Headers
        headers = [
            ("A4", "क्र०", 8),
            ("B4", "निकाय मतदाता का नाम", 22),
            ("C4", "सम्बन्ध", 10),
            ("D4", "पिता / पति का नाम", 22),
            ("E4", "मकान सं०", 10),
            ("F4", "आयु", 8),
            ("G4", "लिंग", 8),
            ("H4", "वि०स० भाग", 11),
            ("I4", "वि०स० क्र०", 11),
            ("J4", "वि०स० मतदाता का नाम", 22),
            ("K4", "सम्बन्ध", 10),
            ("L4", "वि०स० पिता/पति का नाम", 22),
            ("M4", "वि०स० मकान", 10),
            ("N4", "वि०स० आयु/लिंग", 14),
            ("O4", "वि०स० EPIC सं०", 18),
            ("P4", "मिलान प्रकार व निकाय स्थिति", 26)
        ]

        ws.row_dimensions[4].height = 25
        for cell_ref, text, col_width in headers:
            col_letter = cell_ref[0] if cell_ref[1] == '4' else cell_ref[:2]
            ws.column_dimensions[col_letter].width = col_width
            cell = ws[cell_ref]
            cell.value = text
            cell.font = white_bold_10
            cell.alignment = center_wrap
            cell.border = thin_border
            if cell_ref[0] in ['A', 'B', 'C', 'D', 'E', 'F', 'G']:
                cell.fill = nikay_hdr_fill
            elif cell_ref[0] in ['H', 'I', 'J', 'K', 'L', 'M', 'N', 'O']:
                cell.fill = vs_hdr_fill
            else:
                cell.fill = status_hdr_fill

        # Data Rows
        current_row = 5
        for r in records:
            ws.row_dimensions[current_row].height = 20
            is_matched = r.get("is_matched", False)
            is_dup = r.get("is_nikay_duplicate", False)
            vs = r.get("vs_voter") or {}

            # Status note for Excel
            status_parts = []
            if is_dup:
                dup_str = ", ".join(str(s) for s in r.get("duplicate_serials", []) if s is not None)
                status_parts.append(f"निकाय में डबल ({dup_str})")
            if is_matched:
                status_parts.append(f"{r.get('match_tier') or 'मिलान हुआ'}")
            else:
                status_parts.append("वि०स० में अप्राप्त")
            full_status = " | ".join(status_parts)

            row_data = [
                (r.get("nikay_serial_no") or current_row - 4, center_align, bold_cell_font),
                (r.get("nikay_name") or "", left_align, bold_cell_font),
                (r.get("nikay_relation_type") or "पिता", center_align, cell_font),
                (r.get("nikay_relation_name") or "", left_align, cell_font),
                (r.get("nikay_house_no") or "", center_align, cell_font),
                (r.get("nikay_age") or "", center_align, cell_font),
                (r.get("nikay_gender") or "", center_align, cell_font),
                # Vidhan Sabha
                (vs.get("part_no") or "—", center_align, bold_cell_font if is_matched else unmatched_font),
                (vs.get("serial_no") or "—", center_align, bold_cell_font if is_matched else unmatched_font),
                (vs.get("name") or "—", left_align, bold_cell_font if is_matched else unmatched_font),
                (vs.get("relation_type") or "—" if is_matched else "—", center_align, cell_font if is_matched else unmatched_font),
                (vs.get("relation_name") or "—", left_align, cell_font if is_matched else unmatched_font),
                (vs.get("house_no") or "—", center_align, cell_font if is_matched else unmatched_font),
                (f"{vs.get('age') or ''} / {vs.get('gender') or ''}" if is_matched else "—", center_align, cell_font if is_matched else unmatched_font),
                (vs.get("epic_no") or "—", center_align, bold_cell_font if is_matched else unmatched_font),
                # Status
                (full_status, left_align, dup_font if is_dup else (bold_cell_font if is_matched else unmatched_font))
            ]

            row_fill = matched_row_fill if is_matched else unmatched_row_fill

            for col_idx, (val, align, font) in enumerate(row_data, start=1):
                col_letter = get_column_letter(col_idx)
                cell = ws[f"{col_letter}{current_row}"]
                cell.value = val
                cell.font = font
                cell.alignment = align
                cell.border = thin_border
                cell.fill = row_fill

            current_row += 1

        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        wb.save(output_path)
        return output_path



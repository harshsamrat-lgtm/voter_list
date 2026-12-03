"""
Form 6 Registration Service with Google OCR Aadhaar Scanning & <2MB Image Storage.

Capabilities:
1. Compresses Aadhaar Front + Back photos via Pillow (EXIF auto-orient + adaptive JPEG),
   strictly guaranteeing combined size <= 2 MB (target <= 1,900,000 bytes).
2. Scans Aadhaar Front + Back using Google OCR:
   - Primary: Google Gemini Multimodal Vision API (Hindi + English structured extraction)
   - Secondary: Google Cloud Vision REST API (if GOOGLE_CLOUD_VISION_API_KEY is configured)
   - Emergency offline fallback: Local Tesseract OCR (only when Google API is unreachable)
3. Auto-fills ECI Form 6 fields using Aadhaar OCR + Family Anchor Voter metadata
   (Assembly, Part No, Polling Station, Relative Name, Relative Serial No, House No).
4. Persists Form 6 applications & compressed Aadhaar photos in data/form6_applications.db
   and data/form6_aadhaar/ for future viewing, editing, and single-page A4 printing.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import time
import uuid
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageOps

from ..config import DATA_DIR, TESSERACT_CANDIDATE_PATHS
from .font_studio_service import FontStudioService

logger = logging.getLogger("form6_service")

FORM6_DB_PATH = DATA_DIR / "form6_applications.db"
FORM6_IMAGE_DIR = DATA_DIR / "form6_aadhaar"
FORM6_TMP_DIR = FORM6_IMAGE_DIR / "_tmp"

# Hard ceiling: combined Front + Back Aadhaar images MUST NEVER exceed 2 MB
MAX_COMBINED_BYTES = 2 * 1024 * 1024
TARGET_COMBINED_BYTES = 1_850_000
MAX_PER_SIDE_BYTES = 925_000


def _clean_str(val: Any) -> str:
    return re.sub(r"\s+", " ", str(val or "")).strip()


def _digits_only(val: Any) -> str:
    return re.sub(r"\D+", "", str(val or ""))


def _format_aadhaar(val: Any) -> str:
    digits = _digits_only(val)
    if len(digits) == 12:
        return f"{digits[0:4]} {digits[4:8]} {digits[8:12]}"
    return _clean_str(val)


def _normalize_gender_hi(val: Any) -> str:
    s = _clean_str(val).lower()
    if any(k in s for k in ("महिला", "female", "f", "स्त्री", "woman")):
        if s in ("f", "female") or "महिला" in s or "female" in s or "स्त्री" in s:
            return "महिला"
    if any(k in s for k in ("तृतीय", "transgender", "third", "other", "अन्य", "tg")):
        return "तृतीय लिंग"
    if any(k in s for k in ("पुरुष", "male", "m", "man")):
        return "पुरुष"
    return _clean_str(val)


def _normalize_relation_type_hi(val: Any) -> str:
    s = _clean_str(val).lower()
    if any(k in s for k in ("w/o", "wife", "पति", "husband", "h/o")):
        return "पति"
    if any(k in s for k in ("पत्नी",)):
        return "पत्नी"
    if any(k in s for k in ("माता", "mother", "m/o")):
        return "माता"
    if any(k in s for k in ("s/o", "d/o", "father", "पिता", "पुत्र", "पुत्री", "c/o", "f/o")):
        return "पिता"
    return "पिता"


def _compute_age_from_dob(dob_str: str) -> Optional[int]:
    """Computes approximate/exact voter age in years from DD/MM/YYYY or YYYY."""
    s = _clean_str(dob_str)
    if not s:
        return None
    now = datetime.now()
    m_full = re.search(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})", s)
    if m_full:
        try:
            d, m, y = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
            if 1900 <= y <= now.year:
                age = now.year - y - ((now.month, now.day) < (m, d))
                return max(0, min(120, age))
        except Exception:
            pass
    m_year = re.search(r"\b(19\d{2}|20[0-2]\d)\b", s)
    if m_year:
        y = int(m_year.group(1))
        return max(0, min(120, now.year - y))
    return None


def _normalize_town_village_fields(
    village_town: str,
    street_locality: str,
    post_office: str = "",
    raw_address_hi: str = "",
    polling_station: str = "",
) -> Tuple[str, str]:
    """
    Normalizes old Aadhaar urban/revenue-village quirks.
    Example: older Babrala Aadhaar cards print revenue village 'कैल / Kail' alongside town 'बबराला / Babrala'.
    When बबराला is present, treat 'बबराला' as the Nagar/Town and strip stray 'कैल' revenue-village tags.
    """
    vt = _clean_str(village_town)
    sl = _clean_str(street_locality)
    combined = " ".join([vt, sl, _clean_str(post_office), _clean_str(raw_address_hi), _clean_str(polling_station)])
    combined_low = combined.lower()

    has_babrala = ("बबराला" in combined) or ("babrala" in combined_low)
    has_kail = bool(re.search(r"(?:^|[\s,/.\-])कैल(?:$|[\s,/.\-])", combined)) or bool(re.search(r"\bkail\b", combined_low))

    if has_babrala and (has_kail or not vt):
        if not vt or re.search(r"(?:^|[\s,/.\-])कैल(?:$|[\s,/.\-])", vt) or re.search(r"\bkail\b", vt.lower()) or "बबराला" in vt or "babrala" in vt.lower():
            vt = "बबराला"
        if sl:
            sl_cleaned = re.sub(r"(?:ग्राम|गाँव|गांव|ग्राम\s*/\s*नगर)?\s*कैल", " ", sl)
            sl_cleaned = re.sub(r"(?i)\b(?:gram|village|vill\.?)?\s*kail\b", " ", sl_cleaned)
            sl_cleaned = re.sub(r"[,;/\-]+", ", ", sl_cleaned)
            sl_cleaned = re.sub(r"\s+", " ", sl_cleaned).strip(" ,;/-")
            # If removing 'कैल' leaves only duplicate town name 'बबराला', keep street_locality clean
            if sl_cleaned.lower() in ("बबराला", "babrala"):
                sl_cleaned = ""
            sl = sl_cleaned

    return vt, sl


class Form6Service:
    """Service layer for Aadhaar Google OCR, <2MB image compression, and Form 6 persistence."""

    _db_initialized = False
    _TEHSIL_CACHE: Dict[str, str] = {}

    @classmethod
    def _ensure_dirs(cls):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        FORM6_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        FORM6_TMP_DIR.mkdir(parents=True, exist_ok=True)

    @classmethod
    @contextmanager
    def _get_conn(cls):
        cls._ensure_dirs()
        cls.init_db()
        conn = sqlite3.connect(str(FORM6_DB_PATH), timeout=20.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000;")
            yield conn
            conn.commit()
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @classmethod
    def init_db(cls):
        if cls._db_initialized and FORM6_DB_PATH.exists():
            return
        cls._ensure_dirs()
        conn = sqlite3.connect(str(FORM6_DB_PATH), timeout=20.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS form6_applications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    app_ref TEXT UNIQUE NOT NULL,
                    db_id TEXT DEFAULT '',
                    assembly TEXT DEFAULT '',
                    part_no TEXT DEFAULT '',
                    polling_station TEXT DEFAULT '',
                    applicant_name_hi TEXT NOT NULL DEFAULT '',
                    applicant_name_en TEXT DEFAULT '',
                    relation_type TEXT DEFAULT 'पिता',
                    relative_name_hi TEXT DEFAULT '',
                    relative_name_en TEXT DEFAULT '',
                    gender TEXT DEFAULT '',
                    dob TEXT DEFAULT '',
                    age INTEGER DEFAULT NULL,
                    aadhaar_number TEXT DEFAULT '',
                    mobile TEXT DEFAULT '',
                    email TEXT DEFAULT '',
                    house_no TEXT DEFAULT '',
                    street_locality TEXT DEFAULT '',
                    village_town TEXT DEFAULT '',
                    post_office TEXT DEFAULT '',
                    tehsil TEXT DEFAULT '',
                    district TEXT DEFAULT '',
                    state TEXT DEFAULT 'उत्तर प्रदेश',
                    pincode TEXT DEFAULT '',
                    disability TEXT DEFAULT 'कोई नहीं',
                    birth_place TEXT DEFAULT '',
                    residence_since TEXT DEFAULT '',
                    declaration_place TEXT DEFAULT '',
                    declaration_date TEXT DEFAULT '',
                    anchor_voter_id INTEGER DEFAULT NULL,
                    anchor_name TEXT DEFAULT '',
                    anchor_serial_no INTEGER DEFAULT NULL,
                    anchor_part_no TEXT DEFAULT '',
                    anchor_house_no TEXT DEFAULT '',
                    anchor_epic_no TEXT DEFAULT '',
                    anchor_relation_label TEXT DEFAULT '',
                    family_rel_serial_no INTEGER DEFAULT NULL,
                    family_rel_part_no TEXT DEFAULT '',
                    front_image_rel TEXT DEFAULT '',
                    back_image_rel TEXT DEFAULT '',
                    photo_image_rel TEXT DEFAULT '',
                    front_image_size INTEGER DEFAULT 0,
                    back_image_size INTEGER DEFAULT 0,
                    photo_image_size INTEGER DEFAULT 0,
                    total_image_size INTEGER DEFAULT 0,
                    ocr_engine TEXT DEFAULT '',
                    ocr_raw_json TEXT DEFAULT '',
                    notes TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    submitted_by TEXT NOT NULL DEFAULT '',
                    submitted_role TEXT NOT NULL DEFAULT 'user',
                    print_count INTEGER NOT NULL DEFAULT 0,
                    printed_by TEXT DEFAULT '',
                    printed_at TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_form6_submitted_by ON form6_applications(submitted_by);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_form6_status ON form6_applications(status);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_form6_part_no ON form6_applications(part_no);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_form6_created_at ON form6_applications(created_at DESC);"
            )
            # Safe schema migrations for existing form6_applications.db
            for col_sql in (
                "ALTER TABLE form6_applications ADD COLUMN photo_image_rel TEXT DEFAULT '';",
                "ALTER TABLE form6_applications ADD COLUMN photo_image_size INTEGER DEFAULT 0;",
                "ALTER TABLE form6_applications ADD COLUMN birth_place TEXT DEFAULT '';",
                "ALTER TABLE form6_applications ADD COLUMN residence_since TEXT DEFAULT '';",
            ):
                try:
                    conn.execute(col_sql)
                except Exception:
                    pass
            conn.commit()
            cls._db_initialized = True
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 1. STRICT < 2 MB COMBINED IMAGE COMPRESSION
    # ------------------------------------------------------------------
    @staticmethod
    def _encode_single_jpeg(img: Image.Image, max_dim: int, quality: int) -> bytes:
        work = img.copy()
        w, h = work.size
        if max(w, h) > max_dim:
            work.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        work.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
        return buf.getvalue()

    @classmethod
    def compress_aadhaar_pair(cls, front_raw: bytes, back_raw: bytes) -> Tuple[bytes, bytes]:
        """
        Compresses Aadhaar Front & Back images into clean JPEGs whose COMBINED byte
        length is strictly <= TARGET_COMBINED_BYTES (< 2 MB).
        """
        if not front_raw or not back_raw:
            raise ValueError("कृपया आधार कार्ड के आगे और पीछे दोनों तरफ के फोटो चुनें।")

        try:
            front_img = ImageOps.exif_transpose(Image.open(io.BytesIO(front_raw))).convert("RGB")
        except Exception as exc:
            raise ValueError(f"आधार कार्ड का आगे (Front) वाला फोटो अमान्य है: {exc}")

        try:
            back_img = ImageOps.exif_transpose(Image.open(io.BytesIO(back_raw))).convert("RGB")
        except Exception as exc:
            raise ValueError(f"आधार कार्ड का पीछे (Back) वाला फोटो अमान्य है: {exc}")

        # Try progressively lighter dimension/quality presets until combined <= 1.85 MB
        presets = [
            (1450, 82),
            (1300, 75),
            (1150, 68),
            (1024, 60),
            (920, 52),
            (820, 44),
            (720, 36),
        ]

        front_jpg = b""
        back_jpg = b""
        for max_dim, qual in presets:
            front_jpg = cls._encode_single_jpeg(front_img, max_dim, qual)
            back_jpg = cls._encode_single_jpeg(back_img, max_dim, qual)
            if len(front_jpg) + len(back_jpg) <= TARGET_COMBINED_BYTES:
                break

        # Final hard safety loop if still above 1.9 MB
        q = 32
        dim = 680
        while len(front_jpg) + len(back_jpg) > MAX_COMBINED_BYTES and q >= 18:
            front_jpg = cls._encode_single_jpeg(front_img, dim, q)
            back_jpg = cls._encode_single_jpeg(back_img, dim, q)
            q -= 6
            dim = max(480, dim - 80)

        if len(front_jpg) + len(back_jpg) > MAX_COMBINED_BYTES:
            raise ValueError("दोनों आधार फोटो का आकार 2 MB सीमा के भीतर नहीं लाया जा सका। कृपया कम रिज़ॉल्यूशन में फोटो लें।")

        return front_jpg, back_jpg

    @staticmethod
    def _normalize_rotation_deg(deg: Any) -> int:
        try:
            d = int(round(float(deg))) % 360
        except Exception:
            return 0
        # Snap to nearest 90 degrees
        snapped = (round(d / 90.0) * 90) % 360
        return snapped if snapped in (0, 90, 180, 270) else 0

    @classmethod
    def rotate_jpeg_cw(cls, jpg_bytes: bytes, degrees_cw: int) -> bytes:
        """Rotates a JPEG image clockwise by 0/90/180/270 degrees."""
        deg = cls._normalize_rotation_deg(degrees_cw)
        if deg == 0 or not jpg_bytes:
            return jpg_bytes
        img = Image.open(io.BytesIO(jpg_bytes)).convert("RGB")
        # PIL rotate() is counter-clockwise, so use negative for clockwise
        rotated = img.rotate(-deg, expand=True)
        buf = io.BytesIO()
        rotated.save(buf, format="JPEG", quality=84, optimize=True, progressive=True)
        return buf.getvalue()

    @classmethod
    def ensure_pair_under_limit(cls, front_jpg: bytes, back_jpg: bytes, reserve_bytes: int = 0) -> Tuple[bytes, bytes]:
        """Re-compresses pair if combined size (+ optional portrait photo reserve) approaches 2 MB."""
        limit = max(300_000, TARGET_COMBINED_BYTES - max(0, int(reserve_bytes or 0)))
        if len(front_jpg) + len(back_jpg) <= limit and (len(front_jpg) + len(back_jpg) + max(0, int(reserve_bytes or 0))) <= MAX_COMBINED_BYTES:
            return front_jpg, back_jpg
        return cls.compress_aadhaar_pair(front_jpg, back_jpg)

    @classmethod
    def _detect_osd_rotation_cw(cls, jpg_bytes: bytes) -> int:
        """Detects clockwise rotation (0/90/180/270) via Tesseract OSD when available."""
        try:
            import pytesseract
            for cand in TESSERACT_CANDIDATE_PATHS:
                if cand == "tesseract" or os.path.exists(cand):
                    pytesseract.pytesseract.tesseract_cmd = cand
                    break
            img = Image.open(io.BytesIO(jpg_bytes)).convert("RGB")
            osd = pytesseract.image_to_osd(img, output_type=pytesseract.Output.DICT)
            rot = cls._normalize_rotation_deg(osd.get("rotate", 0))
            conf = float(osd.get("orientation_conf", 0) or 0)
            if rot in (90, 180, 270) and conf >= 1.8:
                return rot
        except Exception:
            pass
        return 0

    @classmethod
    def _cleanup_old_tmp(cls):
        cls._ensure_dirs()
        cutoff = time.time() - 7200  # 2 hours
        try:
            for child in FORM6_TMP_DIR.iterdir():
                if child.is_dir():
                    try:
                        if child.stat().st_mtime < cutoff:
                            shutil.rmtree(child, ignore_errors=True)
                    except Exception:
                        pass
        except Exception:
            pass

    @classmethod
    def _refine_portrait_patch(cls, patch_bgr: Any, allow_gap_strip: bool = True) -> Any:
        """
        Trim pure-white card paper margins and any thin adjacent Aadhaar text across a blank gap,
        while strictly protecting the person's hair, face, ears, and shoulders inside the photo box.
        """
        try:
            import cv2
            import numpy as np

            h, w = patch_bgr.shape[:2]
            if w < 30 or h < 36:
                return patch_bgr

            hsv = cv2.cvtColor(patch_bgr, cv2.COLOR_BGR2HSV)
            lab = cv2.cvtColor(patch_bgr, cv2.COLOR_BGR2LAB)
            s_ch = hsv[:, :, 1]
            l_ch = lab[:, :, 0]

            # Estimate bright neutral card paper luminance
            neutral_mask = (s_ch <= 40) & (l_ch >= 145)
            if int(np.sum(neutral_mask)) >= max(20, int(w * h * 0.04)):
                paper_l = float(np.percentile(l_ch[neutral_mask], 80))
            else:
                paper_l = 225.0

            def _trim_axis(cur_bgr: Any, axis: int) -> Any:
                ch, cw = cur_bgr.shape[:2]
                if cw < 24 or ch < 28:
                    return cur_bgr
                hsv = cv2.cvtColor(cur_bgr, cv2.COLOR_BGR2HSV)
                lab = cv2.cvtColor(cur_bgr, cv2.COLOR_BGR2LAB)
                s_ch = hsv[:, :, 1]
                l_ch = lab[:, :, 0]
                is_blank_px = (s_ch <= 28) & (l_ch >= max(165.0, paper_l - 15.0))

                def _is_blank_line(idx: int) -> bool:
                    if axis == 0:
                        blank_row = is_blank_px[idx, :]
                        l_row = l_ch[idx, :]
                    else:
                        blank_row = is_blank_px[:, idx]
                        l_row = l_ch[:, idx]
                    return (float(np.mean(blank_row)) >= 0.88) and (float(np.std(l_row)) < 14.5)

                def _scan_side(reverse: bool) -> int:
                    dim = ch if axis == 0 else cw
                    max_cut = int(dim * 0.24)
                    blank_flags = [
                        _is_blank_line((dim - 1 - idx) if reverse else idx)
                        for idx in range(max_cut)
                    ]
                    direct = 0
                    while direct < max_cut and blank_flags[direct]:
                        direct += 1
                    cut = direct
                    if allow_gap_strip and direct < int(dim * 0.18):
                        scan_lim = int(dim * 0.18)
                        i = direct
                        while i < scan_lim:
                            if blank_flags[i]:
                                j = i
                                while j < max_cut and blank_flags[j]:
                                    j += 1
                                if (j - i) >= 3:
                                    # Check that [cut..i) was sparse text/emblem margin, not solid portrait face/hair
                                    sliver_blank_ratio = sum(1 for k in range(cut, i) if blank_flags[k]) / float(max(1, i - cut))
                                    if axis == 0 and not reverse:
                                        # Top edge may contain BOTH Ashoka Emblem bottom AND "सत्यमेव जयते" separated by gaps
                                        if sliver_blank_ratio >= 0.35 or (i - cut) <= max(6, int(dim * 0.08)):
                                            cut = j
                                            i = j
                                            continue
                                    elif sliver_blank_ratio >= 0.35 or (i - cut) <= max(5, int(dim * 0.06)):
                                        cut = j
                                        break
                                    break
                                i = j
                            else:
                                i += 1
                    return cut

                c1 = _scan_side(False)
                c2 = _scan_side(True)
                dim_len = ch if axis == 0 else cw
                rem = dim_len - c1 - c2
                if rem >= max(24 if axis == 1 else 28, int(dim_len * 0.58)):
                    return cur_bgr[c1 : ch - c2, :] if axis == 0 else cur_bgr[:, c1 : cw - c2]
                return cur_bgr

            # Run vertical then horizontal across 2 passes so header/footer bands trimmed on pass 1
            # don't block column white-gap detection on pass 2 (and vice versa).
            out_bgr = patch_bgr
            for _ in range(2):
                out_bgr = _trim_axis(out_bgr, 0)
                out_bgr = _trim_axis(out_bgr, 1)
            nh, nw = out_bgr.shape[:2]
            if nw >= max(24, int(w * 0.42)) and nh >= max(28, int(h * 0.42)):
                return out_bgr
        except Exception:
            pass
        return patch_bgr

    @classmethod
    def _detect_portrait_contour_inner(cls, upright_card_jpg: bytes) -> Tuple[Optional[Image.Image], Optional[Tuple[int, int, int, int]]]:
        """Locate applicant portrait rectangle cleanly inside an already-cropped upright Aadhaar Front card."""
        if not upright_card_jpg:
            return None, None
        try:
            import cv2
            import numpy as np

            arr = np.frombuffer(upright_card_jpg, dtype=np.uint8)
            bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if bgr is None:
                return None, None
            uh, uw = bgr.shape[:2]
            if uw < 180 or uh < 110:
                return None, None

            # Search strictly inside left portrait zone below the top Ashoka Emblem band
            rx1, ry1 = int(uw * 0.03), int(uh * 0.16)
            rx2, ry2 = int(uw * 0.35), int(uh * 0.76)
            roi = bgr[ry1:ry2, rx1:rx2]
            rh, rw = roi.shape[:2]
            if rw < 30 or rh < 40:
                return None, None

            lab = cv2.cvtColor(roi, cv2.COLOR_BGR2LAB)
            hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
            l_ch = lab[:, :, 0].astype(np.float32)
            s_ch = hsv[:, :, 1].astype(np.float32)

            neutral = (s_ch <= 36) & (l_ch >= 145)
            paper_l = float(np.percentile(l_ch[neutral], 82)) if int(np.sum(neutral)) >= 30 else 212.0

            gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
            gx = cv2.Sobel(gray, cv2.CV_16S, 1, 0, ksize=3)
            gy = cv2.Sobel(gray, cv2.CV_16S, 0, 1, ksize=3)
            grad = cv2.addWeighted(cv2.convertScaleAbs(gx), 0.5, cv2.convertScaleAbs(gy), 0.5, 0)

            # Foreground excludes faint pink/ink stamp stains (S <= 48) so adjacent text never bleeds into portrait
            fg = ((l_ch < (paper_l - 22.0)) | (s_ch > 48) | (grad > 28)).astype(np.uint8) * 255
            k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
            k_open = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
            fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, k_close, iterations=1)
            fg = cv2.morphologyEx(fg, cv2.MORPH_OPEN, k_open, iterations=1)

            contours, _ = cv2.findContours(fg, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            best_box = None
            best_score = 0.0
            for cnt in contours:
                x, y, bw, bh = cv2.boundingRect(cnt)
                area = float(bw * bh)
                if bw < rw * 0.38 or bh < rh * 0.34:
                    continue
                cnt_area = float(cv2.contourArea(cnt))
                fill = cnt_area / max(area, 1.0)
                if fill < 0.55:
                    continue
                ratio = bw / float(max(bh, 1))
                if 0.50 <= ratio <= 1.08:
                    score = area * fill
                    if score > best_score:
                        best_score = score
                        best_box = (x, y, bw, bh)

            if best_box is not None:
                bx, by, bw, bh = best_box
                x1 = rx1 + bx
                y1 = ry1 + by
                x2 = min(uw, rx1 + bx + bw)
                y2 = min(uh, ry1 + by + bh)
                # Guard: if top 0..24% holds a small Ashoka Emblem slice across a clear horizontal white gap, split it off
                patch_l = l_ch[by : by + bh, bx : bx + bw]
                if bh >= 40 and patch_l.size > 0:
                    dark_row_frac = np.mean(patch_l < (paper_l - 18.0), axis=1)
                    max_top_scan = min(int(bh * 0.28), bh - 28)
                    gap_end = 0
                    i = 0
                    while i < max_top_scan:
                        if dark_row_frac[i] < 0.08:
                            j = i
                            while j < max_top_scan and dark_row_frac[j] < 0.08:
                                j += 1
                            if (j - i) >= 3 and (bh - j) >= int(bh * 0.68):
                                gap_end = j
                            break
                        i += 1
                    if gap_end > 0:
                        y1 += gap_end
                patch = bgr[y1:y2, x1:x2]
                rgb = cv2.cvtColor(patch, cv2.COLOR_BGR2RGB)
                return Image.fromarray(rgb), (x1, y1, x2, y2)

            return None, None
        except Exception:
            return None, None

    @classmethod
    def _detect_portrait_contour_with_rect(cls, upright_card_jpg: bytes) -> Tuple[Optional[Image.Image], Optional[Tuple[int, int, int, int]]]:
        """Wrapper exposing detected solid portrait box & image cleanly."""
        return cls._detect_portrait_contour_inner(upright_card_jpg)

    @classmethod
    def _detect_portrait_box_in_upright_card(cls, upright_card_jpg: bytes) -> Optional[Image.Image]:
        """Locate applicant portrait rectangle cleanly inside an already-cropped upright Aadhaar Front card."""
        det_im, _ = cls._detect_portrait_contour_inner(upright_card_jpg)
        if det_im is not None:
            return det_im
        if not upright_card_jpg:
            return None
        try:
            import cv2
            import numpy as np

            arr = np.frombuffer(upright_card_jpg, dtype=np.uint8)
            bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if bgr is None:
                return None
            uh, uw = bgr.shape[:2]
            if uw > uh * 1.12:
                fx1, fy1, fx2, fy2 = int(uw * 0.045), int(uh * 0.22), int(uw * 0.315), int(uh * 0.76)
                patch = cls._refine_portrait_patch(bgr[fy1:fy2, fx1:fx2], allow_gap_strip=True)
                rgb = cv2.cvtColor(patch, cv2.COLOR_BGR2RGB)
                pil_cand = Image.fromarray(rgb)
                from PIL import ImageStat
                stat = ImageStat.Stat(pil_cand)
                if (sum(stat.stddev) / 3.0) >= 16.0:
                    return pil_cand
        except Exception:
            pass
        return None

    @classmethod
    def extract_applicant_photo_from_front(
        cls,
        front_jpg_before_rot: bytes,
        photo_box_2d: Any = None,
        front_rotation_cw: int = 0,
        front_jpg_upright: Optional[bytes] = None,
        card_crop_rect: Optional[Tuple[int, int, int, int, int, int]] = None,
    ) -> Optional[bytes]:
        """
        Extracts the applicant's passport-style portrait photo accurately:
        - Maps & validates coordinates on the cropped, upright Aadhaar Front card so orientation is guaranteed.
        - Adds search slack around Gemini's box (expanding head/shoulders if face-only) and then snaps cleanly
          via white-paper gap trimming to avoid both adjacent text/space and head/shoulder clipping.
        - Falls back to OpenCV solid portrait rectangle detection strictly on the upright cropped card.
        """
        deg = cls._normalize_rotation_deg(front_rotation_cw)

        def _finalize_pil(cropped_img: Image.Image) -> bytes:
            cropped_img = cropped_img.convert("RGB")
            cropped_img.thumbnail((320, 400), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            cropped_img.save(buf, format="JPEG", quality=88, optimize=True)
            return buf.getvalue()

        def _norm_box(box: Any) -> Optional[Tuple[float, float, float, float]]:
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                return None
            ymin, xmin, ymax, xmax = [float(v) for v in box]
            if 0.0 <= ymin <= 1.0 and 0.0 <= xmin <= 1.0 and ymax <= 1.0 and xmax <= 1.0:
                ymin, xmin, ymax, xmax = ymin * 1000.0, xmin * 1000.0, ymax * 1000.0, xmax * 1000.0
            if not (0.0 <= ymin < ymax <= 1000.0 and 0.0 <= xmin < xmax <= 1000.0):
                return None
            bw = xmax - xmin
            bh = ymax - ymin
            if bw < 35 or bh < 45 or (bw * bh) >= 480000:
                return None
            return ymin, xmin, ymax, xmax

        def _rotate_norm_box_cw(ymin: float, xmin: float, ymax: float, xmax: float, rot_deg: int) -> Tuple[float, float, float, float]:
            if rot_deg == 90:
                return xmin, 1000.0 - ymax, xmax, 1000.0 - ymin
            if rot_deg == 180:
                return 1000.0 - ymax, 1000.0 - xmax, 1000.0 - ymin, 1000.0 - xmin
            if rot_deg == 270:
                return 1000.0 - xmax, ymin, 1000.0 - xmin, ymax
            return ymin, xmin, ymax, xmax

        # Priority 1: Gemini Vision bounding box projected cleanly + white-border/clipping refinement
        parsed = _norm_box(photo_box_2d)
        if parsed is not None:
            try:
                import cv2
                import numpy as np
                from PIL import ImageStat

                ymin, xmin, ymax, xmax = parsed

                # Attempt upright-card refinement when clean upright card is supplied
                if front_jpg_upright:
                    with Image.open(io.BytesIO(front_jpg_upright)) as u_im:
                        u_rgb = u_im.convert("RGB")
                        uw, uh = u_rgb.size

                    candidates_upright: List[Tuple[float, float, float, float]] = []
                    if card_crop_rect is not None:
                        cl, ct, cr, cb, ow, oh = card_crop_rect
                        cw_px = max(1, cr - cl)
                        ch_px = max(1, cb - ct)
                        px1 = (xmin / 1000.0) * ow
                        py1 = (ymin / 1000.0) * oh
                        px2 = (xmax / 1000.0) * ow
                        py2 = (ymax / 1000.0) * oh
                        ry1 = max(0.0, min(1000.0, ((py1 - ct) / ch_px) * 1000.0))
                        rx1 = max(0.0, min(1000.0, ((px1 - cl) / cw_px) * 1000.0))
                        ry2 = max(0.0, min(1000.0, ((py2 - ct) / ch_px) * 1000.0))
                        rx2 = max(0.0, min(1000.0, ((px2 - cl) / cw_px) * 1000.0))
                        if rx2 > rx1 + 25 and ry2 > ry1 + 30:
                            candidates_upright.append(_rotate_norm_box_cw(ry1, rx1, ry2, rx2, deg))
                    else:
                        candidates_upright.append(_rotate_norm_box_cw(ymin, xmin, ymax, xmax, deg))

                    # Also keep unrotated fallback candidate in case model returned upright coords directly when deg != 0
                    if deg != 0 and card_crop_rect is None:
                        candidates_upright.append((ymin, xmin, ymax, xmax))

                    for cy1, cx1, cy2, cx2 in candidates_upright:
                        bw_n = cx2 - cx1
                        bh_n = cy2 - cy1
                        if bw_n < 35 or bh_n < 40:
                            continue
                        center_x = (cx1 + cx2) / 2000.0
                        center_y = (cy1 + cy2) / 2000.0
                        # Portrait on upright landscape Aadhaar card resides in left half
                        if uw > uh * 1.12 and not (0.02 <= center_x <= 0.48 and 0.10 <= center_y <= 0.88):
                            continue
                        # Give search slack so clipped hair/shoulders are recovered, then strip blank paper margin
                        pad_x_n = bw_n * 0.06
                        if (bh_n * uh) < (bw_n * uw) * 1.12:
                            pad_top_n = bh_n * 0.14
                            pad_bot_n = bh_n * 0.28
                        else:
                            pad_top_n = bh_n * 0.06
                            pad_bot_n = bh_n * 0.06

                        ux1 = max(0, int(((cx1 - pad_x_n) / 1000.0) * uw))
                        uy1 = max(0, int(((cy1 - pad_top_n) / 1000.0) * uh))
                        ux2 = min(uw, int(((cx2 + pad_x_n) / 1000.0) * uw))
                        uy2 = min(uh, int(((cy2 + pad_bot_n) / 1000.0) * uh))
                        if (ux2 - ux1) >= 24 and (uy2 - uy1) >= 28:
                            gx1 = int((cx1 / 1000.0) * uw)
                            gy1 = int((cy1 / 1000.0) * uh)
                            gx2 = int((cx2 / 1000.0) * uw)
                            gy2 = int((cy2 / 1000.0) * uh)
                            g_area = max(1, (gx2 - gx1) * (gy2 - gy1))
                            det_im, det_rect = cls._detect_portrait_contour_with_rect(front_jpg_upright)
                            if det_im is not None and det_rect is not None:
                                dx1, dy1, dx2, dy2 = det_rect
                                ix1 = max(gx1, dx1)
                                iy1 = max(gy1, dy1)
                                ix2 = min(gx2, dx2)
                                iy2 = min(gy2, dy2)
                                inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
                                dw_det, dh_det = det_im.size
                                d_area = max(1, dw_det * dh_det)
                                # Whenever Gemini's coarse box overlaps a crisp OpenCV portrait rectangle
                                # (or card_crop_rect is unavailable on a cropped landscape front card),
                                # snap to the exact OpenCV rectangle to eliminate emblem/margin/text clipping.
                                det_ratio = dw_det / float(max(dh_det, 1))
                                if 0.48 <= det_ratio <= 1.12 and (
                                    inter >= min(g_area, d_area) * 0.22
                                    or (card_crop_rect is None and uw > uh * 1.12 and center_x <= 0.45)
                                ):
                                    return _finalize_pil(det_im)

                            # Fallback to Gemini box when portrait studio backdrop blends into white card paper:
                            # clamp vertically below Ashoka Emblem + "सत्यमेव जयते" band (~17.5% from card top)
                            if uw > uh * 1.12:
                                uy1 = max(uy1, int(uh * 0.175))
                                ux2 = min(ux2, int(uw * 0.36))
                            if (ux2 - ux1) >= 24 and (uy2 - uy1) >= 28:
                                patch_rgb = np.array(u_rgb.crop((ux1, uy1, ux2, uy2)))
                                patch_bgr = cv2.cvtColor(patch_rgb, cv2.COLOR_RGB2BGR)
                                refined_bgr = cls._refine_portrait_patch(patch_bgr, allow_gap_strip=True)
                                refined_rgb = cv2.cvtColor(refined_bgr, cv2.COLOR_BGR2RGB)
                                cand_im = Image.fromarray(refined_rgb)
                                stat = ImageStat.Stat(cand_im)
                                if (sum(stat.stddev) / 3.0) >= 12.0:
                                    return _finalize_pil(cand_im)

                # Legacy direct raw-image crop if upright card wasn't supplied or synthetic box extends across edge
                with Image.open(io.BytesIO(front_jpg_before_rot)) as img_raw:
                    img_raw = img_raw.convert("RGB")
                    iw, ih = img_raw.size
                    bw = xmax - xmin
                    bh = ymax - ymin
                    pad_x = bw * 0.05
                    pad_top = bh * 0.08
                    pad_bot = bh * (0.22 if bh < bw * 1.12 else 0.06)
                    x1 = max(0, int((max(0.0, xmin - pad_x) / 1000.0) * iw))
                    y1 = max(0, int((max(0.0, ymin - pad_top) / 1000.0) * ih))
                    x2 = min(iw, int((min(1000.0, xmax + pad_x) / 1000.0) * iw))
                    y2 = min(ih, int((min(1000.0, ymax + pad_bot) / 1000.0) * ih))
                    if (x2 - x1) >= 24 and (y2 - y1) >= 24:
                        raw_crop = img_raw.crop((x1, y1, x2, y2))
                        if deg:
                            raw_crop = raw_crop.rotate(-deg, expand=True)
                        patch_bgr = cv2.cvtColor(np.array(raw_crop), cv2.COLOR_RGB2BGR)
                        refined_bgr = cls._refine_portrait_patch(patch_bgr, allow_gap_strip=True)
                        cand_im = Image.fromarray(cv2.cvtColor(refined_bgr, cv2.COLOR_BGR2RGB))
                        stat = ImageStat.Stat(cand_im)
                        if (sum(stat.stddev) / 3.0) >= 12.0:
                            return _finalize_pil(cand_im)
            except Exception as err:
                logger.warning(f"Gemini photo_box_2d crop notice: {err}")

        # Priority 2: Upright cropped Aadhaar card OpenCV portrait detector (NEVER run on uncropped table photo)
        if front_jpg_upright:
            det_im = cls._detect_portrait_box_in_upright_card(front_jpg_upright)
            if det_im is not None:
                return _finalize_pil(det_im)
        return None

    @staticmethod
    def _order_quad_points(pts: Any) -> Any:
        import numpy as np
        rect = np.zeros((4, 2), dtype="float32")
        s = pts.sum(axis=1)
        rect[0] = pts[np.argmin(s)]      # top-left
        rect[2] = pts[np.argmax(s)]      # bottom-right
        diff = np.diff(pts, axis=1)
        rect[1] = pts[np.argmin(diff)]   # top-right
        rect[3] = pts[np.argmax(diff)]   # bottom-left
        return rect

    @classmethod
    def _crop_card_box_2d_with_rect(
        cls,
        jpg_bytes: bytes,
        card_box_2d: Any,
    ) -> Tuple[Optional[bytes], Optional[Tuple[int, int, int, int, int, int]]]:
        """Crop physical Aadhaar card + lamination edge from [ymin, xmin, ymax, xmax] (0..1000) with 3.5% cushion."""
        if not jpg_bytes or not isinstance(card_box_2d, (list, tuple)) or len(card_box_2d) != 4:
            return None, None
        try:
            ymin, xmin, ymax, xmax = [float(v) for v in card_box_2d]
        except (TypeError, ValueError):
            return None, None
        if not (0.0 <= ymin < ymax <= 1000.0 and 0.0 <= xmin < xmax <= 1000.0):
            return None, None
        bw = (xmax - xmin) / 1000.0
        bh = (ymax - ymin) / 1000.0
        area = bw * bh
        # Reject implausibly small boxes; skip if card already fills almost the whole frame
        if bw < 0.20 or bh < 0.16 or area < 0.08:
            return None, None
        if bw >= 0.96 and bh >= 0.96:
            return None, None
        try:
            from PIL import Image
            with Image.open(io.BytesIO(jpg_bytes)) as img:
                w, h = img.size
                if w < 100 or h < 100:
                    return None, None
                pad_x = max(8, min(48, int(bw * w * 0.035)))
                pad_y = max(8, min(48, int(bh * h * 0.035)))
                left = max(0, int(round((xmin / 1000.0) * w)) - pad_x)
                top = max(0, int(round((ymin / 1000.0) * h)) - pad_y)
                right = min(w, int(round((xmax / 1000.0) * w)) + pad_x)
                bottom = min(h, int(round((ymax / 1000.0) * h)) + pad_y)
                if (right - left) < 200 or (bottom - top) < 160:
                    return None, None
                cropped = img.crop((left, top, right, bottom)).convert("RGB")
                buf = io.BytesIO()
                cropped.save(buf, format="JPEG", quality=92, optimize=True)
                return buf.getvalue(), (left, top, right, bottom, w, h)
        except Exception as e:
            logger.debug(f"Card box crop failed: {e}")
            return None, None

    @classmethod
    def _crop_card_with_box_2d(cls, jpg_bytes: bytes, card_box_2d: Any) -> Optional[bytes]:
        cropped, _ = cls._crop_card_box_2d_with_rect(jpg_bytes, card_box_2d)
        return cropped

    @classmethod
    def _outer_corners_have_excess_background(cls, jpg_bytes: bytes) -> bool:
        """
        Return True when >= 2 of the 4 outer corners show dark table/bedsheet OR high-texture cloth
        (e.g. patterned/perforated fabric) outside the card lamination edge.
        """
        try:
            import cv2
            import numpy as np

            arr = np.frombuffer(jpg_bytes, dtype=np.uint8)
            bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if bgr is None:
                return False
            h, w = bgr.shape[:2]
            if w < 220 or h < 160:
                return False
            lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
            hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
            cw = max(10, int(w * 0.05))
            ch = max(10, int(h * 0.05))
            ox = max(2, int(w * 0.008))
            oy = max(2, int(h * 0.008))
            slices = [
                (slice(oy, oy + ch), slice(ox, ox + cw)),
                (slice(oy, oy + ch), slice(w - ox - cw, w - ox)),
                (slice(h - oy - ch, h - oy), slice(ox, ox + cw)),
                (slice(h - oy - ch, h - oy), slice(w - ox - cw, w - ox)),
            ]
            excess = 0
            for sy, sx in slices:
                v_patch = hsv[sy, sx, 2]
                l_patch = lab[sy, sx, 0].astype(np.float32)
                if v_patch.size == 0:
                    continue
                med_v = float(np.median(v_patch))
                std_l = float(np.std(l_patch))
                if med_v < 95.0 or (std_l > 26.0 and med_v < 195.0):
                    excess += 1
            return excess >= 2
        except Exception:
            return False

    @classmethod
    def _warp_quad_with_cushion(
        cls,
        bgr: Any,
        quad: Any,
        expand_scale: float = 1.020,
    ) -> Optional[bytes]:
        """Expand 4-point quad slightly to preserve outer lamination rim and warp cleanly to rectangular JPEG."""
        import cv2
        import numpy as np

        h, w = bgr.shape[:2]
        quad = cls._order_quad_points(quad)
        center = quad.mean(axis=0)
        quad = center + (quad - center) * expand_scale
        quad[:, 0] = np.clip(quad[:, 0], 0, w - 1)
        quad[:, 1] = np.clip(quad[:, 1], 0, h - 1)

        w_top = float(np.linalg.norm(quad[1] - quad[0]))
        w_bot = float(np.linalg.norm(quad[2] - quad[3]))
        h_left = float(np.linalg.norm(quad[3] - quad[0]))
        h_right = float(np.linalg.norm(quad[2] - quad[1]))
        dst_w = int(max(w_top, w_bot))
        dst_h = int(max(h_left, h_right))
        if dst_w < 200 or dst_h < 150:
            return None
        dst = np.array(
            [[0, 0], [dst_w - 1, 0], [dst_w - 1, dst_h - 1], [0, dst_h - 1]],
            dtype="float32",
        )
        matrix = cv2.getPerspectiveTransform(quad, dst)
        warped = cv2.warpPerspective(bgr, matrix, (dst_w, dst_h))
        ok, enc = cv2.imencode(".jpg", warped, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        return enc.tobytes() if ok else None

    @classmethod
    def _crop_card_canny_quad(cls, bgr: Any) -> Optional[bytes]:
        """Detect a crisp 4-corner rectangular card quad via Canny edges (good for tilted or white-desk shots)."""
        import cv2

        h, w = bgr.shape[:2]
        max_dim = max(w, h)
        scale = 1.0 if max_dim <= 900 else 900.0 / float(max_dim)
        sw = max(1, int(w * scale))
        sh = max(1, int(h * scale))
        small = cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA) if scale < 1.0 else bgr
        img_area = float(sw * sh)

        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        blur = cv2.GaussianBlur(gray, (5, 5), 0)
        edges = cv2.Canny(blur, 45, 145)
        closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)), iterations=2)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contours = sorted(contours, key=cv2.contourArea, reverse=True)[:5]

        for cnt in contours:
            c_area = cv2.contourArea(cnt)
            if c_area < img_area * 0.16 or c_area > img_area * 0.90:
                continue
            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, 0.025 * peri, True)
            if len(approx) == 4 and cv2.isContourConvex(approx):
                rx, ry, rw, rh = cv2.boundingRect(approx)
                if rw > 0 and rh > 0 and 0.45 <= (rw / float(rh)) <= 2.4:
                    warped = cls._warp_quad_with_cushion(bgr, approx.reshape(4, 2) / scale, expand_scale=1.020)
                    if warped is not None:
                        return warped
        return None

    @classmethod
    def _crop_card_paper_with_rect(
        cls,
        bgr: Any,
    ) -> Tuple[Optional[bytes], Optional[Tuple[int, int, int, int, int, int]], bool]:
        """
        Detect smooth neutral Aadhaar cardstock core + attached tricolor/footer bands while rejecting
        textured cloth, perforated mats, bedsheets, and dark tables; preserve outer ~2% clear lamination rim.
        Returns (cropped_jpg, (x1, y1, x2, y2, w, h), is_tilted).
        """
        import cv2
        import numpy as np

        h, w = bgr.shape[:2]
        sc = min(1.0, 520.0 / float(max(w, h)))
        sw = max(1, int(w * sc))
        sh = max(1, int(h * sc))
        sm = cv2.resize(bgr, (sw, sh), interpolation=cv2.INTER_AREA) if sc < 1.0 else bgr

        lab = cv2.cvtColor(sm, cv2.COLOR_BGR2LAB)
        hsv = cv2.cvtColor(sm, cv2.COLOR_BGR2HSV)
        l_u8 = lab[:, :, 0]
        s_u8 = hsv[:, :, 1]
        v_ch = hsv[:, :, 2]

        med_l = cv2.medianBlur(l_u8, 15).astype(np.float32)
        med_s = cv2.medianBlur(s_u8, 15).astype(np.float32)
        blur9 = cv2.GaussianBlur(l_u8.astype(np.float32), (9, 9), 0)
        hf = cv2.blur(np.abs(l_u8.astype(np.float32) - blur9), (15, 15))

        cand_neutral = (med_s <= 24.0) & (med_l >= 140.0) & (hf <= 18.0)
        if int(np.sum(cand_neutral)) >= int(sw * sh * 0.05):
            paper_l = float(np.percentile(med_l[cand_neutral], 62))
        else:
            paper_l = 195.0

        paper_thresh = max(136.0, paper_l - 36.0)
        mask = ((med_l >= paper_thresh) & (med_s <= 28.0) & (hf <= 22.0)).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)), iterations=1)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)), iterations=2)

        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not cnts:
            return None, None, False
        cnts = sorted(cnts, key=cv2.contourArea, reverse=True)
        best_cnt = cnts[0]
        bx, by, bw, bh = cv2.boundingRect(best_cnt)
        if (bw * bh) < (sw * sh * 0.14):
            return None, None, False

        rect_area = max(1.0, float(bw * bh))
        m_rect = cv2.minAreaRect(best_cnt)
        ang = abs(float(m_rect[2])) % 90.0
        tilt_deg = min(ang, 90.0 - ang)
        is_tilted = tilt_deg > 4.5 and (cv2.contourArea(best_cnt) / rect_area) < 0.85

        x1, y1, x2, y2 = bx, by, bx + bw, by + bh
        for c in cnts[1:6]:
            if cv2.contourArea(c) < (sw * sh * 0.015):
                continue
            cx, cy, cw, ch = cv2.boundingRect(c)
            ov_x = max(0, min(x2, cx + cw) - max(x1, cx))
            if ov_x >= 0.45 * min(bw, cw):
                x1, y1 = min(x1, cx), min(y1, cy)
                x2, y2 = max(x2, cx + cw), max(y2, cy + ch)

        # Refine each boundary along interior span: strip noisy cloth fringes AND clear-plastic-over-cloth
        # while expanding smoothly across saturated tricolor headers / red footer bands.
        rx1 = max(0, int(x1 + (x2 - x1) * 0.12))
        rx2 = min(sw, int(x2 - (x2 - x1) * 0.12))
        ry1 = max(0, int(y1 + (y2 - y1) * 0.10))
        ry2 = min(sh, int(y2 - (y2 - y1) * 0.10))
        if rx2 <= rx1 + 10 or ry2 <= ry1 + 10:
            return None, None, False

        is_paper_px = (med_l >= paper_thresh - 6.0) & (med_s <= 28.0) & (hf <= 22.0)
        is_paper_tinted_px = (med_l >= paper_thresh - 10.0) & (med_s <= 42.0) & (hf <= 18.0)
        is_colored_band_px = (med_s >= 40.0) & (v_ch >= 120) & (l_u8.astype(np.float32) >= paper_thresh - 55.0) & (hf <= 22.0)
        is_band_or_paper_px = is_paper_px | is_colored_band_px

        def _is_card_col(c_idx: int, ys: int, ye: int, min_frac: float = 0.55) -> bool:
            col_m = is_paper_px[ys:ye, c_idx]
            if float(np.mean(col_m)) >= min_frac:
                return True
            # Preserve side edge when half is crisp bright cardstock and the other half has a smooth thumb/lamp shadow
            col_t = is_paper_tinted_px[ys:ye, c_idx]
            mid = col_t.size // 2
            if mid >= 8 and (float(np.mean(col_t[:mid])) >= 0.80 or float(np.mean(col_t[mid:])) >= 0.80):
                if (
                    float(np.mean(med_l[ys:ye, c_idx])) >= 152.0
                    and float(np.mean(hf[ys:ye, c_idx])) <= 10.5
                    and float(np.mean(med_s[ys:ye, c_idx])) <= 44.0
                ):
                    return True
            return False

        max_exp_y = max(12, int((y2 - y1) * 0.11))
        while y1 < ry1 and float(np.mean(is_band_or_paper_px[y1, rx1:rx2])) < 0.55:
            y1 += 1
        exp_u = 0
        while y1 > 0 and exp_u < max_exp_y and float(np.mean(is_band_or_paper_px[y1 - 1, rx1:rx2])) >= 0.52:
            y1 -= 1
            exp_u += 1

        while y2 > ry2 and float(np.mean(is_band_or_paper_px[y2 - 1, rx1:rx2])) < 0.58:
            y2 -= 1
        exp_d = 0
        while y2 < sh and exp_d < max_exp_y and float(np.mean(is_band_or_paper_px[y2, rx1:rx2])) >= 0.58:
            y2 += 1
            exp_d += 1

        # Left/right edges accept crisp cardstock (or smooth shadowed half-edge), NOT cloth/perforated plastic
        rya = max(0, y1 + int((y2 - y1) * 0.08))
        ryb = min(sh, y2 - int((y2 - y1) * 0.08))
        max_exp_x = max(10, int((x2 - x1) * 0.12))
        if ryb > rya + 10:
            while x1 < rx1 and not _is_card_col(x1, rya, ryb, 0.55):
                x1 += 1
            exp_l = 0
            while x1 > 0 and exp_l < max_exp_x and _is_card_col(x1 - 1, rya, ryb, 0.62):
                x1 -= 1
                exp_l += 1
            while x2 > rx2 and not _is_card_col(x2 - 1, rya, ryb, 0.55):
                x2 -= 1
            exp_r = 0
            while x2 < sw and exp_r < max_exp_x and _is_card_col(x2, rya, ryb, 0.62):
                x2 += 1
                exp_r += 1

        fx1 = int(round(x1 / sc))
        fy1 = int(round(y1 / sc))
        fx2 = int(round(x2 / sc))
        fy2 = int(round(y2 / sc))
        cw_px = fx2 - fx1
        ch_px = fy2 - fy1
        if cw_px < 180 or ch_px < 140:
            return None, None, False
        ratio = cw_px / float(max(ch_px, 1))
        if not (0.42 <= ratio <= 2.50):
            return None, None, False

        # Preserve a crisp, minimal ~1.5% outer lamination rim without pulling back into distant table/cloth
        pad_x = max(8, min(26, int(cw_px * 0.015)))
        pad_y = max(8, min(24, int(ch_px * 0.016)))
        fx1 = max(0, fx1 - pad_x)
        fy1 = max(0, fy1 - pad_y)
        fx2 = min(w, fx2 + pad_x)
        fy2 = min(h, fy2 + pad_y)
        # Skip only when the detected card + rim already fills >=97.5% on both axes (even 1 excess edge gets trimmed)
        if (fx2 - fx1) >= int(w * 0.975) and (fy2 - fy1) >= int(h * 0.975):
            return None, None, False
        cropped = bgr[fy1:fy2, fx1:fx2]
        ok, enc = cv2.imencode(".jpg", cropped, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if not ok:
            return None, None, False
        return enc.tobytes(), (fx1, fy1, fx2, fy2, w, h), is_tilted

    @classmethod
    def _crop_card_opencv_with_rect(
        cls,
        jpg_bytes: bytes,
    ) -> Tuple[Optional[bytes], Optional[Tuple[int, int, int, int, int, int]]]:
        """Detect & crop rectangular Aadhaar card + outer lamination rim against table/cloth/perforated backgrounds."""
        if not jpg_bytes:
            return None, None
        try:
            import cv2
            import numpy as np

            arr = np.frombuffer(jpg_bytes, dtype=np.uint8)
            bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if bgr is None:
                return None, None
            h, w = bgr.shape[:2]
            if w < 220 or h < 160:
                return None, None

            # Pass 1: Smooth neutral cardstock + textured-background rejection (tracks exact crop_rect)
            paper_jpg, paper_rect, is_tilted = cls._crop_card_paper_with_rect(bgr)
            if is_tilted:
                quad_jpg = cls._crop_card_canny_quad(bgr)
                if quad_jpg is not None:
                    return quad_jpg, None
            if paper_jpg is not None:
                return paper_jpg, paper_rect

            # Pass 2: Canny 4-corner quad for white/light desks where background brightness matches card paper
            quad_jpg = cls._crop_card_canny_quad(bgr)
            if quad_jpg is not None:
                return quad_jpg, None
        except Exception as e:
            logger.debug(f"OpenCV card detector failed: {e}")
        return None, None

    @classmethod
    def _crop_card_opencv_fallback(cls, jpg_bytes: bytes) -> Optional[bytes]:
        """Detect & crop rectangular Aadhaar card including outer lamination edge against table/bedsheet background."""
        cropped, _ = cls._crop_card_opencv_with_rect(jpg_bytes)
        return cropped

    @classmethod
    def enhance_aadhaar_for_print(cls, jpg_bytes: bytes) -> bytes:
        """Eliminate harsh lamp/flash glare & dark shadows for crisp matte-white A4 printing."""
        if not jpg_bytes:
            return jpg_bytes
        try:
            import cv2
            import numpy as np
            from PIL import Image, ImageEnhance

            arr = np.frombuffer(jpg_bytes, dtype=np.uint8)
            bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if bgr is None:
                return jpg_bytes
            h, w = bgr.shape[:2]

            lab = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
            l_ch, a_ch, b_ch = cv2.split(lab)
            l_f = l_ch.astype(np.float32)

            # 1. Estimate smooth local illumination field (morph-close erases dark ink/text/QR,
            # leaving bright lamp hotspots and dim corners intact so we can normalize them out).
            k_dim = max(21, min(51, (min(w, h) // 16) | 1))
            kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_dim, k_dim))
            closed = cv2.morphologyEx(l_ch, cv2.MORPH_CLOSE, kernel)
            sigma = float(max(16, min(48, min(w, h) // 18)))
            bg = cv2.GaussianBlur(closed, (0, 0), sigmaX=sigma, sigmaY=sigma).astype(np.float32)

            # Divide out uneven lighting -> flat matte-white background (~224, never >232 glare)
            matte_target = 224.0
            l_flat = np.clip((l_f / np.maximum(bg, 36.0)) * matte_target, 0.0, 232.0)

            # 2. Compress specular flash/bulb glare spots on original luminance too (preserve portrait tones)
            l_tamed = np.where(l_f > 212.0, 212.0 + (l_f - 212.0) * 0.25, l_f)
            l_tamed = np.clip(l_tamed, 0.0, 232.0)

            # Use more illumination-flattening inside glare/shadow mismatch regions
            glare_or_shadow = np.clip(np.abs(bg - 210.0) / 55.0, 0.0, 1.0)
            flat_weight = 0.72 + 0.18 * glare_or_shadow
            l_blend = np.clip(l_flat * flat_weight + l_tamed * (1.0 - flat_weight), 0.0, 232.0).astype(np.uint8)

            # 3. Mild local contrast on washed-out printed areas & crisp dark text (without boosting highlights)
            clahe = cv2.createCLAHE(clipLimit=1.35, tileGridSize=(8, 8))
            l_clahe = clahe.apply(l_blend)
            l_final_f = (0.78 * l_blend.astype(np.float32) + 0.22 * l_clahe.astype(np.float32))
            # Soft highlight rolloff ceiling at 228 & slightly richer text blacks
            l_final_f = np.where(l_final_f > 218.0, 218.0 + (l_final_f - 218.0) * 0.30, l_final_f)
            l_final_f = np.power(np.clip(l_final_f / 230.0, 0.0, 1.0), 1.05) * 228.0
            l_final = np.clip(l_final_f, 0.0, 228.0).astype(np.uint8)

            merged = cv2.merge((l_final, a_ch, b_ch))
            bgr_out = cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)
            rgb_out = cv2.cvtColor(bgr_out, cv2.COLOR_BGR2RGB)

            pil_img = Image.fromarray(rgb_out)
            pil_img = ImageEnhance.Sharpness(pil_img).enhance(1.14)

            buf = io.BytesIO()
            pil_img.save(buf, format="JPEG", quality=88, optimize=True)
            return buf.getvalue()
        except Exception as e:
            logger.debug(f"Aadhaar print enhance failed: {e}")
            return jpg_bytes

    @classmethod
    def get_upright_cropped_card_raw(
        cls,
        jpg_bytes: bytes,
        card_box_2d: Any = None,
        rotation_cw: int = 0,
    ) -> Tuple[bytes, bool, Optional[Tuple[int, int, int, int, int, int]]]:
        """
        Crop excess background outside the card lamination edge and rotate upright, keeping natural
        colors (before glare-removal) so applicant portrait extraction & print enhancement both stay exact.
        """
        out_jpg = jpg_bytes
        was_cropped = False
        crop_rect: Optional[Tuple[int, int, int, int, int, int]] = None

        # Structural OpenCV paper+lamination detector runs FIRST on the full unclipped photo so coarse
        # AI bounding boxes (e.g., 50-step estimates) can never prematurely slice off card headers/text.
        cropped_cv, cv_rect = cls._crop_card_opencv_with_rect(out_jpg)
        if cropped_cv is not None:
            out_jpg = cropped_cv
            was_cropped = True
            crop_rect = cv_rect
        else:
            # Fallback to AI card_box_2d only when background matches white card paper or is uniform
            cropped_ai, ai_rect = cls._crop_card_box_2d_with_rect(out_jpg, card_box_2d)
            if cropped_ai is not None:
                out_jpg = cropped_ai
                was_cropped = True
                crop_rect = ai_rect
                if cls._outer_corners_have_excess_background(out_jpg):
                    tight_cv, tight_rect = cls._crop_card_opencv_with_rect(out_jpg)
                    if tight_cv is not None:
                        out_jpg = tight_cv
                        if ai_rect is not None and tight_rect is not None:
                            al, at, _, _, ow, oh = ai_rect
                            tl, tt, tr, tb, _, _ = tight_rect
                            crop_rect = (al + tl, at + tt, al + tr, at + tb, ow, oh)
                        else:
                            crop_rect = None

        deg = cls._normalize_rotation_deg(rotation_cw)
        if deg:
            out_jpg = cls.rotate_jpeg_cw(out_jpg, deg)

        return out_jpg, was_cropped, crop_rect

    @classmethod
    def crop_rotate_and_enhance_card(
        cls,
        jpg_bytes: bytes,
        card_box_2d: Any = None,
        rotation_cw: int = 0,
        auto_enhance: bool = True,
    ) -> Tuple[bytes, bool]:
        """Remove excess background outside lamination, rotate upright, and remove glare for A4 printing."""
        out_jpg, was_cropped, _ = cls.get_upright_cropped_card_raw(
            jpg_bytes,
            card_box_2d=card_box_2d,
            rotation_cw=rotation_cw,
        )
        if auto_enhance:
            out_jpg = cls.enhance_aadhaar_for_print(out_jpg)
        return out_jpg, was_cropped

    @classmethod
    def save_temp_images(cls, front_jpg: bytes, back_jpg: bytes, photo_jpg: Optional[bytes] = None) -> str:
        cls._cleanup_old_tmp()
        token = f"tmp_{uuid.uuid4().hex[:14]}"
        tdir = FORM6_TMP_DIR / token
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "front.jpg").write_bytes(front_jpg)
        (tdir / "back.jpg").write_bytes(back_jpg)
        if photo_jpg:
            (tdir / "photo.jpg").write_bytes(photo_jpg)
        return token

    @classmethod
    def get_temp_image_path(cls, temp_token: str, side: str) -> Optional[Path]:
        if not re.match(r"^tmp_[a-f0-9]{10,20}$", temp_token or "") or side not in ("front", "back", "photo"):
            return None
        p = FORM6_TMP_DIR / temp_token / f"{side}.jpg"
        return p if p.exists() else None

    # ------------------------------------------------------------------
    # 2. GOOGLE OCR (GEMINI MULTIMODAL + CLOUD VISION FALLBACK)
    # ------------------------------------------------------------------
    @classmethod
    def get_google_ocr_key(cls) -> str:
        """Returns configured Google Gemini / Google API key without exposing it."""
        key = FontStudioService.get_gemini_api_key()
        if not key:
            key = (os.environ.get("GOOGLE_OCR_API_KEY") or "").strip()
        return key

    @classmethod
    def _parse_json_block(cls, text_val: str) -> Optional[Dict[str, Any]]:
        s = (text_val or "").strip()
        if s.startswith("```json"):
            s = s[7:]
        elif s.startswith("```"):
            s = s[3:]
        if s.endswith("```"):
            s = s[:-3]
        s = s.strip()
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            # Try finding outermost braces
            start = s.find("{")
            end = s.rfind("}")
            if start != -1 and end > start:
                try:
                    parsed = json.loads(s[start : end + 1])
                    if isinstance(parsed, dict):
                        return parsed
                except Exception:
                    pass
        return None

    @classmethod
    def _scan_with_google_gemini(cls, front_jpg: bytes, back_jpg: bytes, api_key: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """Calls Google Gemini Vision API with both Front & Back Aadhaar images."""
        if not api_key:
            return None, "missing_api_key"

        prompt = (
            "You are an expert Indian Aadhaar Card OCR & Hindi Form-6 data extractor.\n"
            "You are given TWO images of the same person's Aadhaar card:\n"
            "Image 1: Front side of Aadhaar card.\n"
            "Image 2: Back side of Aadhaar card.\n\n"
            "Carefully read ALL Hindi (Devanagari) and English text from both sides and return a single strict JSON object "
            "with these exact keys (use empty string \"\" if a field is unreadable or absent):\n"
            "{\n"
            '  "applicant_name_hi": "आवेदक का पूरा नाम देवनागरी हिंदी में (यदि केवल अंग्रेजी छपा है तो सही हिंदी लिप्यंतरण करें)",\n'
            '  "applicant_name_en": "Applicant Full Name in English",\n'
            '  "gender": "पुरुष or महिला or तृतीय लिंग",\n'
            '  "dob": "DD/MM/YYYY or YYYY if only birth year printed",\n'
            '  "age": 0,\n'
            '  "aadhaar_number": "12 digit number as XXXX XXXX XXXX",\n'
            '  "relation_type": "पिता or पति or माता or पत्नी or अन्य (detect from S/O, W/O, D/O, C/O, पुत्र, पत्नी, पुत्री on back side)",\n'
            '  "relative_name_hi": "पिता/पति/माता का नाम हिंदी में",\n'
            '  "relative_name_en": "Relative Name in English",\n'
            '  "house_no": "मकान संख्या / House No / Flat / Door No if present",\n'
            '  "street_locality": "गली / मोहल्ला / सेक्टर / मार्ग हिंदी में",\n'
            '  "village_town": "गाँव / शहर / नगर हिंदी में",\n'
            '  "post_office": "डाकघर / Post Office हिंदी में",\n'
            '  "tehsil": "तहसील / Sub-district / Taluka हिंदी में",\n'
            '  "district": "जिला / District हिंदी में",\n'
            '  "state": "राज्य हिंदी में (e.g. उत्तर प्रदेश)",\n'
            '  "pincode": "6 digit PIN code",\n'
            '  "mobile": "10 digit mobile number if printed, else empty",\n'
            '  "raw_address_hi": "पूरा पता हिंदी में एक साथ",\n'
            '  "front_rotation_cw": 0,\n'
            '  "back_rotation_cw": 0,\n'
            '  "photo_box_2d": [0, 0, 0, 0],\n'
            '  "front_card_box_2d": [0, 0, 0, 0],\n'
            '  "back_card_box_2d": [0, 0, 0, 0]\n'
            "}\n"
            "Rules:\n"
            "- Prefer exact Devanagari Hindi text printed on the Aadhaar card whenever visible; transliterate cleanly to natural Devanagari Hindi if only English is printed.\n"
            "- Remove prefixes like 'S/O', 'W/O', 'D/O', 'C/O', 'पुत्र:', 'पत्नी:', 'पुत्री:', 'आत्मज:' from relative_name_hi and relative_name_en, and encode the relation properly in relation_type.\n"
            "- Compute numeric integer age accurately from DOB relative to current year 2026 if DOB is visible.\n"
            "- On older Aadhaar cards for urban towns such as बबराला (Babrala), if an old revenue village name like 'कैल' (Kail) is also printed alongside 'बबराला', treat 'बबराला' as the Town/Nagar and set village_town strictly to 'बबराला' (NOT 'कैल').\n"
            "- If Tehsil is missing on the card, infer the accurate official Tehsil (तहसील) in Devanagari Hindi from the Village/Town, Post Office, District, and PIN code.\n"
            "- For front_rotation_cw and back_rotation_cw: return 0, 90, 180, or 270 indicating the clockwise rotation in degrees needed to make Image 1 / Image 2 completely upright and horizontally readable (0 if already upright).\n"
            "- For photo_box_2d: return [ymin, xmin, ymax, xmax] in normalized 0..1000 coordinates tightly bounding the FULL rectangular passport/portrait photograph on Image 1 (in Image 1's current orientation) — MUST include the complete head, top of hair, ears, neck and upper shoulders inside the photo box while STRICTLY excluding the Ashoka Emblem / 'सत्यमेव जयते' above it, adjacent printed text, or blank white card margins ([] if not visible).\n"
            "- For front_card_box_2d and back_card_box_2d: return [ymin, xmin, ymax, xmax] in normalized 0..1000 coordinates bounding the ENTIRE physical Aadhaar card PLUS only a thin (~1-2%) clear lamination border rim right around the white card edge in Image 1 and Image 2 respectively (in each image's current orientation), strictly excluding surrounding table, bedsheet, perforated cloth/mat (even visible through outer plastic lamination), floor, hands, or fingers ([] ONLY if the card fills >=97% of the frame).\n"
            "- Return ONLY valid JSON."
        )

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": base64.b64encode(front_jpg).decode("ascii"),
                            }
                        },
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": base64.b64encode(back_jpg).decode("ascii"),
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }

        models = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-1.5-flash"]
        last_err = ""
        for model_name in models:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=28) as resp:
                    resp_data = json.loads(resp.read().decode("utf-8"))
                candidates = resp_data.get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts and "text" in parts[0]:
                        parsed = cls._parse_json_block(parts[0]["text"])
                        if parsed:
                            return parsed, f"google_gemini:{model_name}"
            except urllib.error.HTTPError as herr:
                try:
                    err_body = herr.read().decode("utf-8", errors="ignore")[:300]
                except Exception:
                    err_body = str(herr)
                last_err = f"{model_name} HTTP {herr.code}: {err_body}"
                logger.warning(f"Gemini Aadhaar OCR notice: {last_err}")
                continue
            except Exception as err:
                last_err = f"{model_name}: {err}"
                logger.warning(f"Gemini Aadhaar OCR error: {last_err}")
                continue
        return None, last_err

    @classmethod
    def _parse_aadhaar_plain_text(cls, front_text: str, back_text: str) -> Dict[str, Any]:
        """Heuristic Aadhaar parser used if Google Cloud Vision raw text or Tesseract fallback is invoked."""
        combined = f"{front_text}\n{back_text}"
        out: Dict[str, Any] = {
            "applicant_name_hi": "",
            "applicant_name_en": "",
            "gender": "",
            "dob": "",
            "age": None,
            "aadhaar_number": "",
            "relation_type": "पिता",
            "relative_name_hi": "",
            "relative_name_en": "",
            "house_no": "",
            "street_locality": "",
            "village_town": "",
            "post_office": "",
            "tehsil": "",
            "district": "",
            "state": "",
            "pincode": "",
            "mobile": "",
            "raw_address_hi": _clean_str(back_text),
        }

        m_aad = re.search(r"\b(\d{4}[\s\-]?\d{4}[\s\-]?\d{4})\b", combined)
        if m_aad:
            out["aadhaar_number"] = _format_aadhaar(m_aad.group(1))

        m_pin = re.search(r"\b([1-9]\d{5})\b", back_text or combined)
        if m_pin:
            out["pincode"] = m_pin.group(1)

        m_mob = re.search(r"\b([6-9]\d{9})\b", combined)
        if m_mob:
            out["mobile"] = m_mob.group(1)

        m_dob = re.search(r"(?:DOB|जन्म\s*तिथि|Year\s*of\s*Birth|जन्म\s*वर्ष)\s*[:\-]?\s*(\d{2}/\d{2}/\d{4}|\d{4})", front_text, re.I)
        if not m_dob:
            m_dob = re.search(r"\b(\d{2}/\d{2}/(?:19|20)\d{2})\b", front_text)
        if m_dob:
            out["dob"] = m_dob.group(1)
            out["age"] = _compute_age_from_dob(out["dob"])

        if re.search(r"महिला|female", front_text, re.I):
            out["gender"] = "महिला"
        elif re.search(r"पुरुष|male", front_text, re.I):
            out["gender"] = "पुरुष"

        # Relation pattern on back side (W/O, S/O, D/O, C/O)
        m_rel = re.search(r"\b(W/O|S/O|D/O|C/O|Wife of|Son of|Daughter of)\s*[:\-]?\s*([^\n,]+)", back_text, re.I)
        if m_rel:
            tag = m_rel.group(1).upper()
            out["relation_type"] = "पति" if "W/" in tag or "WIFE" in tag else "पिता"
            out["relative_name_en"] = _clean_str(m_rel.group(2))

        m_rel_hi = re.search(r"(?:पत्नी|पुत्र|पुत्री|पिता|पति)\s*[:\-]?\s*([\u0900-\u097F\s]{2,45})", back_text)
        if m_rel_hi:
            out["relative_name_hi"] = _clean_str(m_rel_hi.group(1))

        # First Devanagari / English non-header lines on Front as candidate name
        skip_words = ("भारत सरकार", "government", "unique", "aadhaar", "आधार", "आम आदमी", "dob", "male", "female", "महिला", "पुरुष")
        for line in (front_text or "").splitlines():
            ln = _clean_str(line)
            if len(ln) < 3 or any(sw in ln.lower() for sw in skip_words):
                continue
            if not out["applicant_name_hi"] and re.search(r"[\u0900-\u097F]{2,}", ln):
                out["applicant_name_hi"] = re.sub(r"[^\u0900-\u097F\s]", "", ln).strip()
            elif not out["applicant_name_en"] and re.search(r"^[A-Za-z][A-Za-z\s\.]{2,}$", ln):
                out["applicant_name_en"] = ln
        if not out["applicant_name_hi"] and out["applicant_name_en"]:
            out["applicant_name_hi"] = out["applicant_name_en"]
        if not out["relative_name_hi"] and out["relative_name_en"]:
            out["relative_name_hi"] = out["relative_name_en"]
        return out

    @classmethod
    def _scan_with_google_cloud_vision(cls, front_jpg: bytes, back_jpg: bytes, vision_key: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """Optional secondary Google Cloud Vision REST OCR if GOOGLE_CLOUD_VISION_API_KEY is present."""
        if not vision_key:
            return None, "no_cloud_vision_key"
        try:
            url = f"https://vision.googleapis.com/v1/images:annotate?key={vision_key}"
            body = {
                "requests": [
                    {
                        "image": {"content": base64.b64encode(front_jpg).decode("ascii")},
                        "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
                        "imageContext": {"languageHints": ["hi", "en"]},
                    },
                    {
                        "image": {"content": base64.b64encode(back_jpg).decode("ascii")},
                        "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
                        "imageContext": {"languageHints": ["hi", "en"]},
                    },
                ]
            }
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            responses = data.get("responses") or []
            front_txt = responses[0].get("fullTextAnnotation", {}).get("text", "") if len(responses) > 0 else ""
            back_txt = responses[1].get("fullTextAnnotation", {}).get("text", "") if len(responses) > 1 else ""
            if front_txt or back_txt:
                return cls._parse_aadhaar_plain_text(front_txt, back_txt), "google_cloud_vision"
        except Exception as err:
            logger.warning(f"Google Cloud Vision OCR error: {err}")
        return None, "cloud_vision_failed"

    @classmethod
    def _scan_with_tesseract_fallback(cls, front_jpg: bytes, back_jpg: bytes) -> Tuple[Dict[str, Any], str]:
        """Emergency offline fallback when Google OCR is unreachable (includes OSD auto-rotation)."""
        try:
            import pytesseract
            for cand in TESSERACT_CANDIDATE_PATHS:
                if cand == "tesseract" or os.path.exists(cand):
                    pytesseract.pytesseract.tesseract_cmd = cand
                    break
            f_rot = cls._detect_osd_rotation_cw(front_jpg)
            b_rot = cls._detect_osd_rotation_cw(back_jpg)
            f_bytes = cls.rotate_jpeg_cw(front_jpg, f_rot) if f_rot else front_jpg
            b_bytes = cls.rotate_jpeg_cw(back_jpg, b_rot) if b_rot else back_jpg
            f_img = Image.open(io.BytesIO(f_bytes))
            b_img = Image.open(io.BytesIO(b_bytes))
            f_txt = pytesseract.image_to_string(f_img, lang="hin+eng")
            b_txt = pytesseract.image_to_string(b_img, lang="hin+eng")
            parsed = cls._parse_aadhaar_plain_text(f_txt, b_txt)
            parsed["front_rotation_cw"] = f_rot
            parsed["back_rotation_cw"] = b_rot
            return parsed, "tesseract_fallback"
        except Exception as err:
            logger.warning(f"Tesseract fallback notice: {err}")
            return cls._parse_aadhaar_plain_text("", ""), "manual_empty"

    @classmethod
    def scan_aadhaar_with_google_ocr(cls, front_jpg: bytes, back_jpg: bytes) -> Tuple[Dict[str, Any], str, str]:
        """
        Runs Google OCR on compressed Aadhaar Front & Back JPEGs.
        Returns (ocr_dict, engine_used, note_message).
        """
        gemini_key = cls.get_google_ocr_key()
        vision_key = (os.environ.get("GOOGLE_CLOUD_VISION_API_KEY") or "").strip()

        raw_ocr: Optional[Dict[str, Any]] = None
        engine = ""
        err_note = ""

        if gemini_key:
            raw_ocr, engine_or_err = cls._scan_with_google_gemini(front_jpg, back_jpg, gemini_key)
            if raw_ocr:
                engine = engine_or_err
            else:
                err_note = engine_or_err

        if raw_ocr is None and vision_key:
            raw_ocr, v_eng = cls._scan_with_google_cloud_vision(front_jpg, back_jpg, vision_key)
            if raw_ocr:
                engine = v_eng

        if raw_ocr is None:
            raw_ocr, engine = cls._scan_with_tesseract_fallback(front_jpg, back_jpg)
            if not gemini_key and not vision_key:
                note = "आधार कार्ड ऑफ़लाइन बैकअप मोड में स्कैन किया गया — कृपया विवरण जांच लें।"
            else:
                note = "ऑफ़लाइन बैकअप स्कैन उपयोग किया गया — कृपया विवरण जांच लें।"
        else:
            note = "आधार कार्ड सफलतापूर्वक स्कैन किया गया।"

        # Normalize extracted fields safely
        dob_val = _clean_str(raw_ocr.get("dob"))
        age_val = raw_ocr.get("age")
        try:
            age_int = int(age_val) if age_val not in (None, "", 0, "0") else None
        except Exception:
            age_int = None
        if age_int is None or age_int <= 0 or age_int > 120:
            age_int = _compute_age_from_dob(dob_val)

        clean_village_town, clean_street_locality = _normalize_town_village_fields(
            raw_ocr.get("village_town"),
            raw_ocr.get("street_locality"),
            post_office=raw_ocr.get("post_office"),
            raw_address_hi=raw_ocr.get("raw_address_hi"),
        )

        clean_ocr = {
            "applicant_name_hi": _clean_str(raw_ocr.get("applicant_name_hi")) or _clean_str(raw_ocr.get("applicant_name_en")),
            "applicant_name_en": _clean_str(raw_ocr.get("applicant_name_en")),
            "gender": _normalize_gender_hi(raw_ocr.get("gender")),
            "dob": dob_val,
            "age": age_int,
            "aadhaar_number": _format_aadhaar(raw_ocr.get("aadhaar_number")),
            "relation_type": _normalize_relation_type_hi(raw_ocr.get("relation_type")),
            "relative_name_hi": _clean_str(raw_ocr.get("relative_name_hi")) or _clean_str(raw_ocr.get("relative_name_en")),
            "relative_name_en": _clean_str(raw_ocr.get("relative_name_en")),
            "house_no": _clean_str(raw_ocr.get("house_no")),
            "street_locality": clean_street_locality,
            "village_town": clean_village_town,
            "post_office": _clean_str(raw_ocr.get("post_office")),
            "tehsil": _clean_str(raw_ocr.get("tehsil")),
            "district": _clean_str(raw_ocr.get("district")),
            "state": _clean_str(raw_ocr.get("state")) or "उत्तर प्रदेश",
            "pincode": _digits_only(raw_ocr.get("pincode"))[:6],
            "mobile": _digits_only(raw_ocr.get("mobile"))[-10:] if _digits_only(raw_ocr.get("mobile")) else "",
            "raw_address_hi": _clean_str(raw_ocr.get("raw_address_hi")),
            "front_rotation_cw": cls._normalize_rotation_deg(raw_ocr.get("front_rotation_cw", 0)),
            "back_rotation_cw": cls._normalize_rotation_deg(raw_ocr.get("back_rotation_cw", 0)),
            "photo_box_2d": raw_ocr.get("photo_box_2d") if isinstance(raw_ocr.get("photo_box_2d"), (list, tuple)) else [],
            "front_card_box_2d": raw_ocr.get("front_card_box_2d") if isinstance(raw_ocr.get("front_card_box_2d"), (list, tuple)) else [],
            "back_card_box_2d": raw_ocr.get("back_card_box_2d") if isinstance(raw_ocr.get("back_card_box_2d"), (list, tuple)) else [],
        }
        return clean_ocr, engine, note

    @classmethod
    def resolve_tehsil_via_google(
        cls,
        assembly: str = "",
        village_town: str = "",
        post_office: str = "",
        district: str = "",
        state: str = "उत्तर प्रदेश",
        pincode: str = "",
        current_tehsil: str = "",
    ) -> str:
        """
        Resolves the official Tehsil (तहसील) for the given Assembly + Village/Town + District
        using Gemini with Google Search grounding (cached per locality), falling back cleanly offline.
        """
        asm = _clean_str(assembly)
        vt = _clean_str(village_town)
        po = _clean_str(post_office)
        dist = _clean_str(district)
        st = _clean_str(state) or "उत्तर प्रदेश"
        pin = _clean_str(pincode)
        cur = _clean_str(current_tehsil)

        if not (asm or vt or po or pin or dist):
            return cur

        cache_key = "|".join([asm.lower(), vt.lower(), po.lower(), dist.lower(), pin])
        if cache_key in cls._TEHSIL_CACHE:
            return cls._TEHSIL_CACHE[cache_key] or cur

        resolved = ""
        api_key = cls.get_google_ocr_key()
        if api_key and (asm or vt or pin):
            query_prompt = (
                "Search Google to verify the official Tehsil (तहसील / Sub-district) in India for this Voter / Aadhaar address:\n"
                f"- Vidhan Sabha (Assembly Constituency): {asm or 'N/A'}\n"
                f"- Town / Village: {vt or 'N/A'}\n"
                f"- Post Office: {po or 'N/A'}\n"
                f"- District: {dist or 'N/A'}\n"
                f"- State: {st}\n"
                f"- PIN Code: {pin or 'N/A'}\n"
                'Return ONLY strict JSON with the Tehsil name in Devanagari Hindi (without writing the word तहसील): '
                '{"tehsil_hi": "..."}'
            )
            payload = {
                "contents": [{"parts": [{"text": query_prompt}]}],
                "tools": [{"google_search": {}}],
                "generationConfig": {"temperature": 0.0},
            }
            for model_name in ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-1.5-flash"):
                try:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=8) as resp:
                        resp_data = json.loads(resp.read().decode("utf-8"))
                    candidates = resp_data.get("candidates") or []
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        txt_joined = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
                        parsed = cls._parse_json_block(txt_joined)
                        cand_t = _clean_str(parsed.get("tehsil_hi") if parsed else "")
                        cand_t = re.sub(r"^(?:तहसील|Tehsil|Sub-?District)\s*[:\-]?\s*", "", cand_t, flags=re.IGNORECASE).strip()
                        if cand_t and len(cand_t) <= 45:
                            resolved = cand_t
                            break
                except Exception as exc:
                    logger.debug(f"Google Search tehsil lookup notice ({model_name}): {exc}")
                    continue

        if not resolved:
            # Deterministic offline fallback for known assembly / town mappings & OCR extracted tehsil
            hint = " ".join([asm, vt, po]).lower()
            if any(k in hint for k in ("गुन्नौर", "gunnaur", "बबराला", "babrala", "गवां", "gawan", "रजपुरा", "rajpura", "जुनावई", "junawai")):
                resolved = "गुन्नौर"
            elif any(k in hint for k in ("चन्दौसी", "chandausi", "बहजोई", "bahjoi")):
                resolved = "चन्दौसी"
            elif any(k in hint for k in ("सम्भल", "संभल", "sambhal", "असमौली", "asmoli")):
                resolved = "सम्भल"
            elif cur and cur.lower() not in ("कैल", "kail"):
                resolved = cur

        if resolved:
            cls._TEHSIL_CACHE[cache_key] = resolved
            return resolved
        return cur

    # ------------------------------------------------------------------
    # 3. AUTO-FILL MERGE (AADHAAR OCR + FAMILY ANCHOR INFO)
    # ------------------------------------------------------------------
    @classmethod
    def build_form6_draft(
        cls,
        ocr_data: Dict[str, Any],
        anchor_voter: Optional[Dict[str, Any]] = None,
        family_members: Optional[List[Dict[str, Any]]] = None,
        relation_to_anchor: str = "",
    ) -> Dict[str, Any]:
        """
        Merges Google OCR Aadhaar fields with the selected family anchor voter's
        Assembly, Part No, Polling Station, House No, and Relative Serial No.
        """
        anchor = anchor_voter or {}
        members = family_members or []

        anchor_name = _clean_str(anchor.get("name"))
        anchor_part = _clean_str(anchor.get("part_no"))
        anchor_serial = anchor.get("serial_no")
        anchor_house = _clean_str(anchor.get("house_no"))
        anchor_assembly = _clean_str(anchor.get("assembly"))
        anchor_station = _clean_str(anchor.get("polling_station"))
        anchor_epic = _clean_str(anchor.get("epic_no"))
        anchor_id = anchor.get("id")

        rel_name_hi = _clean_str(ocr_data.get("relative_name_hi"))
        rel_type = _normalize_relation_type_hi(ocr_data.get("relation_type"))

        # Smart family cross-check: find if the Aadhaar relative name matches a member in the family
        matched_rel_member: Optional[Dict[str, Any]] = None
        if rel_name_hi and members:
            rel_low = rel_name_hi.lower()
            for m in members:
                m_name = _clean_str(m.get("name")).lower()
                if m_name and (m_name == rel_low or rel_low in m_name or m_name in rel_low):
                    matched_rel_member = m
                    break

        if not rel_name_hi and anchor_name:
            # Infer relative name from family relation hint if Aadhaar back didn't have clear S/O/W/O
            if relation_to_anchor in ("पुत्र", "पुत्री", "पत्नी", "पति"):
                rel_name_hi = anchor_name
                if relation_to_anchor == "पत्नी":
                    rel_type = "पति"
                elif relation_to_anchor == "पति":
                    rel_type = "पत्नी"
                else:
                    rel_type = "पिता"
            elif _clean_str(anchor.get("relation_name")):
                rel_name_hi = _clean_str(anchor.get("relation_name"))

        # If house number missing on Aadhaar, fall back cleanly to family's house number
        house_no = _clean_str(ocr_data.get("house_no")) or anchor_house

        # Derive locality/village from polling_station if OCR left village_town empty, and normalize Babrala/Kail quirks
        village_town = _clean_str(ocr_data.get("village_town"))
        street_locality = _clean_str(ocr_data.get("street_locality"))
        post_office = _clean_str(ocr_data.get("post_office"))
        district = _clean_str(ocr_data.get("district"))
        state = _clean_str(ocr_data.get("state")) or "उत्तर प्रदेश"
        pincode = _clean_str(ocr_data.get("pincode"))
        if not village_town and anchor_station:
            village_town = anchor_station
        village_town, street_locality = _normalize_town_village_fields(
            village_town,
            street_locality,
            post_office=post_office,
            raw_address_hi=ocr_data.get("raw_address_hi", ""),
            polling_station=anchor_station,
        )

        tehsil = cls.resolve_tehsil_via_google(
            assembly=anchor_assembly,
            village_town=village_town,
            post_office=post_office,
            district=district,
            state=state,
            pincode=pincode,
            current_tehsil=_clean_str(ocr_data.get("tehsil")),
        )

        today_str = datetime.now().strftime("%d/%m/%Y")
        decl_place = district or village_town or anchor_assembly

        return {
            "assembly": anchor_assembly,
            "part_no": anchor_part,
            "polling_station": anchor_station,
            "applicant_name_hi": _clean_str(ocr_data.get("applicant_name_hi")),
            "applicant_name_en": _clean_str(ocr_data.get("applicant_name_en")),
            "relation_type": rel_type,
            "relative_name_hi": rel_name_hi,
            "relative_name_en": _clean_str(ocr_data.get("relative_name_en")),
            "gender": _clean_str(ocr_data.get("gender")) or "पुरुष",
            "dob": _clean_str(ocr_data.get("dob")),
            "age": ocr_data.get("age"),
            "aadhaar_number": _clean_str(ocr_data.get("aadhaar_number")),
            "mobile": _clean_str(ocr_data.get("mobile")),
            "email": "",
            "house_no": house_no,
            "street_locality": street_locality,
            "village_town": village_town,
            "post_office": post_office,
            "tehsil": tehsil,
            "district": district,
            "state": state,
            "pincode": pincode,
            "disability": "कोई नहीं",
            "birth_place": village_town or district,
            "residence_since": "जन्म से",
            "declaration_place": decl_place,
            "declaration_date": today_str,
            # Family Anchor / Relative Reference (Printed at bottom of Form 6 in handwriting)
            "anchor_voter_id": int(anchor_id) if anchor_id else None,
            "anchor_name": anchor_name,
            "anchor_serial_no": int(anchor_serial) if anchor_serial not in (None, "") else None,
            "anchor_part_no": anchor_part,
            "anchor_house_no": anchor_house,
            "anchor_epic_no": anchor_epic,
            "anchor_relation_label": _clean_str(relation_to_anchor) or "परिवार सदस्य",
            "family_rel_serial_no": (
                int(matched_rel_member.get("serial_no"))
                if matched_rel_member and matched_rel_member.get("serial_no") not in (None, "")
                else (int(anchor_serial) if anchor_serial not in (None, "") else None)
            ),
            "family_rel_part_no": (
                _clean_str(matched_rel_member.get("part_no"))
                if matched_rel_member and matched_rel_member.get("part_no")
                else anchor_part
            ),
        }

    # ------------------------------------------------------------------
    # 4. DATABASE CRUD + PERSISTENT STORAGE
    # ------------------------------------------------------------------
    @classmethod
    def _row_to_dict(cls, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["front_image_url"] = f"/api/form6/applications/{d['id']}/image/front" if d.get("front_image_rel") else ""
        d["back_image_url"] = f"/api/form6/applications/{d['id']}/image/back" if d.get("back_image_rel") else ""
        d["photo_image_url"] = f"/api/form6/applications/{d['id']}/image/photo" if d.get("photo_image_rel") else ""
        return d

    @classmethod
    def create_application(
        cls,
        data: Dict[str, Any],
        front_jpg: bytes,
        back_jpg: bytes,
        submitted_by: str,
        submitted_role: str = "user",
        ocr_engine: str = "",
        ocr_raw_json: str = "",
        photo_jpg: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        # Strictly verify/re-compress combined size (front + back + photo) <= 2 MB before writing permanently
        photo_sz = len(photo_jpg) if photo_jpg else 0
        if len(front_jpg) + len(back_jpg) + photo_sz > MAX_COMBINED_BYTES:
            front_jpg, back_jpg = cls.compress_aadhaar_pair(front_jpg, back_jpg)
            if len(front_jpg) + len(back_jpg) + photo_sz > MAX_COMBINED_BYTES and photo_jpg:
                # Re-compress front+back slightly tighter to leave room for the tiny portrait
                front_jpg = cls._encode_single_jpeg(Image.open(io.BytesIO(front_jpg)).convert("RGB"), 900, 55)
                back_jpg = cls._encode_single_jpeg(Image.open(io.BytesIO(back_jpg)).convert("RGB"), 900, 55)

        front_sz = len(front_jpg)
        back_sz = len(back_jpg)
        total_sz = front_sz + back_sz + photo_sz
        if total_sz > MAX_COMBINED_BYTES:
            raise ValueError("आधार कार्ड के दोनों फोटो 2 MB से अधिक नहीं हो सकते।")

        now_iso = datetime.now().isoformat(timespec="seconds")
        app_ref = f"F6-{datetime.now().strftime('%y%m%d')}-{uuid.uuid4().hex[:6].upper()}"

        def _opt_int(v: Any) -> Optional[int]:
            try:
                return int(v) if v not in (None, "", "null") else None
            except Exception:
                return None

        with cls._get_conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO form6_applications (
                    app_ref, db_id, assembly, part_no, polling_station,
                    applicant_name_hi, applicant_name_en, relation_type, relative_name_hi, relative_name_en,
                    gender, dob, age, aadhaar_number, mobile, email,
                    house_no, street_locality, village_town, post_office, tehsil, district, state, pincode,
                    disability, birth_place, residence_since, declaration_place, declaration_date,
                    anchor_voter_id, anchor_name, anchor_serial_no, anchor_part_no, anchor_house_no,
                    anchor_epic_no, anchor_relation_label, family_rel_serial_no, family_rel_part_no,
                    front_image_rel, back_image_rel, photo_image_rel, front_image_size, back_image_size, photo_image_size, total_image_size,
                    ocr_engine, ocr_raw_json, notes, status, submitted_by, submitted_role,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    '', '', '', ?, ?, ?, ?,
                    ?, ?, ?, 'pending', ?, ?,
                    ?, ?
                );
                """,
                (
                    app_ref,
                    _clean_str(data.get("db_id")),
                    _clean_str(data.get("assembly")),
                    _clean_str(data.get("part_no")),
                    _clean_str(data.get("polling_station")),
                    _clean_str(data.get("applicant_name_hi")) or "अनाम आवेदक",
                    _clean_str(data.get("applicant_name_en")),
                    _normalize_relation_type_hi(data.get("relation_type")),
                    _clean_str(data.get("relative_name_hi")),
                    _clean_str(data.get("relative_name_en")),
                    _normalize_gender_hi(data.get("gender")) or "पुरुष",
                    _clean_str(data.get("dob")),
                    _opt_int(data.get("age")),
                    _format_aadhaar(data.get("aadhaar_number")),
                    _digits_only(data.get("mobile"))[-10:] if _digits_only(data.get("mobile")) else "",
                    _clean_str(data.get("email")),
                    _clean_str(data.get("house_no")),
                    _clean_str(data.get("street_locality")),
                    _clean_str(data.get("village_town")),
                    _clean_str(data.get("post_office")),
                    _clean_str(data.get("tehsil")),
                    _clean_str(data.get("district")),
                    _clean_str(data.get("state")) or "उत्तर प्रदेश",
                    _digits_only(data.get("pincode"))[:6],
                    _clean_str(data.get("disability")) or "कोई नहीं",
                    _clean_str(data.get("birth_place")) or _clean_str(data.get("village_town")),
                    _clean_str(data.get("residence_since")) or "जन्म से",
                    _clean_str(data.get("declaration_place")),
                    _clean_str(data.get("declaration_date")) or datetime.now().strftime("%d/%m/%Y"),
                    _opt_int(data.get("anchor_voter_id")),
                    _clean_str(data.get("anchor_name")),
                    _opt_int(data.get("anchor_serial_no")),
                    _clean_str(data.get("anchor_part_no")),
                    _clean_str(data.get("anchor_house_no")),
                    _clean_str(data.get("anchor_epic_no")),
                    _clean_str(data.get("anchor_relation_label")),
                    _opt_int(data.get("family_rel_serial_no")),
                    _clean_str(data.get("family_rel_part_no")),
                    front_sz,
                    back_sz,
                    photo_sz,
                    total_sz,
                    _clean_str(ocr_engine),
                    ocr_raw_json or "",
                    _clean_str(data.get("notes")),
                    _clean_str(submitted_by) or "user",
                    _clean_str(submitted_role) or "user",
                    now_iso,
                    now_iso,
                ),
            )
            app_id = cur.lastrowid

            app_dir = FORM6_IMAGE_DIR / str(app_id)
            app_dir.mkdir(parents=True, exist_ok=True)
            front_rel = f"{app_id}/front.jpg"
            back_rel = f"{app_id}/back.jpg"
            photo_rel = f"{app_id}/photo.jpg" if photo_jpg else ""
            (FORM6_IMAGE_DIR / front_rel).write_bytes(front_jpg)
            (FORM6_IMAGE_DIR / back_rel).write_bytes(back_jpg)
            if photo_jpg:
                (FORM6_IMAGE_DIR / photo_rel).write_bytes(photo_jpg)

            conn.execute(
                "UPDATE form6_applications SET front_image_rel = ?, back_image_rel = ?, photo_image_rel = ?, photo_image_size = ? WHERE id = ?;",
                (front_rel, back_rel, photo_rel, photo_sz, app_id),
            )
            row = conn.execute("SELECT * FROM form6_applications WHERE id = ?;", (app_id,)).fetchone()
            return cls._row_to_dict(row)

    @classmethod
    def list_applications(
        cls,
        submitted_by: Optional[str] = None,
        status: Optional[str] = None,
        part_no: Optional[str] = None,
        query: Optional[str] = None,
        limit: int = 200,
    ) -> Dict[str, Any]:
        where: List[str] = []
        params: List[Any] = []

        if submitted_by:
            where.append("LOWER(submitted_by) = LOWER(?)")
            params.append(submitted_by.strip())
        if status and status != "all":
            where.append("status = ?")
            params.append(status.strip())
        if part_no and part_no != "all":
            where.append("part_no = ?")
            params.append(part_no.strip())
        if query:
            q = f"%{query.strip()}%"
            where.append(
                "(applicant_name_hi LIKE ? OR applicant_name_en LIKE ? OR relative_name_hi LIKE ? "
                "OR aadhaar_number LIKE ? OR anchor_name LIKE ? OR app_ref LIKE ? OR submitted_by LIKE ?)"
            )
            params.extend([q, q, q, q, q, q, q])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""

        with cls._get_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM form6_applications {where_sql} ORDER BY id DESC LIMIT ?;",
                [*params, max(1, min(1000, int(limit)))],
            ).fetchall()

            # Overall counts (scoped to user if submitted_by provided)
            cnt_where = "WHERE LOWER(submitted_by) = LOWER(?)" if submitted_by else ""
            cnt_params = [submitted_by.strip()] if submitted_by else []
            stat_row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_count,
                    SUM(CASE WHEN status = 'printed' THEN 1 ELSE 0 END) AS printed_count,
                    SUM(CASE WHEN status IN ('submitted_eci', 'completed') THEN 1 ELSE 0 END) AS completed_count,
                    COALESCE(SUM(total_image_size), 0) AS total_storage_bytes
                FROM form6_applications {cnt_where};
                """,
                cnt_params,
            ).fetchone()

        return {
            "items": [cls._row_to_dict(r) for r in rows],
            "counts": {
                "total": int(stat_row["total"] or 0),
                "pending": int(stat_row["pending_count"] or 0),
                "printed": int(stat_row["printed_count"] or 0),
                "completed": int(stat_row["completed_count"] or 0),
                "total_storage_bytes": int(stat_row["total_storage_bytes"] or 0),
            },
        }

    @classmethod
    def get_application(cls, app_id: int) -> Optional[Dict[str, Any]]:
        with cls._get_conn() as conn:
            row = conn.execute("SELECT * FROM form6_applications WHERE id = ?;", (int(app_id),)).fetchone()
            return cls._row_to_dict(row) if row else None

    @classmethod
    def update_application(cls, app_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        allowed_text_cols = {
            "assembly", "part_no", "polling_station",
            "applicant_name_hi", "applicant_name_en", "relation_type", "relative_name_hi", "relative_name_en",
            "gender", "dob", "aadhaar_number", "mobile", "email",
            "house_no", "street_locality", "village_town", "post_office", "tehsil", "district", "state", "pincode",
            "disability", "birth_place", "residence_since", "declaration_place", "declaration_date",
            "anchor_name", "anchor_part_no", "anchor_house_no", "anchor_epic_no", "anchor_relation_label",
            "family_rel_part_no", "notes", "status",
        }
        allowed_int_cols = {"age", "anchor_serial_no", "family_rel_serial_no"}

        set_parts: List[str] = []
        vals: List[Any] = []

        for col in allowed_text_cols:
            if col in updates and updates[col] is not None:
                val = _clean_str(updates[col])
                if col == "aadhaar_number":
                    val = _format_aadhaar(val)
                elif col == "gender":
                    val = _normalize_gender_hi(val)
                elif col == "relation_type":
                    val = _normalize_relation_type_hi(val)
                elif col == "pincode":
                    val = _digits_only(val)[:6]
                elif col == "mobile":
                    d = _digits_only(val)
                    val = d[-10:] if d else ""
                elif col == "status" and val not in ("pending", "printed", "submitted_eci", "completed", "rejected"):
                    continue
                set_parts.append(f"{col} = ?")
                vals.append(val)

        for col in allowed_int_cols:
            if col in updates:
                v = updates[col]
                try:
                    iv = int(v) if v not in (None, "", "null") else None
                except Exception:
                    iv = None
                set_parts.append(f"{col} = ?")
                vals.append(iv)

        if not set_parts:
            return cls.get_application(app_id)

        set_parts.append("updated_at = ?")
        vals.append(datetime.now().isoformat(timespec="seconds"))
        vals.append(int(app_id))

        with cls._get_conn() as conn:
            conn.execute(
                f"UPDATE form6_applications SET {', '.join(set_parts)} WHERE id = ?;",
                vals,
            )
            row = conn.execute("SELECT * FROM form6_applications WHERE id = ?;", (int(app_id),)).fetchone()
            return cls._row_to_dict(row) if row else None

    @classmethod
    def mark_printed(cls, app_id: int, printed_by: str) -> Optional[Dict[str, Any]]:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with cls._get_conn() as conn:
            conn.execute(
                """
                UPDATE form6_applications
                SET print_count = print_count + 1,
                    printed_by = ?,
                    printed_at = ?,
                    status = CASE WHEN status = 'pending' THEN 'printed' ELSE status END,
                    updated_at = ?
                WHERE id = ?;
                """,
                (_clean_str(printed_by), now_iso, now_iso, int(app_id)),
            )
            row = conn.execute("SELECT * FROM form6_applications WHERE id = ?;", (int(app_id),)).fetchone()
            return cls._row_to_dict(row) if row else None

    @classmethod
    def delete_application(cls, app_id: int) -> bool:
        with cls._get_conn() as conn:
            row = conn.execute("SELECT id FROM form6_applications WHERE id = ?;", (int(app_id),)).fetchone()
            if not row:
                return False
            conn.execute("DELETE FROM form6_applications WHERE id = ?;", (int(app_id),))
        app_dir = FORM6_IMAGE_DIR / str(int(app_id))
        if app_dir.exists():
            shutil.rmtree(app_dir, ignore_errors=True)
        return True

    @classmethod
    def get_image_path(cls, app_id: int, side: str) -> Optional[Path]:
        if side not in ("front", "back", "photo"):
            return None
        app = cls.get_application(app_id)
        if not app:
            return None
        rel_key = "front_image_rel" if side == "front" else ("back_image_rel" if side == "back" else "photo_image_rel")
        rel = app.get(rel_key) or ""
        if not rel:
            return None
        p = (FORM6_IMAGE_DIR / rel).resolve()
        try:
            p.relative_to(FORM6_IMAGE_DIR.resolve())
        except Exception:
            return None
        return p if p.exists() else None

    @classmethod
    def rotate_temp_image(cls, temp_token: str, side: str, degrees_cw: int = 90) -> Dict[str, int]:
        """Rotates a temporary Aadhaar image (front/back/photo) clockwise and enforces combined <= 2 MB limit."""
        if side not in ("front", "back", "photo"):
            raise ValueError("अमान्य साइड।")
        fp = cls.get_temp_image_path(temp_token, "front")
        bp = cls.get_temp_image_path(temp_token, "back")
        pp = cls.get_temp_image_path(temp_token, "photo")
        if not fp or not bp:
            raise ValueError("अस्थायी आधार फोटो उपलब्ध नहीं हैं।")
        f_bytes = fp.read_bytes()
        b_bytes = bp.read_bytes()
        p_bytes = pp.read_bytes() if (pp and pp.exists()) else b""
        if side == "front":
            f_bytes = cls.rotate_jpeg_cw(f_bytes, degrees_cw)
        elif side == "back":
            b_bytes = cls.rotate_jpeg_cw(b_bytes, degrees_cw)
        elif p_bytes:
            p_bytes = cls.rotate_jpeg_cw(p_bytes, degrees_cw)
        f_bytes, b_bytes = cls.ensure_pair_under_limit(f_bytes, b_bytes)
        fp.write_bytes(f_bytes)
        bp.write_bytes(b_bytes)
        if pp and p_bytes:
            pp.write_bytes(p_bytes)
        return {
            "front_image_size": len(f_bytes),
            "back_image_size": len(b_bytes),
            "photo_image_size": len(p_bytes),
            "total_image_size": len(f_bytes) + len(b_bytes) + len(p_bytes),
        }

    @classmethod
    def rotate_saved_application_image(cls, app_id: int, side: str, degrees_cw: int = 90) -> Optional[Dict[str, Any]]:
        """Rotates a saved application's Aadhaar image clockwise while enforcing combined <= 2 MB."""
        if side not in ("front", "back", "photo"):
            raise ValueError("अमान्य साइड।")
        fp = cls.get_image_path(app_id, "front")
        bp = cls.get_image_path(app_id, "back")
        pp = cls.get_image_path(app_id, "photo")
        if not fp or not bp:
            return None
        f_bytes = fp.read_bytes()
        b_bytes = bp.read_bytes()
        p_bytes = pp.read_bytes() if (pp and pp.exists()) else b""
        if side == "front":
            f_bytes = cls.rotate_jpeg_cw(f_bytes, degrees_cw)
        elif side == "back":
            b_bytes = cls.rotate_jpeg_cw(b_bytes, degrees_cw)
        elif p_bytes:
            p_bytes = cls.rotate_jpeg_cw(p_bytes, degrees_cw)
        f_bytes, b_bytes = cls.ensure_pair_under_limit(f_bytes, b_bytes)
        fp.write_bytes(f_bytes)
        bp.write_bytes(b_bytes)
        if pp and p_bytes:
            pp.write_bytes(p_bytes)
        now_iso = datetime.now().isoformat(timespec="seconds")
        with cls._get_conn() as conn:
            conn.execute(
                """
                UPDATE form6_applications
                SET front_image_size = ?, back_image_size = ?, photo_image_size = ?, total_image_size = ?, updated_at = ?
                WHERE id = ?;
                """,
                (len(f_bytes), len(b_bytes), len(p_bytes), len(f_bytes) + len(b_bytes) + len(p_bytes), now_iso, int(app_id)),
            )
            row = conn.execute("SELECT * FROM form6_applications WHERE id = ?;", (int(app_id),)).fetchone()
            return cls._row_to_dict(row) if row else None

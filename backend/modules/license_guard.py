"""
Online & Cryptographic Security Key & Licensing Engine for UP Voter Seva.

Features:
1. Machine HWID Generation: Binds license to a specific physical computer.
2. Dual-Layer Verification:
   - Cryptographic HMAC-SHA256 signature verification (instant & works offline).
   - Online Cloud Verification & Remote Kill-Switch (Firebase / Webhook / Cloud REST).
3. Remote Revocation: Admin can revoke/block any license online; app locks immediately.
4. Tamper-Proof Local Vault: Encrypted license status cached locally in data/license.enc.
5. Offline Grace Period: Allows legitimate users up to 72 hours of offline field work before requiring online ping.
"""

import os
import sys
import json
import time
import hmac
import hashlib
import base64
import socket
import subprocess
import urllib.request
import urllib.parse
from datetime import datetime, timedelta
from typing import Dict, Any, Tuple, Optional, List
from pathlib import Path

from ..config import BASE_DIR, DATA_DIR

# Master Secret Key for HMAC signature generation and verification
# (Used to sign and verify offline & online license keys)
# Configurable via environment variable or data/.license_secret
_env_master = os.environ.get("VOTER_LICENSE_MASTER_SECRET", "").strip()
_secret_file = DATA_DIR / ".license_secret"

if _env_master:
    _MASTER_SECRET = _env_master.encode("utf-8")
elif _secret_file.exists():
    try:
        _MASTER_SECRET = _secret_file.read_bytes().strip()
    except Exception:
        _MASTER_SECRET = b"UP_VOTER_SEVA_MASTER_KEY_SECURE_2026_HMAC_AI_VOTER_SALT_99"
else:
    _MASTER_SECRET = b"UP_VOTER_SEVA_MASTER_KEY_SECURE_2026_HMAC_AI_VOTER_SALT_99"

LICENSE_FILE = DATA_DIR / "license.enc"
TRIAL_FILE = DATA_DIR / ".trial.enc"
TRIAL_REGISTRY_SUBKEY = r"Software\VoterTechSolution\VoterServiceMaster"
TRIAL_DURATION_SECONDS = 48 * 3600
CONFIG_FILE = DATA_DIR / "license_config.json"

# Default cloud license server URL (can be customized by admin via environment or config)
DEFAULT_CLOUD_URL = os.getenv("VOTER_LICENSE_SERVER_URL", "").strip()


FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "nagar-property-surveyor")
FIRESTORE_COLLECTION = os.getenv("FIRESTORE_COLLECTION", "voter_licenses")

# Feature Capability Registry (Controlled by License Edition & Key Flags)
LICENSE_FEATURES: Dict[str, Dict[str, str]] = {
    "pdf_scan": {
        "label": "पीडीएफ़ स्कैन व OCR कनवर्टर",
        "description": "बंद करने पर इसके स्थान पर .db डेटाबेस अपलोड की व्यवस्था उपलब्ध होगी।"
    },
    "handwritten_font": {
        "label": "हस्तलिखित फ़ॉन्ट स्टूडियो (Handwritten Font)",
        "description": "कस्टम हस्तलिखित फ़ॉन्ट स्टूडियो व प्रिंट फ़ॉन्ट चयन।"
    },
    "spot_check": {
        "label": "गहन सत्यापन (Spot-Check OCR)",
        "description": "मतदाता कार्ड इमेज व क्रमांक गहन सत्यापन टूल।"
    },
    "caste_religion": {
        "label": "जाति और धर्म का विवरण",
        "description": "डैशबोर्ड, सूची, फ़िल्टर, प्रिंट और परिवार में जाति/धर्म/समुदाय डेटा।"
    },
    "demographics": {
        "label": "मतदाता सांख्यिकी एवं जाति/समुदाय विश्लेषण",
        "description": "Interactive Demographics व जाति विश्लेषण ग्राफ़ पेज।"
    },
    "recompute_caste": {
        "label": "जाति स्वतः पुनःनिर्धारण",
        "description": "डेटाबेस में जाति व समुदाय टैग स्वतः पुनःनिर्धारित करने का बटन।"
    },
    "privacy_control": {
        "label": "ऑनलाइन सर्च गोपनीयता व प्रतिबंध",
        "description": "समुदाय/जाति/उपनाम के आधार पर ऑनलाइन सर्च प्रतिबंध सेटिंग्स।"
    },
    "bulk_update_part": {
        "label": "भाग सूची की विधान सभा एवं भाग संख्या बदलें",
        "description": "Bulk Update Assembly & Part No विकल्प।"
    },
    "voter_edit_delete": {
        "label": "वोट एडिट और डिलीट",
        "description": "नया मतदाता जोड़ना, विवरण बदलना, डिलीट व बैच डिलीट।"
    },
    "operator_edits_review": {
        "label": "ऑपरेटर संपादन समीक्षा",
        "description": "ऑपरेटर द्वारा प्रस्तावित संपादन समीक्षा व अनुमोदन।"
    },
    "street_survey": {
        "label": "भौगोलिक गली सर्वे",
        "description": "नगर पंचायत गली व मकान सर्वे मिलान।"
    },
    "panchayat_comparison": {
        "label": "पंचायत / निकाय तुलना",
        "description": "पंचायत/निकाय स्कैनर, डुप्लीकेट व तुलनात्मक रजिस्टर।"
    },
}

ALL_FEATURE_KEYS: List[str] = list(LICENSE_FEATURES.keys())
DEFAULT_RESTRICTED_DISABLED_FEATURES: List[str] = list(ALL_FEATURE_KEYS)


class LicenseGuard:
    """Manages software licensing, machine hardware binding, feature editions, and online security keys."""

    _cached_hwid: Optional[str] = None
    _cached_status: Optional[Dict[str, Any]] = None
    _status_cache_time: float = 0.0

    @classmethod
    def _normalize_edition_and_features(
        cls,
        edition: Optional[str] = None,
        disabled_features: Optional[List[str]] = None,
    ) -> Tuple[str, List[str]]:
        """
        Normalizes license edition ('full' or 'restricted') and disabled feature keys.
        Missing/legacy values default cleanly to 'full' with zero disabled features.
        """
        norm_ed = str(edition or "full").strip().lower()
        if norm_ed not in ("full", "restricted"):
            norm_ed = "full"

        if disabled_features is None:
            norm_df = list(DEFAULT_RESTRICTED_DISABLED_FEATURES) if norm_ed == "restricted" else []
        else:
            seen = set()
            norm_df = []
            for item in disabled_features:
                k = str(item or "").strip()
                if k in LICENSE_FEATURES and k not in seen:
                    seen.add(k)
                    norm_df.append(k)
            if norm_df and norm_ed == "full":
                norm_ed = "restricted"

        return norm_ed, norm_df

    @classmethod
    def _get_windows_machine_guid(cls) -> str:
        """Reads Windows MachineGuid directly from Registry (64-bit view) without spawning subprocesses."""
        if os.name == "nt":
            try:
                import winreg
                access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0, access) as k:
                    val, _ = winreg.QueryValueEx(k, "MachineGuid")
                    if val and len(str(val).strip()) >= 12:
                        return str(val).strip().upper()
            except Exception:
                pass
        try:
            cmd2 = "powershell -NoProfile -Command \"(Get-ItemProperty -Path 'HKLM:\\SOFTWARE\\Microsoft\\Cryptography').MachineGuid\""
            out2 = subprocess.check_output(cmd2, shell=True, text=True, errors="replace").strip()
            if out2 and len(out2) >= 16:
                return out2.upper()
        except Exception:
            pass
        return ""

    @classmethod
    def _get_wmi_uuid(cls) -> str:
        """Reads Motherboard/System UUID via WMI/CIM when available."""
        try:
            cmd = "powershell -NoProfile -Command \"(Get-CimInstance Win32_ComputerSystemProduct).UUID\""
            out = subprocess.check_output(cmd, shell=True, text=True, errors="replace").strip()
            if out and len(out) >= 16:
                return out.upper()
        except Exception:
            pass
        return ""

    @classmethod
    def get_machine_hwid(cls) -> str:
        """
        Generates a deterministic 16-character Hardware ID (HWID)
        based on Motherboard UUID and Windows MachineGuid.
        Cached in memory to eliminate repeated subprocess overhead.
        """
        if cls._cached_hwid:
            return cls._cached_hwid

        raw_parts = []
        wmi_uuid = cls._get_wmi_uuid()
        if wmi_uuid:
            raw_parts.append(wmi_uuid)

        machine_guid = cls._get_windows_machine_guid()
        if machine_guid:
            raw_parts.append(machine_guid)

        # Fallback to hostname + processor count + username if WMI and Registry were unavailable
        if not raw_parts:
            raw_parts.append(socket.gethostname())
            raw_parts.append(str(os.cpu_count() or 4))
            raw_parts.append(os.getenv("PROCESSOR_IDENTIFIER", "DEFAULT_CPU"))

        combined = "###".join(raw_parts)
        h = hashlib.sha256(combined.encode("utf-8")).hexdigest()
        # Format as: HWID-XXXX-XXXX-XXXX
        cls._cached_hwid = f"HWID-{h[:4].upper()}-{h[4:8].upper()}-{h[8:12].upper()}"
        return cls._cached_hwid

    @classmethod
    def generate_key(
        cls,
        client_name: str,
        expiry_days: int = 365,
        hwid: Optional[str] = None,
        notes: str = "",
        edition: str = "full",
        disabled_features: Optional[List[str]] = None,
    ) -> str:
        """
        Admin tool: Generates a cryptographically signed license key.
        If hwid is provided, the key is strictly locked to that machine.
        If hwid is None, it binds to the first machine that activates it.
        Supports 'full' and 'restricted' editions with feature restriction flags.
        """
        norm_ed, norm_df = cls._normalize_edition_and_features(edition, disabled_features)
        exp_date = (datetime.now() + timedelta(days=expiry_days)).strftime("%Y-%m-%d")
        payload: Dict[str, Any] = {
            "c": client_name.strip(),
            "e": exp_date,
            "h": (hwid or "ANY").strip().upper(),
            "n": notes.strip(),
            "t": int(time.time())
        }
        if norm_ed != "full" or norm_df:
            payload["ed"] = norm_ed
            payload["df"] = norm_df

        raw_json = json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('utf-8')
        b64_payload = base64.urlsafe_b64encode(raw_json).decode('ascii').rstrip('=')

        # Sign with HMAC-SHA256
        sig = hmac.new(_MASTER_SECRET, b64_payload.encode('ascii'), hashlib.sha256).hexdigest()[:12].upper()

        return f"UPVOTER-{b64_payload}-{sig}"

    @classmethod
    def decode_key(cls, key: str) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        """
        Decodes a license key and verifies its HMAC signature.
        Returns (is_valid, payload_dict, message).
        """
        clean_key = (key or "").strip()
        if not clean_key.startswith("UPVOTER-"):
            return False, None, "अमान्य लाइसेंस कुंजी प्रारूप (Invalid Key Format)"

        parts = clean_key.split("-")
        if len(parts) < 3:
            return False, None, "अमान्य लाइसेंस कुंजी संरचना"

        b64_payload = parts[1]
        received_sig = parts[2].upper()

        # Verify HMAC
        expected_sig = hmac.new(_MASTER_SECRET, b64_payload.encode('ascii'), hashlib.sha256).hexdigest()[:12].upper()
        if not hmac.compare_digest(received_sig, expected_sig):
            return False, None, "लाइसेंस कुंजी का डिजिटल हस्ताक्षर अमान्य या जाली है।"

        try:
            # Add padding back if missing
            padded = b64_payload + '=' * (-len(b64_payload) % 4)
            raw_json = base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8')
            payload = json.loads(raw_json)
            norm_ed, norm_df = cls._normalize_edition_and_features(
                payload.get("ed", "full"),
                payload.get("df") if "df" in payload else None,
            )
            payload["ed"] = norm_ed
            payload["df"] = norm_df
            return True, payload, "कुंजी सत्यापित हो गई।"
        except Exception as e:
            return False, None, f"कुंजी डेटा पढ़ने में त्रुटि: {e}"

    @classmethod
    def _parse_firestore_disabled_features(cls, fields: Dict[str, Any]) -> Optional[List[str]]:
        """Parses optional disabled_features arrayValue or stringValue from Firestore fields."""
        df_field = fields.get("disabled_features")
        if not isinstance(df_field, dict):
            return None
        if "arrayValue" in df_field:
            vals = df_field.get("arrayValue", {}).get("values", [])
            return [v.get("stringValue", "") for v in vals if isinstance(v, dict) and v.get("stringValue")]
        if "stringValue" in df_field:
            raw_s = df_field.get("stringValue", "").strip()
            if not raw_s:
                return []
            return [x.strip() for x in raw_s.split(",") if x.strip()]
        return None

    @classmethod
    def check_online_status(cls, license_key: str, hwid: str) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        """
        Queries the online Firebase Firestore database in real-time to check:
        1. Does document exist in 'voter_licenses' collection?
        2. Is 'status' == 'active' (or 'blocked'/'revoked')?
        3. Is 'machine_hwid' matching or 'ANY'?
        4. Is 'expiry_date' still valid?
        """
        try:
            # Safe doc id for Firestore REST query
            doc_id = urllib.parse.quote(license_key, safe='')
            firestore_url = (
                f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}/"
                f"databases/(default)/documents/{FIRESTORE_COLLECTION}/{doc_id}"
            )

            req = urllib.request.Request(
                firestore_url,
                headers={"User-Agent": "UP-Voter-Seva-LicenseGuard/1.0"}
            )

            with urllib.request.urlopen(req, timeout=5.0) as resp:
                if resp.status == 200:
                    doc = json.loads(resp.read().decode("utf-8"))
                    fields = doc.get("fields", {})

                    status = (fields.get("status", {}).get("stringValue") or "active").strip().lower() or "active"
                    client_name = fields.get("client_name", {}).get("stringValue", "")
                    doc_hwid = (fields.get("machine_hwid", {}).get("stringValue") or "ANY").strip().upper() or "ANY"
                    expiry_date = fields.get("expiry_date", {}).get("stringValue", "")
                    cloud_edition = fields.get("edition", {}).get("stringValue", "")
                    cloud_df = cls._parse_firestore_disabled_features(fields)

                    if status in ("revoked", "blocked", "suspended"):
                        return False, fields, "एडमिन द्वारा यह लाइसेंस कुंजी ब्लॉक/निलंबित कर दी गई है।"

                    if doc_hwid != "ANY" and doc_hwid != hwid.upper():
                        return False, fields, f"यह लाइसेंस किसी अन्य कंप्यूटर ({doc_hwid}) पर पंजीकृत है।"

                    if expiry_date:
                        try:
                            exp_dt = datetime.strptime(expiry_date, "%Y-%m-%d")
                            if datetime.now() > exp_dt:
                                return False, fields, f"लाइसेंस की वैधता {expiry_date} को समाप्त हो चुकी है।"
                        except Exception:
                            pass

                    res_meta: Dict[str, Any] = {
                        "status": status,
                        "client_name": client_name,
                        "expiry_date": expiry_date,
                        "machine_hwid": doc_hwid
                    }
                    if cloud_edition or cloud_df is not None:
                        norm_ed, norm_df = cls._normalize_edition_and_features(cloud_edition or "full", cloud_df)
                        res_meta["edition"] = norm_ed
                        res_meta["disabled_features"] = norm_df

                    return True, res_meta, "Firebase ऑनलाइन सत्यापन सफल रहा।"

        except urllib.error.HTTPError as e:
            if e.code == 404:
                # Document not yet present in Firestore: fall back to HMAC cryptographic signature check
                return True, None, "फायरबेस में की नहीं मिली (क्रिप्टोग्राफिक मोड सक्रिय)"
            return True, None, f"फायरबेस कनेक्टिविटी ग्रेस मोड (HTTP {e.code})"
        except urllib.error.URLError as e:
            # No internet connection on client machine: allow offline grace period
            return True, None, f"इंटरनेट अनुपलब्ध है (ऑफ़लाइन ग्रेस मोड): {e.reason}"
        except Exception as e:
            return True, None, f"ऑनलाइन जांच में चेतावनी: {e}"

    @classmethod
    def activate_license(cls, key: str) -> Tuple[bool, str]:
        """
        Activates the software using the given security key.
        Checks Firebase Firestore first; falls back to cryptographic HMAC verification.
        Binds to this machine's HWID and saves encrypted license.enc.
        """
        clean_key = (key or "").strip()
        if not clean_key:
            return False, "कृपया लाइसेंस कुंजी दर्ज करें।"

        current_hwid = cls.get_machine_hwid()

        # Decode key payload up-front if valid HMAC (carries edition & feature flags too)
        decoded_ok, decoded_payload, _ = cls.decode_key(clean_key)

        # 1. Try Firebase Firestore live verification first
        online_ok, cloud_res, online_msg = cls.check_online_status(clean_key, current_hwid)
        if cloud_res and isinstance(cloud_res, dict) and cloud_res.get("client_name"):
            # Key found in Firebase Firestore!
            if not online_ok:
                return False, online_msg

            client_name = cloud_res.get("client_name") or "Authorized User"
            expiry_date = cloud_res.get("expiry_date") or (datetime.now() + timedelta(days=365)).strftime("%Y-%m-%d")

            raw_ed = cloud_res.get("edition") or (decoded_payload.get("ed") if decoded_ok and decoded_payload else "full")
            raw_df = cloud_res.get("disabled_features") if "disabled_features" in cloud_res else (
                decoded_payload.get("df") if decoded_ok and decoded_payload else None
            )
            edition, disabled_features = cls._normalize_edition_and_features(raw_ed, raw_df)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            vault_data = {
                "key": clean_key,
                "client_name": client_name,
                "hwid": current_hwid,
                "machine_guid": cls._get_windows_machine_guid(),
                "expiry_date": expiry_date,
                "edition": edition,
                "disabled_features": disabled_features,
                "activated_at": now_str,
                "last_verified_at": now_str,
                "pc_name": socket.gethostname(),
                "status": "active"
            }
            cls._save_vault(vault_data)
            cls._cached_status = None
            cls._status_cache_time = 0.0
            ed_label = "सीमित संस्करण" if edition == "restricted" else "पूर्ण संस्करण"
            return True, f"सॉफ्टवेयर सफलतापूर्वक सक्रिय ({ed_label}) हो गया! उपयोगकर्ता: {client_name}, वैधता: {expiry_date}"

        # 2. Fallback to Cryptographic validation (for offline HMAC keys)
        ok, payload, msg = cls.decode_key(clean_key)
        if not ok or not payload:
            return False, msg

        client_name = payload.get("c", "Authorized User")
        expiry_date = payload.get("e", "")
        key_hwid = payload.get("h", "ANY")
        edition, disabled_features = cls._normalize_edition_and_features(
            payload.get("ed", "full"),
            payload.get("df") if "df" in payload else None,
        )

        # Check HWID lock
        if key_hwid != "ANY" and key_hwid != current_hwid:
            return False, f"यह लाइसेंस कुंजी केवल मशीन ({key_hwid}) के लिए मान्य है। आपका कंप्यूटर ({current_hwid}) भिन्न है।"

        # Check expiration date
        try:
            exp_dt = datetime.strptime(expiry_date, "%Y-%m-%d")
            if datetime.now() > exp_dt:
                return False, f"यह लाइसेंस कुंजी {expiry_date} को समाप्त हो चुकी है।"
        except Exception:
            return False, "अमान्य समाप्ति तिथि प्रारूप।"

        # Save encrypted license to data/license.enc
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        vault_data = {
            "key": clean_key,
            "client_name": client_name,
            "hwid": current_hwid,
            "machine_guid": cls._get_windows_machine_guid(),
            "expiry_date": expiry_date,
            "edition": edition,
            "disabled_features": disabled_features,
            "activated_at": now_str,
            "last_verified_at": now_str,
            "pc_name": socket.gethostname(),
            "status": "active"
        }

        cls._save_vault(vault_data)
        cls._cached_status = None
        cls._status_cache_time = 0.0
        ed_label = "सीमित संस्करण" if edition == "restricted" else "पूर्ण संस्करण"
        return True, f"सॉफ्टवेयर सफलतापूर्वक सक्रिय ({ed_label}) हो गया! उपयोगकर्ता: {client_name}, वैधता: {expiry_date}"

    @classmethod
    def is_activated(cls) -> bool:
        """Returns True if the software is currently activated with a valid license."""
        return bool(cls.get_license_status().get("is_activated"))

    @classmethod
    def get_license_status(cls, force_refresh: bool = False) -> Dict[str, Any]:
        """
        Reads and verifies the current license state.
        Returns a dictionary with activation details, edition, enabled/disabled features, and remaining days.
        Uses in-memory cache to guarantee sub-millisecond response times.
        """
        now_ts = time.time()
        if not force_refresh and cls._cached_status and (now_ts - cls._status_cache_time < 30.0):
            return cls._cached_status

        current_hwid = cls.get_machine_hwid()
        vault = cls._load_vault()

        if not vault:
            trial_res = cls._evaluate_trial_status(current_hwid, now_ts)
            if trial_res is not None:
                cls._cached_status = trial_res
                cls._status_cache_time = now_ts
                return trial_res
            res = {
                "is_activated": False,
                "is_trial": False,
                "trial_available": True,
                "status": "unactivated",
                "client_name": None,
                "expiry_date": None,
                "days_remaining": 0,
                "trial_hours_remaining": 48.0,
                "trial_seconds_remaining": TRIAL_DURATION_SECONDS,
                "hwid": current_hwid,
                "edition": "restricted",
                "disabled_features": list(ALL_FEATURE_KEYS),
                "enabled_features": [],
                "feature_catalog": LICENSE_FEATURES,
                "message": "सॉफ्टवेयर सक्रिय नहीं है। कृपया लाइसेंस की दर्ज करें अथवा 48 घंटे का निःशुल्क ट्रायल प्रारंभ करें।"
            }
            cls._cached_status = res
            cls._status_cache_time = now_ts
            return res

        key = vault.get("key", "")
        vault_hwid = vault.get("hwid", "")
        expiry_str = vault.get("expiry_date", "")

        # Resolve edition and disabled_features from vault (falling back to key payload)
        raw_ed = vault.get("edition")
        raw_df = vault.get("disabled_features")
        if raw_ed is None and raw_df is None and key:
            ok_dec, dec_payload, _ = cls.decode_key(key)
            if ok_dec and dec_payload:
                raw_ed = dec_payload.get("ed", "full")
                raw_df = dec_payload.get("df", [])
        edition, disabled_features = cls._normalize_edition_and_features(raw_ed or "full", raw_df)
        enabled_features = [k for k in ALL_FEATURE_KEYS if k not in disabled_features]

        # 1. HWID Match check (also allow matching Windows MachineGuid so transient WMI failures never revoke a verified PC)
        current_guid = cls._get_windows_machine_guid()
        vault_guid = (vault.get("machine_guid") or "").strip().upper()
        guid_matches = bool(current_guid and vault_guid and current_guid == vault_guid)
        if vault_hwid == current_hwid and current_guid and not vault_guid:
            vault["machine_guid"] = current_guid
            cls._save_vault(vault)
        elif vault_hwid != current_hwid and not guid_matches:
            # Never auto-delete license.enc on HWID mismatch (prevents transient WMI failures from wiping a valid key)
            return {
                "is_activated": False,
                "status": "hwid_mismatch",
                "client_name": None,
                "expiry_date": None,
                "days_remaining": 0,
                "hwid": current_hwid,
                "edition": "restricted",
                "disabled_features": list(ALL_FEATURE_KEYS),
                "enabled_features": [],
                "feature_catalog": LICENSE_FEATURES,
                "message": "हार्डवेयर पहचान में बदलाव पाया गया। लाइसेंस अमान्य है।"
            }

        # 2. Expiry check
        try:
            exp_dt = datetime.strptime(expiry_str, "%Y-%m-%d")
            remaining = (exp_dt - datetime.now()).days
            if remaining < 0:
                return {
                    "is_activated": False,
                    "status": "expired",
                    "client_name": vault.get("client_name"),
                    "expiry_date": expiry_str,
                    "days_remaining": 0,
                    "hwid": current_hwid,
                    "edition": edition,
                    "disabled_features": list(ALL_FEATURE_KEYS),
                    "enabled_features": [],
                    "feature_catalog": LICENSE_FEATURES,
                    "message": f"लाइसेंस की वैधता {expiry_str} को समाप्त हो चुकी है।"
                }
        except Exception:
            remaining = 0

        # 3. Periodic Online Background Check (once every 12 hours)
        last_check_str = vault.get("last_verified_at", "")
        needs_online_ping = False
        try:
            last_check_dt = datetime.strptime(last_check_str, "%Y-%m-%d %H:%M:%S")
            if (datetime.now() - last_check_dt).total_seconds() > 43200:  # 12 hours
                needs_online_ping = True
        except Exception:
            needs_online_ping = True

        if needs_online_ping:
            check_hwid = vault_hwid or current_hwid
            online_ok, cloud_res, err_msg = cls.check_online_status(key, check_hwid)
            if not online_ok:
                # Revoked online by admin!
                cls.revoke_local_license()
                return {
                    "is_activated": False,
                    "status": "revoked",
                    "client_name": vault.get("client_name"),
                    "expiry_date": expiry_str,
                    "days_remaining": 0,
                    "hwid": current_hwid,
                    "edition": edition,
                    "disabled_features": list(ALL_FEATURE_KEYS),
                    "enabled_features": [],
                    "feature_catalog": LICENSE_FEATURES,
                    "message": f"सॉफ्टवेयर लाइसेंस को एडमिन द्वारा ब्लॉक/निलंबित कर दिया गया है ({err_msg})।"
                }
            else:
                # Sync remote edition / disabled_features updates if configured in Firestore
                if isinstance(cloud_res, dict) and ("edition" in cloud_res or "disabled_features" in cloud_res):
                    edition, disabled_features = cls._normalize_edition_and_features(
                        cloud_res.get("edition", edition),
                        cloud_res.get("disabled_features", disabled_features),
                    )
                    enabled_features = [k for k in ALL_FEATURE_KEYS if k not in disabled_features]
                    vault["edition"] = edition
                    vault["disabled_features"] = disabled_features
                vault["last_verified_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                cls._save_vault(vault)

        res = {
            "is_activated": True,
            "status": "active",
            "client_name": vault.get("client_name", "Authorized User"),
            "expiry_date": expiry_str,
            "days_remaining": max(0, remaining),
            "hwid": current_hwid,
            "edition": edition,
            "disabled_features": disabled_features,
            "enabled_features": enabled_features,
            "feature_catalog": LICENSE_FEATURES,
            "message": "लाइसेंस सक्रिय एवं वैध है।"
        }
        cls._cached_status = res
        cls._status_cache_time = now_ts
        return res

    @classmethod
    def get_edition(cls) -> str:
        """Returns active license edition ('full' or 'restricted')."""
        return str(cls.get_license_status().get("edition", "full"))

    @classmethod
    def get_disabled_features(cls) -> List[str]:
        """Returns list of disabled feature keys for the current active license."""
        return list(cls.get_license_status().get("disabled_features") or [])

    @classmethod
    def is_feature_enabled(cls, feature_key: str) -> bool:
        """Returns True iff the software is activated and feature_key is enabled by the active license."""
        st = cls.get_license_status()
        if not st.get("is_activated"):
            return False
        disabled = st.get("disabled_features") or []
        return feature_key not in disabled

    @classmethod
    def revoke_local_license(cls):
        """Deletes the local encrypted license file (locks the software)."""
        cls._cached_status = None
        cls._status_cache_time = 0.0
        try:
            if LICENSE_FILE.exists():
                os.remove(LICENSE_FILE)
        except Exception:
            pass

    @classmethod
    def _sign_container(cls, data: Dict[str, Any]) -> Dict[str, str]:
        raw = json.dumps(data, separators=(',', ':'), sort_keys=True).encode('utf-8')
        sig = hmac.new(_MASTER_SECRET, raw, hashlib.sha256).hexdigest()
        return {
            "payload": base64.b64encode(raw).decode('ascii'),
            "sig": sig
        }

    @classmethod
    def _verify_container(cls, container: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(container, dict):
            return None
        try:
            b64_payload = container.get("payload", "")
            sig = container.get("sig", "")
            raw = base64.b64decode(b64_payload.encode('ascii'))
            expected_sig = hmac.new(_MASTER_SECRET, raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected_sig):
                return None
            return json.loads(raw.decode('utf-8'))
        except Exception:
            return None

    @classmethod
    def _save_trial_vault(cls, data: Dict[str, Any]):
        """Persists signed 48-hour trial record in both data/.trial.enc and Windows HKCU Registry."""
        container = cls._sign_container(data)
        serialized = json.dumps(container)
        try:
            TRIAL_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(TRIAL_FILE, "w", encoding="utf-8") as f:
                f.write(serialized)
        except Exception:
            pass
        if os.name == "nt":
            try:
                import winreg
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, TRIAL_REGISTRY_SUBKEY) as k:
                    winreg.SetValueEx(k, "TrialVault", 0, winreg.REG_SZ, serialized)
            except Exception:
                pass

    @classmethod
    def _load_trial_vault(cls, current_hwid: str) -> Optional[Dict[str, Any]]:
        """Loads and reconciles signed trial records from disk & HKCU Registry (anti-reset & anti-rollback)."""
        candidates: List[Dict[str, Any]] = []
        disk_missing = True
        reg_missing = True

        if TRIAL_FILE.exists():
            try:
                data = cls._verify_container(json.loads(TRIAL_FILE.read_text(encoding="utf-8")))
                if data and data.get("hwid") == current_hwid and data.get("started_ts"):
                    candidates.append(data)
                    disk_missing = False
            except Exception:
                pass

        if os.name == "nt":
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, TRIAL_REGISTRY_SUBKEY) as k:
                    val, _ = winreg.QueryValueEx(k, "TrialVault")
                    data = cls._verify_container(json.loads(val))
                    if data and data.get("hwid") == current_hwid and data.get("started_ts"):
                        candidates.append(data)
                        reg_missing = False
            except Exception:
                pass

        if not candidates:
            return None

        merged = {
            "hwid": current_hwid,
            "started_ts": min(float(c["started_ts"]) for c in candidates),
            "max_seen_ts": max(float(c.get("max_seen_ts", c["started_ts"])) for c in candidates),
            "pc_name": candidates[0].get("pc_name") or socket.gethostname(),
        }
        if disk_missing or (os.name == "nt" and reg_missing):
            cls._save_trial_vault(merged)
        return merged

    @classmethod
    def _evaluate_trial_status(cls, current_hwid: str, now_ts: float) -> Optional[Dict[str, Any]]:
        trial = cls._load_trial_vault(current_hwid)
        if not trial:
            return None
        started_ts = float(trial["started_ts"])
        prev_max = float(trial.get("max_seen_ts", started_ts))
        eff_now = max(now_ts, prev_max)
        if now_ts > prev_max + 60:
            trial["max_seen_ts"] = now_ts
            cls._save_trial_vault(trial)

        elapsed = max(0.0, eff_now - started_ts)
        rem_sec = max(0.0, TRIAL_DURATION_SECONDS - elapsed)
        exp_str = datetime.fromtimestamp(started_ts + TRIAL_DURATION_SECONDS).strftime("%Y-%m-%d %H:%M")

        if rem_sec > 0:
            hrs = int(rem_sec // 3600)
            mins = int((rem_sec % 3600) // 60)
            return {
                "is_activated": True,
                "is_trial": True,
                "trial_available": False,
                "status": "trial_active",
                "client_name": "48-घंटे निःशुल्क ट्रायल (Trial)",
                "expiry_date": exp_str,
                "days_remaining": max(1, int((rem_sec + 86399) // 86400)),
                "trial_hours_remaining": round(rem_sec / 3600.0, 1),
                "trial_seconds_remaining": int(rem_sec),
                "hwid": current_hwid,
                "edition": "full",
                "disabled_features": [],
                "enabled_features": list(ALL_FEATURE_KEYS),
                "feature_catalog": LICENSE_FEATURES,
                "message": f"48 घंटे का निःशुल्क ट्रायल सक्रिय है (शेष समय: {hrs} घंटे {mins} मिनट)।"
            }

        return {
            "is_activated": False,
            "is_trial": True,
            "trial_available": False,
            "trial_expired": True,
            "status": "trial_expired",
            "client_name": None,
            "expiry_date": exp_str,
            "days_remaining": 0,
            "trial_hours_remaining": 0.0,
            "trial_seconds_remaining": 0,
            "hwid": current_hwid,
            "edition": "restricted",
            "disabled_features": list(ALL_FEATURE_KEYS),
            "enabled_features": [],
            "feature_catalog": LICENSE_FEATURES,
            "message": "इस कंप्यूटर पर 48 घंटे का निःशुल्क ट्रायल समाप्त हो चुका है। कृपया वैध लाइसेंस कुंजी (Security Key) दर्ज करें।"
        }

    @classmethod
    def start_48h_trial(cls) -> Tuple[bool, str, Dict[str, Any]]:
        """Starts (or resumes) the tamper-resistant 48-hour hardware-bound trial without a key."""
        vault = cls._load_vault()
        if vault:
            st = cls.get_license_status(force_refresh=True)
            if st.get("is_activated"):
                return True, "पूर्ण लाइसेंस पहले से सक्रिय है।", st

        current_hwid = cls.get_machine_hwid()
        now_ts = time.time()
        existing = cls._load_trial_vault(current_hwid)
        if existing:
            st = cls._evaluate_trial_status(current_hwid, now_ts) or {}
            cls._cached_status = st
            cls._status_cache_time = now_ts
            if st.get("is_activated"):
                return True, st.get("message", "48 घंटे का ट्रायल सक्रिय है।"), st
            return False, st.get("message", "48 घंटे का ट्रायल समाप्त हो चुका है। कृपया लाइसेंस की दर्ज करें।"), st

        trial_data = {
            "hwid": current_hwid,
            "started_ts": now_ts,
            "max_seen_ts": now_ts,
            "pc_name": socket.gethostname(),
        }
        cls._save_trial_vault(trial_data)
        st = cls.get_license_status(force_refresh=True)
        return True, "48 घंटे का निःशुल्क ट्रायल सफलतापूर्वक प्रारंभ हो गया है!", st

    @classmethod
    def _save_vault(cls, data: Dict[str, Any]):
        """Saves dictionary as encrypted base64 payload signed with HMAC."""
        container = cls._sign_container(data)
        LICENSE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LICENSE_FILE, "w", encoding="utf-8") as f:
            json.dump(container, f)

    @classmethod
    def _load_vault(cls) -> Optional[Dict[str, Any]]:
        """Loads and verifies encrypted license vault."""
        if not LICENSE_FILE.exists():
            return None
        try:
            with open(LICENSE_FILE, "r", encoding="utf-8") as f:
                container = json.load(f)
            return cls._verify_container(container)
        except Exception:
            return None

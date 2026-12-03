"""
Public Search Manager: Vidhan Sabha Voter Search via Restricted QR Code & Mobile Limit Control
Allows Super-Admin / Admin to generate public QR codes & links for citizens/voters to search
their name strictly within a specific Vidhan Sabha (Assembly Constituency) without logging in.
Enforces:
1. Valid until a fixed cutoff date (निश्चित दिनांक तक ही मान्य).
2. Per-device search count limit (admin द्वारा तय लिमिट संख्या e.g., 5 या 10 बार).
3. Live remaining searches tracking visible on user's mobile screen.
4. Strict assembly locking (no tampering allowed).
"""

import hashlib
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple

import qrcode
import io
import base64

from ..config import BASE_DIR, DATA_DIR
from .db_manager import DatabaseManager
from .database import VoterDatabase
from .tunnel_service import TunnelService

logger = logging.getLogger("PublicSearchManager")
logger.setLevel(logging.INFO)

TOKENS_FILE = DATA_DIR / "public_search_tokens.json"
AUDIT_DB_PATH = DATA_DIR / "public_search_audit.db"


class PublicSearchManager:
    """Manages public Vidhan Sabha search access tokens, device limits, and QR codes."""

    MASTER_TOKEN: str = "master_public_search"

    @classmethod
    def get_master_config(cls, port: int = 8000) -> Dict[str, Any]:
        """
        Retrieves or initializes the unified Master Public QR Code configuration.
        This single QR code is generated using Ngrok and shared with all mobile users.
        """
        data = cls._load_data()
        tokens = data.setdefault("tokens", {})

        all_dbs = DatabaseManager.get_all_databases()
        default_db = next((d for d in all_dbs if d.get("is_default_search")), (all_dbs[0] if all_dbs else {"id": "default", "name": "मुख्य मतदाता डेटाबेस"}))
        default_db_id = default_db.get("id", "default")
        default_db_name = default_db.get("name", "मुख्य मतदाता डेटाबेस")

        item = tokens.get(cls.MASTER_TOKEN)
        if not item:
            assemblies = cls.get_assemblies_for_database(default_db_id)
            initial_assembly = assemblies[0] if assemblies else "सभी विधान सभा"
            from datetime import timedelta
            exp_dt = datetime.now() + timedelta(days=15)
            exp_iso = exp_dt.replace(hour=23, minute=59, second=59).isoformat()
            exp_formatted = exp_dt.strftime("%d/%m/%Y 11:59 PM")

            item = {
                "token": cls.MASTER_TOKEN,
                "title": f"{initial_assembly} — सार्वजनिक मतदाता खोज",
                "db_id": default_db_id,
                "db_name": default_db_name,
                "assembly": initial_assembly,
                "valid_until": exp_iso,
                "valid_until_formatted": exp_formatted,
                "search_limit": 5,
                "created_at": datetime.now().isoformat(),
                "created_by": "admin",
                "is_active": True,
                "total_scans": 0,
                "total_searches": 0,
                "devices": {}
            }
            tokens[cls.MASTER_TOKEN] = item
            cls._save_data(data)

        # Check expiry
        now = datetime.now()
        is_expired = False
        days_left = 0
        try:
            valid_dt = datetime.fromisoformat(item.get("valid_until", ""))
            is_expired = now > valid_dt
            if not is_expired:
                days_left = max(0, (valid_dt - now).days)
        except Exception:
            is_expired = False

        urls = cls.get_server_urls(cls.MASTER_TOKEN, port=port)
        qr_code = cls.generate_qr_base64(urls["preferred_url"])

        current_db_id = item.get("db_id", default_db_id)
        current_assemblies = cls.get_assemblies_for_database(current_db_id)
        if not current_assemblies and current_db_id != "default":
            current_assemblies = cls.get_assemblies_for_database("default")

        res = dict(item)
        res["is_expired"] = is_expired
        res["days_left"] = days_left
        res["unique_devices"] = len(item.get("devices", {}))
        res.update(urls)
        res["qr_code"] = qr_code
        res["available_databases"] = [
            {"id": d.get("id"), "name": d.get("name"), "total_voters": d.get("total_voters", 0)}
            for d in all_dbs
        ]
        res["available_assemblies"] = current_assemblies
        return res

    @classmethod
    def save_master_config(
        cls,
        db_id: str,
        assembly: str,
        valid_until: str,
        search_limit: int = 5,
        title: Optional[str] = None,
        port: int = 8000
    ) -> Dict[str, Any]:
        """
        Updates the Master QR configuration (selected database, Vidhan Sabha, cutoff date, per-mobile limit).
        """
        data = cls._load_data()
        tokens = data.setdefault("tokens", {})

        db_id = (db_id or "default").strip()
        assembly = (assembly or "").strip()
        if not assembly:
            raise ValueError("कृपया विधान सभा का चयन करें।")

        all_dbs = DatabaseManager.get_all_databases()
        matched_db = next((d for d in all_dbs if d.get("id") == db_id), None)
        db_name = matched_db.get("name", "मुख्य मतदाता डेटाबेस") if matched_db else "मुख्य मतदाता डेटाबेस"

        # Parse valid_until
        try:
            if "T" in valid_until:
                valid_dt = datetime.fromisoformat(valid_until)
            else:
                valid_dt = datetime.strptime(valid_until, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            valid_until_iso = valid_dt.isoformat()
            valid_until_formatted = valid_dt.strftime("%d/%m/%Y %I:%M %p")
        except Exception:
            raise ValueError("अंतिम तिथि का प्रारूप अमान्य है। YYYY-MM-DD प्रारूप में चुनें।")

        try:
            search_limit = int(search_limit)
            if search_limit < 1:
                search_limit = 5
        except Exception:
            search_limit = 5

        item = tokens.get(cls.MASTER_TOKEN, {
            "token": cls.MASTER_TOKEN,
            "created_at": datetime.now().isoformat(),
            "created_by": "admin",
            "total_scans": 0,
            "total_searches": 0,
            "devices": {}
        })

        item["db_id"] = db_id
        item["db_name"] = db_name
        item["assembly"] = assembly
        item["valid_until"] = valid_until_iso
        item["valid_until_formatted"] = valid_until_formatted
        item["search_limit"] = search_limit
        item["title"] = (title or f"{assembly} — सार्वजनिक मतदाता खोज").strip()
        item["updated_at"] = datetime.now().isoformat()
        item["is_active"] = True

        tokens[cls.MASTER_TOKEN] = item
        cls._save_data(data)

        return cls.get_master_config(port=port)

    @classmethod
    def _load_data(cls) -> Dict[str, Any]:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not TOKENS_FILE.exists():
            default_data = {"tokens": {}}
            cls._save_data(default_data)
            return default_data
        try:
            return json.loads(TOKENS_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error(f"Error loading public search tokens: {e}")
            return {"tokens": {}}

    @classmethod
    def _save_data(cls, data: Dict[str, Any]):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        try:
            temp_file = TOKENS_FILE.with_suffix(".tmp")
            temp_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            temp_file.replace(TOKENS_FILE)
        except Exception as e:
            logger.error(f"Error saving public search tokens: {e}")

    @classmethod
    def generate_qr_base64(cls, url: str) -> str:
        """Generates a high-quality base64 PNG data URL for a given target URL."""
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=2,
        )
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#1E3A8A", back_color="#FFFFFF")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
        return f"data:image/png;base64,{b64}"

    @classmethod
    def get_server_urls(cls, token: str, port: int = 8000) -> Dict[str, str]:
        """Calculates preferred public URL, tunnel URL, and local network Wi-Fi URL."""
        token_param = f"token={token}"

        # 1. Check tunnel (Ngrok / Cloudflare)
        tunnel_url = None
        t_url = TunnelService.get_tunnel_url()
        if t_url:
            clean_t = t_url.rstrip("/")
            if "ngrok" in clean_t:
                tunnel_url = f"{clean_t}/search?{token_param}&ngrok-skip-browser-warning=true"
            else:
                tunnel_url = f"{clean_t}/search?{token_param}"

        # 2. Local Wi-Fi network IP
        local_ip = TunnelService.get_local_ip()
        local_url = f"http://{local_ip}:{port}/search?{token_param}"

        preferred_url = tunnel_url if tunnel_url else local_url
        return {
            "preferred_url": preferred_url,
            "tunnel_url": tunnel_url,
            "local_url": local_url,
            "is_online_tunnel": bool(tunnel_url),
        }

    @classmethod
    def get_assemblies_for_database(cls, db_id: Optional[str] = "default") -> List[str]:
        """Returns distinct assembly constituency names available in target database."""
        stats = VoterDatabase.get_stats(db_id=db_id)
        return stats.get("assemblies", [])

    @classmethod
    def create_token(
        cls,
        db_id: str,
        assembly: str,
        valid_until: str,
        search_limit: int = 5,
        title: Optional[str] = None,
        created_by: str = "admin",
        port: int = 8000
    ) -> Dict[str, Any]:
        """
        Creates a new public search token with restricted assembly and device search limits.
        """
        db_id = db_id.strip() if db_id else "default"
        assembly = assembly.strip() if assembly else ""
        if not assembly:
            raise ValueError("विधान सभा का नाम चुनना अनिवार्य है।")

        # Resolve database name
        all_dbs = DatabaseManager.get_all_databases()
        matched_db = next((d for d in all_dbs if d.get("id") == db_id), None)
        db_name = matched_db.get("name", "मुख्य मतदाता डेटाबेस") if matched_db else "मुख्य मतदाता डेटाबेस"

        # Parse & normalize valid_until
        try:
            # Handle YYYY-MM-DD or YYYY-MM-DDTHH:MM or ISO
            valid_dt = None
            if "T" in valid_until:
                valid_dt = datetime.fromisoformat(valid_until)
            else:
                valid_dt = datetime.strptime(valid_until, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            valid_until_iso = valid_dt.isoformat()
        except Exception:
            raise ValueError("अंतिम तिथि का प्रारूप अमान्य है। कृपया YYYY-MM-DD प्रारूप में दिनांक चुनें।")

        if valid_dt < datetime.now():
            raise ValueError("अंतिम तिथि भविष्य (Future Date) की होनी चाहिए।")

        try:
            search_limit = int(search_limit)
            if search_limit < 1:
                search_limit = 5
        except (ValueError, TypeError):
            search_limit = 5

        token = f"pst_{secrets.token_hex(12)}"
        clean_title = (title or f"{assembly} — सार्वजनिक मतदाता खोज").strip()

        data = cls._load_data()
        token_entry = {
            "token": token,
            "title": clean_title,
            "db_id": db_id,
            "db_name": db_name,
            "assembly": assembly,
            "valid_until": valid_until_iso,
            "valid_until_formatted": valid_dt.strftime("%d/%m/%Y %I:%M %p"),
            "search_limit": search_limit,
            "created_at": datetime.now().isoformat(),
            "created_by": created_by,
            "is_active": True,
            "total_scans": 0,
            "total_searches": 0,
            "devices": {}
        }
        data["tokens"][token] = token_entry
        cls._save_data(data)

        # Generate URLs & QR Code
        urls = cls.get_server_urls(token, port=port)
        qr_code = cls.generate_qr_base64(urls["preferred_url"])

        token_entry.update(urls)
        token_entry["qr_code"] = qr_code
        return token_entry

    @classmethod
    def list_tokens(cls, port: int = 8000) -> List[Dict[str, Any]]:
        """Returns all public search tokens with live status, remaining days, and usage stats."""
        data = cls._load_data()
        tokens_list = []
        now = datetime.now()

        for token, item in data.get("tokens", {}).items():
            valid_until_str = item.get("valid_until", "")
            is_expired = False
            days_left = 0
            try:
                valid_dt = datetime.fromisoformat(valid_until_str)
                is_expired = now > valid_dt
                if not is_expired:
                    delta = valid_dt - now
                    days_left = max(0, delta.days)
            except Exception:
                is_expired = False

            urls = cls.get_server_urls(token, port=port)
            device_count = len(item.get("devices", {}))

            entry = dict(item)
            entry["is_expired"] = is_expired
            entry["days_left"] = days_left
            entry["unique_devices"] = device_count
            entry["preferred_url"] = urls["preferred_url"]
            entry["tunnel_url"] = urls["tunnel_url"]
            entry["local_url"] = urls["local_url"]
            entry["is_online_tunnel"] = urls["is_online_tunnel"]
            tokens_list.append(entry)

        tokens_list.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return tokens_list

    @classmethod
    def get_token_details(cls, token: str, port: int = 8000) -> Optional[Dict[str, Any]]:
        """Returns full details and QR code for admin view (compatible with get_master_config UI)."""
        data = cls._load_data()
        item = data.get("tokens", {}).get(token)
        if not item:
            return None

        urls = cls.get_server_urls(token, port=port)
        qr_code = cls.generate_qr_base64(urls["preferred_url"])

        now = datetime.now()
        is_expired = False
        days_left = 0
        try:
            valid_dt = datetime.fromisoformat(item.get("valid_until", ""))
            is_expired = now > valid_dt
            if not is_expired:
                days_left = max(0, (valid_dt - now).days)
        except Exception:
            is_expired = False

        all_dbs = DatabaseManager.get_all_databases()
        current_db_id = item.get("db_id", "default")
        current_assemblies = cls.get_assemblies_for_database(current_db_id)
        if not current_assemblies and current_db_id != "default":
            current_assemblies = cls.get_assemblies_for_database("default")

        res = dict(item)
        res["is_expired"] = is_expired
        res["days_left"] = days_left
        res["unique_devices"] = len(item.get("devices", {}))
        res.update(urls)
        res["qr_code"] = qr_code
        res["available_databases"] = [
            {"id": d.get("id"), "name": d.get("name"), "total_voters": d.get("total_voters", 0)}
            for d in all_dbs
        ]
        res["available_assemblies"] = current_assemblies
        return res

    @classmethod
    def update_token(
        cls,
        token: str,
        valid_until: Optional[str] = None,
        search_limit: Optional[int] = None,
        is_active: Optional[bool] = None,
        title: Optional[str] = None,
        db_id: Optional[str] = None,
        assembly: Optional[str] = None
    ) -> Dict[str, Any]:
        """Updates database, assembly, validity, limit, title, or active status of an existing public token."""
        data = cls._load_data()
        if token not in data.get("tokens", {}):
            raise ValueError("सर्च टोकन नहीं मिला।")

        item = data["tokens"][token]
        if db_id is not None and db_id.strip():
            clean_db_id = db_id.strip()
            item["db_id"] = clean_db_id
            all_dbs = DatabaseManager.get_all_databases()
            matched_db = next((d for d in all_dbs if d.get("id") == clean_db_id), None)
            item["db_name"] = matched_db.get("name", "मुख्य मतदाता डेटाबेस") if matched_db else "मुख्य मतदाता डेटाबेस"

        if assembly is not None and assembly.strip():
            item["assembly"] = assembly.strip()

        if valid_until:
            try:
                if "T" in valid_until:
                    v_dt = datetime.fromisoformat(valid_until)
                else:
                    v_dt = datetime.strptime(valid_until, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
                item["valid_until"] = v_dt.isoformat()
                item["valid_until_formatted"] = v_dt.strftime("%d/%m/%Y %I:%M %p")
            except Exception:
                raise ValueError("अंतिम तिथि अमान्य है।")

        if search_limit is not None:
            try:
                sl = int(search_limit)
                if sl > 0:
                    item["search_limit"] = sl
            except Exception:
                pass

        if is_active is not None:
            item["is_active"] = bool(is_active)

        if title is not None and title.strip():
            item["title"] = title.strip()

        item["updated_at"] = datetime.now().isoformat()
        cls._save_data(data)
        return item

    @classmethod
    def delete_token(cls, token: str) -> bool:
        """Permanently revokes and removes a public search token (protects primary master campaign)."""
        if token == cls.MASTER_TOKEN:
            raise ValueError("प्राथमिक मुख्य अभियान हटाया नहीं जा सकता। आप इसे 'रोकें (Pause)' कर सकते हैं।")
        data = cls._load_data()
        if token in data.get("tokens", {}):
            del data["tokens"][token]
            cls._save_data(data)
            return True
        return False

    @classmethod
    def get_public_search_status(
        cls,
        token: str,
        device_id: Optional[str] = None,
        ip: Optional[str] = None,
        user_agent: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Public unauthenticated query:
        Returns status, remaining searches for this mobile device, assembly, and expiry information.
        """
        data = cls._load_data()
        item = data.get("tokens", {}).get(token)
        if not item:
            return {
                "valid": False,
                "error": "यह सर्च लिंक अथवा QR कोड अमान्य है। (Invalid Search Link)",
                "error_code": "TOKEN_NOT_FOUND"
            }

        if not item.get("is_active", True):
            return {
                "valid": False,
                "error": "प्रशासक (Admin) द्वारा यह सार्वजनिक सर्च लिंक निष्क्रिय कर दिया गया है।",
                "error_code": "TOKEN_INACTIVE",
                "title": item.get("title", ""),
                "assembly": item.get("assembly", "")
            }

        # Check expiry
        now = datetime.now()
        is_expired = False
        valid_until_str = item.get("valid_until", "")
        try:
            valid_dt = datetime.fromisoformat(valid_until_str)
            if now > valid_dt:
                is_expired = True
        except Exception:
            is_expired = False

        if is_expired:
            return {
                "valid": False,
                "error": f"यह सर्च सुविधा {item.get('valid_until_formatted', valid_until_str)} को समाप्त हो चुकी है। अब इस लिंक से सर्च नहीं किया जा सकता।",
                "error_code": "TOKEN_EXPIRED",
                "title": item.get("title", ""),
                "assembly": item.get("assembly", ""),
                "valid_until_formatted": item.get("valid_until_formatted", valid_until_str),
                "is_expired": True
            }

        search_limit = int(item.get("search_limit", 5))
        clean_dev = (device_id or "").strip()
        used_searches = 0
        extra_limit = 0
        short_code = ""
        quota_requested = False
        requester_name = ""

        # Register device scan if device_id is present
        if clean_dev:
            devices = item.setdefault("devices", {})
            changed = False
            if clean_dev not in devices:
                short_code = cls._generate_short_code(devices)
                devices[clean_dev] = {
                    "first_seen": datetime.now().isoformat(),
                    "search_count": 0,
                    "extra_limit": 0,
                    "short_code": short_code,
                    "quota_requested": False,
                    "requester_name": "",
                    "last_search_at": None,
                    "ip": ip,
                    "user_agent": (user_agent or "")[:120]
                }
                item["total_scans"] = item.get("total_scans", 0) + 1
                changed = True
            else:
                if not devices[clean_dev].get("short_code"):
                    devices[clean_dev]["short_code"] = cls._generate_short_code(devices)
                    changed = True
                short_code = devices[clean_dev]["short_code"]

            if changed:
                cls._save_data(data)

            dev_rec = devices[clean_dev]
            used_searches = int(dev_rec.get("search_count", 0))
            extra_limit = int(dev_rec.get("extra_limit", 0))
            quota_requested = bool(dev_rec.get("quota_requested", False))
            requester_name = dev_rec.get("requester_name", "")

        effective_limit = search_limit + extra_limit
        remaining = max(0, effective_limit - used_searches)
        is_exhausted = remaining <= 0
        s_name = (dev_rec.get("searcher_name", "") if clean_dev else "").strip()
        s_mobile = (dev_rec.get("searcher_mobile", "") if clean_dev else "").strip()
        searcher_registered = bool(s_name and len(s_mobile) >= 10)

        return {
            "valid": True,
            "token": token,
            "title": item.get("title", ""),
            "db_id": item.get("db_id", "default"),
            "db_name": item.get("db_name", ""),
            "assembly": item.get("assembly", ""),
            "valid_until": valid_until_str,
            "valid_until_formatted": item.get("valid_until_formatted", valid_until_str),
            "search_limit": effective_limit,
            "used_searches": used_searches,
            "remaining_searches": remaining,
            "is_exhausted": is_exhausted,
            "device_id": clean_dev,
            "short_code": short_code,
            "searcher_registered": searcher_registered,
            "searcher_name": s_name,
            "searcher_mobile": s_mobile,
            "is_expired": False
        }

    @classmethod
    def register_device_searcher(
        cls,
        token: str,
        device_id: str,
        searcher_name: str,
        searcher_mobile: str,
        ip: Optional[str] = None,
        user_agent: Optional[str] = None
    ) -> Dict[str, Any]:
        """Registers a first-time campaign QR searcher's name & 10-digit mobile number for this device."""
        clean_dev = (device_id or "").strip()
        if not clean_dev:
            raise ValueError("डिवाइस पहचान उपलब्ध नहीं है। कृपया पेज रिफ्रेश करें।")

        clean_name = re.sub(r'\s+', ' ', (searcher_name or "").strip())
        if len(clean_name) < 2:
            raise ValueError("कृपया खोजी का सही नाम (कम से कम 2 अक्षर) दर्ज करें।")
        clean_name = clean_name[:80]

        digits = re.sub(r'\D', '', (searcher_mobile or "").strip())
        if len(digits) > 10:
            digits = digits[-10:]
        if len(digits) != 10 or digits[0] not in "6789":
            raise ValueError("कृपया 10 अंकों का मान्य मोबाइल नंबर दर्ज करें।")

        data = cls._load_data()
        item = data.get("tokens", {}).get(token)
        if not item:
            raise ValueError("अमान्य सर्च लिंक अथवा QR कोड।")
        if not item.get("is_active", True):
            raise ValueError("यह सार्वजनिक सर्च लिंक निष्क्रिय है।")

        devices = item.setdefault("devices", {})
        if clean_dev not in devices:
            devices[clean_dev] = {
                "first_seen": datetime.now().isoformat(),
                "search_count": 0,
                "extra_limit": 0,
                "short_code": cls._generate_short_code(devices),
                "quota_requested": False,
                "requester_name": "",
                "last_search_at": None,
                "ip": ip,
                "user_agent": (user_agent or "")[:120]
            }
            item["total_scans"] = item.get("total_scans", 0) + 1

        dev_rec = devices[clean_dev]
        if not dev_rec.get("short_code"):
            dev_rec["short_code"] = cls._generate_short_code(devices)

        dev_rec["searcher_name"] = clean_name
        dev_rec["searcher_mobile"] = digits
        dev_rec["registered_at"] = datetime.now().isoformat()
        if not dev_rec.get("requester_name"):
            dev_rec["requester_name"] = f"{clean_name} ({digits})"
        if ip:
            dev_rec["ip"] = ip
        if user_agent:
            dev_rec["user_agent"] = user_agent[:120]

        cls._save_data(data)
        return cls.get_public_search_status(token=token, device_id=clean_dev, ip=ip, user_agent=user_agent)

    @classmethod
    def _generate_short_code(cls, devices: Dict[str, Any]) -> str:
        """Generates a unique 4-digit mobile code like M-4821 for easy phone/WhatsApp identification."""
        used_codes = {d.get("short_code") for d in devices.values() if d.get("short_code")}
        for _ in range(50):
            num = 1000 + secrets.randbelow(9000)
            cand = f"M-{num}"
            if cand not in used_codes:
                return cand
        return f"M-{secrets.token_hex(2).upper()}"

    @classmethod
    def _parse_device_label(cls, ua: str) -> str:
        """Extracts a clean Hindi/readable phone model label from User-Agent."""
        u = (ua or "").lower()
        if "iphone" in u or "ipad" in u or "cpu iphone os" in u:
            return "📱 iPhone / iOS"
        if "samsung" in u or "sm-" in u:
            return "📱 Samsung Android"
        if "android" in u:
            return "📱 Android फोन"
        if "windows" in u:
            return "💻 Windows PC"
        return "📱 मोबाइल / ब्राउज़र"

    @classmethod
    def request_device_quota(
        cls,
        token: str,
        device_id: str,
        requester_name: Optional[str] = None,
        ip: Optional[str] = None,
        user_agent: Optional[str] = None
    ) -> Dict[str, Any]:
        """Allows a citizen whose quota is exhausted to send a quota-increase request to Admin."""
        clean_dev = (device_id or "").strip()
        if not clean_dev:
            raise ValueError("डिवाइस पहचान उपलब्ध नहीं है।")

        data = cls._load_data()
        item = data.get("tokens", {}).get(token)
        if not item:
            raise ValueError("सर्च लिंक अमान्य है।")

        devices = item.setdefault("devices", {})
        if clean_dev not in devices:
            devices[clean_dev] = {
                "first_seen": datetime.now().isoformat(),
                "search_count": 0,
                "extra_limit": 0,
                "short_code": cls._generate_short_code(devices),
                "last_search_at": None,
                "ip": ip,
                "user_agent": (user_agent or "")[:120]
            }
        dev_rec = devices[clean_dev]
        if not dev_rec.get("short_code"):
            dev_rec["short_code"] = cls._generate_short_code(devices)

        dev_rec["quota_requested"] = True
        dev_rec["requested_at"] = datetime.now().isoformat()
        if requester_name and requester_name.strip():
            dev_rec["requester_name"] = requester_name.strip()[:60]
        if ip:
            dev_rec["ip"] = ip

        cls._save_data(data)
        return {
            "success": True,
            "short_code": dev_rec["short_code"],
            "message": f"आपका अनुरोध (मोबाइल कोड: {dev_rec['short_code']}) एडमिन को भेज दिया गया है।"
        }

    @classmethod
    def list_devices(cls, token: str = None) -> List[Dict[str, Any]]:
        """Lists all devices that scanned a token, sorted with pending requests and exhausted devices first."""
        target_token = token or cls.MASTER_TOKEN
        data = cls._load_data()
        item = data.get("tokens", {}).get(target_token)
        if not item:
            return []

        base_limit = int(item.get("search_limit", 5))
        devices = item.get("devices", {})
        changed = False
        result = []

        for dev_id, d in devices.items():
            if not d.get("short_code"):
                d["short_code"] = cls._generate_short_code(devices)
                changed = True
            used = int(d.get("search_count", 0))
            extra = int(d.get("extra_limit", 0))
            effective = base_limit + extra
            remaining = max(0, effective - used)
            is_exhausted = remaining <= 0
            req_flag = bool(d.get("quota_requested", False))

            result.append({
                "device_id": dev_id,
                "short_code": d.get("short_code"),
                "searcher_name": d.get("searcher_name", ""),
                "searcher_mobile": d.get("searcher_mobile", ""),
                "requester_name": d.get("requester_name", ""),
                "last_query": d.get("last_query", ""),
                "device_label": cls._parse_device_label(d.get("user_agent", "")),
                "ip": d.get("ip", ""),
                "first_seen": d.get("first_seen", ""),
                "last_search_at": d.get("last_search_at", ""),
                "search_count": used,
                "base_limit": base_limit,
                "extra_limit": extra,
                "effective_limit": effective,
                "remaining_searches": remaining,
                "is_exhausted": is_exhausted,
                "quota_requested": req_flag,
                "requested_at": d.get("requested_at", "")
            })

        if changed:
            cls._save_data(data)

        # Pending requests first, then exhausted, then most recently seen/searched
        result.sort(
            key=lambda x: (
                0 if x["quota_requested"] else (1 if x["is_exhausted"] else 2),
                -(1 if x["last_search_at"] else 0),
                x["last_search_at"] or x["first_seen"] or ""
            ),
        )
        # Keep reverse chronological within each priority group
        pending = sorted([x for x in result if x["quota_requested"]], key=lambda x: x["requested_at"] or "", reverse=True)
        exhausted = sorted([x for x in result if not x["quota_requested"] and x["is_exhausted"]], key=lambda x: x["last_search_at"] or x["first_seen"] or "", reverse=True)
        active = sorted([x for x in result if not x["quota_requested"] and not x["is_exhausted"]], key=lambda x: x["last_search_at"] or x["first_seen"] or "", reverse=True)
        return pending + exhausted + active

    @classmethod
    def update_device_limit(
        cls,
        token: str,
        device_id_or_code: str,
        add_extra: int = 0,
        reset_used: bool = False
    ) -> Dict[str, Any]:
        """Admin-only: Increases search quota or resets count ONLY for one specific mobile device."""
        target = (device_id_or_code or "").strip()
        if not target:
            raise ValueError("कृपया मोबाइल कोड या डिवाइस ID दर्ज करें।")

        data = cls._load_data()
        item = data.get("tokens", {}).get(token)
        if not item:
            raise ValueError("अभियान टोकन नहीं मिला।")

        devices = item.setdefault("devices", {})
        matched_dev_id = None
        if target in devices:
            matched_dev_id = target
        else:
            norm_code = target.upper().replace(" ", "")
            if norm_code.isdigit():
                norm_code = f"M-{norm_code}"
            elif norm_code.startswith("M") and not norm_code.startswith("M-") and norm_code[1:].isdigit():
                norm_code = f"M-{norm_code[1:]}"
            for dev_id, d in devices.items():
                sc = (d.get("short_code") or "").upper()
                if sc == norm_code or sc == target.upper() or dev_id == target:
                    matched_dev_id = dev_id
                    break

        if not matched_dev_id:
            raise ValueError(f"मोबाइल कोड '{target}' से कोई स्कैन किया हुआ डिवाइस नहीं मिला।")

        dev_rec = devices[matched_dev_id]
        base_limit = int(item.get("search_limit", 5))
        if reset_used:
            dev_rec["search_count"] = 0
            dev_rec["searched_fingerprints"] = []

        if add_extra != 0:
            curr_extra = int(dev_rec.get("extra_limit", 0))
            dev_rec["extra_limit"] = max(0, curr_extra + int(add_extra))

        dev_rec["quota_requested"] = False
        dev_rec["approved_at"] = datetime.now().isoformat()
        cls._save_data(data)

        used = int(dev_rec.get("search_count", 0))
        extra = int(dev_rec.get("extra_limit", 0))
        effective = base_limit + extra
        remaining = max(0, effective - used)

        return {
            "success": True,
            "device_id": matched_dev_id,
            "short_code": dev_rec.get("short_code", ""),
            "search_count": used,
            "extra_limit": extra,
            "effective_limit": effective,
            "remaining_searches": remaining,
            "message": f"✅ केवल मोबाइल {dev_rec.get('short_code', matched_dev_id[:8])} की नई सीमा {effective} (शेष: {remaining}) कर दी गई!"
        }

    @classmethod
    def compute_query_fingerprint(
        cls,
        q: Optional[str] = None,
        name: Optional[str] = None,
        relation_name: Optional[str] = None,
        epic_no: Optional[str] = None,
        part_no: Optional[str] = None,
        house_no: Optional[str] = None,
        gender: Optional[str] = None,
        min_age: Optional[int] = None,
        max_age: Optional[int] = None,
    ) -> str:
        """Builds a normalized hash for search filters so repeat/identical queries do not consume extra quota."""
        def _norm(val: Optional[str], strip_all_spaces: bool = False) -> str:
            s = (val or "").strip()
            if not s:
                return ""
            s = re.sub(r"\s+", "" if strip_all_spaces else " ", s)
            return s.lower()

        canonical = "|".join([
            f"q={_norm(q)}",
            f"n={_norm(name)}",
            f"r={_norm(relation_name)}",
            f"e={_norm(epic_no, strip_all_spaces=True)}",
            f"p={_norm(part_no, strip_all_spaces=True)}",
            f"h={_norm(house_no, strip_all_spaces=True)}",
            f"g={_norm(gender)}",
            f"a1={min_age if min_age is not None else ''}",
            f"a2={max_age if max_age is not None else ''}",
        ])
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

    @classmethod
    def record_and_verify_search(
        cls,
        token: str,
        device_id: str,
        ip: Optional[str] = None,
        user_agent: Optional[str] = None,
        search_query: Optional[str] = None,
        query_fingerprint: Optional[str] = None
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Verifies that the device has search quota remaining, increments search count
        ONLY for newly searched queries (repeat/identical queries do not consume extra quota),
        and returns updated remaining quota plus strict token database & assembly binding.
        """
        clean_dev = (device_id or "").strip()
        if not clean_dev:
            return False, {
                "error": "मोबाइल डिवाइस पहचान (Device ID) अनुपलब्ध है। कृपया पेज रिफ्रेश करें।",
                "error_code": "NO_DEVICE_ID"
            }

        data = cls._load_data()
        item = data.get("tokens", {}).get(token)
        if not item:
            return False, {"error": "अमान्य सर्च लिंक।", "error_code": "TOKEN_NOT_FOUND"}

        if not item.get("is_active", True):
            return False, {"error": "यह सार्वजनिक सर्च लिंक निष्क्रिय है।", "error_code": "TOKEN_INACTIVE"}

        # Expiry check
        now = datetime.now()
        try:
            valid_dt = datetime.fromisoformat(item.get("valid_until", ""))
            if now > valid_dt:
                return False, {
                    "error": f"यह सर्च सुविधा {item.get('valid_until_formatted')} को समाप्त हो चुकी है।",
                    "error_code": "TOKEN_EXPIRED"
                }
        except Exception:
            pass

        base_limit = int(item.get("search_limit", 5))
        devices = item.setdefault("devices", {})

        if clean_dev not in devices:
            devices[clean_dev] = {
                "first_seen": datetime.now().isoformat(),
                "search_count": 0,
                "extra_limit": 0,
                "short_code": cls._generate_short_code(devices),
                "quota_requested": False,
                "requester_name": "",
                "last_search_at": None,
                "ip": ip,
                "user_agent": (user_agent or "")[:120]
            }
        dev_record = devices[clean_dev]
        if not dev_record.get("short_code"):
            dev_record["short_code"] = cls._generate_short_code(devices)

        extra_limit = int(dev_record.get("extra_limit", 0))
        effective_limit = base_limit + extra_limit

        searched_fps = dev_record.setdefault("searched_fingerprints", [])
        if not isinstance(searched_fps, list):
            searched_fps = []
            dev_record["searched_fingerprints"] = searched_fps

        is_repeat_query = bool(query_fingerprint and query_fingerprint in searched_fps)
        curr_count = int(dev_record.get("search_count", 0))

        if is_repeat_query:
            dev_record["last_search_at"] = datetime.now().isoformat()
            if ip:
                dev_record["ip"] = ip
            cls._save_data(data)
            new_count = curr_count
        else:
            if curr_count >= effective_limit:
                cls._save_data(data)
                return False, {
                    "error": "आपके मोबाइल की निर्धारित सर्च सीमा पूर्ण हो चुकी है।",
                    "error_code": "SEARCH_LIMIT_EXHAUSTED",
                    "search_limit": effective_limit,
                    "remaining_searches": 0
                }

            # Deduct / increment quota for new distinct search query
            new_count = curr_count + 1
            dev_record["search_count"] = new_count
            dev_record["last_search_at"] = datetime.now().isoformat()
            if search_query and str(search_query).strip():
                dev_record["last_query"] = str(search_query).strip()[:45]
            if query_fingerprint:
                searched_fps.append(query_fingerprint)
                if len(searched_fps) > 200:
                    dev_record["searched_fingerprints"] = searched_fps[-200:]
            if ip:
                dev_record["ip"] = ip
            item["total_searches"] = item.get("total_searches", 0) + 1
            cls._save_data(data)

        remaining = max(0, effective_limit - new_count)
        return True, {
            "token": token,
            "token_entry": item,
            "assembly": item.get("assembly", ""),
            "db_id": item.get("db_id", "default"),
            "db_name": item.get("db_name", ""),
            "title": item.get("title", ""),
            "valid_until_formatted": item.get("valid_until_formatted", ""),
            "base_limit": base_limit,
            "extra_limit": extra_limit,
            "search_limit": effective_limit,
            "used_searches": new_count,
            "remaining_searches": remaining,
            "is_repeat_query": is_repeat_query,
            "short_code": dev_record.get("short_code", ""),
            "searcher_name": dev_record.get("searcher_name", ""),
            "searcher_mobile": dev_record.get("searcher_mobile", ""),
            "device_label": cls._parse_device_label(user_agent or dev_record.get("user_agent", ""))
        }

    @classmethod
    def record_allowed_family_anchors(cls, token: str, device_id: str, voter_ids: List[int]) -> None:
        """Stores unlocked voter IDs from this device's search results so family expansion stays scoped."""
        clean_dev = (device_id or "").strip()
        if not clean_dev or not voter_ids:
            return
        data = cls._load_data()
        item = data.get("tokens", {}).get(token)
        if not item:
            return
        dev_record = item.get("devices", {}).get(clean_dev)
        if not dev_record:
            return
        allowed = dev_record.setdefault("allowed_family_anchors", [])
        if not isinstance(allowed, list):
            allowed = []
        seen = set(int(x) for x in allowed if str(x).isdigit())
        added = False
        for vid in voter_ids:
            try:
                iv = int(vid)
                if iv not in seen:
                    allowed.append(iv)
                    seen.add(iv)
                    added = True
            except Exception:
                continue
        if len(allowed) > 250:
            allowed = allowed[-250:]
        if added:
            dev_record["allowed_family_anchors"] = allowed
            cls._save_data(data)

    @classmethod
    def verify_family_access(cls, token: str, device_id: str, voter_id: int, increment_view: bool = True) -> Tuple[bool, Dict[str, Any]]:
        """Verifies citizen may view family for an anchor voter returned in their search (consumes 0 extra quota)."""
        clean_dev = (device_id or "").strip()
        if not clean_dev:
            return False, {"error": "मोबाइल डिवाइस पहचान अनुपलब्ध है।", "error_code": "NO_DEVICE_ID"}

        data = cls._load_data()
        item = data.get("tokens", {}).get(token)
        if not item:
            return False, {"error": "अमान्य सर्च लिंक।", "error_code": "TOKEN_NOT_FOUND"}
        if not item.get("is_active", True):
            return False, {"error": "यह सार्वजनिक सर्च लिंक निष्क्रिय है।", "error_code": "TOKEN_INACTIVE"}

        try:
            valid_dt = datetime.fromisoformat(item.get("valid_until", ""))
            if datetime.now() > valid_dt:
                return False, {"error": "इस अभियान की समय सीमा समाप्त हो चुकी है।", "error_code": "TOKEN_EXPIRED"}
        except Exception:
            pass

        dev_record = item.get("devices", {}).get(clean_dev)
        if not dev_record:
            return False, {"error": "कृपया पहले मतदाता खोजें।", "error_code": "REGISTRATION_REQUIRED"}

        s_name = (dev_record.get("searcher_name") or "").strip()
        s_mobile = (dev_record.get("searcher_mobile") or "").strip()
        if not (s_name and len(s_mobile) >= 10):
            return False, {"error": "खोज शुरू करने से पहले कृपया अपना नाम और मोबाइल नंबर दर्ज करें।", "error_code": "REGISTRATION_REQUIRED"}

        allowed = {int(x) for x in (dev_record.get("allowed_family_anchors") or []) if str(x).isdigit()}
        if int(voter_id) not in allowed:
            return False, {
                "error": "कृपया पहले मतदाता का नाम खोजें, फिर खोज परिणाम में से उनके परिवार के वोट देखें।",
                "error_code": "FAMILY_ANCHOR_NOT_SEARCHED"
            }

        if increment_view:
            dev_record["family_views_count"] = int(dev_record.get("family_views_count", 0)) + 1
            dev_record["last_family_view_at"] = datetime.now().isoformat()
            cls._save_data(data)

        return True, {
            "token": token,
            "db_id": item.get("db_id") or "default",
            "assembly": item.get("assembly") or "",
            "short_code": dev_record.get("short_code", ""),
            "searcher_name": s_name,
            "searcher_mobile": s_mobile,
        }

    # =========================================================================
    # CAMPAIGN SEARCH AUDIT LOGS (किस खोजी ने किस मतदाता को खोजा + न मिले नाम)
    # =========================================================================

    @classmethod
    def _get_audit_conn(cls) -> sqlite3.Connection:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(AUDIT_DB_PATH), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE IF NOT EXISTS public_search_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT NOT NULL,
                device_id TEXT NOT NULL,
                short_code TEXT,
                searcher_name TEXT,
                searcher_mobile TEXT,
                db_id TEXT,
                db_name TEXT,
                assembly TEXT,
                query_name TEXT,
                query_relation_name TEXT,
                query_epic TEXT,
                query_part_no TEXT,
                query_house_no TEXT,
                query_gender TEXT,
                query_min_age INTEGER,
                query_max_age INTEGER,
                query_summary TEXT,
                total_matches INTEGER DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'not_found',
                matched_voters_json TEXT,
                page_no INTEGER DEFAULT 1,
                ip TEXT,
                device_label TEXT,
                searched_at TEXT NOT NULL
            );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_psl_token_time ON public_search_logs(token, searched_at DESC);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_psl_status ON public_search_logs(status);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_psl_mobile ON public_search_logs(searcher_mobile);")
        conn.commit()
        return conn

    @classmethod
    def log_campaign_search(
        cls,
        token: str,
        device_id: str,
        short_code: str = "",
        searcher_name: str = "",
        searcher_mobile: str = "",
        db_id: str = "default",
        db_name: str = "",
        assembly: str = "",
        q: Optional[str] = None,
        name: Optional[str] = None,
        relation_name: Optional[str] = None,
        epic_no: Optional[str] = None,
        part_no: Optional[str] = None,
        house_no: Optional[str] = None,
        gender: Optional[str] = None,
        min_age: Optional[int] = None,
        max_age: Optional[int] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        total_matches: int = 0,
        page_no: int = 1,
        ip: Optional[str] = None,
        device_label: Optional[str] = None
    ):
        """Persists every campaign search with searcher identity, exact filters, matched voters or not-found status."""
        parts = []
        if q and q.strip():
            parts.append(f"खोज: {q.strip()}")
        if name and name.strip():
            parts.append(f"नाम: {name.strip()}")
        if relation_name and relation_name.strip():
            parts.append(f"पिता/पति: {relation_name.strip()}")
        if epic_no and epic_no.strip():
            parts.append(f"EPIC: {epic_no.strip().upper()}")
        if part_no and part_no.strip():
            parts.append(f"भाग: {part_no.strip()}")
        if house_no and house_no.strip():
            parts.append(f"मकान: {house_no.strip()}")
        if gender and gender != "all" and gender.strip():
            parts.append(f"लिंग: {gender.strip()}")
        if min_age or max_age:
            parts.append(f"आयु: {min_age or '18'}-{max_age or '120'}")
        query_summary = " | ".join(parts)

        matched_list = []
        for r in (records or [])[:15]:
            matched_list.append({
                "id": r.get("id"),
                "serial_no": r.get("serial_no"),
                "name": r.get("name", ""),
                "relation_type": r.get("relation_type", "पिता"),
                "relation_name": r.get("relation_name", ""),
                "epic_no": r.get("epic_no", ""),
                "part_no": r.get("part_no", ""),
                "house_no": r.get("house_no", ""),
                "age": r.get("age"),
                "gender": r.get("gender", ""),
                "polling_station": r.get("polling_station", "")
            })

        status_val = "found" if int(total_matches or 0) > 0 else "not_found"
        now_iso = datetime.now().isoformat()

        conn = cls._get_audit_conn()
        try:
            conn.execute("""
                INSERT INTO public_search_logs (
                    token, device_id, short_code, searcher_name, searcher_mobile,
                    db_id, db_name, assembly, query_name, query_relation_name,
                    query_epic, query_part_no, query_house_no, query_gender,
                    query_min_age, query_max_age, query_summary, total_matches,
                    status, matched_voters_json, page_no, ip, device_label, searched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                token,
                (device_id or "").strip(),
                short_code or "",
                (searcher_name or "").strip(),
                (searcher_mobile or "").strip(),
                db_id or "default",
                db_name or "",
                assembly or "",
                (name or q or "").strip(),
                (relation_name or "").strip(),
                (epic_no or "").strip().upper(),
                (part_no or "").strip(),
                (house_no or "").strip(),
                (gender or "").strip(),
                min_age,
                max_age,
                query_summary,
                int(total_matches or 0),
                status_val,
                json.dumps(matched_list, ensure_ascii=False),
                int(page_no or 1),
                ip or "",
                device_label or "",
                now_iso
            ))
            conn.commit()
        finally:
            conn.close()

    @classmethod
    def log_campaign_family_view(
        cls,
        token: str,
        device_id: str,
        short_code: str = "",
        searcher_name: str = "",
        searcher_mobile: str = "",
        db_id: str = "default",
        db_name: str = "",
        assembly: str = "",
        anchor_voter: Optional[Dict[str, Any]] = None,
        same_part_count: int = 0,
        cross_part_count: int = 0,
        family_members: Optional[List[Dict[str, Any]]] = None,
        ip: Optional[str] = None,
        device_label: Optional[str] = None,
    ):
        """Logs when a searcher opens 'परिवार के सभी वोट दिखाओ' for any voter in the audit trail."""
        anchor = anchor_voter or {}
        anchor_name = (anchor.get("name") or "").strip()
        anchor_rel = (anchor.get("relation_name") or "").strip()
        anchor_part = str(anchor.get("part_no") or "").strip()
        anchor_serial = anchor.get("serial_no")
        anchor_house = str(anchor.get("house_no") or "").strip()
        anchor_epic = (anchor.get("epic_no") or "").strip().upper()
        total_fam = int(same_part_count or 0) + int(cross_part_count or 0)

        query_summary = (
            f"👨‍👩‍👧‍👦 परिवार देखा: {anchor_name or '--'} "
            f"(भाग {anchor_part or '-'}, क्र० {anchor_serial or '-'}) • {total_fam} सदस्य"
        )

        snap_list: List[Dict[str, Any]] = []
        seen_snap: set = set()
        for src in ([anchor] + list(family_members or [])):
            sid = src.get("id")
            if sid and sid in seen_snap:
                continue
            if sid:
                seen_snap.add(sid)
            snap_list.append({
                "id": sid,
                "serial_no": src.get("serial_no"),
                "name": src.get("name", ""),
                "relation_type": src.get("relation_type", "पिता"),
                "relation_name": src.get("relation_name", ""),
                "epic_no": src.get("epic_no", ""),
                "part_no": src.get("part_no", ""),
                "house_no": src.get("house_no", ""),
                "age": src.get("age"),
                "gender": src.get("gender", ""),
                "polling_station": src.get("polling_station", ""),
                "is_anchor": (sid == anchor.get("id")) if sid else (len(snap_list) == 0),
                "family_role": src.get("family_role", ""),
            })
            if len(snap_list) >= 15:
                break

        now_iso = datetime.now().isoformat()
        conn = cls._get_audit_conn()
        try:
            conn.execute("""
                INSERT INTO public_search_logs (
                    token, device_id, short_code, searcher_name, searcher_mobile,
                    db_id, db_name, assembly, query_name, query_relation_name,
                    query_epic, query_part_no, query_house_no, query_gender,
                    query_min_age, query_max_age, query_summary, total_matches,
                    status, matched_voters_json, page_no, ip, device_label, searched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                token,
                (device_id or "").strip(),
                short_code or "",
                (searcher_name or "").strip(),
                (searcher_mobile or "").strip(),
                db_id or "default",
                db_name or "",
                assembly or anchor.get("assembly") or "",
                anchor_name,
                anchor_rel,
                anchor_epic,
                anchor_part,
                anchor_house,
                (anchor.get("gender") or "").strip(),
                None,
                None,
                query_summary,
                total_fam,
                "family_view",
                json.dumps(snap_list, ensure_ascii=False),
                1,
                ip or "",
                device_label or "",
                now_iso,
            ))
            conn.commit()
        finally:
            conn.close()

    @classmethod
    def get_campaign_search_logs(
        cls,
        token: Optional[str] = None,
        status: str = "all",
        search: str = "",
        page: int = 1,
        limit: int = 50
    ) -> Dict[str, Any]:
        """Admin query for organized campaign search logs, stats, and aggregated not-found names."""
        target_token = (token or cls.MASTER_TOKEN).strip()
        is_all_tokens = target_token.lower() == "all"
        tokens_map = cls._load_data().get("tokens", {})

        conn = cls._get_audit_conn()
        try:
            cur = conn.cursor()

            base_token_sql = "1=1" if is_all_tokens else "token = ?"
            base_token_params: List[Any] = [] if is_all_tokens else [target_token]

            # Overall stats for this campaign token (or all campaigns)
            cur.execute(f"""
                SELECT
                    COUNT(*) AS total_searches,
                    SUM(CASE WHEN status = 'found' THEN 1 ELSE 0 END) AS found_count,
                    SUM(CASE WHEN status = 'not_found' THEN 1 ELSE 0 END) AS not_found_count,
                    SUM(CASE WHEN status = 'family_view' THEN 1 ELSE 0 END) AS family_views_count,
                    COUNT(DISTINCT COALESCE(NULLIF(searcher_mobile, ''), device_id)) AS unique_searchers
                FROM public_search_logs
                WHERE {base_token_sql};
            """, base_token_params)
            srow = cur.fetchone()
            stats = {
                "total_searches": int(srow["total_searches"] or 0),
                "found_count": int(srow["found_count"] or 0),
                "not_found_count": int(srow["not_found_count"] or 0),
                "family_views_count": int(srow["family_views_count"] or 0),
                "unique_searchers": int(srow["unique_searchers"] or 0)
            }

            where_clauses = [] if is_all_tokens else ["token = ?"]
            params: List[Any] = [] if is_all_tokens else [target_token]
            if status in ("found", "not_found", "family_view"):
                where_clauses.append("status = ?")
                params.append(status)

            q = (search or "").strip()
            if q:
                like_q = f"%{q}%"
                where_clauses.append(
                    "(searcher_name LIKE ? OR searcher_mobile LIKE ? OR short_code LIKE ? "
                    "OR query_name LIKE ? OR query_relation_name LIKE ? OR query_epic LIKE ? "
                    "OR query_summary LIKE ? OR matched_voters_json LIKE ? OR assembly LIKE ?)"
                )
                params.extend([like_q] * 9)

            where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"
            cur.execute(f"SELECT COUNT(*) FROM public_search_logs WHERE {where_sql};", params)
            filtered_total = int(cur.fetchone()[0] or 0)

            offset = max(0, (max(1, page) - 1) * limit)
            cur.execute(f"""
                SELECT * FROM public_search_logs
                WHERE {where_sql}
                ORDER BY id DESC
                LIMIT ? OFFSET ?;
            """, params + [limit, offset])

            logs = []
            for row in cur.fetchall():
                d = dict(row)
                try:
                    d["matched_voters"] = json.loads(d.get("matched_voters_json") or "[]")
                except Exception:
                    d["matched_voters"] = []
                d.pop("matched_voters_json", None)
                tok_info = tokens_map.get(d.get("token", ""), {})
                d["campaign_title"] = tok_info.get("title") or d.get("assembly") or d.get("token", "")
                logs.append(d)

            # Aggregated Not-Found summary for Admin quick review
            nf_where = "status = 'not_found'" if is_all_tokens else "token = ? AND status = 'not_found'"
            cur.execute(f"""
                SELECT query_summary, query_name, query_relation_name, query_epic, query_part_no,
                       COUNT(*) AS search_count, MAX(searched_at) AS last_searched_at,
                       GROUP_CONCAT(DISTINCT COALESCE(NULLIF(searcher_name, ''), short_code, 'अज्ञात') || CASE WHEN searcher_mobile != '' THEN ' (' || searcher_mobile || ')' ELSE '' END) AS searchers
                FROM public_search_logs
                WHERE {nf_where}
                GROUP BY query_summary
                ORDER BY last_searched_at DESC
                LIMIT 100;
            """, base_token_params)
            not_found_summary = [dict(r) for r in cur.fetchall()]

            return {
                "success": True,
                "stats": stats,
                "total": filtered_total,
                "page": max(1, page),
                "limit": limit,
                "total_pages": max(1, (filtered_total + limit - 1) // limit),
                "logs": logs,
                "not_found_summary": not_found_summary
            }
        finally:
            conn.close()

    @classmethod
    def export_campaign_search_logs_excel(
        cls,
        output_path: str,
        token: Optional[str] = None,
        status: str = "all",
        search: str = ""
    ) -> str:
        """Generates a 2-sheet Excel report: (1) All Search Logs, (2) Not-Found Names."""
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment

        res = cls.get_campaign_search_logs(token=token, status=status, search=search, page=1, limit=5000)
        logs = res.get("logs", [])
        nf_summary = res.get("not_found_summary", [])

        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "खोज इतिहास (Search Audit)"

        headers1 = ["क्र०", "दिनांक व समय", "मोबाइल कोड", "खोजी का नाम", "मोबाइल नंबर", "विधान सभा", "खोज विवरण", "परिणाम", "कुल मिले", "मिले मतदाता (नाम / पिता-पति / EPIC / भाग)"]
        ws1.append(headers1)
        hdr_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
        hdr_font = Font(bold=True, color="FFFFFF", size=11)
        for col_idx in range(1, len(headers1) + 1):
            c = ws1.cell(row=1, column=col_idx)
            c.fill = hdr_fill
            c.font = hdr_font
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        for idx, item in enumerate(logs, start=1):
            st = item.get("status")
            matched_txt = " ; ".join([
                f"{mv.get('name', '')} ({mv.get('relation_type', 'पिता')}: {mv.get('relation_name', '')}, EPIC: {mv.get('epic_no', '')}, भाग: {mv.get('part_no', '')}, क्र०: {mv.get('serial_no', '')})"
                for mv in item.get("matched_voters", [])
            ]) if st in ("found", "family_view") else "❌ सूची में नहीं मिला"
            status_hi = "👨‍👩‍👧‍👦 परिवार देखा" if st == "family_view" else ("✅ मिला" if st == "found" else "❌ नहीं मिला")
            ts_str = (item.get("searched_at") or "").replace("T", " ")[:19]
            ws1.append([
                idx, ts_str, item.get("short_code", ""), item.get("searcher_name", "") or "—",
                item.get("searcher_mobile", "") or "—", item.get("assembly", ""),
                item.get("query_summary", ""), status_hi, item.get("total_matches", 0), matched_txt
            ])

        widths1 = [6, 20, 12, 22, 14, 22, 34, 14, 10, 55]
        for ci, w in enumerate(widths1, start=1):
            ws1.column_dimensions[openpyxl.utils.get_column_letter(ci)].width = w

        ws2 = wb.create_sheet(title="न मिले नाम (Not Found)")
        headers2 = ["क्र०", "न मिला हुआ खोज विवरण", "खोजा गया नाम", "पिता/पति का नाम", "EPIC नं०", "भाग", "खोज संख्या", "अंतिम खोज समय", "खोजी (नाम व मोबाइल)"]
        ws2.append(headers2)
        nf_fill = PatternFill(start_color="991B1B", end_color="991B1B", fill_type="solid")
        for col_idx in range(1, len(headers2) + 1):
            c = ws2.cell(row=1, column=col_idx)
            c.fill = nf_fill
            c.font = hdr_font
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        for idx, nf in enumerate(nf_summary, start=1):
            ts_str = (nf.get("last_searched_at") or "").replace("T", " ")[:19]
            ws2.append([
                idx, nf.get("query_summary", ""), nf.get("query_name", ""),
                nf.get("query_relation_name", ""), nf.get("query_epic", ""),
                nf.get("query_part_no", ""), nf.get("search_count", 1),
                ts_str, nf.get("searchers", "")
            ])

        widths2 = [6, 36, 22, 22, 15, 10, 12, 20, 36]
        for ci, w in enumerate(widths2, start=1):
            ws2.column_dimensions[openpyxl.utils.get_column_letter(ci)].width = w

        wb.save(output_path)
        return output_path

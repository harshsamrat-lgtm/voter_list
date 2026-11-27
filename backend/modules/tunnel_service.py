"""
Unified Tunnel Manager Service for Online Voter Search Portal.
Supports both Ngrok (Permanent Static Domain) and Cloudflare Quick Tunnel.
Includes Autonomous Self-Healing Watchdog (Zero-Manual-Refresh on Internet Tripping)
and pipe drainer to eliminate OS buffer deadlocks.
"""

import os
import sys
import re
import time
import json
import socket
import subprocess
import threading
import urllib.request
from pathlib import Path
from typing import Dict, Any, Optional, List

BASE_DIR = Path(__file__).resolve().parent.parent.parent
CLOUDFLARED_EXE = BASE_DIR / "cloudflared.exe"
NGROK_EXE = BASE_DIR / "ngrok.exe"
OUTPUT_DIR = BASE_DIR / "outputs"
CONFIG_FILE = BASE_DIR / "data" / "tunnel_config.json"


class TunnelService:
    _lock = threading.Lock()
    _process: Optional[subprocess.Popen] = None
    _current_url: Optional[str] = None
    _current_provider: str = "ngrok"
    _is_online: bool = False
    _last_started: Optional[float] = None
    _log_history: List[str] = []
    _watchdog_started: bool = False
    _reader_thread: Optional[threading.Thread] = None

    @classmethod
    def get_config(cls) -> Dict[str, Any]:
        """Reads tunnel configuration from disk."""
        default_cfg = {
            "provider": "ngrok" if NGROK_EXE.exists() else "cloudflare",
            "ngrok_authtoken": "",
            "ngrok_domain": ""
        }
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                default_cfg.update(data)
            except Exception:
                pass
        return default_cfg

    @classmethod
    def save_config(cls, provider: str, ngrok_authtoken: Optional[str] = None, ngrok_domain: Optional[str] = None) -> Dict[str, Any]:
        """Saves tunnel configuration to disk."""
        cfg = cls.get_config()
        cfg["provider"] = provider or cfg.get("provider", "ngrok")
        if ngrok_authtoken is not None:
            cfg["ngrok_authtoken"] = ngrok_authtoken.strip()
        if ngrok_domain is not None:
            cfg["ngrok_domain"] = ngrok_domain.strip().replace("https://", "").replace("http://", "").rstrip("/")

        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        return cfg

    @classmethod
    def get_local_ip(cls) -> str:
        """Finds the local network IPv4 address for WiFi access fallback."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "127.0.0.1"

    @classmethod
    def is_internet_available(cls) -> bool:
        """Fast check whether outbound internet connectivity is working."""
        for host in ("8.8.8.8", "1.1.1.1"):
            try:
                s = socket.create_connection((host, 53), timeout=1.5)
                s.close()
                return True
            except Exception:
                continue
        return False

    @classmethod
    def is_process_alive(cls) -> bool:
        """Returns True if the child process is actively running."""
        return cls._process is not None and cls._process.poll() is None

    @classmethod
    def is_tunnel_healthy(cls) -> bool:
        """
        Verifies that the active tunnel is truly up, connected to gateway, and ready to accept traffic.
        Does NOT just check if OS process is running.
        """
        if not cls.is_process_alive() or not cls._current_url:
            return False

        if cls._current_provider == "ngrok":
            try:
                req = urllib.request.Request(
                    "http://127.0.0.1:4040/api/tunnels",
                    headers={"ngrok-skip-browser-warning": "true", "User-Agent": "TunnelHealthCheck"}
                )
                with urllib.request.urlopen(req, timeout=1.8) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode())
                        tunnels = data.get("tunnels", [])
                        return len(tunnels) > 0
            except Exception:
                return False
            return False
        elif cls._current_provider == "cloudflare":
            return cls.is_process_alive()

        return False

    @classmethod
    def read_saved_link(cls) -> Optional[str]:
        """Reads latest online link from file if it exists."""
        link_file = OUTPUT_DIR / "latest_online_link.txt"
        if link_file.exists():
            try:
                txt = link_file.read_text(encoding="utf-8").strip()
                if txt.startswith("https://"):
                    return txt
            except Exception:
                pass
        return None

    @classmethod
    def get_tunnel_url(cls) -> Optional[str]:
        """Returns current online tunnel base URL if available."""
        if cls._current_url and cls._is_online:
            return cls._current_url
        saved = cls.read_saved_link()
        if saved:
            return saved
        try:
            status = cls.get_status(auto_start=False)
            return status.get("url") or status.get("portal_url")
        except Exception:
            return None

    @classmethod
    def _format_search_url(cls, base_url: str) -> str:
        """Formats the search portal URL, automatically adding ngrok warning bypass param if using ngrok."""
        clean = base_url.rstrip("/")
        if "ngrok" in clean:
            return f"{clean}/search?ngrok-skip-browser-warning=true"
        return f"{clean}/search"

    @classmethod
    def get_status(cls, auto_start: bool = True) -> Dict[str, Any]:
        """
        Returns the current live tunnel status.
        If tunnel process died or is unhealthy, attempts auto-start if auto_start=True.
        """
        cfg = cls.get_config()
        provider = cfg.get("provider", "ngrok")

        with cls._lock:
            # Check if active tunnel is healthy and working
            if cls.is_tunnel_healthy():
                cls._is_online = True
                search_url = cls._format_search_url(cls._current_url)
                return {
                    "status": "success",
                    "is_online": True,
                    "provider": cls._current_provider,
                    "tunnel_url": cls._current_url,
                    "search_url": search_url,
                    "qr_endpoint": f"/api/portal-qr?url={search_url}",
                    "mode": f"{cls._current_provider}_tunnel",
                    "is_static_domain": bool(cfg.get("ngrok_domain")) if cls._current_provider == "ngrok" else False,
                    "auto_reconnect": True,
                    "uptime_seconds": int(time.time() - (cls._last_started or time.time()))
                }

            # If auto_start is requested and internet is up, start or revive
            if auto_start and cls.is_internet_available():
                return cls._start_tunnel_locked(timeout=18, force=False)

            # If not running, check if saved link exists
            saved_url = cls.read_saved_link()
            if saved_url:
                search_url = cls._format_search_url(saved_url)
                return {
                    "status": "reconnecting" if cls.is_internet_available() else "offline",
                    "is_online": False,
                    "provider": provider,
                    "tunnel_url": saved_url,
                    "search_url": search_url,
                    "qr_endpoint": f"/api/portal-qr?url={search_url}",
                    "mode": f"{provider}_tunnel",
                    "auto_reconnect": True,
                    "message": "इंटरनेट ट्रिप हुआ है; स्वतः पुनः कनेक्ट हो रहा है..." if cls.is_internet_available() else "इंटरनेट कनेक्शन प्रतीक्षारत..."
                }

            # Fallback to local network IP
            local_ip = cls.get_local_ip()
            local_url = f"http://{local_ip}:8000"
            search_url = f"{local_url}/search"
            return {
                "status": "fallback",
                "is_online": False,
                "provider": provider,
                "tunnel_url": local_url,
                "search_url": search_url,
                "qr_endpoint": f"/api/portal-qr?url={search_url}",
                "mode": "local_network",
                "auto_reconnect": True
            }

    @classmethod
    def refresh_tunnel(cls) -> Dict[str, Any]:
        """Forcibly restarts the active tunnel."""
        with cls._lock:
            return cls._start_tunnel_locked(timeout=25, force=True)

    @classmethod
    def save_config_and_restart(cls, provider: str, ngrok_authtoken: Optional[str] = None, ngrok_domain: Optional[str] = None) -> Dict[str, Any]:
        """Saves configuration and restarts tunnel."""
        cls.save_config(provider, ngrok_authtoken, ngrok_domain)
        with cls._lock:
            return cls._start_tunnel_locked(timeout=25, force=True)

    @classmethod
    def _save_link_and_assets(cls, found_url: str, is_static: bool = False):
        """Saves online link to files and generates QR code image."""
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        link_file = OUTPUT_DIR / "latest_online_link.txt"
        link_file.write_text(found_url, encoding="utf-8")

        search_url = cls._format_search_url(found_url)

        # Update WhatsApp text file
        wa_message = (
            "🇮🇳 *मतदाता सेवा — ऑनलाइन वोटर सर्च पोर्टल* 🇮🇳\n\n"
            "निर्वाचक नामावली (वोटर लिस्ट) में अपना व अपने पूरे परिवार का नाम, भाग संख्या, व क्रम संख्या आसानी से खोजें:\n\n"
            f"🔗 *वेब लिंक:* {search_url}\n\n"
            "📱 बिना किसी ऐप के सीधे मोबाइल ब्राउज़र में खोलें और 1 सेकंड में अपनी डिजिटल मतदाता पर्ची देखें!"
        )
        wa_file = OUTPUT_DIR / "whatsapp_share_info.txt"
        wa_file.write_text(wa_message, encoding="utf-8")

        # Generate QR code PNG
        try:
            import qrcode
            qr = qrcode.QRCode(border=1)
            qr.add_data(search_url)
            qr.make(fit=True)
            qr_png = OUTPUT_DIR / "voter_search_qr.png"
            qr.make_image(fill_color="black", back_color="white").save(str(qr_png))
        except Exception:
            pass

    @classmethod
    def _start_stdout_drainer(cls, proc: subprocess.Popen):
        """
        CRITICAL FIX FOR WINDOWS: Continuously reads child process stdout in background.
        Prevents Windows OS pipe buffer (4KB/64KB) from filling up and freezing ngrok.exe!
        """
        def drain():
            try:
                for line in iter(proc.stdout.readline, ''):
                    if not line:
                        break
                    clean = line.strip()
                    if clean:
                        cls._log_history.append(clean)
                        if len(cls._log_history) > 60:
                            cls._log_history.pop(0)
            except Exception:
                pass
            finally:
                try:
                    if proc.stdout:
                        proc.stdout.close()
                except Exception:
                    pass

        t = threading.Thread(target=drain, daemon=True, name="TunnelStdoutDrainer")
        t.start()
        cls._reader_thread = t

    @classmethod
    def _kill_stale_ngrok(cls):
        """Terminates any orphaned ngrok.exe processes so port 4040 and the static domain stay conflict-free."""
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/IM", "ngrok.exe"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5
                )
            else:
                subprocess.run(
                    ["pkill", "-f", "ngrok"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5
                )
            time.sleep(0.6)
        except Exception:
            pass

    @classmethod
    def stop_tunnel(cls):
        """Stops the active tunnel process cleanly (called on server shutdown)."""
        with cls._lock:
            if cls._process is not None:
                try:
                    cls._process.terminate()
                    cls._process.wait(timeout=2)
                except Exception:
                    try:
                        cls._process.kill()
                    except Exception:
                        pass
                cls._process = None
            cls._current_url = None
            cls._is_online = False

    @classmethod
    def _start_tunnel_locked(cls, timeout: int = 20, force: bool = False) -> Dict[str, Any]:
        """Internal worker method under lock. Safely stops old process and creates a fresh tunnel."""
        # Terminate any existing process tracked by this server instance
        if cls._process is not None:
            try:
                cls._process.terminate()
                cls._process.wait(timeout=2)
            except Exception:
                try:
                    cls._process.kill()
                except Exception:
                    pass
            cls._process = None
            cls._current_url = None
            cls._is_online = False

        cls._log_history.clear()

        cfg = cls.get_config()
        provider = cfg.get("provider", "ngrok")
        cls._current_provider = provider

        # -------------------------------------------------------------
        # 1. NGROK PROVIDER (PERMANENT STATIC DOMAIN)
        # -------------------------------------------------------------
        if provider == "ngrok":
            # Kill any orphaned ngrok.exe processes from prior runs to prevent ERR_NGROK_6030 / port 4040 conflicts
            cls._kill_stale_ngrok()
            if not NGROK_EXE.exists():
                local_ip = cls.get_local_ip()
                local_url = f"http://{local_ip}:8000"
                return {
                    "status": "warning",
                    "is_online": False,
                    "provider": "ngrok",
                    "tunnel_url": local_url,
                    "search_url": f"{local_url}/search",
                    "message": "ngrok.exe सर्वर पर नहीं मिला।",
                    "mode": "local_network"
                }

            authtoken = cfg.get("ngrok_authtoken", "").strip()
            domain = cfg.get("ngrok_domain", "").strip()

            if not authtoken:
                local_ip = cls.get_local_ip()
                local_url = f"http://{local_ip}:8000"
                return {
                    "status": "needs_auth",
                    "is_online": False,
                    "provider": "ngrok",
                    "tunnel_url": local_url,
                    "search_url": f"{local_url}/search",
                    "qr_endpoint": f"/api/portal-qr?url={local_url}/search",
                    "mode": "local_network",
                    "message": "कृपया Ngrok Authtoken दर्ज करें। (dashboard.ngrok.com से 1 सेकंड में मुफ़्त प्राप्त करें)"
                }

            cmd = [str(NGROK_EXE), "http"]
            if domain:
                clean_dom = domain.replace("https://", "").replace("http://", "").rstrip("/")
                cmd.extend(["--url", clean_dom])
            cmd.extend(["--authtoken", authtoken, "8000", "--log=stdout"])

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(BASE_DIR),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace"
                )
                cls._process = proc
                cls._last_started = time.time()

                # Start continuous background drainer to prevent pipe deadlocks
                cls._start_stdout_drainer(proc)

                found_url = None
                start_t = time.time()

                while time.time() - start_t < timeout:
                    if proc.poll() is not None:
                        break

                    # 1. Check local ngrok inspect API
                    try:
                        req = urllib.request.Request(
                            "http://127.0.0.1:4040/api/tunnels",
                            headers={"ngrok-skip-browser-warning": "true", "User-Agent": "TunnelChecker"}
                        )
                        with urllib.request.urlopen(req, timeout=1.0) as resp:
                            if resp.status == 200:
                                t_data = json.loads(resp.read().decode())
                                for t in t_data.get("tunnels", []):
                                    pu = t.get("public_url", "")
                                    if pu.startswith("https://"):
                                        found_url = pu
                                        break
                                if found_url:
                                    break
                    except Exception:
                        pass

                    # 2. Check in memory log lines from drainer
                    for l in reversed(cls._log_history[-15:]):
                        m = re.search(r'url=(https://[a-zA-Z0-9.-]+\.ngrok[a-zA-Z0-9.-]*)', l)
                        if m:
                            found_url = m.group(1).strip()
                            break
                    if found_url:
                        break

                    time.sleep(0.4)

                if found_url:
                    # Confirm child ngrok process did not immediately exit with an error (e.g. ERR_NGROK_6030)
                    time.sleep(0.35)
                    if proc.poll() is not None:
                        found_url = None

                if found_url:
                    cls._current_url = found_url
                    cls._is_online = True
                    cls._save_link_and_assets(found_url, is_static=bool(domain))
                    print(f"[TUNNEL] Ngrok Live: {found_url}")
                    search_url = cls._format_search_url(found_url)
                    return {
                        "status": "success",
                        "is_online": True,
                        "provider": "ngrok",
                        "tunnel_url": found_url,
                        "search_url": search_url,
                        "qr_endpoint": f"/api/portal-qr?url={search_url}",
                        "mode": "ngrok_tunnel",
                        "is_static_domain": bool(domain),
                        "auto_reconnect": True,
                        "message": "Ngrok स्थायी टनल सफलतापूर्वक सक्रिय है (इंटरनेट ट्रिपिंग पर भी लिंक नहीं बदलेगा)!"
                    }
                else:
                    last_err = cls._log_history[-1] if cls._log_history else "Process exited or timed out"
                    err_msg = f"Ngrok टनल शुरू नहीं हो सका: {last_err[:160]}"
                    print(f"[TUNNEL] {err_msg}")
                    local_ip = cls.get_local_ip()
                    local_url = f"http://{local_ip}:8000"
                    return {
                        "status": "error",
                        "is_online": False,
                        "provider": "ngrok",
                        "tunnel_url": local_url,
                        "search_url": f"{local_url}/search",
                        "qr_endpoint": f"/api/portal-qr?url={local_url}/search",
                        "mode": "local_network",
                        "auto_reconnect": True,
                        "message": err_msg
                    }
            except Exception as e:
                print(f"[TUNNEL] Error starting ngrok: {e}")

        # -------------------------------------------------------------
        # 2. CLOUDFLARE PROVIDER (QUICK TUNNEL)
        # -------------------------------------------------------------
        elif provider == "cloudflare":
            if not CLOUDFLARED_EXE.exists():
                local_ip = cls.get_local_ip()
                local_url = f"http://{local_ip}:8000"
                return {
                    "status": "warning",
                    "is_online": False,
                    "provider": "cloudflare",
                    "tunnel_url": local_url,
                    "search_url": f"{local_url}/search",
                    "message": "cloudflared.exe not found on server",
                    "mode": "local_network"
                }

            cmd = [str(CLOUDFLARED_EXE), "tunnel", "--url", "http://127.0.0.1:8000"]
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(BASE_DIR),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace"
                )
                cls._process = proc
                cls._last_started = time.time()
                cls._start_stdout_drainer(proc)

                found_url = None
                start_t = time.time()
                while time.time() - start_t < timeout:
                    if proc.poll() is not None:
                        break
                    for l in reversed(cls._log_history[-15:]):
                        m = re.search(r'(https://[a-zA-Z0-9-]+\.trycloudflare\.com)', l)
                        if m:
                            found_url = m.group(1).strip()
                            break
                    if found_url:
                        break
                    time.sleep(0.3)

                if found_url:
                    cls._current_url = found_url
                    cls._is_online = True
                    cls._save_link_and_assets(found_url, is_static=False)
                    print(f"[TUNNEL] Fresh Cloudflare Tunnel Live: {found_url}")
                    return {
                        "status": "success",
                        "is_online": True,
                        "provider": "cloudflare",
                        "tunnel_url": found_url,
                        "search_url": f"{found_url.rstrip('/')}/search",
                        "qr_endpoint": f"/api/portal-qr?url={found_url.rstrip('/')}/search",
                        "mode": "cloudflare_tunnel",
                        "auto_reconnect": True,
                        "message": "नया Cloudflare टनल सक्रिय हो गया है।"
                    }
            except Exception as e:
                print(f"[TUNNEL] Error starting cloudflared: {e}")

        # Fallback to local network IP
        local_ip = cls.get_local_ip()
        local_url = f"http://{local_ip}:8000"
        return {
            "status": "fallback",
            "is_online": False,
            "provider": provider,
            "tunnel_url": local_url,
            "search_url": f"{local_url}/search",
            "qr_endpoint": f"/api/portal-qr?url={local_url}/search",
            "mode": "local_network",
            "auto_reconnect": True,
            "message": "ऑनलाइन टनल प्राप्त नहीं हो सका; स्थानीय नेटवर्क लिंक सक्रिय है।"
        }

    # =========================================================================
    # AUTONOMOUS SELF-HEALING WATCHDOG ENGINE
    # =========================================================================
    @classmethod
    def start_watchdog(cls):
        """Starts the background self-healing watchdog daemon thread."""
        with cls._lock:
            if cls._watchdog_started:
                return
            cls._watchdog_started = True

        t = threading.Thread(target=cls._watchdog_loop, daemon=True, name="TunnelAutonomousWatchdog")
        t.start()
        print("[TUNNEL WATCHDOG] 🛡️ Autonomous Self-Healing Tunnel Watchdog started.")

    @classmethod
    def _watchdog_loop(cls):
        """
        Autonomous background loop that monitors internet and tunnel health.
        When internet trips and restores, it automatically revives the tunnel without ANY user action!
        """
        # Brief initial sleep to let backend initialize
        time.sleep(2)

        while True:
            try:
                cfg = cls.get_config()
                provider = cfg.get("provider", "ngrok")

                # If provider is ngrok but not configured with token, wait
                if provider == "ngrok" and not cfg.get("ngrok_authtoken"):
                    time.sleep(4)
                    continue

                internet_up = cls.is_internet_available()

                if not internet_up:
                    # Internet is currently tripped/offline
                    if cls._is_online:
                        print("[TUNNEL WATCHDOG] ⚠️ इंटरनेट कनेक्शन ड्रॉप/ट्रिप हुआ! टनल स्थिति: अस्थायी रूप से ऑफलाइन")
                        cls._is_online = False
                    time.sleep(3)
                    continue

                # Internet is UP! Now verify if tunnel is healthy and working
                healthy = cls.is_tunnel_healthy()

                if not healthy:
                    # Internet is back, but tunnel is down or frozen from the trip!
                    print("[TUNNEL WATCHDOG] 🔄 इंटरनेट सक्रिय है परंतु टनल डिस्कनेक्ट है। स्वतः पुनः कनेक्ट (Auto-Healing) किया जा रहा है...")
                    with cls._lock:
                        res = cls._start_tunnel_locked(timeout=16, force=True)
                    if res.get("is_online"):
                        print(f"[TUNNEL WATCHDOG] ✅ टनल सफलतापूर्वक स्वतः रीस्टोर हो गया: {res.get('search_url')}")
                    else:
                        print(f"[TUNNEL WATCHDOG] ⏳ पुनः प्रयास जारी... ({res.get('message', 'reconnecting')})")
                    time.sleep(4)
                else:
                    cls._is_online = True
                    time.sleep(5)

            except Exception as e:
                print(f"[TUNNEL WATCHDOG] Watchdog error: {e}")
                time.sleep(4)


# Watchdog is started cleanly on FastAPI @app.on_event("startup") in backend/main.py
# so importing helper modules in CLI/test scripts does not spawn duplicate ngrok tunnels.

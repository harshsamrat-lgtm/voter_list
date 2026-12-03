"""
Admin License Manager Tool for UP Voter Seva.
Usage:
  python scripts/manage_license.py hwid
  python scripts/manage_license.py generate "Client Name" --days 365 [--hwid HWID-XXXX-XXXX-XXXX]
  python scripts/manage_license.py verify "UPVOTER-..."
  python scripts/manage_license.py status
"""

import sys
import os
import argparse

# Add parent directory to sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.modules.license_guard import LicenseGuard, LICENSE_FEATURES, ALL_FEATURE_KEYS


def _format_edition_label(edition: str) -> str:
    return "सीमित संस्करण (Restricted Edition)" if edition == "restricted" else "पूर्ण संस्करण (Full Edition)"


def _print_feature_summary(disabled_features):
    if not disabled_features:
        print("• सुविधाएँ            : सभी सुविधाएँ चालू (All Features Enabled)")
        return
    print(f"• प्रतिबंधित सुविधाएँ ({len(disabled_features)}):")
    for fkey in disabled_features:
        meta = LICENSE_FEATURES.get(fkey, {})
        print(f"   ⛔ {fkey}: {meta.get('label', fkey)}")


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')

    parser = argparse.ArgumentParser(description="UP Voter Seva - License & Security Key Manager")
    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    # Command: hwid
    subparsers.add_parser("hwid", help="Show this machine's Hardware ID (HWID)")

    # Command: features
    subparsers.add_parser("features", help="List all controllable license feature keys")

    # Command: generate
    gen_parser = subparsers.add_parser("generate", help="Generate a new security/license key")
    gen_parser.add_argument("client", type=str, help="Client or Operator name")
    gen_parser.add_argument("--days", type=int, default=365, help="Validity in days (default: 365)")
    gen_parser.add_argument("--hwid", type=str, default=None, help="Lock key to specific Machine HWID (optional)")
    gen_parser.add_argument("--notes", type=str, default="", help="Optional notes or district/city")
    gen_parser.add_argument(
        "--edition",
        type=str,
        choices=["full", "restricted"],
        default="full",
        help="License edition: 'full' (all features) or 'restricted' (blocks 12 restricted features, enables DB Upload)"
    )
    gen_parser.add_argument(
        "--disable",
        type=str,
        nargs="*",
        default=None,
        help="Optional explicit feature keys to disable (comma-separated or space-separated). Defaults to all 12 restricted features when --edition restricted."
    )

    # Command: verify
    verify_parser = subparsers.add_parser("verify", help="Verify and decode a license key")
    verify_parser.add_argument("key", type=str, help="The UPVOTER-... license key string")

    # Command: status
    subparsers.add_parser("status", help="Check current local machine license status")

    # Command: activate
    act_parser = subparsers.add_parser("activate", help="Activate this machine with a license key")
    act_parser.add_argument("key", type=str, help="The license key to activate")

    args = parser.parse_args()

    if args.command == "hwid":
        hwid = LicenseGuard.get_machine_hwid()
        print("\n" + "=" * 50)
        print(f"🖥️  इस कंप्यूटर की मशीन पहचान (Machine HWID):")
        print(f"👉  {hwid}")
        print("=" * 50 + "\n")

    elif args.command == "features":
        print("\n" + "=" * 60)
        print("🧩  नियंत्रण योग्य लाइसेंस सुविधा कुंजियाँ (Controllable Features):")
        print("=" * 60)
        for idx, fkey in enumerate(ALL_FEATURE_KEYS, start=1):
            meta = LICENSE_FEATURES[fkey]
            print(f"{idx:2d}. {fkey:<22} -> {meta['label']}")
        print("=" * 60 + "\n")

    elif args.command == "generate":
        disabled_list = None
        if args.disable is not None:
            parsed = []
            for item in args.disable:
                for part in str(item).split(","):
                    p = part.strip()
                    if p:
                        parsed.append(p)
            disabled_list = parsed

        key = LicenseGuard.generate_key(
            client_name=args.client,
            expiry_days=args.days,
            hwid=args.hwid,
            notes=args.notes,
            edition=args.edition,
            disabled_features=disabled_list,
        )
        ok, payload, _ = LicenseGuard.decode_key(key)
        ed = payload.get("ed", "full") if ok and payload else args.edition
        df = payload.get("df", []) if ok and payload else []

        print("\n" + "=" * 64)
        print("🔑  सफलतापूर्वक नई लाइसेंस/सिक्योरिटी की तैयार हो गई:")
        print("=" * 64)
        print(f"📌  ग्राहक/ऑपरेटर  : {args.client}")
        print(f"🛡️   संस्करण (Edition): {_format_edition_label(ed)}")
        print(f"⏳  वैधता अवधि    : {args.days} दिन")
        print(f"🔒  HWID लॉक      : {args.hwid or 'ANY (पहले एक्टिवेट करने वाले PC पर स्वतः लॉक)'}")
        _print_feature_summary(df)
        print("-" * 64)
        print(f"👉  लाइसेंस की    : {key}")
        print("=" * 64 + "\n")

    elif args.command == "verify":
        ok, payload, msg = LicenseGuard.decode_key(args.key)
        if ok and payload:
            ed = payload.get("ed", "full")
            df = payload.get("df", [])
            print("\n✅  लाइसेंस की मान्य (Valid) है:")
            print(f"• ग्राहक             : {payload.get('c')}")
            print(f"• संस्करण            : {_format_edition_label(ed)}")
            print(f"• समाप्ति तिथि       : {payload.get('e')}")
            print(f"• मशीन लॉक          : {payload.get('h')}")
            print(f"• नोट्स              : {payload.get('n', '')}")
            _print_feature_summary(df)
            print()
        else:
            print(f"\n❌  लाइसेंस अमान्य: {msg}\n")

    elif args.command == "status":
        st = LicenseGuard.get_license_status()
        print("\n" + "=" * 56)
        print("📋  स्थानीय कंप्यूटर लाइसेंस स्थिति (Status):")
        print("=" * 56)
        print(f"• सक्रिय (Activated) : {'हाँ (YES)' if st['is_activated'] else 'नहीं (NO)'}")
        print(f"• स्थिति (Status)    : {st['status']}")
        print(f"• संस्करण (Edition)  : {_format_edition_label(st.get('edition', 'full'))}")
        print(f"• ग्राहक का नाम      : {st.get('client_name') or 'N/A'}")
        print(f"• समाप्ति तिथि       : {st.get('expiry_date') or 'N/A'}")
        print(f"• शेष दिन            : {st.get('days_remaining')} दिन")
        print(f"• इस PC का HWID      : {st['hwid']}")
        print(f"• संदेश              : {st['message']}")
        _print_feature_summary(st.get("disabled_features", []))
        print("=" * 56 + "\n")

    elif args.command == "activate":
        ok, msg = LicenseGuard.activate_license(args.key)
        if ok:
            print(f"\n✅ {msg}\n")
        else:
            print(f"\n❌ एक्टिवेशन विफल: {msg}\n")

    else:
        parser.print_help()


if __name__ == "__main__":
    main()

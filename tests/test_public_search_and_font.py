"""
Comprehensive test script for:
1. Font compilation without [Errno 13] Permission denied.
2. Public Vidhan Sabha Search QR Code Engine:
   - Creation with fixed cutoff date & search quota per device.
   - Public info retrieval with live remaining search count.
   - Query execution strictly restricted to the specified assembly.
   - Quota decrement per search.
   - Limit exhaustion enforcement.
   - Caste / demographic data redaction for privacy.
"""

import sys
import os
from pathlib import Path
from datetime import datetime, timedelta

# Add project root to sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from backend.main import (
    api_admin_public_search_assemblies,
    api_admin_public_search_create,
    api_admin_public_search_list,
    api_public_search_info,
    api_public_search_query,
    CreatePublicSearchTokenRequest
)
from backend.modules.font_studio_service import FontStudioService
from backend.modules.public_search_manager import PublicSearchManager
from starlette.requests import Request

def make_dummy_request(path="/", headers=None, client_ip="127.0.0.1", port=8000):
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [(k.lower().encode("latin1"), v.encode("latin1")) for k, v in (headers or {}).items()],
        "server": ("127.0.0.1", port),
        "client": (client_ip, 12345),
        "query_string": b"",
    }
    return Request(scope)

def test_font_compilation_no_permission_error():
    print("--- 1. Testing Font Compilation ---")
    res = FontStudioService.compile_custom_font()
    assert res.get("success") is True, f"Font compile failed: {res}"
    print(f"✅ Font compiled successfully: version={res.get('version')}, glyphs={res.get('compiled_glyphs')}")


def test_public_vidhan_sabha_search_engine():
    print("\n--- 2. Testing Public Vidhan Sabha Search Engine ---")

    # Step A: Check Assemblies for default DB
    resp = api_admin_public_search_assemblies(db_id="default")
    assert resp.get("status") == "success", f"Assemblies fetch failed: {resp}"
    assemblies = resp.get("assemblies", [])
    print(f"✅ Available Assemblies: {assemblies}")
    target_assembly = assemblies[0] if assemblies else "गुन्नौर"

    # Step B: Create a token with limit=3 and expiry=tomorrow
    tomorrow = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
    create_payload = CreatePublicSearchTokenRequest(
        db_id="default",
        assembly=target_assembly,
        valid_until=tomorrow,
        search_limit=3,
        title=f"{target_assembly} पब्लिक टेस्ट सर्च"
    )
    req = make_dummy_request(headers={"x-admin-token": "up_voter_sec_2026"})
    resp = api_admin_public_search_create(create_payload, req)
    assert resp.get("status") == "success", f"Create token failed: {resp}"
    token_data = resp["token"]
    token = token_data["token"]
    assert token.startswith("pst_"), f"Invalid token format: {token}"
    assert "qr_code" in token_data and token_data["qr_code"].startswith("data:image/png;base64,"), "QR Code not generated"
    print(f"✅ Created Token: {token} for assembly: {target_assembly}, limit=3, expires={tomorrow}")

    # Step C: Public unauthenticated info query
    test_device_1 = "mobile_device_alpha_99"
    req_pub = make_dummy_request(client_ip="192.168.1.50")
    info = api_public_search_info(req_pub, token=token, device_id=test_device_1)
    assert info["valid"] is True
    assert info["assembly"] == target_assembly
    assert info["remaining_searches"] == 3
    assert info["search_limit"] == 3
    print(f"✅ Initial mobile screen status: Remaining = {info['remaining_searches']} / {info['search_limit']}")

    # Step D: Execute Search 1
    res1 = api_public_search_query(req_pub, token=token, device_id=test_device_1, q="राम")
    assert not isinstance(res1, dict) or "error" not in res1 or "records" in res1
    if hasattr(res1, "body"):
        import json
        res1 = json.loads(res1.body.decode("utf-8"))
    assert res1["remaining_searches"] == 2, f"Expected 2 remaining, got {res1.get('remaining_searches')}"
    print(f"✅ Search 1 successful: Found {len(res1.get('records', []))} records. Remaining quota: {res1['remaining_searches']} / 3")

    # Verify Caste Redaction
    for r in res1.get("records", []):
        assert r.get("caste_key") is None, f"Caste key not redacted: {r.get('caste_key')}"
        assert r.get("is_muslim") == 0, f"Muslim status not redacted"
        assert r.get("assembly") == target_assembly, f"Record not from target assembly: {r.get('assembly')}"
    print("✅ Verified: Sensitive caste and demographic columns are strictly redacted for public searchers.")
    print(f"✅ Verified: Results are strictly locked to {target_assembly}.")

    # Step E: Execute Search 2
    res2 = api_public_search_query(req_pub, token=token, device_id=test_device_1, q="कुमार")
    assert res2["remaining_searches"] == 1, f"Expected 1 remaining, got {res2.get('remaining_searches')}"
    print(f"✅ Search 2 successful: Remaining quota: {res2['remaining_searches']} / 3")

    # Step F: Execute Search 3 (Final allowed search)
    res3 = api_public_search_query(req_pub, token=token, device_id=test_device_1, q="देवी")
    assert res3["remaining_searches"] == 0, f"Expected 0 remaining, got {res3.get('remaining_searches')}"
    print(f"✅ Search 3 successful: Remaining quota: {res3['remaining_searches']} / 3 (Quota Exhausted!)")

    # Step G: Execute Search 4 (Exceeds quota -> Must be rejected with HTTP 403!)
    res4 = api_public_search_query(req_pub, token=token, device_id=test_device_1, q="सिंह")
    assert hasattr(res4, "status_code") and res4.status_code == 403
    import json
    blocked_data = json.loads(res4.body.decode("utf-8"))
    assert blocked_data.get("error_code") == "SEARCH_LIMIT_EXHAUSTED" or blocked_data.get("error_code") == "LIMIT_EXCEEDED"
    print(f"✅ Search 4 correctly BLOCKED: {blocked_data.get('error')}")

    # Step H: Verify Another Device Has Its Own Independent 3-Search Quota
    test_device_2 = "mobile_device_beta_88"
    req_pub2 = make_dummy_request(client_ip="192.168.1.51")
    info2 = api_public_search_info(req_pub2, token=token, device_id=test_device_2)
    assert info2["remaining_searches"] == 3, f"Device 2 should have full 3 searches, got {info2['remaining_searches']}"
    print(f"✅ Device 2 has independent remaining quota: {info2['remaining_searches']} / 3")

    # Step I: List tokens check
    req_list = make_dummy_request(headers={"x-admin-token": "up_voter_sec_2026"})
    resp_list = api_admin_public_search_list(req_list)
    tokens_list = resp_list.get("tokens", [])
    found = next((t for t in tokens_list if t["token"] == token), None)
    assert found is not None
    assert found["total_searches"] == 3
    assert found["unique_devices"] == 2
    print(f"✅ Admin Token List verified: total_searches={found['total_searches']}, unique_devices={found['unique_devices']}")

    # Clean up test token
    PublicSearchManager.delete_token(token)
    print("✅ Cleaned up test token.")

if __name__ == "__main__":
    test_font_compilation_no_permission_error()
    test_public_vidhan_sabha_search_engine()
    print("\n🎉 ALL UNIT AND INTEGRATION TESTS PASSED 100%!")

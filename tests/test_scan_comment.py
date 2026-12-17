import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from scan_comment import render

def sample():
    return {
      "target": {"display": "example.org", "host": "example.org", "kind": "domain"},
      "scanned_at": "2026-01-01T00:00:00Z", "duration_ms": 123,
      "resolved_ips": ["192.0.2.1"],
      "conflicts": [{"section": "ip_intelligence", "field": "city", "ip-api": "A", "ipwho.is": "B"}],
      "sections": {
        "dns": {"status": "ok", "data": {"dnssec_ds_or_dnskey_present": True, "records": {
            "A": {"agree": True, "cloudflare": {"answers": [{"data": "192.0.2.1"}]}}}}},
        "tls": {"status": "ok", "data": {"host": "example.org", "protocol": "TLSv1.3",
            "chain_verified": True, "issuer": {"organizationName": "CA", "commonName": "X1"},
            "not_after": "2027-01-01", "days_until_expiry": 365, "san_dns": ["example.org"]}},
        "http": {"status": "ok", "data": {"https": {"chain": [{"url": "https://example.org/", "status": 200}], "final": {}}}},
        "ports": {"status": "ok", "data": {"ip": "192.0.2.1", "checked": 20,
            "open": [{"port": 443, "service": "https"}], "all": []}},
        "certificate_transparency": {"status": "ok", "data": {"certificates": 3, "unique_names": 2,
            "latest_not_after": "2027-01-01", "subdomains": ["www.example.org"]}},
        "email_security": {"status": "ok", "data": {"mx": [], "spf": ["v=spf1 -all"],
            "dmarc": ["v=DMARC1; p=reject; rua=mailto:someone@example.com"],
            "dmarc_issue": "Duplicate DMARC records: receivers ignore the policy",
            "verdict": {"spf": True, "dmarc": False, "dkim_any_selector": False}}},
        "blocklists": {"status": "ok", "data": {"results": [
            {"list": "zen.spamhaus.org", "listed": False, "status": "inconclusive", "codes": ["127.255.255.254"]},
            {"list": "bl.spamcop.net", "listed": False, "status": "not_listed", "codes": []}]}},
      }}

def test_detailed_comment():
    out = render(sample(), [{"target": "example.org", "file": "20260101-example-org.json"}])
    assert "https://unaveragetech.github.io/PagesXcrawler/scan.html?file=20260101-example-org.json" in out
    assert "github.io//" not in out
    assert "192.0.2.1" in out and "TLSv1.3" in out and "365 days" in out
    assert "443/https" in out and "www.example.org" in out and "[200]" in out
    assert "Duplicate DMARC" in out and "inconclusive" in out
    assert "someone@example.com" not in out and "[email redacted]" in out
    assert "ip-api=A vs ipwho.is=B" in out

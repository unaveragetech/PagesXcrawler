import json, sys, unittest
from unittest import mock
sys.path.insert(0, ".")
import scanner

class Normalize(unittest.TestCase):
    def test_domain(self):
        t = scanner.normalize_target("Example.COM.")
        self.assertEqual((t["kind"], t["host"]), ("domain", "example.com"))
    def test_url_port_path(self):
        t = scanner.normalize_target("https://sub.example.com:8443/x?y=1")
        self.assertEqual((t["host"], t["port"], t["scheme"]), ("sub.example.com", 8443, "https"))
    def test_host_port(self):
        self.assertEqual(scanner.normalize_target("example.com:8080")["port"], 8080)
    def test_ipv4_ipv6(self):
        self.assertEqual(scanner.normalize_target("1.1.1.1")["kind"], "ipv4")
        self.assertEqual(scanner.normalize_target("[2606:4700:4700::1111]:443")["kind"], "ipv6")
        self.assertEqual(scanner.normalize_target("2606:4700:4700::1111")["port"], None)
    def test_idna(self):
        t = scanner.normalize_target("münchen.de")
        self.assertTrue(t["host"].startswith("xn--")); self.assertEqual(t["display"], "münchen.de")
    def test_invalid(self):
        for bad in ("", "localhost", "not a domain", "http://", "-bad-.com"):
            with self.assertRaises(ValueError): scanner.normalize_target(bad)

class Safety(unittest.TestCase):
    def test_private_blocked(self):
        for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "192.168.1.1"):
            r = scanner.scan(ip)
            self.assertIn("blocked", r, ip)
    def test_domain_resolving_private_blocked(self):
        fake_dns = {"section": "dns", "status": "ok", "data": {"records": {
            "A": {"cloudflare": {"answers": [{"data": "10.1.2.3"}]}}}, "conflicts": []}}
        with mock.patch.object(scanner, "dns_section", return_value=fake_dns):
            r = scanner.scan("evil.example.com")
        self.assertIn("blocked", r)

class MockedScan(unittest.TestCase):
    def test_sections_and_conflicts(self):
        def fake_json(url, timeout=8, headers=None):
            if "dns-query" in url or "dns.google" in url:
                return {"Status": 0, "AD": True, "Answer": [
                    {"name": "example.com", "type": 1, "TTL": 60, "data": "93.184.216.34"}]}, None, 1.0
            if "rdap.org" in url:
                return {"ldhName": "example.com", "status": ["active"], "events": [],
                        "entities": [], "nameservers": []}, None, 1.0
            if "ip-api" in url:
                return {"countryCode": "US", "city": "Norwell", "as": "AS15133 Edgecast"}, None, 1.0
            if "ipwho.is" in url:
                return {"country_code": "US", "city": "Norwell",
                        "connection": {"asn": 15133, "org": "Edgecast"}}, None, 1.0
            if "peeringdb" in url:
                return {"data": [{"name": "Edgecast", "info_type": "Content"}]}, None, 1.0
            if "crt.sh" in url:
                return [{"name_value": "www.example.com", "issuer_name": "Test CA",
                         "not_after": "2030-01-01"}], None, 1.0
            return {}, None, 1.0
        def fake_get(url, timeout=8, headers=None, max_bytes=2_000_000, method="GET"):
            return {"status": 200, "url": url, "headers": {"Server": "nginx"},
                    "body": b"<title>Hi</title>", "ms": 1.0, "error": None}
        with mock.patch.object(scanner, "http_json", side_effect=fake_json), \
             mock.patch.object(scanner, "http_get", side_effect=fake_get), \
             mock.patch.object(scanner, "http_probe", return_value={
                 "chain": [{"url": "https://example.com/", "status": 200, "ms": 1}],
                 "final": {"status": 200, "title": "Hi", "headers": {},
                           "security_headers": {}, "meta": {}, "tech_hints": []}}), \
             mock.patch.object(scanner, "tls_section", return_value={
                 "section": "tls", "status": "ok", "data": {"host": "example.com"}}), \
             mock.patch.object(scanner, "port_section", return_value={
                 "section": "ports", "status": "ok", "data": {"open": []}}), \
             mock.patch("socket.gethostbyaddr", return_value=("host.example", [], [])):
            r = scanner.scan("example.com")
        self.assertEqual(r["schema"], "pagesxcrawler-scan/2")
        self.assertEqual(r["resolved_ips"], ["93.184.216.34"])
        for s in ("dns", "rdap", "ip_intelligence", "http",
                  "certificate_transparency", "email_security", "blocklists"):
            self.assertIn(s, r["sections"], s)
        self.assertEqual(r["sections"]["ip_intelligence"]["data"]["asn"], 15133)
        json.dumps(r)  # fully serializable

class DnsblCodes(unittest.TestCase):
    def test_error_codes_inconclusive_not_listed(self):
        for code in ("127.255.255.252", "127.255.255.253",
                     "127.255.255.254", "127.255.255.255"):
            status, note = scanner.interpret_dnsbl([code])
            self.assertEqual(status, "inconclusive", code)
            self.assertIn("not a listing", note)
    def test_real_listing_codes(self):
        for code in ("127.0.0.2", "127.0.0.4", "127.0.1.2"):
            self.assertEqual(scanner.interpret_dnsbl([code])[0], "listed")
    def test_listing_wins_over_error_code(self):
        self.assertEqual(scanner.interpret_dnsbl(
            ["127.255.255.254", "127.0.0.2"])[0], "listed")
    def test_empty_and_garbage(self):
        self.assertEqual(scanner.interpret_dnsbl([])[0], "not_listed")
        self.assertEqual(scanner.interpret_dnsbl(["203.0.113.9"])[0],
                         "inconclusive")
        self.assertEqual(scanner.interpret_dnsbl([], "timeout")[0],
                         "inconclusive")
    def test_section_reports_inconclusive(self):
        def fake_doh(name, rtype, resolver=0):
            code = "127.255.255.254" if "spamhaus" in name or \
                "abuseat" in name else None
            return {"answers": [{"data": code}] if code else [],
                    "error": None}
        with mock.patch.object(scanner, "doh_query", side_effect=fake_doh):
            data = scanner.blocklist_section("104.21.68.27")["data"]
        self.assertEqual(data["listed_on"], [])
        self.assertEqual(sorted(data["inconclusive_on"]),
                         ["cbl.abuseat.org", "zen.spamhaus.org"])

class EmailSecurity(unittest.TestCase):
    def run_email(self, txt_map):
        def fake_doh(name, rtype, resolver=0):
            vals = txt_map(name)
            return {"answers": [{"data": f'"{v}"'} for v in vals],
                    "error": None}
        dns = {"records": {"TXT": {"cloudflare": {"answers": [
            {"data": '"v=spf1 -all"'}]}}, "MX": {"cloudflare": {"answers": []}}}}
        with mock.patch.object(scanner, "doh_query", side_effect=fake_doh):
            return scanner.email_section("example.com", dns)["data"]
    def test_dkim_wildcard_not_found(self):
        # every selector incl. the random probe answers v=DKIM1; p=
        data = self.run_email(lambda n: ["v=DKIM1; p="]
                              if "_domainkey" in n else
                              ["v=DMARC1; p=reject"] if "_dmarc" in n else [])
        self.assertTrue(data["dkim_wildcard"])
        self.assertEqual(data["dkim_selectors_found"], {})
        self.assertFalse(data["verdict"]["dkim_any_selector"])
    def test_dkim_real_selector_and_empty_revoked(self):
        def txt_map(n):
            if n.startswith("google._domainkey"):
                return ["v=DKIM1; k=rsa; p=MIGfMA0GCSqGSIb3"]
            if n.startswith("default._domainkey"):
                return ["v=DKIM1; p="]
            if "_dmarc" in n:
                return ["v=DMARC1; p=reject"]
            return []
        data = self.run_email(txt_map)
        self.assertFalse(data["dkim_wildcard"])
        self.assertIn("google", data["dkim_selectors_found"])
        self.assertIn("default", data["dkim_empty_or_revoked"])
        self.assertTrue(data["verdict"]["dkim_any_selector"])
    def test_duplicate_dmarc_invalid(self):
        data = self.run_email(lambda n: ["v=DMARC1; p=reject",
                                         "v=DMARC1; p=none"]
                              if "_dmarc" in n else [])
        self.assertFalse(data["dmarc_valid"])
        self.assertFalse(data["verdict"]["dmarc"])
        self.assertIn("multiple DMARC", data["dmarc_issue"])
    def test_single_dmarc_valid(self):
        data = self.run_email(lambda n: ["v=DMARC1; p=reject"]
                              if "_dmarc" in n else [])
        self.assertTrue(data["dmarc_valid"])
        self.assertIsNone(data["dmarc_issue"])
        self.assertTrue(data["verdict"]["dmarc"])

if __name__ == "__main__":
    unittest.main()

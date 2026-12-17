#!/usr/bin/env python3
"""PagesXcrawler deep scanner: any IP or domain, many sources, cross-checked.

Stdlib only. Every section records its source, status and timing; a failing
source is recorded, never fatal. Public targets only unless --allow-private.
"""
import argparse, base64, concurrent.futures, hashlib, ipaddress, json, os, re
import socket, ssl, sys, time
from datetime import datetime, timezone
from urllib.parse import urlparse, quote
import urllib.request, urllib.error

UA = "PagesXcrawler-Scanner/2.0 (+https://github.com/unaveragetech/PagesXcrawler)"
TIMEOUT = 8

def now(): return datetime.now(timezone.utc).isoformat()
def ms(t): return round((time.time()-t)*1000, 1)

def http_get(url, timeout=TIMEOUT, headers=None, max_bytes=2_000_000, method="GET"):
    req = urllib.request.Request(url, method=method,
        headers={"User-Agent": UA, "Accept": "*/*", **(headers or {})})
    t = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(max_bytes)
            return {"status": r.status, "url": r.geturl(),
                    "headers": dict(r.headers.items()), "body": body,
                    "ms": ms(t), "error": None}
    except urllib.error.HTTPError as e:
        try: body = e.read(max_bytes)
        except Exception: body = b""
        return {"status": e.code, "url": e.geturl(),
                "headers": dict(e.headers.items()) if e.headers else {},
                "body": body, "ms": ms(t), "error": None}
    except Exception as e:
        return {"status": None, "url": url, "headers": {}, "body": b"",
                "ms": ms(t), "error": f"{type(e).__name__}: {e}"}

def http_json(url, timeout=TIMEOUT, headers=None):
    r = http_get(url, timeout, headers)
    if r["error"]: return None, r["error"], r["ms"]
    try: return json.loads(r["body"].decode("utf-8", "replace")), None, r["ms"]
    except Exception as e: return None, f"bad JSON (HTTP {r['status']}): {e}", r["ms"]

class Section:
    def __init__(self, name, source):
        self.name, self.source, self.t = name, source, time.time()
    def done(self, data, status="ok", error=None):
        return {"section": self.name, "source": self.source, "status": status,
                "ms": ms(self.t), "error": error, "data": data}

# ---------------------------------------------------------------- input ----
def normalize_target(raw):
    """Return dict(kind=domain|ipv4|ipv6, host, display, port, scheme, path)."""
    s = (raw or "").strip().strip("<>\"'")
    if not s: raise ValueError("empty target")
    scheme = path = None; port = None
    if "://" in s:
        u = urlparse(s); scheme, path = u.scheme.lower(), u.path or "/"
        host, port = u.hostname, u.port
        if not host: raise ValueError(f"no host in {raw!r}")
    else:
        host = s.split("/")[0].split("?")[0].split("#")[0]
        if host.startswith("[") and "]" in host:            # [v6]:port
            h, _, rest = host[1:].partition("]")
            host = h
            if rest.startswith(":") and rest[1:].isdigit(): port = int(rest[1:])
        elif host.count(":") == 1 and host.rsplit(":",1)[1].isdigit():
            host, p = host.rsplit(":", 1); port = int(p)
    host = host.strip().rstrip(".").lower()
    if "@" in host: host = host.rsplit("@", 1)[1]
    try:
        ip = ipaddress.ip_address(host)
        return {"kind": "ipv6" if ip.version == 6 else "ipv4", "host": str(ip),
                "display": str(ip), "port": port, "scheme": scheme,
                "path": path, "ip": ip}
    except ValueError:
        pass
    if not re.fullmatch(r"[a-z0-9_\-\.]+", host.encode("idna").decode()
                        if any(ord(c) > 127 for c in host) else host):
        # try IDNA; reject spaces/underscores-only junk below
        pass
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except Exception:
        raise ValueError(f"invalid domain: {raw!r}")
    labels = ascii_host.split(".")
    if len(labels) < 2 or any(not l or l.startswith("-") or l.endswith("-")
                              or not re.fullmatch(r"[a-z0-9\-]+", l) for l in labels):
        raise ValueError(f"invalid domain: {raw!r} (need a registrable-looking name)")
    return {"kind": "domain", "host": ascii_host,
            "display": host if host != ascii_host else ascii_host,
            "punycode": ascii_host if host != ascii_host else None,
            "port": port, "scheme": scheme, "path": path, "ip": None}

def is_public_ip(ip):
    return not (ip.is_private or ip.is_loopback or ip.is_reserved or
                ip.is_link_local or ip.is_multicast or ip.is_unspecified)

# ------------------------------------------------------------------ DNS ----
DOH = [("Cloudflare DoH", "https://cloudflare-dns.com/dns-query"),
       ("Google DoH", "https://dns.google/resolve")]
RTYPES = {1:"A",2:"NS",5:"CNAME",6:"SOA",15:"MX",16:"TXT",28:"AAAA",
          33:"SRV",43:"DS",46:"RRSIG",48:"DNSKEY",257:"CAA",65:"HTTPS",64:"SVCB"}

def doh_query(name, rtype, resolver=0):
    src, base = DOH[resolver]
    url = f"{base}?name={quote(name)}&type={rtype}&do=1"
    data, err, t = http_json(url, headers={"Accept": "application/dns-json"})
    if err or not data: return {"source": src, "error": err or "empty", "ms": t}
    ans = [{"name": a.get("name","").rstrip("."), "type": RTYPES.get(a.get("type"), a.get("type")),
            "ttl": a.get("TTL"), "data": a.get("data","").rstrip(".") if rtype in
            ("NS","CNAME","MX","PTR") else a.get("data","")}
           for a in data.get("Answer", []) if a.get("type") != 46]  # drop RRSIG
    return {"source": src, "status_code": data.get("Status"),
            "authenticated_data": data.get("AD"), "answers": ans, "ms": t,
            "authority": [a.get("data","") for a in data.get("Authority", [])]}

def dns_section(host):
    sec = Section("dns", "Cloudflare DoH + Google DoH (cross-check)")
    types = ["A","AAAA","CNAME","MX","NS","TXT","SOA","CAA","SRV","HTTPS","DS","DNSKEY"]
    records, conflicts = {}, []
    def one(rt):
        a, b = doh_query(host, rt, 0), doh_query(host, rt, 1)
        norm = lambda v: v.strip().strip('"').lower().rstrip(".")
        sa = sorted(norm(x["data"]) for x in a.get("answers", []))
        sb = sorted(norm(x["data"]) for x in b.get("answers", []))
        return rt, a, b, sa, sb
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        for rt, a, b, sa, sb in ex.map(one, types):
            if sa or sb or a.get("error"):
                records[rt] = {"cloudflare": a, "google": b,
                               "agree": sa == sb}
                if sa != sb and sa and sb:
                    conflicts.append({"type": rt, "cloudflare": sa, "google": sb})
    dnssec = bool(records.get("DS", {}).get("cloudflare", {}).get("answers")) or \
             bool(records.get("DNSKEY", {}).get("cloudflare", {}).get("answers"))
    ad = any(v.get("cloudflare", {}).get("authenticated_data")
             for v in records.values())
    return sec.done({"records": records, "conflicts": conflicts,
                     "dnssec_ds_or_dnskey_present": dnssec,
                     "resolver_authenticated_data_flag": ad})

def resolve_ips(host, dns_data=None):
    ips = []
    if dns_data:
        for rt in ("A", "AAAA"):
            for a in dns_data["records"].get(rt, {}).get("cloudflare", {}).get("answers", []):
                ips.append(a["data"])
    if not ips:
        try:
            for fam, *_ , sa in socket.getaddrinfo(host, None):
                ips.append(sa[0])
        except Exception: pass
    out = []
    for i in ips:
        try:
            ip = ipaddress.ip_address(i)
            if str(ip) not in out: out.append(str(ip))
        except ValueError: pass
    return out

def reverse_dns(ip):
    sec = Section("reverse_dns", "PTR via DoH + system resolver")
    name = ipaddress.ip_address(ip).reverse_pointer
    ptr = doh_query(name, "PTR", 0)
    sysname = None
    try: sysname = socket.gethostbyaddr(ip)[0]
    except Exception as e: sysname = f"({type(e).__name__})"
    return sec.done({"ptr_query": name, "doh": ptr, "system_resolver": sysname})

# ----------------------------------------------------------------- RDAP ----
def rdap_section(target):
    sec = Section("rdap", "rdap.org (IANA bootstrap redirect)")
    kind = "domain" if target["kind"] == "domain" else "ip"
    data, err, t = http_json(f"https://rdap.org/{kind}/{quote(target['host'])}",
                             timeout=12, headers={"Accept": "application/rdap+json"})
    if err or not data:
        return sec.done(None, "error", err or "no data")
    def evts(d):
        return {e.get("eventAction"): e.get("eventDate") for e in d.get("events", [])}
    entities = []
    for e in data.get("entities", []):
        name = None
        for item in (e.get("vcardArray") or [None, []])[1]:
            if item and item[0] in ("fn", "org"): name = item[3]
        entities.append({"roles": e.get("roles"), "name": name,
                         "handle": e.get("handle")})
    out = {"handle": data.get("handle"), "ldh_name": data.get("ldhName"),
           "status": data.get("status"), "events": evts(data),
           "entities": entities,
           "nameservers": [n.get("ldhName") for n in data.get("nameservers", [])],
           "secure_dns": data.get("secureDNS"),
           "start_address": data.get("startAddress"),
           "end_address": data.get("endAddress"),
           "ip_version": data.get("ipVersion"), "country": data.get("country"),
           "name": data.get("name"), "type": data.get("type"),
           "port43_whois": data.get("port43")}
    return sec.done(out)

# ------------------------------------------------------------- IP intel ----
def ip_intel(ip):
    sec = Section("ip_intelligence",
                  "ip-api.com + ipwho.is + RDAP + PeeringDB (cross-check)")
    sources = {}
    d, e, _ = http_json(f"http://ip-api.com/json/{ip}?fields=status,country,"
                        "countryCode,regionName,city,zip,lat,lon,timezone,isp,org,"
                        "as,asname,reverse,mobile,proxy,hosting,query")
    sources["ip-api"] = d or {"error": e}
    d2, e2, _ = http_json(f"https://ipwho.is/{ip}")
    if d2:
        sources["ipwho.is"] = {k: d2.get(k) for k in
            ("country","country_code","region","city","latitude","longitude",
             "timezone","isp","org","asn","connection","success","message")}
        if isinstance(sources["ipwho.is"].get("connection"), dict):
            c = sources["ipwho.is"]["connection"]
            sources["ipwho.is"]["asn"] = c.get("asn")
            sources["ipwho.is"]["org"] = c.get("org") or c.get("isp")
    else:
        sources["ipwho.is"] = {"error": e2}
    asn = None
    m = re.search(r"AS(\d+)", str(sources["ip-api"].get("as", ""))) \
        if isinstance(sources["ip-api"], dict) else None
    if m: asn = int(m.group(1))
    elif isinstance(sources.get("ipwho.is"), dict) and sources["ipwho.is"].get("asn"):
        asn = sources["ipwho.is"]["asn"]
    peering = None
    if asn:
        pd, pe, _ = http_json(f"https://www.peeringdb.com/api/net?asn={asn}")
        if pd and pd.get("data"):
            n = pd["data"][0]
            peering = {k: n.get(k) for k in ("name","aka","website","info_type",
                        "info_traffic","info_scope","policy_general","irr_as_set")}
        else:
            peering = {"error": pe or "not in PeeringDB"}
    conflicts = []
    a, b = sources["ip-api"], sources["ipwho.is"]
    if isinstance(a, dict) and isinstance(b, dict):
        for ka, kb, label in (("countryCode","country_code","country"),
                              ("city","city","city")):
            if a.get(ka) and b.get(kb) and str(a[ka]).lower() != str(b[kb]).lower():
                conflicts.append({"field": label, "ip-api": a[ka], "ipwho.is": b[kb]})
    return sec.done({"ip": ip, "asn": asn, "sources": sources,
                     "peeringdb": peering, "conflicts": conflicts})

# ------------------------------------------------------------------ TLS ----
def tls_section(host, ip, port=443):
    sec = Section("tls", "direct TLS handshake (ssl module)")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        t = time.time()
        with socket.create_connection((ip, port), timeout=TIMEOUT) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ss:
                der = ss.getpeercert(binary_form=True)
                cert = {}
                if der:  # CERT_NONE gives no dict; decode DER via stdlib
                    import tempfile
                    with tempfile.NamedTemporaryFile(suffix=".pem", delete=False) as tf:
                        tf.write(ssl.DER_cert_to_PEM_cert(der).encode()); pem = tf.name
                    try: cert = ssl._ssl._test_decode_cert(pem)
                    except Exception: cert = {}
                    os.unlink(pem)
                proto, cipher = ss.version(), ss.cipher()
                alpn = ss.selected_alpn_protocol()
        # verified handshake separately (hostname + chain)
        verified, verr = False, None
        try:
            vctx = ssl.create_default_context()
            with socket.create_connection((ip, port), timeout=TIMEOUT) as s2:
                with vctx.wrap_socket(s2, server_hostname=host):
                    verified = True
        except Exception as e:
            verr = f"{type(e).__name__}: {e}"
        def flat(x):
            return {k: v for grp in (x or ()) for k, v in grp}
        san = [v for k, v in cert.get("subjectAltName", ()) if k == "DNS"]
        not_after = cert.get("notAfter")
        days = None
        if not_after:
            try:
                exp = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z")\
                              .replace(tzinfo=timezone.utc)
                days = (exp - datetime.now(timezone.utc)).days
            except Exception: pass
        return sec.done({
            "host": host, "ip": ip, "port": port, "protocol": proto,
            "cipher": cipher, "alpn": alpn, "handshake_ms": ms(t),
            "chain_verified": verified, "verify_error": verr,
            "subject": flat(cert.get("subject")), "issuer": flat(cert.get("issuer")),
            "san_dns": san[:100], "san_count": len(san),
            "not_before": cert.get("notBefore"), "not_after": not_after,
            "days_until_expiry": days, "serial": cert.get("serialNumber"),
            "sha256_fingerprint": hashlib.sha256(der).hexdigest() if der else None,
            "ocsp_uris": cert.get("OCSP"), "ca_issuers": cert.get("caIssuers")})
    except Exception as e:
        return sec.done({"host": host, "ip": ip, "port": port}, "error",
                        f"{type(e).__name__}: {e}")

# ----------------------------------------------------------------- HTTP ----
SEC_HEADERS = ["strict-transport-security","content-security-policy",
  "x-content-type-options","x-frame-options","referrer-policy",
  "permissions-policy","cross-origin-opener-policy",
  "cross-origin-resource-policy","x-xss-protection"]
TECH = [("cloudflare", r"cloudflare"), ("nginx", r"nginx"), ("apache", r"apache"),
        ("wordpress", r"wp-content|wordpress"), ("shopify", r"shopify"),
        ("github-pages", r"github\.io|github-pages"), ("vercel", r"vercel"),
        ("netlify", r"netlify"), ("aws", r"amazonaws|cloudfront"),
        ("google", r"gws|google"), ("microsoft-iis", r"microsoft-iis"),
        ("php", r"php"), ("django", r"django"), ("rails", r"phusion|rails"),
        ("react", r"react"), ("nextjs", r"_next/"), ("jquery", r"jquery")]

def http_probe(url):
    """Manual redirect chain, both recorded hop by hop."""
    chain, cur = [], url
    for hop in range(8):
        req = urllib.request.Request(cur, method="GET",
            headers={"User-Agent": UA})
        opener = urllib.request.build_opener(NoRedirect)
        t = time.time()
        try:
            with opener.open(req, timeout=TIMEOUT) as r:
                body = r.read(1_500_000); status, hdrs = r.status, dict(r.headers.items())
        except urllib.error.HTTPError as e:
            body = e.read(1_500_000) if e.fp else b""
            status, hdrs = e.code, dict(e.headers.items()) if e.headers else {}
        except Exception as e:
            chain.append({"url": cur, "error": f"{type(e).__name__}: {e}", "ms": ms(t)})
            return {"chain": chain, "final": None}
        loc = hdrs.get("Location") or hdrs.get("location")
        chain.append({"url": cur, "status": status, "ms": ms(t),
                      "location": loc, "server": hdrs.get("Server")})
        if status in (301,302,303,307,308) and loc:
            from urllib.parse import urljoin
            cur = urljoin(cur, loc); continue
        text = body.decode("utf-8", "replace")
        title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I|re.S)
        meta = {}
        for m in re.finditer(r'<meta[^>]+(?:name|property)=["\']([^"\']+)["\']'
                             r'[^>]*content=["\']([^"\']*)', text, re.I):
            meta[m.group(1).lower()] = m.group(2)[:300]
        low_h = {k.lower(): v for k, v in hdrs.items()}
        cookies = []
        # urllib collapses Set-Cookie; re-read raw via headers object lost — note it
        if "set-cookie" in low_h: cookies = [low_h["set-cookie"][:200]]
        blob = (str(hdrs) + text[:20000]).lower()
        return {"chain": chain, "final": {
            "url": cur, "status": status, "headers": hdrs,
            "security_headers": {h: low_h.get(h) for h in SEC_HEADERS},
            "security_headers_present": [h for h in SEC_HEADERS if h in low_h],
            "cookies_sample": cookies, "content_type": low_h.get("content-type"),
            "content_length": len(body),
            "title": re.sub(r"\s+", " ", title.group(1)).strip()[:200] if title else None,
            "meta": meta, "generator": meta.get("generator"),
            "tech_hints": sorted({n for n, p in TECH if re.search(p, blob)}),
            "links": len(re.findall(r"<a\s", text, re.I)),
            "forms": len(re.findall(r"<form", text, re.I)),
            "scripts": len(re.findall(r"<script", text, re.I))}}
    return {"chain": chain, "final": None, "error": "too many redirects"}

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None

def http_section(host, port=None):
    sec = Section("http", "direct HTTP + HTTPS probes")
    disp = f"[{host}]" if ":" in host else host
    out = {}
    for scheme, p in (("https", port or 443), ("http", 80)):
        suffix = "" if p in (80, 443) else f":{p}"
        out[scheme] = http_probe(f"{scheme}://{disp}{suffix}/")
    for name in ("robots.txt", "sitemap.xml", ".well-known/security.txt"):
        r = http_get(f"https://{disp}/{name}", timeout=6, max_bytes=200_000)
        out[name] = {"status": r["status"], "error": r["error"],
                     "excerpt": r["body"][:600].decode("utf-8","replace")
                     if r["status"] == 200 else None}
    return sec.done(out)

# ---------------------------------------------------------------- ports ----
PORTS = {21:"ftp",22:"ssh",23:"telnet",25:"smtp",53:"dns",80:"http",
 110:"pop3",143:"imap",443:"https",465:"smtps",587:"submission",993:"imaps",
 995:"pop3s",3306:"mysql",3389:"rdp",5432:"postgres",6379:"redis",
 8080:"http-alt",8443:"https-alt",27017:"mongodb"}
BANNER_PORTS = {21,22,25,110,143}

def port_section(ip, extra_port=None):
    sec = Section("ports", "TCP connect only, 1.5s timeout, banner read on greeting ports")
    ports = sorted(set(PORTS) | ({extra_port} if extra_port else set()))
    def check(p):
        fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
        t = time.time(); banner = None
        try:
            with socket.socket(fam, socket.SOCK_STREAM) as s:
                s.settimeout(1.5); s.connect((ip, p))
                if p in BANNER_PORTS:
                    s.settimeout(1.2)
                    try: banner = s.recv(200).decode("utf-8","replace").strip()[:200]
                    except Exception: banner = None
            return {"port": p, "service": PORTS.get(p, "custom"),
                    "state": "open", "ms": ms(t), "banner": banner}
        except Exception as e:
            return {"port": p, "service": PORTS.get(p, "custom"),
                    "state": "closed/filtered", "ms": ms(t),
                    "error": type(e).__name__}
    with concurrent.futures.ThreadPoolExecutor(20) as ex:
        res = list(ex.map(check, ports))
    return sec.done({"ip": ip, "checked": len(ports),
                     "open": [r for r in res if r["state"] == "open"],
                     "all": res})

# ------------------------------------------------------- CT / subdomains ---
def ct_section(domain):
    sec = Section("certificate_transparency", "crt.sh")
    data, err, _ = http_json(
        f"https://crt.sh/?q=%25.{quote(domain)}&output=json", timeout=25)
    if err or not isinstance(data, list):
        # fallback source: Cert Spotter (keyless, rate-limited)
        cs, e2, _ = http_json("https://api.certspotter.com/v1/issuances"
            f"?domain={quote(domain)}&include_subdomains=true&expand=dns_names",
            timeout=15)
        if isinstance(cs, list) and cs:
            data = [{"name_value": "\n".join(c.get("dns_names", [])),
                     "issuer_name": (c.get("issuer") or {}).get("name", "?"),
                     "not_after": c.get("not_after")} for c in cs]
            sec.source = "crt.sh (timed out) -> Cert Spotter fallback"
        else:
            return sec.done(None, "error",
                            f"crt.sh: {err}; certspotter: {e2}")
    names, issuers, latest = set(), {}, None
    for c in data:
        for n in str(c.get("name_value", "")).split("\n"):
            n = n.strip().lower().lstrip("*.")
            if n.endswith(domain): names.add(n)
        issuers[c.get("issuer_name", "?")] = issuers.get(c.get("issuer_name","?"), 0) + 1
        if c.get("not_after") and (latest is None or c["not_after"] > latest):
            latest = c["not_after"]
    subs = sorted(names - {domain})[:200]
    resolved = {}
    def res(n):
        a = doh_query(n, "A", 0)
        return n, [x["data"] for x in a.get("answers", [])]
    with concurrent.futures.ThreadPoolExecutor(10) as ex:
        for n, ips in ex.map(res, subs[:60]):
            if ips: resolved[n] = ips
    return sec.done({"certificates": len(data), "unique_names": len(names),
                     "subdomains": subs, "subdomains_resolving_sample": resolved,
                     "issuers": dict(sorted(issuers.items(),
                                     key=lambda kv: -kv[1])[:10]),
                     "latest_not_after": latest})

# --------------------------------------------------------- email security --
def email_section(domain, dns_data):
    sec = Section("email_security", "SPF/DMARC/DKIM-selector/MTA-STS via DoH")
    def txt(name):
        q = doh_query(name, "TXT", 0)
        return [a["data"].strip('"') for a in q.get("answers", [])]
    root_txt = [a["data"].strip('"') for a in
                dns_data["records"].get("TXT", {}).get("cloudflare", {})
                .get("answers", [])] if dns_data else txt(domain)
    spf = [t for t in root_txt if t.lower().startswith("v=spf1")]
    dmarc_all = txt(f"_dmarc.{domain}")
    dmarc = [t for t in dmarc_all if t.lower().startswith("v=dmarc1")]
    # RFC 7489 §6.6.3: more than one DMARC record => receivers ignore the
    # policy entirely, so duplicates are invalid, not "extra valid".
    dmarc_issue = (f"multiple DMARC records ({len(dmarc)}) — invalid per "
                   "RFC 7489, receivers ignore the policy"
                   if len(dmarc) > 1 else None)
    def dkim_key(record):
        for part in record.split(";"):
            part = part.strip()
            if part.lower().startswith("p="):
                return part[2:].strip()
        return None
    def dkim_hit(vals):
        return [v for v in vals
                if "v=dkim1" in v.lower() or dkim_key(v) is not None]
    selectors = ["default","google","selector1","selector2","k1","mail","dkim","s1","s2"]
    # Wildcard probe: a random selector cannot have a real key, so any
    # DKIM-looking answer for it proves a wildcard *._domainkey record and
    # every "found" selector is just that wildcard answering.
    import secrets as _secrets
    probe_sel = f"pxc-probe-{_secrets.token_hex(6)}"
    dkim, dkim_empty = {}, {}
    with concurrent.futures.ThreadPoolExecutor(10) as ex:
        futs = list(ex.map(lambda s: txt(f"{s}._domainkey.{domain}"),
                           selectors + [probe_sel]))
    wildcard_hit = dkim_hit(futs[-1])
    dkim_wildcard = bool(wildcard_hit)
    for sel, vals in zip(selectors, futs[:-1]):
        for v in dkim_hit(vals):
            if dkim_key(v):  # empty p= = revoked / no key, not a selector
                dkim[sel] = v[:160]
            else:
                dkim_empty[sel] = v[:160]
    if dkim_wildcard:
        dkim, dkim_empty = {}, {}
    mta = txt(f"_mta-sts.{domain}")
    tlsrpt = txt(f"_smtp._tls.{domain}")
    mx = [a["data"] for a in dns_data["records"].get("MX", {})
          .get("cloudflare", {}).get("answers", [])] if dns_data else []
    return sec.done({"mx": mx, "spf": spf, "dmarc": dmarc,
                     "dmarc_valid": len(dmarc) == 1,
                     "dmarc_issue": dmarc_issue,
                     "dkim_selectors_found": dkim,
                     "dkim_empty_or_revoked": dkim_empty,
                     "dkim_wildcard": dkim_wildcard,
                     "dkim_wildcard_record": (wildcard_hit[0][:160]
                                              if wildcard_hit else None),
                     "dkim_note": ("wildcard *._domainkey record answers "
                                   "every selector — no real DKIM selector "
                                   "found" if dkim_wildcard else None),
                     "mta_sts": mta,
                     "tls_rpt": tlsrpt,
                     "verdict": {"spf": bool(spf),
                                 "dmarc": len(dmarc) == 1,
                                 "dkim_any_selector": bool(dkim)}})

# ------------------------------------------------------------ blocklists ---
DNSBL = ["zen.spamhaus.org","bl.spamcop.net","b.barracudacentral.org",
         "dnsbl.sorbs.net","cbl.abuseat.org"]
def blocklist_section(ip):
    sec = Section("blocklists", "DNSBL via DoH (A query on reversed IP)")
    if ":" in ip:
        return sec.done({"note": "DNSBLs checked for IPv4 only"}, "skipped")
    rev = ".".join(reversed(ip.split(".")))
    def check(bl):
        q = doh_query(f"{rev}.{bl}", "A", 0)
        ans = [a["data"] for a in q.get("answers", [])]
        status, note = interpret_dnsbl(ans, q.get("error"))
        return {"list": bl, "listed": status == "listed",
                "status": status, "codes": ans, "note": note,
                "error": q.get("error")}
    with concurrent.futures.ThreadPoolExecutor(5) as ex:
        res = list(ex.map(check, DNSBL))
    return sec.done({"ip": ip, "results": res,
                     "listed_on": [r["list"] for r in res if r["listed"]],
                     "inconclusive_on": [r["list"] for r in res
                                         if r["status"] == "inconclusive"]})

def interpret_dnsbl(codes, error=None):
    """DNSBL return-code semantics.

    A listing is a 127.0.0.0/8 code EXCEPT 127.255.255.0/24, which
    Spamhaus/CBL (and mirrors) use for query errors: .252 typing error,
    .253 query via public/open resolver, .254 query blocked / excessive
    queries, .255 other error. Those mean "no answer", never "listed".
    Non-127 answers are not valid DNSBL codes either.
    """
    if error:
        return "inconclusive", f"query failed: {error}"
    listing, errors, other = [], [], []
    for c in codes:
        try:
            octets = [int(x) for x in str(c).split(".")]
            assert len(octets) == 4 and all(0 <= x <= 255 for x in octets)
        except (ValueError, AssertionError):
            other.append(c); continue
        if octets[:3] == [127, 255, 255]:
            errors.append(c)
        elif octets[0] == 127:
            listing.append(c)
        else:
            other.append(c)
    if listing:
        return "listed", None
    if errors:
        return ("inconclusive",
                "DNSBL returned error code(s) " + ", ".join(errors) +
                " (127.255.255.0/24 = query blocked/error, not a listing)")
    if other:
        return ("inconclusive",
                "unexpected non-DNSBL answer(s): " + ", ".join(map(str, other)))
    return "not_listed", None

# ------------------------------------------------------------- reputation --
def reputation_section(target):
    sec = Section("reputation_archive",
                  "Wayback Machine availability + URLScan search (keyless)")
    host = target["host"]
    wb, e1, _ = http_json(
        f"https://archive.org/wayback/available?url={quote(host)}")
    us, e2, _ = http_json(
        f"https://urlscan.io/api/v1/search/?q=domain:{quote(host)}&size=5")
    scans = []
    if us:
        for r in us.get("results", [])[:5]:
            scans.append({"time": r.get("task", {}).get("time"),
                          "url": r.get("task", {}).get("url"),
                          "verdict": r.get("verdicts", {}).get("overall", {})})
    return sec.done({"wayback": (wb or {}).get("archived_snapshots") or
                     {"error": e1},
                     "urlscan_recent": scans, "urlscan_error": e2,
                     "urlscan_total": (us or {}).get("total")})

# ----------------------------------------------------------------- scan ----
def scan(raw, allow_private=False, quick=False):
    t0 = time.time()
    target = normalize_target(raw)
    report = {"schema": "pagesxcrawler-scan/2", "input": raw,
              "target": {k: v for k, v in target.items() if k != "ip"},
              "scanned_at": now(), "scanner": "PagesXcrawler scanner.py",
              "sections": {}}
    host = target["host"]
    if target["ip"] is not None and not allow_private \
            and not is_public_ip(target["ip"]):
        report["blocked"] = ("private/reserved/loopback target refused "
                             "(use --allow-private locally, never in Actions)")
        report["duration_ms"] = ms(t0); return report
    dns_data = None
    if target["kind"] == "domain":
        s = dns_section(host); report["sections"]["dns"] = s; dns_data = s["data"]
        ips = resolve_ips(host, dns_data)
    else:
        ips = [host]
    # SSRF guard: a domain resolving only to private space is refused too
    public_ips = [i for i in ips if is_public_ip(ipaddress.ip_address(i))]
    if ips and not public_ips and not allow_private:
        report["blocked"] = f"resolves only to non-public addresses {ips}; refused"
        report["duration_ms"] = ms(t0); return report
    use_ips = public_ips or ips
    report["resolved_ips"] = ips
    report["ipv4"] = [i for i in ips if ":" not in i]
    report["ipv6"] = [i for i in ips if ":" in i]
    jobs = {}
    def run(name, fn, *a):
        try: report["sections"][name] = fn(*a)
        except Exception as e:
            report["sections"][name] = {"section": name, "status": "error",
                "error": f"{type(e).__name__}: {e}", "data": None}
    run("rdap", rdap_section, target)
    if use_ips:
        primary = use_ips[0]
        run("reverse_dns", reverse_dns, primary)
        run("ip_intelligence", ip_intel, primary)
        run("tls", tls_section, host, primary, target["port"] or 443)
        run("ports", port_section, primary, target["port"])
        run("blocklists", blocklist_section, primary)
        # reachability per family (TCP 443/80 connect timing)
        reach = {}
        for ip in use_ips[:6]:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            tt = time.time()
            try:
                with socket.socket(fam, socket.SOCK_STREAM) as sk:
                    sk.settimeout(3); sk.connect((ip, 443))
                reach[ip] = {"tcp443": "open", "ms": ms(tt)}
            except Exception as e:
                reach[ip] = {"tcp443": type(e).__name__, "ms": ms(tt)}
        report["sections"]["reachability"] = {
            "section": "reachability", "source": "TCP connect :443",
            "status": "ok", "data": reach}
    run("http", http_section, host, target["port"])
    if target["kind"] == "domain" and not quick:
        run("certificate_transparency", ct_section, host)
        run("email_security", email_section, host, dns_data)
    run("reputation_archive", reputation_section, target)
    # cross-source conflicts summary
    conflicts = []
    for name, s in report["sections"].items():
        d = s.get("data") or {}
        for c in d.get("conflicts", []) if isinstance(d, dict) else []:
            conflicts.append({"section": name, **c})
    report["conflicts"] = conflicts
    report["duration_ms"] = ms(t0)
    return report

def main(argv=None):
    p = argparse.ArgumentParser(description="Deep-scan any IP or domain")
    p.add_argument("target", help="domain, IP, URL, or host:port")
    p.add_argument("--allow-private", action="store_true",
                   help="local use only: allow private/reserved targets")
    p.add_argument("--quick", action="store_true", help="skip CT + email sections")
    p.add_argument("--out", default="data/scan.json")
    p.add_argument("--history-dir", default="data/scans")
    a = p.parse_args(argv)
    try:
        report = scan(a.target, a.allow_private, a.quick)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr); return 2
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with open(a.out, "w") as f: json.dump(report, f, indent=2)
    os.makedirs(a.history_dir, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", report["target"]["host"].lower()).strip("-")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    hist = os.path.join(a.history_dir, f"{stamp}-{slug}.json")
    with open(hist, "w") as f: json.dump(report, f, indent=2)
    idx_path = os.path.join(a.history_dir, "index.json")
    idx = []
    if os.path.exists(idx_path):
        try: idx = json.load(open(idx_path))
        except Exception: idx = []
    idx.insert(0, {"target": report["target"]["host"],
                   "kind": report["target"]["kind"],
                   "scanned_at": report["scanned_at"],
                   "file": os.path.basename(hist),
                   "blocked": report.get("blocked")})
    json.dump(idx[:200], open(idx_path, "w"), indent=2)
    print(json.dumps({"target": report["target"], "ips": report.get("resolved_ips"),
                      "blocked": report.get("blocked"),
                      "sections": {k: v.get("status") for k, v in
                                   report["sections"].items()},
                      "conflicts": report.get("conflicts"),
                      "duration_ms": report["duration_ms"],
                      "out": a.out, "history": hist}, indent=2))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())

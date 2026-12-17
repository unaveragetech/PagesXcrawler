#!/usr/bin/env python3
"""Render a detailed GitHub issue comment from data/scan.json.

Usage: python scripts/scan_comment.py [scan.json] [index.json]
Prints markdown to stdout. Emails are redacted (DMARC rua etc.).
"""
import json, re, sys, urllib.parse

PAGES = "https://unaveragetech.github.io/PagesXcrawler"

def redact(s):
    return re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "[email redacted]", str(s))

def sec(r, name):
    return (r.get("sections") or {}).get(name) or {}

def data(r, name):
    return sec(r, name).get("data") or {}

def render(r, index=None):
    t = r.get("target") or {}
    host = t.get("display") or t.get("host") or r.get("input", "?")
    lines = [f"## 🔎 Deep scan complete: **{host}** ({t.get('kind','?')})", ""]
    if r.get("blocked"):
        lines += [f"⛔ **Blocked:** {r['blocked']}", ""]
    lines.append(f"- **Scanned:** {r.get('scanned_at','?')} ({r.get('duration_ms','?')} ms)")
    ips = r.get("resolved_ips") or []
    lines.append(f"- **Resolved IPs ({len(ips)}):** " + (", ".join(f"`{i}`" for i in ips) or "none"))

    dns = data(r, "dns")
    if dns.get("records"):
        lines += ["", "### DNS (Cloudflare + Google DoH, cross-checked)"]
        for rt in ("A","AAAA","CNAME","MX","NS","TXT","CAA","SOA","HTTPS","DS","DNSKEY"):
            v = dns["records"].get(rt)
            if not v: continue
            ans = [a.get("data","") for a in (v.get("cloudflare") or {}).get("answers") or []]
            if ans:
                agree = "resolvers agree" if v.get("agree") else "⚠️ resolvers differ"
                lines.append(f"- **{rt}:** " + "; ".join(f"`{redact(a)}`" for a in ans[:6]) + f" ({agree})")
        if "dnssec_ds_or_dnskey_present" in dns:
            lines.append(f"- **DNSSEC DS/DNSKEY present:** {dns['dnssec_ds_or_dnskey_present']}")

    rdap = data(r, "rdap")
    if rdap:
        ev = rdap.get("events") or {}
        reg = next((e.get("name") for e in rdap.get("entities") or [] if "registrar" in (e.get("roles") or [])), None)
        bits = [b for b in [f"registrar {reg}" if reg else None,
                f"registered {ev.get('registration')}" if ev.get("registration") else None,
                f"expires {ev.get('expiration')}" if ev.get("expiration") else None,
                f"status {', '.join(rdap.get('status') or [])}" if rdap.get("status") else None] if b]
        if bits: lines += ["", "### Registration (RDAP)", "- " + " · ".join(bits)]

    ip = data(r, "ip_intelligence")
    if ip.get("ip"):
        src = (ip.get("sources") or {}).get("ip-api") or {}
        lines += ["", "### IP intelligence",
                  f"- `{ip['ip']}` · ASN {ip.get('asn','?')} · {src.get('org') or src.get('isp') or ''} · "
                  f"{src.get('city','')}, {src.get('regionName','')}, {src.get('country','')} (ip-api; see conflicts)"]

    tls = data(r, "tls")
    if tls.get("host"):
        iss = tls.get("issuer") or {}
        lines += ["", "### TLS",
                  f"- {tls.get('protocol')} · chain verified: {tls.get('chain_verified')} · "
                  f"issuer {iss.get('organizationName','')} {iss.get('commonName','')}".rstrip(),
                  f"- Expires {tls.get('not_after')} (**{tls.get('days_until_expiry')} days**) · SANs: " +
                  ", ".join(f"`{s}`" for s in tls.get("san_dns") or [])]

    http = data(r, "http")
    if http:
        lines += ["", "### HTTP"]
        for sch in ("https", "http"):
            p = http.get(sch) or {}
            chain = p.get("chain") or []
            if chain:
                lines.append(f"- **{sch.upper()}:** " + " → ".join(
                    f"{c.get('url')} [{c.get('status', c.get('error'))}]" for c in chain))
            fin = p.get("final") or {}
            if fin.get("title"):
                lines.append(f"  - Title: {redact(fin['title'])}")

    ports = data(r, "ports")
    if ports.get("all") is not None:
        op = ports.get("open") or []
        lines += ["", "### Ports",
                  f"- Open ({len(op)}/{ports.get('checked','?')} checked on `{ports.get('ip','')}`): " +
                  (", ".join(f"{p['port']}/{p.get('service','')}" for p in op) or "none")]

    ct = data(r, "certificate_transparency")
    if ct.get("certificates") is not None:
        lines += ["", "### Certificate transparency",
                  f"- {ct['certificates']} certificates · {ct.get('unique_names')} unique names · latest expiry {ct.get('latest_not_after')}",
                  "- Subdomains: " + (", ".join(f"`{s}`" for s in ct.get("subdomains") or []) or "none")]

    em = data(r, "email_security")
    if em:
        v = em.get("verdict") or {}
        lines += ["", "### Email security",
                  f"- MX: {', '.join(redact(m) for m in em.get('mx') or []) or 'none'} · "
                  f"SPF: {'✅' if v.get('spf') else '❌'} · DMARC: {'✅' if v.get('dmarc') else '❌'} · "
                  f"DKIM selector: {'✅' if v.get('dkim_any_selector') else '❌'}"]
        for rec in em.get("spf") or []: lines.append(f"  - SPF `{redact(rec)}`")
        for rec in em.get("dmarc") or []: lines.append(f"  - DMARC `{redact(rec)}`")
        if em.get("dmarc_issue"): lines.append(f"  - ⚠️ {em['dmarc_issue']}")
        if em.get("dkim_wildcard"): lines.append("  - ⚠️ DKIM wildcard record — no real selector found")
        if em.get("dkim_note"): lines.append(f"  - ⚠️ {em['dkim_note']}")

    bl = data(r, "blocklists")
    if bl.get("results"):
        parts = []
        for x in bl["results"]:
            if x.get("listed"): parts.append(f"{x['list']}: **LISTED**")
            elif x.get("status") == "inconclusive": parts.append(f"{x['list']}: inconclusive (query blocked/error)")
            else: parts.append(f"{x['list']}: not listed")
        lines += ["", "### DNS blocklists", "- " + " · ".join(parts)]

    conf = r.get("conflicts") or []
    lines += ["", f"### Cross-source conflicts: {len(conf)}"]
    for c in conf:
        lines.append(f"- {c.get('section')}.{c.get('field')}: " +
                     " vs ".join(f"{k}={v}" for k, v in c.items() if k not in ("section","field")))

    statuses = ", ".join(f"{k}={v.get('status')}" for k, v in (r.get("sections") or {}).items())
    lines += ["", f"_Sections: {statuses}_", ""]

    file = None
    if index:
        for e in index:
            if e.get("target") == host or e.get("target") == t.get("host"):
                file = e.get("file"); break
    link = f"{PAGES}/scan.html" + (f"?file={urllib.parse.quote(file)}" if file else "")
    lines.append(f"📊 **Full report:** {link}")
    lines.append(f"🧾 Raw JSON: {PAGES}/data/scan.json")
    return redact("\n".join(lines)) + "\n"

if __name__ == "__main__":
    scan_path = sys.argv[1] if len(sys.argv) > 1 else "data/scan.json"
    index_path = sys.argv[2] if len(sys.argv) > 2 else "data/scans/index.json"
    r = json.load(open(scan_path))
    try: index = json.load(open(index_path))
    except Exception: index = None
    sys.stdout.write(render(r, index))

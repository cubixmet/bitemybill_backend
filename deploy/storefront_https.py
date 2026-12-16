#!/usr/bin/env python3
"""Gives every restaurant's customer app (<slug>-app.bitemybills.tech) HTTPS.

Runs as root every few minutes (bitemybills-storefront-https.timer). For each active restaurant it
gets a certificate and writes one nginx file, so a new restaurant's address works without anybody
doing anything. Archived restaurants lose their nginx file; their certificate stays.

It only ever touches SITES and STATE. A faulty nginx setup is put back, never loaded.
Install as a root-owned copy in /usr/local/sbin: root must not run a file the app can change.
"""

import fcntl
import json
import re
import subprocess
import sys
import time
from pathlib import Path

API = Path("/srv/bitemybills/api")
SITES = Path("/etc/nginx/bitemybills-storefronts")
STATE = Path("/var/lib/bitemybills-storefront-https")
CERTS = Path("/etc/letsencrypt/live")
WEBROOT = "/var/www/certbot"
HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,56}[a-z0-9])?-app\.bitemybills\.tech")
# Let's Encrypt allows five failures an hour for one name, and a limited number of new names a week.
RETRY_AFTER = 3600
NEW_PER_RUN = 10

SITE = """\
# Written by storefront_https.py. Changes here are lost.
server {{
    listen 80;
    listen [::]:80;
    server_name {host};
    location /.well-known/acme-challenge/ {{ root {webroot}; }}
    location / {{ return 301 https://$host$request_uri; }}
}}
server {{
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name {host};
    ssl_certificate {certs}/{host}/fullchain.pem;
    ssl_certificate_key {certs}/{host}/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;
    location / {{
        proxy_pass http://bitemybills_customer;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
    }}
}}
"""


def run(*command, **options):
    return subprocess.run(command, capture_output=True, text=True, **options)


def wanted_hosts():
    """None when the app could not answer: then nothing is changed."""
    result = run(
        "sudo", "-u", "www-data", "env", "PYTHONDONTWRITEBYTECODE=1",
        str(API / ".venv/bin/python"), "manage.py", "storefront_hosts",
        cwd=API, timeout=120,
    )
    if result.returncode:
        print("The app did not give its addresses:", result.stderr[-500:], file=sys.stderr)
        return None
    hosts = []
    for line in result.stdout.split():
        if HOST.fullmatch(line):
            hosts.append(line)
        else:
            print(f"Not an address this can serve: {line!r}", file=sys.stderr)
    return hosts or None


def get_certificate(host):
    result = run(
        "certbot", "certonly", "--webroot", "-w", WEBROOT, "-d", host, "--cert-name", host,
        "--non-interactive", "--agree-tos", "--keep-until-expiring",
        "--deploy-hook", "systemctl reload nginx",
        timeout=300,
    )
    if result.returncode:
        print(f"No certificate for {host}:", (result.stderr or result.stdout)[-800:], file=sys.stderr)
    return result.returncode == 0


def has_certificate(host):
    return (CERTS / host / "fullchain.pem").exists()


def get_missing_certificates(hosts, now):
    failures = STATE / "failures.json"
    failed = json.loads(failures.read_text()) if failures.exists() else {}
    tries = 0
    for host in hosts:
        if has_certificate(host) or now - failed.get(host, 0) < RETRY_AFTER:
            continue
        if tries == NEW_PER_RUN:
            break
        tries += 1
        failed.pop(host, None)
        if not get_certificate(host):
            failed[host] = now
    failures.write_text(json.dumps({h: t for h, t in failed.items() if h in hosts}))


def write_sites(hosts):
    """Makes SITES match `hosts`. Puts everything back if nginx does not accept it."""
    before = {f: f.read_text() for f in SITES.glob("*.conf")}
    after = {
        SITES / f"{host}.conf": SITE.format(host=host, webroot=WEBROOT, certs=CERTS)
        for host in hosts
        if has_certificate(host)
    }
    if before == after:
        return True

    def put(files, instead_of):
        for file in instead_of.keys() - files.keys():
            file.unlink()
        for file, text in files.items():
            file.write_text(text)

    put(after, before)
    test = run("nginx", "-t")
    if test.returncode:
        put(before, after)
        print("nginx refused the new addresses, nothing changed:", test.stderr[-800:], file=sys.stderr)
        return False
    reload = run("systemctl", "reload", "nginx")
    if reload.returncode:
        print("nginx did not reload:", reload.stderr[-500:], file=sys.stderr)
        return False
    for file in sorted(after.keys() - before.keys()):
        print("Added", file.stem)
    for file in sorted(before.keys() - after.keys()):
        print("Removed", file.stem)
    return True


def main():
    SITES.mkdir(exist_ok=True)
    STATE.mkdir(exist_ok=True)
    with open(STATE / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        hosts = wanted_hosts()
        if hosts is None:
            return 1
        get_missing_certificates(hosts, time.time())
        return 0 if write_sites(hosts) else 1


if __name__ == "__main__":
    sys.exit(main())

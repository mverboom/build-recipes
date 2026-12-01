#!/usr/bin/env python3
"""Render the main pages of PowerDNS-Admin and syntax-check their inline JavaScript.

Why this exists: the alsyundawy fork has shipped releases where

  * base.html raised a BuildError, so every page returned 500,
  * domain.html's inline <script> had a syntax error, so every button on the
    zone page (Add Record, Save Changes, edit, delete) silently did nothing, and
  * dashboard.html built its AJAX URLs from a variable that is never defined.

None of that is visible from a successful build: the bundles were fine and the
application imported cleanly. A page only breaks when it is rendered, and a
button only breaks when its script parses.

This runs the real application with the Flask test client against a scratch
SQLite database and a canned PowerDNS API answer (no network, nothing of yours
is touched), then runs `node --check` over every inline script it rendered.

Usage: smoke-test.py <app-root>

Exit code 0 = every page rendered and every inline script parsed.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile

# Pages that must render for the UI to be usable. All of them extend base.html,
# so this also covers the shared layout and navigation.
PAGES = [
    "/dashboard/",
    "/domain/{zone}",
    "/domain/setting/{zone}/manage",
    "/domain/{zone}/changelog",
    "/domain/add",
    "/domain/remove",
    "/admin/manage-user",
    "/admin/manage-account",
    "/admin/setting/basic",
    "/admin/setting/pdns",
    "/admin/history",
    "/user/profile",
]

# Strings that must not appear in the rendered output. Each one is a bug that
# shipped in 0.4.2 - 0.4.5 and is valid JavaScript, so only an explicit check
# catches it.
FORBIDDEN = [
    ("window.SCRIPT_ROOT",
     "dashboard.html builds AJAX URLs from window.SCRIPT_ROOT, but base.html "
     "defines $SCRIPT_ROOT (the DNSSEC dialog 404s)"),
    ("link.onclick = function(event) {",
     "domain.html closes an onclick assignment with '});' -- the syntax error "
     "kills every handler on the zone page"),
    ("jqTds[7]",
     "custom.js writes record-row buttons into cell 7, which does not exist"),
    ("node_modules/fastclick/lib/fastclick.js",
     "assets.py references fastclick, which AdminLTE 4 no longer ships"),
]

ZONE = "smoke.example"


def canned_pdns():
    """Answer what the zone and settings pages ask the PowerDNS API for."""
    zone = {
        "id": ZONE + ".",
        "name": ZONE + ".",
        "type": "Zone",
        "kind": "Master",
        "serial": 2024010101,
        "notified_serial": 0,
        "last_check": 0,
        "masters": [],
        "dnssec": False,
        "soa_edit_api": "DEFAULT",
        "rrsets": [
            {
                "name": ZONE + ".",
                "type": "SOA",
                "ttl": 3600,
                "records": [{"content": "ns1.smoke.example. hostmaster.smoke.example. "
                                         "1 10800 3600 604800 3600",
                             "disabled": False}],
                "comments": [],
            },
            {
                "name": ZONE + ".",
                "type": "A",
                "ttl": 3600,
                "records": [{"content": "192.0.2.1", "disabled": False}],
                "comments": [{"content": "smoke", "account": "smoke"}],
            },
            {
                "name": "www." + ZONE + ".",
                "type": "CNAME",
                "ttl": 3600,
                "records": [{"content": ZONE + ".", "disabled": False}],
                "comments": [],
            },
        ],
    }

    def fake_fetch_json(url, *args, **kwargs):
        path = str(url)
        if path.rstrip("/").endswith("/zones"):
            return [zone]
        if "/zones/" in path:
            return zone
        return []

    return fake_fetch_json


def patch_pdns_api():
    """Replace the PowerDNS HTTP client everywhere it was imported."""
    fake = canned_pdns()
    patched = 0
    for name, module in list(sys.modules.items()):
        if name.startswith("powerdnsadmin") and hasattr(module, "fetch_json"):
            module.fetch_json = fake
            patched += 1
    if not patched:
        raise SystemExit("ERROR: could not patch the PowerDNS API client")
    print("smoke: PowerDNS API stubbed in %d module(s)" % patched)


def redirect_asset_cache(root, scratch):
    """Point the webassets cache at the scratch directory.

    The packaged tree symlinks static/.webassets-cache to /var/lib/<app>. That
    path does not exist inside the build container (and the build user cannot
    create it), so webassets fails on the first render.
    """
    link = os.path.join(root, "powerdnsadmin", "static", ".webassets-cache")
    if not os.path.islink(link):
        return
    cache_dir = os.path.join(scratch, "webassets-cache")
    os.makedirs(cache_dir, exist_ok=True)
    try:
        from powerdnsadmin.assets import assets as assets_env
        import webassets.cache as webassets_cache

        assets_env.cache = webassets_cache.FilesystemCache(cache_dir)
    except Exception as exc:
        raise SystemExit("ERROR: cannot redirect the webassets cache: %s" % exc)
    print("smoke: asset cache redirected to the scratch directory")


def seed_db(db, Role, User, Domain):
    """A minimal instance: one administrator and one zone."""
    db.create_all()
    for role in ("Administrator", "User", "Operator"):
        if not Role.query.filter_by(name=role).first():
            db.session.add(Role(name=role, description=role))
    db.session.commit()

    admin = User(username="smoke", firstname="Smoke", lastname="Test",
                 email="smoke@example.invalid",
                 role_id=Role.query.filter_by(name="Administrator").first().id)
    # User(plain_text_password=...) only hashes inside create(), which this
    # model does not have, so hash it here.
    admin.password = admin.get_hashed_password("smoke").decode("utf-8")
    admin.confirmed = 1
    db.session.add(admin)
    db.session.commit()

    if not Domain.query.filter_by(name=ZONE).first():
        db.session.add(Domain(name=ZONE, type="Master", serial=2024010101, dnssec=0))
        db.session.commit()
    return admin


def inline_scripts(html):
    """Yield (index, source) for every inline JavaScript block in the page."""
    for index, match in enumerate(re.finditer(r"<script([^>]*)>(.*?)</script>", html, re.S)):
        attrs, body = match.group(1), match.group(2)
        if "src=" in attrs:
            continue
        found = re.search(r'type=["\']([^"\']+)', attrs)
        if found and "javascript" not in found.group(1).lower():
            continue  # application/ld+json and friends
        if not body.strip():
            continue
        yield index, body


def check_js(node, blocks, label, failures):
    dump = os.environ.get("SMOKE_DUMP")
    for index, body in blocks:
        if dump:
            safe = re.sub(r"[^A-Za-z0-9]+", "_", label).strip("_")
            with open(os.path.join(dump, "%s.%d.js" % (safe, index)), "w") as out:
                out.write(body)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as handle:
            handle.write(body)
            path = handle.name
        try:
            result = subprocess.run([node, "--check", path],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout).strip().splitlines()
                detail = " ".join(line.strip() for line in detail[1:4]) if detail else "?"
                failures.append("%s: inline script #%d does not parse: %s"
                                % (label, index, detail))
        finally:
            os.unlink(path)


def main():
    root = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "/opt/powerdns-admin")
    node = os.environ.get("SMOKE_NODE") or "node"
    try:
        subprocess.run([node, "--version"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise SystemExit("ERROR: node is required for the inline-script check")

    scratch = tempfile.mkdtemp(prefix="pdns-smoke-")
    config = os.path.join(scratch, "config.py")
    with open(config, "w") as handle:
        handle.write(
            "SECRET_KEY = 'smoke-test-only'\n"
            "SQLALCHEMY_DATABASE_URI = %r\n"
            "SESSION_COOKIE_SECURE = False\n"
            "PDNS_API_URL = 'http://127.0.0.1:1'\n"
            "PDNS_API_KEY = 'smoke'\n"
            "SAML_ENABLED = False\n" % ("sqlite:///" + os.path.join(scratch, "smoke.db"))
        )
    os.environ["FLASK_CONF"] = config

    # Werkzeug 3 dropped __version__, which Flask's test client still reads.
    import werkzeug

    if not hasattr(werkzeug, "__version__"):
        werkzeug.__version__ = "3.0.0"

    sys.path.insert(0, root)
    os.chdir(root)

    from powerdnsadmin import create_app
    from powerdnsadmin.models.base import db
    from powerdnsadmin.models.domain import Domain
    from powerdnsadmin.models.role import Role
    from powerdnsadmin.models.user import User

    patch_pdns_api()
    app = create_app()

    # The application catches exceptions in several places and only logs them,
    # so a page can return 200 while being silently broken. Any logged traceback
    # is a failure.
    import logging

    class ExceptionCollector(logging.Handler):
        def __init__(self):
            super().__init__()
            self.seen = []

        def emit(self, record):
            if record.exc_info:
                self.seen.append("%s: %s" % (record.getMessage()[:120],
                                             record.exc_info[1]))
                if os.environ.get("SMOKE_DEBUG"):
                    import traceback
                    traceback.print_exception(*record.exc_info)

    collector = ExceptionCollector()
    app.logger.addHandler(collector)
    failures = []

    with app.app_context():
        redirect_asset_cache(root, scratch)
        admin = seed_db(db, Role, User, Domain)

        with app.test_client() as client:
            # Log in by setting the session directly: going through the login
            # form stores a detached user object in the session, so every role
            # check afterwards fails.
            with client.session_transaction() as session:
                session["_user_id"] = str(admin.id)
                session["_fresh"] = True

            for template in PAGES:
                path = template.format(zone=ZONE)
                response = client.get(path)
                body = response.data.decode("utf-8", "replace")
                if response.status_code != 200:
                    failures.append("%s: HTTP %d" % (path, response.status_code))
                    continue
                print("smoke: %-38s 200" % path)
                check_js(node, list(inline_scripts(body)), path, failures)
                for marker, why in FORBIDDEN:
                    if marker in body:
                        failures.append("%s: contains %r -- %s" % (path, marker, why))

    # the login page is only reachable logged out
    with app.test_client() as anonymous:
        response = anonymous.get("/login")
        if response.status_code != 200:
            failures.append("/login: HTTP %d" % response.status_code)
        else:
            print("smoke: %-38s 200" % "/login")
            check_js(node, list(inline_scripts(response.data.decode("utf-8", "replace"))),
                     "/login", failures)

    for message in collector.seen:
        failures.append("logged exception while rendering: " + message)

    shutil.rmtree(scratch, ignore_errors=True)

    if failures:
        print("\nsmoke test FAILED:", file=sys.stderr)
        for failure in failures:
            print("  - " + failure, file=sys.stderr)
        return 1

    print("smoke: %d pages rendered, all inline scripts parse" % (len(PAGES) + 1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

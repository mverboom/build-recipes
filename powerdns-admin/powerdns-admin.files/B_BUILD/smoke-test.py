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

It then drives the requests the buttons make, because a control can also be
rendered and still do nothing (the DNSSEC button asked for a URL that 404s, the
zone page could not save records):

  * GET  /domain/<zone>/dnssec  -- what the dashboard DNSSEC dialog fetches,
  * POST /domain/<zone>/apply   -- what "Save Changes" sends, checked down to
    the RRsets that reach the PowerDNS API.

Usage: smoke-test.py <app-root>

Exit code 0 = every page rendered, every inline script parsed, every button
handler defined and every button request answered.
"""

import copy
import json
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

# Controls that must be present in the rendered page. Each one is something that
# has gone missing or stopped working in a shipped release: the DNSSEC lock
# button in the dashboard zone list, and the record-table buttons on a zone page.
# A page that renders but has lost its controls is still broken. `class` entries
# are matched against a real element's class attribute, not against the jQuery
# selector in the page's own handler code.
REQUIRED = [
    ("/dashboard/", "text", "$SCRIPT_ROOT + '/domain/'",
     "the DNSSEC dialog URL must be built from the script root"),
    ("/domain/{zone}", "class", "button_add_record", "the zone page lost its Add Record button"),
    ("/domain/{zone}", "class", "button_apply_changes", "the zone page lost its Save Changes button"),
    ("/domain/{zone}", "class", "button_edit", "a saved record has no Edit button"),
    ("/domain/{zone}", "class", "button_delete", "a saved record has no Delete button"),
]

# The Save/Cancel buttons of a row being edited are created by custom.js, so they
# only exist in the bundle. jqTds[6] is the Actions cell; the fork wrote the
# second button of each pair into jqTds[7], which is the hidden sorting column,
# so the button was never visible -- "can't save records" from the user's side.
BUNDLE = "powerdnsadmin/static/generated/main.js"
BUNDLE_REQUIRED = ["button_save", "button_cancel", "button_edit", "button_delete"]
BUNDLE_PATTERNS = [
    (r"jqTds\[6\]\.innerHTML\s*\+=",
     "the Cancel button must be appended to the Actions cell (jqTds[6])"),
]
BUNDLE_FORBIDDEN = [("jqTds[7]",
                    "custom.js writes the Cancel button into the hidden column 7")]

ZONE = "smoke.example"


def canned_pdns():
    """Answer what the zone, settings, DNSSEC and record-save paths ask for.

    The returned function keeps every call in ``.calls`` so a test can check what
    was actually sent to PowerDNS (for instance the RRsets of a zone PATCH).
    """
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

    calls = []

    def fake_fetch_json(url, *args, **kwargs):
        del args
        method = str(kwargs.get("method") or "GET").upper()
        data = kwargs.get("data")
        path = str(url).rstrip("/")
        calls.append({"method": method, "url": path, "data": data})

        if method == "PATCH":
            # PowerDNS answers a successful zone PATCH with a result message.
            return {"result": "Records were updated"}
        if path.endswith("/cryptokeys"):
            return []          # no keys yet: "Enable DNSSEC" is offered
        if path.endswith("/zones"):
            return [copy.deepcopy(zone)]
        if "/zones/" in path:
            # a fresh copy: compare() mutates the rrsets it gets back
            return copy.deepcopy(zone)
        return []

    fake_fetch_json.calls = calls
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
    return fake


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


def elements_with_class(html, cls):
    """True if the rendered page has a real element with this class."""
    for tag in re.findall(r"<[a-zA-Z][^>]*>", html):
        found = re.search(r"""class\s*=\s*["']([^"']*)["']""", tag)
        if found and cls in found.group(1).split():
            return True
    return False


def check_bundle(root, failures):
    """Check the bundled JavaScript for the record-row buttons."""
    try:
        with open(os.path.join(root, BUNDLE), encoding="utf-8") as handle:
            bundle = handle.read()
    except OSError as exc:
        failures.append("%s: not readable (%s) -- the page has no record-row "
                        "buttons at all" % (BUNDLE, exc))
        return
    for marker in BUNDLE_REQUIRED:
        if marker not in bundle:
            failures.append("%s: missing %r -- the record table cannot show its "
                            "buttons" % (BUNDLE, marker))
    for pattern, why in BUNDLE_PATTERNS:
        if not re.search(pattern, bundle):
            failures.append("%s: no match for %r -- %s" % (BUNDLE, pattern, why))
    for marker, why in BUNDLE_FORBIDDEN:
        if marker in bundle:
            failures.append("%s: contains %r -- %s" % (BUNDLE, marker, why))
    if not any(f.startswith(BUNDLE) for f in failures):
        print("smoke: %-38s 200 (record-row buttons)" % BUNDLE)


def check_handlers(root, html, label, failures):
    """Every function called from an onclick= attribute must be defined.

    The zone page's Changelog button calls show_record_changelog() from an
    onclick attribute; if that function disappears the button is rendered and
    does nothing. Handlers may live in the page's inline scripts or in a bundled
    JS file.
    """
    sources = "".join(body for _, body in inline_scripts(html))
    try:
        with open(os.path.join(root, BUNDLE), encoding="utf-8") as handle:
            sources += handle.read()
    except OSError:
        pass
    defined = set(re.findall(r"function\s+([A-Za-z_$][\w$]*)\s*\(", sources))
    defined |= set(re.findall(r"([A-Za-z_$][\w$]*)\s*=\s*function\b", sources))
    for name in sorted(set(re.findall(r"onclick=[\"']([A-Za-z_$][\w$]*)\(", html))):
        if name not in defined:
            failures.append("%s: onclick calls %s(), which no script defines"
                            % (label, name))


def check_buttons(client, fake, failures):
    """Drive the requests the buttons make and check what comes back.

    A rendered button is not a working button: the dashboard DNSSEC dialog
    fetched a URL that 404'd, and "Save Changes" only works if /apply turns the
    submitted record table into a PowerDNS PATCH.
    """
    # 1. The lock button on the dashboard shows its dialog through this call.
    #    The zone row itself (and with it the button) is rendered by a
    #    server-side DataTable request, not by the dashboard page.
    path = "/dashboard/domains-custom/forward"
    response = client.get(path, query_string={"draw": 1, "start": 0, "length": 10})
    payload = response.get_json(silent=True)
    if response.status_code != 200 or not isinstance(payload, dict):
        failures.append("%s: HTTP %d -- the dashboard lists no zones"
                        % (path, response.status_code))
    else:
        rows = payload.get("data") or []
        if not rows:
            failures.append("%s: no zone rows -- the dashboard lists nothing" % path)
        elif not any(elements_with_class(str(cell), "button_dnssec")
                     for cell in rows[0]):
            failures.append("%s: the DNSSEC button is missing from the zone row"
                            % path)
        else:
            print("smoke: %-38s 200 (zone row has the DNSSEC button)" % path)

    path = "/domain/%s/dnssec" % ZONE
    response = client.get(path)
    payload = response.get_json(silent=True)
    if response.status_code != 200:
        failures.append("%s: HTTP %d -- the DNSSEC dialog cannot show anything"
                        % (path, response.status_code))
    elif (not isinstance(payload, dict) or payload.get("status") != "ok"
          or not isinstance(payload.get("dnssec"), list)):
        failures.append("%s: unexpected answer %r -- the DNSSEC dialog cannot "
                        "parse it" % (path, payload))
    else:
        print("smoke: %-38s 200 (DNSSEC dialog)" % path)

    # 2. "Save Changes" posts the whole record table to /<zone>/apply. The CSRF
    #    token goes in the JSON body, exactly as custom.js does it.
    with client.session_transaction() as session:
        token = session.get("_csrf_token")
    if not token:
        failures.append("no CSRF token in the session -- the Save Changes request "
                        "cannot be tested")
        return
    submitted = [
        {"record_name": "@", "record_type": "A", "record_status": "Active",
         "record_ttl": "3600", "record_data": "192.0.2.1",
         "record_comment": "smoke"},
        {"record_name": "www", "record_type": "CNAME", "record_status": "Active",
         "record_ttl": "3600", "record_data": ZONE + ".", "record_comment": ""},
        {"record_name": "added", "record_type": "TXT", "record_status": "Active",
         "record_ttl": "3600", "record_data": "smoke test", "record_comment": ""},
    ]
    path = "/domain/%s/apply" % ZONE
    before = len(fake.calls)
    response = client.post(path, json={"serial": 2024010101, "record": submitted,
                                        "_csrf_token": token})
    payload = response.get_json(silent=True)
    if response.status_code != 200:
        failures.append("%s: HTTP %d -- Save Changes would fail"
                        % (path, response.status_code))
    elif not isinstance(payload, dict) or payload.get("status") != "ok":
        failures.append("%s: unexpected answer %r -- Save Changes would fail"
                        % (path, payload))
    else:
        patches = [c for c in fake.calls[before:] if c["method"] == "PATCH"]
        sent = json.dumps([c["data"] for c in patches])
        if not patches:
            failures.append("%s: no zone PATCH reached the PowerDNS API" % path)
        elif "added." + ZONE + "." not in sent or "smoke test" not in sent:
            failures.append("%s: the new TXT record is missing from the PowerDNS "
                            "PATCH payload: %s" % (path, sent[:400]))
        else:
            print("smoke: %-38s 200 (record change saved to PowerDNS)" % path)

    # 3. After applying, the page reloads the zone serial from /info.
    path = "/domain/%s/info" % ZONE
    response = client.get(path)
    if response.status_code != 200 or not isinstance(response.get_json(silent=True), dict):
        failures.append("%s: HTTP %d -- the serial is not refreshed after Save "
                        "Changes" % (path, response.status_code))
    else:
        print("smoke: %-38s 200 (zone serial)" % path)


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
            "SAML_ENABLED = False\n"
            # Saving an A/AAAA record with auto_ptr on makes PowerDNS-Admin
            # create the matching reverse zone, which needs a lot more of the
            # PowerDNS API than the canary above stubs. That is not what this
            # test is about.
            "AUTO_PTR = False\n"
            % ("sqlite:///" + os.path.join(scratch, "smoke.db"))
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

    fake = patch_pdns_api()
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
                check_handlers(root, body, path, failures)
                for marker, why in FORBIDDEN:
                    if marker in body:
                        failures.append("%s: contains %r -- %s" % (path, marker, why))
                for page, kind, marker, why in REQUIRED:
                    if page.format(zone=ZONE) != path:
                        continue
                    if kind == "class":
                        present = elements_with_class(body, marker)
                    else:
                        present = marker in body
                    if not present:
                        failures.append("%s: missing %r -- %s" % (path, marker, why))

            # The deployment serves the app under /powerdns-admin/ via
            # X-Forwarded-Prefix. If ProxyFix does not honour it, every AJAX URL
            # loses the prefix and buttons post into the void (the 2026-12
            # "saving a record does nothing" bug).
            proxied = client.get("/dashboard/",
                                 headers={"X-Forwarded-Prefix": "/powerdns-admin"})
            body = proxied.data.decode("utf-8", "replace")
            missing = [needle for needle in ('"script_root": "/powerdns-admin"',
                                             "/powerdns-admin/static/")
                       if needle not in body]
            if proxied.status_code != 200 or missing:
                failures.append("X-Forwarded-Prefix /powerdns-admin not honoured (%s)"
                                % (missing or "HTTP %d" % proxied.status_code))
            else:
                print("smoke: %-38s honoured" % "X-Forwarded-Prefix")

            # --- what the buttons' requests do (not just render) ---
            check_bundle(root, failures)
            check_buttons(client, fake, failures)

    # the login page is only reachable logged out
    with app.test_client() as anonymous:
        response = anonymous.get("/login")
        if response.status_code != 200:
            failures.append("/login: HTTP %d" % response.status_code)
        else:
            print("smoke: %-38s 200" % "/login")
            body = response.data.decode("utf-8", "replace")
            check_js(node, list(inline_scripts(body)), "/login", failures)

            # The login page has no pdaConfig block; just check that the
            # prefix reaches the generated asset URLs.
            proxied = anonymous.get("/login",
                                    headers={"X-Forwarded-Prefix": "/powerdns-admin"})
            if (proxied.status_code != 200
                    or "/powerdns-admin/static/" not in proxied.data.decode("utf-8", "replace")):
                failures.append("X-Forwarded-Prefix /powerdns-admin ignored by /login")

    for message in collector.seen:
        failures.append("logged exception while rendering: " + message)

    shutil.rmtree(scratch, ignore_errors=True)

    if failures:
        print("\nsmoke test FAILED:", file=sys.stderr)
        for failure in failures:
            print("  - " + failure, file=sys.stderr)
        return 1

    print("smoke: %d pages rendered, all inline scripts parse, every button "
          "check passed" % (len(PAGES) + 1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

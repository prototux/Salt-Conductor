import re

import pytest

from test_pages import PAGES


@pytest.mark.parametrize("page", [*PAGES, "/login", "/vault"])
def test_scripts_run_under_the_csp(page, app, admin, remote):
    resp = app.test_client().get(page) if page == "/login" else admin.get(page)
    nonce = re.search(r"'nonce-([^']+)'", resp.headers["Content-Security-Policy"]).group(1)
    tags = re.findall(r"<script\b[^>]*>", resp.text)
    assert tags
    assert all(f'nonce="{nonce}"' in tag or 'src="/static/' in tag for tag in tags)
    # inline handlers are blocked by the policy, so a page using one would be broken
    assert not re.search(r"<[^>]+\son[a-z]+=\"", resp.text)


def test_nonce_changes(admin):
    assert admin.get("/").headers["Content-Security-Policy"] != admin.get("/").headers["Content-Security-Policy"]


def test_dynamic_pages_are_not_cached(app, admin):
    resp = admin.get("/")
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert app.test_client().get("/static/js/app.js").headers["Cache-Control"] != "no-store"

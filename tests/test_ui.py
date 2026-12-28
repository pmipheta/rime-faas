from pathlib import Path

from tests.api_helpers import running_app


async def test_root_redirects_to_ui_and_static_assets_are_public(tmp_path):
    async with running_app(tmp_path) as (client, app):
        root = await client.get("/")
        assert root.status_code == 307
        assert root.headers["location"] == "/ui/"

        ui = await client.get("/ui/")
        assert ui.status_code == 200
        assert ui.headers["content-type"].startswith("text/html")
        html = ui.text
        assert "Rime — Serverless control room" in html
        assert "app.js" in html
        assert "styles.css" in html
        assert "fonts.googleapis.com" not in html
        assert "sessionStorage" not in html or "rime.adminToken" not in html

        js = await client.get("/ui/app.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]
        assert "Every function" not in js.text
        assert "INVOKE_EXAMPLES" in js.text
        assert "cron-next" in js.text
        assert "short-links" in js.text
        css = await client.get("/ui/styles.css")
        assert css.status_code == 200
        assert css.headers["content-type"].startswith("text/css")
        assert "--accent" in css.text
        favicon = await client.get("/ui/favicon.svg")
        assert favicon.status_code == 200
        assert "svg" in favicon.headers["content-type"]
        font = await client.get("/ui/fonts/IBMPlexSans-Regular.woff2")
        assert font.status_code == 200
        assert len(font.content) > 1000
        assert (await client.get("/ui/missing-file")).status_code == 404
        assert (await client.get("/docs")).status_code == 200


async def test_ui_assets_do_not_contain_tokens(tmp_path):
    async with running_app(tmp_path) as (client, app):
        for path in ("/ui/", "/ui/app.js", "/ui/styles.css"):
            response = await client.get(path)
            assert response.status_code == 200
            assert "admin-test-token" not in response.text
            assert "worker-test-token" not in response.text
        assets = Path(__file__).resolve().parents[1] / "src" / "rime_faas" / "ui"
        assert (assets / "fonts" / "JetBrainsMono-OFL.txt").is_file()
        assert (assets / "fonts" / "IBMPlex-OFL.txt").is_file()
        assert (assets / "fonts" / "JetBrainsMono-Regular.woff2").is_file()
        assert (assets / "fonts" / "IBMPlexSans-Regular.woff2").is_file()


async def test_control_room_uses_dense_operations_overview(tmp_path):
    async with running_app(tmp_path) as (client, app):
        html = (await client.get("/ui/")).text
        assert 'class="page-head"' in html
        assert 'class="hero"' not in html
        assert 'class="topbar"' not in html
        assert "Operations / overview" in html
        assert 'class="title-accent"' in html
        assert 'id="mode-chip"' in html
        assert 'id="auth-button"' in html
        assert "Live · 2s" in html
        assert 'aria-label="Invocation ledger, scroll horizontally to see every column"' in html

        css = (await client.get("/ui/styles.css")).text
        assert "color-scheme: light" in css
        assert "--signal:" in css
        assert "prefers-reduced-motion" in css

"""Host nginx is rendered from the deployment profile's ANVESHAK_DOMAIN.

pytest.mark.unit -- reads files, and runs scripts/nginx_install.sh against a
temporary directory with stand-ins for sudo, nginx and systemctl.

The defect this pins: infra/nginx/anveshak.conf hardcoded anveshak.grosint.com
while both profiles in infra/env/ set ANVESHAK_DOMAIN=anveshak.grosint.in, and
nothing read ANVESHAK_DOMAIN at all. The domain nginx served and the origin the
api allowed could disagree with no test noticing. The template now holds a
placeholder and `make nginx-install` fills it from the profile.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "render_nginx.py"
INSTALLER = REPO_ROOT / "scripts" / "nginx_install.sh"
TEMPLATE = REPO_ROOT / "infra" / "nginx" / "anveshak.conf.template"
PROFILES = sorted((REPO_ROOT / "infra" / "env").glob("*.env"))
MAKEFILE = (REPO_ROOT / "Makefile").read_text()
DEPLOY = (REPO_ROOT / "scripts" / "deploy.sh").read_text()
BOOTSTRAP = (REPO_ROOT / "scripts" / "bootstrap-vm.sh").read_text()
DOMAIN = "anveshak.example.in"


def _load_renderer():
    spec = importlib.util.spec_from_file_location("render_nginx", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["render_nginx"] = module
    spec.loader.exec_module(module)
    return module


render_nginx = _load_renderer()


def _render(domain: str = DOMAIN, *, tls: bool = True) -> str:
    return render_nginx.render(TEMPLATE.read_text(), domain, tls=tls)


def _directives(config: str) -> str:
    """The config with comment lines removed, so a comment cannot satisfy a check."""
    return "\n".join(line for line in config.splitlines() if not line.lstrip().startswith("#"))


def _server_names(config: str) -> list[str]:
    return re.findall(r"^\s*server_name\s+([^;]+);", _directives(config), re.MULTILINE)


def _server_blocks(config: str) -> list[str]:
    return re.split(r"^server \{$", _directives(config), flags=re.MULTILINE)[1:]


class TestTemplate:
    def test_names_no_domain_of_its_own(self):
        template = TEMPLATE.read_text()
        assert "grosint" not in _directives(template)
        assert set(_server_names(template)) == {"${ANVESHAK_DOMAIN}"}

    def test_the_old_hardcoded_config_is_gone(self):
        assert not (REPO_ROOT / "infra" / "nginx" / "anveshak.conf").exists()

    def test_no_ocsp_stapling(self):
        """Let's Encrypt certificates carry no OCSP URL since 2025."""
        assert "ssl_stapling" not in _directives(TEMPLATE.read_text())


class TestHardening:
    def test_client_cannot_choose_the_forwarded_address(self):
        """The api rate-limits on the left-most X-Forwarded-For entry."""
        directives = _directives(_render())
        assert "proxy_set_header X-Forwarded-For $remote_addr;" in directives
        assert "$proxy_add_x_forwarded_for" not in directives

    def test_redirect_goes_to_the_configured_domain_not_the_host_header(self):
        http_server = _server_blocks(_render())[0]
        assert f"return 301 https://{DOMAIN}$request_uri;" in http_server
        assert "$host" not in http_server

    def test_server_tokens_off_for_an_http_only_render(self):
        directives = _directives(_render(tls=False))
        assert "server_tokens off;" in directives.split("server {", 1)[0]

    def test_no_location_drops_the_security_headers(self):
        """An add_header inside a location stops it inheriting the server's."""
        tls_server = _server_blocks(_render())[1]
        locations = re.split(r"^\s*location ", tls_server, flags=re.MULTILINE)[1:]
        assert locations
        assert not [loc for loc in locations if "add_header" in loc]


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
class TestRendersEachProfile:
    def test_server_name_and_certificate_follow_the_profile(self, profile):
        domain = dotenv_values(profile)["ANVESHAK_DOMAIN"]
        config = _render(domain)
        assert _server_names(config) == [domain, domain]
        assert f"ssl_certificate /etc/letsencrypt/live/{domain}/fullchain.pem;" in config
        assert f"ssl_certificate_key /etc/letsencrypt/live/{domain}/privkey.pem;" in config
        assert "${" not in config

    def test_nginx_and_allowed_origins_name_the_same_domain(self, profile):
        values = dotenv_values(profile)
        origins = {f"https://{name}" for name in _server_names(_render(values["ANVESHAK_DOMAIN"]))}
        assert origins == {values["API_ALLOWED_ORIGINS"]}


class TestTlsBlock:
    def test_without_tls_only_the_http_server_remains(self):
        directives = _directives(_render(tls=False))
        assert _server_names(directives) == [DOMAIN]
        assert "listen 443" not in directives
        assert "ssl_certificate" not in directives
        assert "/.well-known/acme-challenge/" in directives

    def test_markers_do_not_survive_an_http_only_render(self):
        assert "# BEGIN TLS" not in _render(tls=False)

    def test_broken_markers_fail_even_when_tls_is_on(self):
        template = TEMPLATE.read_text().replace("# END TLS\n", "")
        with pytest.raises(render_nginx.RenderError, match="END TLS"):
            render_nginx.render(template, DOMAIN, tls=True)

    def test_a_mode_must_be_chosen(self):
        """No auto mode: the certificate check needs root, so the caller makes it."""
        with pytest.raises(SystemExit):
            render_nginx.main([f"--domain={DOMAIN}"])


class TestRefusesWhatWouldChangeTheConfig:
    @pytest.mark.parametrize(
        "domain",
        [
            "",
            "localhost",
            "Anveshak.Grosint.In",
            "anveshak.grosint.in;",
            "anveshak.grosint.in; include /etc/passwd",
            "anveshak grosint.in",
            "anveshak.grosint.in\n",
            "*.grosint.in",
            "../etc.in",
            "-anveshak.grosint.in",
            "anveshak.grosint.in.",
            "a" * 64 + ".in",
        ],
    )
    @pytest.mark.parametrize("mode", [["--tls", "on"], ["--validate-only"]])
    def test_invalid_domain(self, domain, mode, capsys):
        assert render_nginx.main([f"--domain={domain}", *mode]) == 1
        captured = capsys.readouterr()
        assert "render_nginx:" in captured.err
        assert captured.out == ""

    def test_unknown_placeholder(self):
        template = TEMPLATE.read_text() + "# ${OTHER_VAR}\n"
        with pytest.raises(render_nginx.RenderError, match="OTHER_VAR"):
            render_nginx.render(template, DOMAIN, tls=True)


# ---------------------------------------------------------------------------
# scripts/nginx_install.sh, against stand-ins for sudo, nginx and systemctl
# ---------------------------------------------------------------------------

_SUDO = '#!/bin/sh\necho "$*" >> "$FAKE_LOG"\nexec "$@"\n'
# `nginx -t` fails while the installed site holds the word the test plants.
_NGINX = (
    "#!/bin/sh\n"
    'if [ -f "$NGINX_SITE" ] && grep -q BROKEN "$NGINX_SITE"; then\n'
    '  echo "nginx: [emerg] broken" >&2; exit 1\n'
    "fi\n"
    "exit 0\n"
)
_SYSTEMCTL = '#!/bin/sh\necho "systemctl $*" >> "$FAKE_LOG"\nexit 0\n'


class _Host:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, body in (("sudo", _SUDO), ("nginx", _NGINX), ("systemctl", _SYSTEMCTL)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        (root / "sites-available").mkdir()
        (root / "sites-enabled").mkdir()
        self.site = root / "sites-available" / "anveshak"
        self.link = root / "sites-enabled" / "anveshak"
        self.live = root / "letsencrypt" / "live"
        self.log = root / "calls.log"
        self.log.touch()

    def issue_certificate(self, domain: str = DOMAIN) -> None:
        cert_dir = self.live / domain
        cert_dir.mkdir(parents=True)
        (cert_dir / "fullchain.pem").write_text("cert")
        (cert_dir / "privkey.pem").write_text("key")

    def run(self, command: str, domain: str = DOMAIN, **extra: str):
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "ANVESHAK_DOMAIN": domain,
            "NGINX_SITE": str(self.site),
            "NGINX_LINK": str(self.link),
            "LETSENCRYPT_LIVE": str(self.live),
            "ACME_WEBROOT": str(self.root / "certbot"),
            "FAKE_LOG": str(self.log),
            **extra,
        }
        return subprocess.run(
            ["bash", str(INSTALLER), command],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    return _Host(tmp_path)


class TestInstall:
    def test_first_install_is_http_only_and_prints_the_certbot_step(self, host):
        result = host.run("install")
        assert result.returncode == 0, result.stderr
        assert _server_names(host.site.read_text()) == [DOMAIN]
        assert host.link.resolve() == host.site.resolve()
        assert (host.root / "certbot").is_dir()
        assert "systemctl reload-or-restart nginx" in host.log.read_text()
        assert f"certbot certonly --webroot -w {host.root / 'certbot'} -d {DOMAIN}" in result.stdout

    def test_https_once_the_certificate_exists_checked_under_sudo(self, host):
        host.issue_certificate()
        result = host.run("install")
        assert result.returncode == 0, result.stderr
        assert "listen 443" in host.site.read_text()
        assert f"test -f {host.live}/{DOMAIN}/fullchain.pem" in host.log.read_text()
        assert "over HTTPS" in result.stdout

    def test_refuses_to_take_https_off_a_running_site(self, host):
        host.issue_certificate()
        assert host.run("install").returncode == 0
        installed = host.site.read_text()
        for name in ("fullchain.pem", "privkey.pem"):
            (host.live / DOMAIN / name).unlink()

        result = host.run("install")
        assert result.returncode == 1
        assert "refusing to install an HTTP-only config" in result.stderr
        assert host.site.read_text() == installed

        forced = host.run("install", NGINX_ALLOW_HTTP_ONLY="1")
        assert forced.returncode == 0, forced.stderr
        assert "listen 443" not in host.site.read_text()

    def test_refuses_to_replace_a_hand_copied_https_config(self, host):
        """The VM config predates the template and carries no TLS marker."""
        legacy = "server {\n    listen 443 ssl http2;\n    server_name anveshak.grosint.com;\n}\n"
        host.site.write_text(legacy)
        result = host.run("install")
        assert result.returncode == 1
        assert "refusing to install an HTTP-only config" in result.stderr
        assert host.site.read_text() == legacy

    def test_rejected_config_restores_the_previous_one(self, host):
        assert host.run("install").returncode == 0
        previous = host.site.read_text()
        reloads = host.log.read_text().count("reload-or-restart")
        broken = host.root / "broken.template"
        broken.write_text(TEMPLATE.read_text() + "# BROKEN\n")
        result = host.run("install", NGINX_TEMPLATE=str(broken))
        assert result.returncode == 1
        assert "previous config is back and passes nginx -t" in result.stderr
        assert host.site.read_text() == previous
        assert (
            host.log.read_text().count("reload-or-restart") == reloads
        ), "reloaded a rejected config"

    def test_invalid_domain_stops_before_any_sudo(self, host):
        result = host.run("install", domain="evil.in; include /etc/shadow")
        assert result.returncode == 1
        assert "not a lowercase fully qualified hostname" in result.stderr
        assert host.log.read_text() == ""
        assert not host.site.exists()

    def test_empty_domain_names_the_profile(self, host):
        result = host.run("install", domain="")
        assert result.returncode == 1
        assert "infra/env/" in result.stderr


class TestCheck:
    def test_passes_when_nginx_serves_the_profile_domain(self, host):
        assert host.run("install").returncode == 0
        assert host.run("check").returncode == 0

    def test_fails_when_the_profile_domain_moved(self, host):
        assert host.run("install", domain="anveshak.grosint.com").returncode == 0
        result = host.run("check", domain="anveshak.grosint.in")
        assert result.returncode == 1
        assert (
            "serves 'anveshak.grosint.com', the profile says anveshak.grosint.in" in result.stderr
        )

    def test_fails_when_nothing_is_installed(self, host):
        result = host.run("check")
        assert result.returncode == 1
        assert "run make nginx-install" in result.stderr


class TestWiring:
    def test_make_targets_load_the_profile_before_the_installer(self):
        recipe = MAKEFILE.split("\nnginx-install nginx-check:\n", 1)[1].split("\n\n", 1)[0]
        assert "@$(LOAD_ENV); bash scripts/nginx_install.sh $(patsubst nginx-%,%,$@)" in recipe

    def test_deploy_warns_when_nginx_serves_another_domain(self):
        assert "make --no-print-directory nginx-check" in DEPLOY

    def test_bootstrap_does_not_install_the_certbot_nginx_plugin(self):
        """`certbot --nginx` would edit the file the next render overwrites."""
        assert "python3-certbot-nginx" not in BOOTSTRAP

#!/usr/bin/env python3
"""Render the host nginx config from infra/nginx/anveshak.conf.template.

The deployment profile in infra/env/ is the one place a deployment's public
domain is written down, as ANVESHAK_DOMAIN. This fills that domain into the
template, so nginx's server_name and certificate paths always match the
profile, and so does API_ALLOWED_ORIGINS, which the profile derives from the
same domain. `make nginx-install` is the caller.

Usage:
    python3 scripts/render_nginx.py --domain=anveshak.grosint.in --tls on|off
    python3 scripts/render_nginx.py --domain=anveshak.grosint.in --validate-only

The rendered config goes to stdout. Exits 1 on an invalid domain or a
malformed template, so a caller never installs a config it did not mean to.

TLS: the HTTPS server block sits between the `# BEGIN TLS` and `# END TLS`
lines of the template, and `--tls off` leaves it out. nginx refuses to start
when a certificate file it names is missing, and the certificate cannot be
issued until nginx answers the ACME challenge on port 80. Whether the
certificate exists is decided by scripts/nginx_install.sh under sudo, not
here: certbot keeps /etc/letsencrypt/live root-only, and a check from an
unprivileged process would read "no certificate" and take HTTPS off a site.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = REPO_ROOT / "infra" / "nginx" / "anveshak.conf.template"

PLACEHOLDER = "${ANVESHAK_DOMAIN}"
TLS_BEGIN = "# BEGIN TLS"
TLS_END = "# END TLS"

# A fully qualified hostname: lowercase LDH labels of 1 to 63 characters, no
# leading or trailing hyphen, at least two labels. The value is written into
# nginx directives and a filesystem path, so anything else is refused rather
# than escaped: a space, `;` or `/` here would change what nginx reads.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")
_MAX_DOMAIN_LENGTH = 253


class RenderError(ValueError):
    """The domain or the template cannot produce a valid config."""


def validate_domain(domain: str) -> str:
    if not domain:
        raise RenderError(
            "ANVESHAK_DOMAIN is empty; set it in the deployment profile in infra/env/"
        )
    if len(domain) > _MAX_DOMAIN_LENGTH or not _DOMAIN.fullmatch(domain):
        raise RenderError(f"ANVESHAK_DOMAIN={domain!r} is not a lowercase fully qualified hostname")
    return domain


def _strip_tls_block(lines: list[str]) -> list[str]:
    begins = [i for i, line in enumerate(lines) if line.strip() == TLS_BEGIN]
    ends = [i for i, line in enumerate(lines) if line.strip() == TLS_END]
    if len(begins) != 1 or len(ends) != 1 or begins[0] > ends[0]:
        raise RenderError(
            f"template must hold exactly one {TLS_BEGIN!r} line before one {TLS_END!r} line"
        )
    return lines[: begins[0]] + lines[ends[0] + 1 :]


def render(template: str, domain: str, *, tls: bool) -> str:
    validate_domain(domain)
    if PLACEHOLDER not in template:
        raise RenderError(f"template holds no {PLACEHOLDER} placeholder")
    lines = template.splitlines(keepends=True)
    # Checked in both modes, so a template whose markers are broken fails on
    # the first render rather than on the first render without a certificate.
    stripped = _strip_tls_block(lines)
    if not tls:
        lines = stripped
    rendered = "".join(lines).replace(PLACEHOLDER, domain)
    leftover = re.findall(r"\$\{[^}]*\}", rendered)
    if leftover:
        raise RenderError(f"template holds unknown placeholders {sorted(set(leftover))}")
    return rendered


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--domain", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tls", choices=("on", "off"))
    mode.add_argument(
        "--validate-only",
        action="store_true",
        help="check the domain and print nothing, before a caller uses it in a path",
    )
    parser.add_argument("--template", type=Path, default=TEMPLATE)
    args = parser.parse_args(argv)

    try:
        domain = validate_domain(args.domain)
        if not args.validate_only:
            sys.stdout.write(render(args.template.read_text(), domain, tls=args.tls == "on"))
    except (RenderError, OSError) as exc:
        print(f"render_nginx: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

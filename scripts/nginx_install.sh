#!/usr/bin/env bash
# =============================================================================
# Anveshak - install or check the host nginx config
#
# The deployment profile in infra/env/ is the one place a deployment's domain
# is written down, as ANVESHAK_DOMAIN. This renders
# infra/nginx/anveshak.conf.template for that domain with
# scripts/render_nginx.py and installs it. Run through make, which loads .env
# and then the profile, so the profile wins as it does for the containers:
#
#   make nginx-install    render, install, nginx -t, reload
#   make nginx-check      fail when the installed server_name is not the domain
#
# install:
#   - HTTPS is rendered only once the domain's certificate exists. The check
#     runs under sudo, because certbot keeps /etc/letsencrypt/live root-only.
#   - A config that serves HTTPS, detected by its `listen 443` rather than a
#     marker so a hand-copied config from before the template counts too, is
#     never replaced by an HTTP-only render, which would take HTTPS off a
#     running site. NGINX_ALLOW_HTTP_ONLY=1
#     overrides, for a deliberate re-issue.
#   - The previous config is put back when `nginx -t` rejects the new one, so
#     a bad render never reaches a reload or the next nginx restart.
#
# Environment overrides, for running the same steps outside the VM:
#   NGINX_SITE        installed config   (/etc/nginx/sites-available/anveshak)
#   NGINX_LINK        enabling symlink   (/etc/nginx/sites-enabled/anveshak)
#   LETSENCRYPT_LIVE  certificate root   (/etc/letsencrypt/live)
#   ACME_WEBROOT      challenge webroot  (/var/www/certbot)
#   NGINX_TEMPLATE    template to render (infra/nginx/anveshak.conf.template)
# =============================================================================

set -Eeuo pipefail

NGINX_SITE="${NGINX_SITE:-/etc/nginx/sites-available/anveshak}"
NGINX_LINK="${NGINX_LINK:-/etc/nginx/sites-enabled/anveshak}"
LETSENCRYPT_LIVE="${LETSENCRYPT_LIVE:-/etc/letsencrypt/live}"
ACME_WEBROOT="${ACME_WEBROOT:-/var/www/certbot}"
NGINX_TEMPLATE="${NGINX_TEMPLATE:-infra/nginx/anveshak.conf.template}"

cd "$(dirname "$0")/.."

die()  { printf "  ERROR: %s\n" "$1" >&2; exit 1; }
info() { printf "  %s\n" "$1"; }

# The domain is checked before it reaches a path or a sudo command.
DOMAIN="${ANVESHAK_DOMAIN:-}"
python3 scripts/render_nginx.py --domain="${DOMAIN}" --validate-only

# The server_name values of the installed config, one per line.
installed_server_names() {
    sed -n -E 's/^[[:space:]]*server_name[[:space:]]+([^;]+);.*/\1/p' "${NGINX_SITE}"
}

check() {
    [ -f "${NGINX_SITE}" ] || die "no nginx config at ${NGINX_SITE}; run make nginx-install"
    local names
    names="$(installed_server_names | sort -u)"
    [ "${names}" = "${DOMAIN}" ] \
        || die "${NGINX_SITE} serves '${names//$'\n'/ }', the profile says ${DOMAIN}; run make nginx-install"
    info "nginx serves ${DOMAIN}, as the profile says"
}

install_config() {
    local tls=off
    if sudo test -f "${LETSENCRYPT_LIVE}/${DOMAIN}/fullchain.pem" \
        -a -f "${LETSENCRYPT_LIVE}/${DOMAIN}/privkey.pem"; then
        tls=on
    fi

    if [ "${tls}" = off ] && sudo test -f "${NGINX_SITE}" \
        && sudo grep -qE '^[[:space:]]*listen[[:space:]]+([^;]*:)?443([[:space:];]|$)' "${NGINX_SITE}" \
        && [ "${NGINX_ALLOW_HTTP_ONLY:-}" != 1 ]; then
        die "${NGINX_SITE} serves HTTPS, but there is no certificate at ${LETSENCRYPT_LIVE}/${DOMAIN}; refusing to install an HTTP-only config. Set NGINX_ALLOW_HTTP_ONLY=1 to do it anyway"
    fi

    local rendered backup
    rendered="$(mktemp -t anveshak-nginx.XXXXXX)"
    backup="$(mktemp -t anveshak-nginx-prev.XXXXXX)"
    # shellcheck disable=SC2064
    trap "rm -f '${rendered}' '${backup}'" EXIT

    python3 scripts/render_nginx.py --domain="${DOMAIN}" --tls "${tls}" --template "${NGINX_TEMPLATE}" > "${rendered}"

    sudo mkdir -p "${ACME_WEBROOT}"
    local had_previous=0
    if sudo test -f "${NGINX_SITE}"; then
        sudo cp "${NGINX_SITE}" "${backup}"
        had_previous=1
    fi
    sudo install -m 0644 "${rendered}" "${NGINX_SITE}"
    sudo ln -sfn "${NGINX_SITE}" "${NGINX_LINK}"

    if ! sudo nginx -t; then
        if [ "${had_previous}" = 1 ]; then
            sudo install -m 0644 "${backup}" "${NGINX_SITE}"
        else
            sudo rm -f "${NGINX_SITE}" "${NGINX_LINK}"
        fi
        if sudo nginx -t >/dev/null 2>&1; then
            die "nginx -t rejected the config for ${DOMAIN}; the previous config is back and passes nginx -t"
        fi
        die "nginx -t rejected the config for ${DOMAIN}; the previous config is back, but nginx -t still fails, so the cause is elsewhere under /etc/nginx"
    fi

    # reload-or-restart, so a stopped nginx is started rather than left down.
    sudo systemctl reload-or-restart nginx
    sudo systemctl is-active --quiet nginx || die "nginx is not running after reload-or-restart"

    if [ "${tls}" = on ]; then
        info "nginx serves ${DOMAIN} over HTTPS"
    else
        info "nginx serves ${DOMAIN} over HTTP only: no certificate yet"
        info "Issue it, then run make nginx-install again:"
        info "    sudo certbot certonly --webroot -w ${ACME_WEBROOT} -d ${DOMAIN} --deploy-hook 'systemctl reload nginx'"
    fi
}

case "${1:-}" in
    install) install_config ;;
    check)   check ;;
    *)       die "usage: bash scripts/nginx_install.sh install|check" ;;
esac

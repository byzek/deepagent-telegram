#!/bin/sh
# Load this role's nftables rules, then run it as `egress` with every
# capability gone (including the NET_ADMIN used here), so a compromised
# process can't rewrite the rules.
set -eu

mode="${1:-enforcer}"
case "$mode" in
  enforcer|edge) ;;
  *) echo "usage: entrypoint.sh enforcer|edge" >&2; exit 64 ;;
esac

ports="" upstream=""
if [ "$mode" = edge ]; then
  routes=$(printf '%s' "${EDGE_ROUTES:?EDGE_ROUTES is required}" | tr -d ' ')
  ports=$(printf '%s' "$routes" | sed -e 's/=[^,]*//g')
  upstream=$(printf '%s' "$routes" | sed -e 's/[^,]*://g')
fi

sed -e "s|@SUBNETS@|${EGRESS_INTERNAL_SUBNETS:?EGRESS_INTERNAL_SUBNETS is required}|g" \
    -e "s|@UID@|$(id -u egress)|g" \
    -e "s|@UPSTREAM_PORTS@|${upstream}|g" \
    -e "s|@PORTS@|${ports}|g" \
    "/app/nft-${mode}.conf" > /tmp/nft.conf
nft -f /tmp/nft.conf

exec setpriv --reuid=egress --regid=egress --init-groups \
  --bounding-set=-all --inh-caps=-all --no-new-privs \
  python "/app/${mode}.py"

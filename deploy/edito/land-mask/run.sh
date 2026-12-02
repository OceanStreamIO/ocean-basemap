#!/usr/bin/env bash
# =============================================================================
# run.sh — rasterise the coastline for data renderers, as a Job
# =============================================================================
#   ./deploy/edito/land-mask/run.sh             # ship HEAD, start the Job
#   ./deploy/edito/land-mask/run.sh --dry-run   # validate only
#
# Runs the committed HEAD (git archive), so commit first. The code travels in
# the ConfigMap beside job.sh -- the package and its lock file are a few hundred
# KB -- so nothing is uploaded from here and kubectl is the only credential this
# needs; the Job reaches the bucket with the namespace's own. The archives land
# in s3://oceanstream-bucket/basemap-build/out/tiles/, not yet public; see the
# end of the Job's log for the two commands that publish them.
# =============================================================================
set -euo pipefail

NAMESPACE="${NAMESPACE:-project-oceanstream}"
CONTEXT="${KUBE_CONTEXT:-edito-oceanstream}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
CODE_REV="${CODE_REV:-$(git -C "$REPO" rev-parse --short HEAD)}"
JOB=basemap-land-mask

DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

info() { printf '\033[1;34m▶ %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m  ✓ %s\033[0m\n' "$*"; }

KUBECTL=(kubectl --context "$CONTEXT" -n "$NAMESPACE")
# Server side: a client-side apply would copy the tarball into the
# last-applied annotation, which is capped at 256 KB.
APPLY=("${KUBECTL[@]}" apply --server-side --force-conflicts)
(( DRY_RUN )) && APPLY+=(--dry-run=server)

info "Code $CODE_REV"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
tarball="ocean-basemap-$CODE_REV.tar.gz"
git -C "$REPO" archive --format=tar.gz --prefix=ocean-basemap/ -o "$tmp/$tarball" \
    "$CODE_REV" pyproject.toml uv.lock README.md src
ok "$tarball, $(( $(wc -c <"$tmp/$tarball") / 1024 )) KB"

info "Script and code"
"${KUBECTL[@]}" create configmap "$JOB" \
    --from-file=job.sh="$HERE/job.sh" --from-file="$tarball=$tmp/$tarball" \
    --dry-run=client -o yaml | "${APPLY[@]}" -f - >/dev/null
ok "configmap/$JOB"

info "Job"
manifest="$(sed "s/__CODE_REV__/$CODE_REV/" "$HERE/10-land-mask-job.yaml")"
if (( DRY_RUN )); then
    # The Job's own name only (the first), not the ConfigMap it mounts
    awk -v j="name: $JOB" '!done && $0 ~ j"$" { sub(j, j "-dryrun"); done = 1 } { print }' \
        <<<"$manifest" | "${APPLY[@]}" -f -
    ok "Dry run passed; nothing was started"
    exit 0
fi
"${KUBECTL[@]}" delete job "$JOB" --ignore-not-found --wait
"${APPLY[@]}" -f - <<<"$manifest"
ok "Started. Follow it with:"
echo "  kubectl --context $CONTEXT -n $NAMESPACE logs -f job/$JOB"

#!/usr/bin/env bash
# specs.sh build [DIR] - the specs image of this checkout (ADR 7).
#
# Builds the Cypress project in DIR (this repository's root by default:
# cypress.config.js, cypress/ and app/, as Git tracks them) into an image
# from specs/Dockerfile, reproducibly: SOURCE_DATE_EPOCH=0, timestamps
# rewritten, every file 0644 and every directory 0755, uncompressed, with the
# flagship's pinned BuildKit. It is pushed by its manifest's digest to the
# registry beside the kind cluster (scripts/models.sh registry, started here
# if it is not running), and the digest is printed: scripts/spec-job.py puts
# it in the spec Job, and admission takes only specs named by digest.
#
# SPECS_PLATFORM defaults to the Docker server's own (linux/amd64 on a CI
# runner, linux/arm64 on an arm64 laptop); the digest differs between them.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILDKIT=moby/buildkit:v0.32.2@sha256:28a898719c18a33f4e8000685287fa36fd0dd9560c6440227d3a732d79bb41d8
REPO=specs/cypress-cloud-triage-agent
PLATFORM="${SPECS_PLATFORM:-linux/$(docker version --format '{{.Server.Arch}}')}"

[ "${1:-}" = build ] || { sed -n '2,16p' "$0" >&2; exit 2; }
dir="$(cd "${2:-$ROOT}" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"; docker buildx rm specs >/dev/null 2>&1 || true' EXIT
mkdir -p "$work/context"
if [ "$dir" = "$ROOT" ]; then
  while IFS= read -r f; do
    mkdir -p "$work/context/$(dirname "$f")"
    cp "$ROOT/$f" "$work/context/$f"
  done < <(cd "$ROOT" && git ls-files -- cypress.config.js cypress app)
else
  cp -R "$dir/." "$work/context/"
fi
chmod -R u=rwX,go=rX "$work/context"
"$ROOT/scripts/models.sh" registry >/dev/null
docker buildx inspect specs >/dev/null 2>&1 \
  || docker buildx create --name specs --driver docker-container --driver-opt "image=$BUILDKIT" >/dev/null
SOURCE_DATE_EPOCH=0 docker buildx build --builder specs --platform "$PLATFORM" --provenance=false --sbom=false \
  -f "$ROOT/specs/Dockerfile" --output "type=oci,dest=$work/specs.tar,rewrite-timestamp=true,compression=uncompressed" \
  "$work/context" >/dev/null 2>"$work/build.log" || { cat "$work/build.log" >&2; exit 1; }
mkdir -p "$work/layout" && tar -xf "$work/specs.tar" -C "$work/layout"
python3 -I "$ROOT/scripts/push-layout.py" "$work/layout" 127.0.0.1:5001 "$REPO"

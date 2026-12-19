#!/usr/bin/env bash
set -euo pipefail
# Оператор один раз создает /opt/bluegreen-source как отдельный Git-клон.
[[ "$#" -eq 1 && "$1" =~ ^[0-9a-f]{40}$ ]] || { echo "Expected release commit SHA" >&2; exit 2; }
sha="$1"
controller=/opt/bluegreen
source_repo=/opt/bluegreen-source
git -C "$source_repo" fetch --tags origin
commit=$(git -C "$source_repo" rev-parse "$sha^{commit}")
# Разрешены только коммиты, на которые указывает тег релиза v*.
git -C "$source_repo" tag --points-at "$commit" | grep -E '^v[0-9]' >/dev/null
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
git -C "$source_repo" archive "$commit" | tar -x -C "$tmp"
image="bluegreen-demo:$commit"
docker build --tag "$image" "$tmp"
python3 "$controller/deploy.py" deploy "$image"

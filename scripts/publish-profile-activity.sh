#!/bin/bash
set -euo pipefail

pair=${1:?Expected the SVG artifact directory}
generated_ref=refs/heads/profile-generated
expected_tree=$'100644 blob activity-dark.svg\n100644 blob activity-light.svg'

verify_tree() {
  local entries
  entries=$(git ls-tree --format='%(objectmode) %(objecttype) %(path)' "$1")
  if [[ "$entries" != "$expected_tree" ]]; then
    echo "Expected exactly two regular SVGs in the Git tree." >&2
    exit 1
  fi
}

verify_tree HEAD
shopt -s dotglob nullglob
pair_entries=("$pair"/*)
if [[ -L "$pair" || ${#pair_entries[@]} != 2 ]]; then
  echo "Expected exactly two SVG artifacts." >&2
  exit 1
fi
for svg in activity-light.svg activity-dark.svg; do
  if [[ ! -f "$pair/$svg" || -L "$pair/$svg" || ! -f "$svg" || -L "$svg" ]]; then
    echo "Expected a regular file for $svg." >&2
    exit 1
  fi
done

python3 -IB - "$pair" "${BASH_SOURCE[0]%/*}" <<'PY'
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[2])
from profile_activity import PALETTES, validate_publication_week, validate_svg_pair

pair = Path(sys.argv[1])
snapshot = validate_svg_pair({theme: (pair / f"activity-{theme}.svg").read_bytes() for theme in PALETTES})
validate_publication_week(snapshot, datetime.now(timezone.utc))
PY

for svg in activity-light.svg activity-dark.svg; do
  cp -- "$pair/$svg" "$svg"
done
git add -- activity-light.svg activity-dark.svg
verify_tree "$(git write-tree)"
git diff --cached --check
changed=$(git diff --cached --name-only)

# Refuse branch creation or replacement if the remote moves after checkout.
export PROFILE_BASE
PROFILE_BASE=$(git rev-parse HEAD)
case "$changed" in
  '')
    if ! remote=$(git ls-remote --exit-code --refs origin "$generated_ref") ||
       [[ "$remote" != "$PROFILE_BASE"$'\t'"$generated_ref" ]]; then
      echo "The generated branch is missing or changed since checkout." >&2
      exit 1
    fi
    exit 0 ;;
  activity-dark.svg|activity-light.svg|$'activity-dark.svg\nactivity-light.svg') ;;
  *) exit 1 ;;
esac

hooks=$(mktemp -d)
trap 'rm -rf -- "$hooks"' EXIT
cat > "$hooks/pre-push" <<'HOOK'
#!/bin/bash
set -euo pipefail
read -r local_ref local_oid remote_ref remote_oid || exit 1
if [[ "$remote_ref" != refs/heads/profile-generated || "$remote_oid" != "$PROFILE_BASE" ]]; then
  echo "The generated branch is missing or changed since checkout." >&2
  exit 1
fi
if read -r extra; then exit 1; fi
HOOK
chmod +x "$hooks/pre-push"

git -c core.hooksPath="$hooks" -c user.name='github-actions[bot]' \
    -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
    commit -m 'Refresh public activity SVGs'
verify_tree HEAD
git -c core.hooksPath="$hooks" push origin "HEAD:$generated_ref"

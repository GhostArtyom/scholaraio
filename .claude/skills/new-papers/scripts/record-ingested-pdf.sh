#!/usr/bin/env bash
# Record a verified ingested PDF by content hash without storing local paths.
set -euo pipefail

skill_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
repo_dir=$(cd -- "$skill_dir/../../.." && pwd -P)
script_path="$skill_dir/scripts/record-ingested-pdf.sh"
hash_table=${SCHOLARAIO_PDF_HASH_TABLE:-"$repo_dir/workspace/_system/output/ingested-pdf-hashes.json"}

for dependency in jq sha256sum stat flock find; do
  command -v "$dependency" >/dev/null || { echo "Missing dependency: $dependency" >&2; exit 1; }
done

if [[ ${1:-} == "--scan-library" ]]; then
  [[ $# == 2 && -d "$2" ]] || { echo "Usage: $0 --scan-library PAPERS_DIR" >&2; exit 2; }
  papers_dir=$2
  while IFS= read -r -d '' meta_path; do
    paper_dir=${meta_path%/meta.json}
    while IFS= read -r -d '' pdf_path; do
      bash "$script_path" "$pdf_path" "$meta_path"
    done < <(find "$paper_dir" -maxdepth 1 -type f -iname '*.pdf' -print0 | sort -z)
  done < <(find "$papers_dir" -mindepth 2 -maxdepth 2 -type f -name 'meta.json' -print0 | sort -z)
  exit 0
fi

[[ $# == 2 ]] || { echo "Usage: $0 PDF_PATH META_JSON_PATH" >&2; exit 2; }
pdf_path=$1
meta_path=$2
[[ -f "$pdf_path" ]] || { echo "PDF does not exist: $pdf_path" >&2; exit 1; }
[[ -f "$meta_path" ]] || { echo "Paper metadata does not exist: $meta_path" >&2; exit 1; }
jq -e 'type == "object" and ((.id // "") | type == "string")' "$meta_path" >/dev/null

mkdir -p -- "$(dirname -- "$hash_table")"
lock_path="$hash_table.lock"
exec 9>"$lock_path"
flock -x 9

if [[ -s "$hash_table" ]]; then
  jq -e 'type == "object" and (.schema_version == 1) and (.files | type == "object")' "$hash_table" >/dev/null || {
    echo "Invalid PDF hash table: $hash_table" >&2
    exit 1
  }
else
  printf '{"schema_version":1,"files":{}}\n' > "$hash_table"
fi

before=$(stat -c '%s:%y' -- "$pdf_path")
sha256=$(sha256sum < "$pdf_path")
sha256=${sha256%% *}
after=$(stat -c '%s:%y' -- "$pdf_path")
[[ "$before" == "$after" ]] || { echo "PDF changed during hashing: $pdf_path" >&2; exit 1; }

paper_id=$(jq -r '.id // empty' "$meta_path")
[[ -n "$paper_id" ]] || paper_id=$(basename -- "$(dirname -- "$meta_path")")
paper_dir=$(basename -- "$(dirname -- "$meta_path")")
title=$(jq -r '.title // empty' "$meta_path")
year=$(jq -c '.year // null' "$meta_path")
verified=0
while IFS= read -r -d '' canonical_pdf; do
  canonical_sha=$(sha256sum < "$canonical_pdf")
  canonical_sha=${canonical_sha%% *}
  if [[ "$canonical_sha" == "$sha256" ]]; then
    verified=1
    break
  fi
done < <(find "$(dirname -- "$meta_path")" -maxdepth 1 -type f -iname '*.pdf' -print0)
[[ $verified == 1 ]] || {
  echo "Source PDF hash does not match a PDF in the paper directory: $paper_dir" >&2
  exit 1
}
temporary=$(mktemp "$(dirname -- "$hash_table")/.ingested-pdf-hashes.XXXXXX")
trap 'rm -f -- "$temporary"' EXIT

jq -S --arg sha256 "$sha256" --arg paper_id "$paper_id" --arg paper_dir "$paper_dir" \
  --arg title "$title" --argjson year "$year" '
  .files[$sha256] as $existing |
  if $existing and $existing.paper_id != $paper_id then
    error("hash is already linked to a different paper ID")
  else
    .files[$sha256] = {paper_id: $paper_id, paper_dir: $paper_dir, title: $title, year: $year}
  end
' "$hash_table" > "$temporary" || {
  echo "PDF hash $sha256 is already linked to another paper; review the existing record before changing it" >&2
  exit 1
}
mv -- "$temporary" "$hash_table"
printf 'Recorded SHA-256 %s for %s\n' "$sha256" "$paper_id"

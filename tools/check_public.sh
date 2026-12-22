#!/usr/bin/env bash
# Scan the tree (and optionally git history) for personal paths, keys, session links and similar leaks.
# Names with a rank, receipt numbers and anything inside history blobs are checked by check_private.py.
# Usage: tools/check_public.sh [--history]   exit 0 = clean
# Extra private patterns (names, hosts) can be supplied in a file outside the repo:
#   CHECK_PUBLIC_EXTRA=/path/to/patterns.txt   (one extended regex per line)
set -u
cd "$(dirname "$0")/.."
# Use the system grep directly: shell grep wrappers can skip ignored paths or hit regex limits silently.
G=grep; [ -x /usr/bin/grep ] && G=/usr/bin/grep
# Any '.local' host name, whatever follows it. The one exception is the Python call written exactly 'self.local(',
# which is not a host; other text on the same line is still checked.
LOCAL_HOST='\.local([^A-Za-z0-9_(]|$)|(^|[^f]|[^l]f|[^e]lf|[^s]elf|[A-Za-z0-9_.-]self)\.local\('
PAT='/Users/|/home/[a-z]|C:\\Users|sk-(proj-|ant-|or-v1-)?[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{35}|up_[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20}|github_pat_|AKIA[0-9A-Z]{16}|xox[bp]-|Bearer [A-Za-z0-9]{12}|-----BEGIN [A-Z ]*PRIVATE KEY|claude\.ai/(code|chat|share|artifact)|@gmail\.|@naver\.|@korea\.kr|@kakao\.com|@daum\.net|@hanmail\.net|ssh [a-z0-9-]+ |'"$LOCAL_HOST"'|/tmp/'
TREE_PAT="$PAT"
if [ -n "${CHECK_PUBLIC_EXTRA:-}" ] && [ -f "$CHECK_PUBLIC_EXTRA" ]; then
  EXTRA_PAT="$(paste -sd'|' "$CHECK_PUBLIC_EXTRA")"
  PAT="$PAT|$EXTRA_PAT"
  TREE_PAT="$TREE_PAT|$EXTRA_PAT"
fi
# The top-level runs/ holds local-only canonical stores; skip it only while git really ignores it.
# With git, list files through git so a nested runs/ folder is still scanned.
in_git=0; git rev-parse -q --git-dir >/dev/null 2>&1 && in_git=1
list_files() {
  if [ "$in_git" = 1 ]; then git ls-files -z --cached --others --exclude-standard
  else find . -type f ! -path './runs/*' ! -path '*/__pycache__/*' ! -path '*/.pytest_cache/*' ! -path '*/.git/*' -print0; fi
}
tracked_bad=0
if [ "$in_git" = 1 ]; then
  tracked_bad=$(git ls-files | "$G" -E '(^runs/|\.db$|\.sqlite3?$|\.bak($|_)|(^|/)\.env($|\.)|\.corrupt$|(^|/)\.[^/]+\.lock$)' | tee /dev/stderr | wc -l | tr -d ' ')
fi
n=$(list_files | { "$G" -zvE '(^|/)check_public\.sh$|\.(gz|db|pyc)$|\.bak' || true; } | xargs -0 "$G" -niE "$TREE_PAT" /dev/null 2>/dev/null | tee /dev/stderr | wc -l | tr -d ' ')
n=$((n + tracked_bad))
# Data rows (plain and gzip): phone numbers (hyphenated, unhyphenated, area short numbers, leftover extensions), e-mail addresses and RRNs.
CONTACT='(^|[^0-9])(0[0-9]{1,2}|1[5-9][0-9]{2})[-.)] ?[0-9]{3,4}[-. ][0-9]{4}([^0-9]|$)|(^|[^A-Za-z0-9])(\+820?|0)(2[0-9]{7,8}|(1[016789]|[3-6][1-5]|70)[0-9]{7,8})([^A-Za-z0-9]|$)|(^|[^A-Za-z0-9])0(2|[3-6][1-5])-[0-9]{4}([^A-Za-z0-9-]|$)|\[연락처 생략\][, ~/∼-]+[0-9]{1,4}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(^|[^0-9])[0-9]{2}(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01]) ?- ?[1-4][0-9]{6}([^0-9]|$)'
PII="$CONTACT"''
# Count matching lines in one file or one stored blob; only the place is reported. Tests may carry made-up contacts.
scan_one() {
  name="$2"; pat="$TREE_PAT|$PII"; case "/$name" in /data/*|/./data/*) ;; */tests/*) pat="$TREE_PAT";; esac
  if [ "$1" = file ]; then src() { cat "$name"; }; else src() { git cat-file blob "$1"; }; fi
  if [ "${name%.gz}" != "$name" ]; then c=$(src "$1" | gzip -dc 2>/dev/null | "$G" -aicE "$pat"); else c=$(src "$1" | "$G" -aicE "$pat"); fi
  [ "$c" != 0 ] && echo "pii/leak: $name $c" >&2
  echo "$c"
}
export -f scan_one; export G TREE_PAT PII
# Reads NUL-separated "file|<sha>", "<name>" pairs, scans four at a time and prints the total.
scan_all() { xargs -0 -n 2 -P 4 bash -c '[ $# = 2 ] || exit 0; scan_one "$@"' scan | awk '{n += $1} END {print n + 0}'; }
# Everything under data/, plus compressed files anywhere else.
p=$({ find data -type f ! -name '*.db' ! -name '*.pyc' -print0
      list_files | { "$G" -zE '\.gz$' || true; } | { "$G" -zvE '^(\./)?data/' || true; }
    } | while IFS= read -r -d '' f; do printf 'file\0%s\0' "$f"; done | scan_all)
# Outside data/ the tests carry made-up contact strings on purpose, so only they are skipped.
c=$(list_files | { "$G" -zvE '^(\./)?data/|(^|/)tests/|(^|/)check_public\.sh$|\.(db|pyc)$' || true; } | xargs -0 "$G" -niE "$CONTACT" /dev/null 2>/dev/null | tee /dev/stderr | wc -l | tr -d ' ')
p=$((p + c))
h=0
if [ "${1:-}" = "--history" ] && git rev-parse -q --verify HEAD >/dev/null; then
  h_tree=$(git log -p --all -- . ':!tools/check_public.sh' | "$G" -iE "^\+.*($TREE_PAT)" | tee /dev/stderr | wc -l | tr -d ' ')
  h_data=$(git log -p --all -- data | "$G" -iE "^\+.*($PII)" | tee /dev/stderr | wc -l | tr -d ' ')
  # A patch shows neither the contents of compressed files nor the commit and tag messages.
  h_gz=$(git rev-list --objects --all | "$G" -E '\.gz$' | sort -u -k1,1 \
    | while read -r sha name; do printf '%s\0%s\0' "$sha" "$name"; done | scan_all)
  h_msg=$({ git log --all --format='%h %s%n%b'; git for-each-ref --format='%(contents)' refs/tags; } \
    | sed -E 's/<[A-Za-z0-9._+-]*noreply[A-Za-z0-9._+-]*@[A-Za-z0-9.-]+>//g' | "$G" -aicE "$TREE_PAT|$CONTACT")
  [ "$h_msg" != 0 ] && echo "pii/leak: history commit or tag messages $h_msg" >&2
  h=$((h_tree + h_data + h_gz + h_msg))
fi
PY="${PYTHON:-python3}"
if [ "${1:-}" = "--history" ]; then "$PY" tools/check_private.py --history; else "$PY" tools/check_private.py; fi
private=$?
echo "check_public: tree=$n data=$p history=$h private_exit=$private"
[ "$n" = 0 ] && [ "$p" = 0 ] && [ "$h" = 0 ] && [ "$private" = 0 ]

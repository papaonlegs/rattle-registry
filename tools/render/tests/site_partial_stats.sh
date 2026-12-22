#!/bin/sh
# End-to-end: the whole site generator with no stats, and with partial stats.
#
#   bazel build //tools/site:site
#   tools/render/tests/site_partial_stats.sh bazel-bin/tools/site/site
#
# Needs a built generator, so it runs where Rattle is bootstrapped, not in CI.
# Exits non-zero on the first failed check.

set -eu
SITE="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

ok() { echo "  ok   $1"; }
no() { echo "  FAIL $1"; exit 1; }
order() { grep -o 'data-name="[a-z0-9_]*"' "$1" | sed 's/data-name="//; s/"$//' | tr '\n' ' '; }

modules=$(ls -d "$ROOT"/modules/*/ | wc -l | tr -d ' ')

# --- 1. no stats/ at all -------------------------------------------------------
mkdir "$WORK/none"
cp -r "$ROOT/modules" "$ROOT/site" "$ROOT/bazel_registry.json" "$WORK/none/"
"$SITE" "$WORK/none" "$WORK/out-none" > /dev/null
n=$(grep -o "No download data yet" "$WORK/out-none/index.html" | wc -l | tr -d ' ')
[ "$n" = "$modules" ] && ok "no stats: all $n rows say so" || no "no stats: $n of $modules rows say so"
first=$(order "$WORK/out-none/index.html" | cut -d' ' -f1)
expect=$(ls "$ROOT/modules" | sort | head -1)
[ "$first" = "$expect" ] && ok "no stats: ordered by name" || no "no stats: first row is $first, not $expect"
for page in "$WORK"/out-none/m/*/index.html; do
  grep -q "No download data yet" "$page" || no "no stats: $page has no notice"
  grep -q "<svg" "$page" && no "no stats: $page draws a chart from nothing"
done
ok "no stats: every module page renders, without a chart"

# --- 2. partial stats ----------------------------------------------------------
# A module the snapshot has never seen, one whose entry was dropped, and nulls.
cp -r "$WORK/none" "$WORK/part"
mkdir -p "$WORK/part/stats" "$WORK/part/modules/zzz_new/0.1.0"
some=$(ls "$ROOT/modules" | head -1)
somever=$(ls "$ROOT/modules/$some" | grep -v metadata | head -1)
cp "$ROOT/modules/$some/$somever/"* "$WORK/part/modules/zzz_new/0.1.0/"
echo '{"versions":["0.1.0"]}' > "$WORK/part/modules/zzz_new/metadata.json"
cat > "$WORK/part/stats/latest.json" <<'JSON'
{"schema":1,"generated_at":"2027-01-01T04:17:00Z","own_traffic_cutoff":"2026-12-23","modules":{
 "rattle_crypto":{"downloads":50,"downloads_30d":40,"downloads_30d_complete":true,"daily":[null,1,2,null],
   "stars":null,"latest_release":"2026-12-21T15:49:32Z","versions":{"0.3.0":{"downloads":null,"size":null}}},
 "rattle_tar":{"downloads":60,"downloads_30d":40,"downloads_30d_complete":false,"stars":3,"open_issues":1,
   "latest_release":"2026-12-21T16:26:48Z","versions":{}},
 "coilson":{"downloads":"many","downloads_30d":-4}
}}
JSON
"$SITE" "$WORK/part" "$WORK/out-part" > /dev/null
got=$(order "$WORK/out-part/index.html")
case "$got" in
  "rattle_tar rattle_crypto "*) ok "partial: counted modules first, tie on 30 days broken by all-time" ;;
  *) no "partial: order is $got" ;;
esac
case "$got" in
  *" zzz_new ") ok "partial: the new module renders, sorted last" ;;
  *) no "partial: zzz_new is not last in: $got" ;;
esac
grep -q "<dd>40+</dd>" "$WORK/out-part/m/rattle_tar/index.html" && ok "partial: incomplete window shown as a lower bound" || no "partial: no lower bound"
grep -q "No download data yet" "$WORK/out-part/m/coilson/index.html" && ok "partial: a malformed count is no data, not a number" || no "partial: malformed count shown"
grep -q 'class="gap"' "$WORK/out-part/m/rattle_crypto/index.html" && ok "partial: null days are gaps" || no "partial: null days drawn"
grep -q '<td class="num">&ndash;</td>' "$WORK/out-part/m/rattle_crypto/index.html" && ok "partial: unknown version count is a dash" || no "partial: unknown version count"
grep -q "Stars" "$WORK/out-part/m/rattle_crypto/index.html" && no "partial: stars tile without stars" || ok "partial: no stars tile when stars are unknown"
[ -f "$WORK/out-part/m/zzz_new/index.html" ] && ok "partial: the new module has a page" || no "partial: no page for zzz_new"
for o in updated name; do
  [ "$(order "$WORK/out-part/sort/$o/index.html" | wc -w)" = "$((modules + 1))" ] || no "partial: sort/$o lost a module"
done
ok "partial: every order lists every module"
echo "site_partial_stats: all checks passed"

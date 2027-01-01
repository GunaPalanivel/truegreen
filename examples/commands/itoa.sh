set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
rustc --edition=2021 --crate-type lib --crate-name itoa src/lib.rs -o "$tmp/libitoa.rlib"
rustc --edition=2021 --test tests/test.rs --extern itoa="$tmp/libitoa.rlib" -o "$tmp/test"
"$tmp/test"

#!/usr/bin/env bash
# Build the scoring kernel and copy it next to the Python package.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
manifest="$root/rust/sim_kernel/Cargo.toml"
export PYO3_BUILD_EXTENSION_MODULE=1

cargo build --release --manifest-path "$manifest"

case "$(uname -s)" in
  Darwin)
    src="$root/rust/sim_kernel/target/release/libsim_kernel_rust.dylib"
    ;;
  *)
    src="$root/rust/sim_kernel/target/release/libsim_kernel_rust.so"
    ;;
esac
dest="$root/src/ceminidfs/_sim_kernel_rust.so"
cp -f "$src" "$dest"

# macOS kills a freshly linked cdylib that keeps the stale linker signature.
# An ad-hoc signature makes the copy loadable again.
if [[ "$(uname -s)" == "Darwin" ]] && command -v codesign >/dev/null 2>&1; then
  codesign --force --sign - "$dest" >/dev/null 2>&1 || true
fi

printf '%s\n' "$dest"

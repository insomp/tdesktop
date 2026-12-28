#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/../.."
src=Telegram/SourceFiles
tools=tools/independent_backend
build=${1:-out/independent-backend}
mkdir -p "$build"
build=$(realpath "$build")
export TMPDIR="$build"

prefix=${QT_PREFIX:-/usr}
prefix=$(realpath "$prefix")
for qt in "$prefix"/include/{qt6,*/qt6}; do
	[[ -f "$qt/QtCore/QCoreApplication" ]] && break
done
for lib in "$prefix"/{lib,lib64,lib/*}; do
	[[ -e "$lib/libQt6Core.so" ]] && break
done
if [[ ! -f "$qt/QtCore/QCoreApplication" || ! -e "$lib/libQt6Core.so" ]]; then
	echo "Qt6Core development files missing under $prefix. Set QT_PREFIX." >&2
	exit 1
fi
export LD_LIBRARY_PATH="$lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

python3 -IB "$src/codegen/scheme/codegen_scheme.py" "-o$build/scheme" \
	"$src/mtproto/scheme/api.tl" "$src/mtproto/scheme/mtproto.tl"

"${CXX:-c++}" -std=c++20 -D_DEBUG -O0 -fPIC -pipe \
	-I"$build" -I"$src" -ITelegram/lib_base -ITelegram/lib_rpl -ITelegram/lib_tl \
	-I"$qt" -I"$qt/QtCore" -I"$prefix/include" \
	"$build/scheme.cpp" "$src/tests/test_independent_backend.cpp" \
	"$tools/assertion.cpp" -L"$lib" -lQt6Core -o "$build/test_independent_backend"

"$build/test_independent_backend" "$(command -v python3)" "$tools/bridge.py"

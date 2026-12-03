# NCrypt backport — build and distribution notes

## Provenance

- Upstream: https://github.com/ValveSoftware/wine
- Wine commit: `957ac7cfa4f533fe995b3cccdddf9646b25f16f0`
- Valve tag used in the original experiment: `proton-wine-11.0-3`
- Tested runtime: Proton 11.0-3, Windows x64, Manjaro Linux.
- Change: narrowly scoped ECDSA P-256 public-key import and curve descriptor
  handling in `dlls/ncrypt/main.c`; signature verification is unchanged.
- Wine's original NCrypt copyright notice identifies Alex Henrie (2016).
  Wine NCrypt is LGPL-2.1-or-later; preserve the upstream notices.
- `ncrypt-p256-backport.patch` is the actual experimental functional patch,
  not a reconstructed approximation.
- `ncrypt-regression.c` is the standalone test used in the investigation, with
  the provider identifier corrected to its explicit Windows name.

The test run on the original environment passed 25 checks including valid
signature acceptance, modified signature/hash rejection and wrong-key
signature rejection. Constellation's v151 to v156 automatic update and restart
then succeeded with the PowerShell wrapper installed through Protontricks.

## Build a new copy

Use a fresh dedicated checkout, not a live Proton installation. Install the
normal Wine build prerequisites, including Git, GNU make, GCC, Clang/LLVM,
LLD, flex, bison, pkg-config, and Autoconf (plus any dependencies reported
by configure). This procedure targets only the Windows x64 NCrypt DLL; it
does not build the complete Wine runtime. The exact toolchain in the original
experiment was Clang 23.1.5 with LLD; other versions are not validated here.

From the directory containing this BUILD.md:

```bash
COMPAT="$(pwd -P)"
WORK="$(mktemp -d)"
git clone https://github.com/ValveSoftware/wine.git "$WORK/wine"
git -C "$WORK/wine" checkout --detach 957ac7cfa4f533fe995b3cccdddf9646b25f16f0
git -C "$WORK/wine" apply --check "$COMPAT/ncrypt-p256-backport.patch"
git -C "$WORK/wine" apply "$COMPAT/ncrypt-p256-backport.patch"

WINE_SRC="$WORK/wine"
BUILD_DIR="$WORK/wine-build-ncrypt"

(cd "$WINE_SRC" && ./autogen.sh)
mkdir -p "$BUILD_DIR"
cd "$BUILD_DIR"
"$WINE_SRC/configure" --enable-win64 --disable-tests \
    --without-x --without-wayland --without-vulkan --without-opengl \
    --without-freetype --without-fontconfig --without-alsa \
    --without-pulse --without-gstreamer
make -j"$(nproc)" dlls/ncrypt/x86_64-windows/ncrypt.dll

# Native-style relink: deliberately omit -Wl,--wine-builtin.
tools/winegcc/winegcc \
    -o "$WORK/ncrypt.dll" \
    --wine-objdir . -b x86_64-windows -shared \
    "$WINE_SRC/dlls/ncrypt/ncrypt.spec" -Wb,--prefer-native \
    dlls/ncrypt/x86_64-windows/main.o \
    dlls/bcrypt/x86_64-windows/libbcrypt.a \
    dlls/winecrt0/x86_64-windows/libwinecrt0.a \
    libs/compiler-rt/x86_64-windows/libcompiler-rt.a \
    dlls/ucrtbase/x86_64-windows/libucrtbase.a \
    dlls/kernel32/x86_64-windows/libkernel32.a \
    dlls/ntdll/x86_64-windows/libntdll.a \
    --no-default-config -fms-hotpatch -Wl,-debug:dwarf -Wl,--build-id

file "$WORK/ncrypt.dll"
llvm-readobj --coff-imports "$WORK/ncrypt.dll"
if LC_ALL=C grep -aq 'Wine builtin DLL' "$WORK/ncrypt.dll"; then
    echo 'Unexpected Wine builtin marker' >&2
    exit 1
fi
sha256sum "$WORK/ncrypt.dll"
```

This recipe reproduces the tested build and relink procedure, but a newly
compiled binary is not guaranteed to be bit-identical or compatible with
every Wine/Proton version. Retest each binary before publishing. The native
PE module uses Windows/Wine runtime exports rather than Linux shared-library
linkage. Debug sections may contain local build paths. If you strip debug
information from a release copy, rerun the tests against that exact copy.

## Regression test build

From the same configured build directory:

```bash
make -j"$(nproc)" dlls/ncrypt/x86_64-windows/libncrypt.a
mkdir -p "$WORK/regression"
cp "$WORK/ncrypt.dll" "$WORK/regression/ncrypt.dll"
tools/winegcc/winegcc \
    --wine-objdir . -b x86_64-windows -mconsole --no-default-config \
    -I"$WINE_SRC/include" -I"$WINE_SRC/include/msvcrt" -I"$BUILD_DIR/include" \
    -D_UCRT -o "$WORK/regression/ncrypt-regression.exe" \
    "$COMPAT/ncrypt-regression.c" \
    dlls/ncrypt/x86_64-windows/libncrypt.a \
    dlls/bcrypt/x86_64-windows/libbcrypt.a \
    dlls/winecrt0/x86_64-windows/libwinecrt0.a \
    libs/compiler-rt/x86_64-windows/libcompiler-rt.a \
    dlls/ucrtbase/x86_64-windows/libucrtbase.a \
    dlls/kernel32/x86_64-windows/libkernel32.a \
    dlls/ntdll/x86_64-windows/libntdll.a
```

Run the test executable under the target Proton environment with the
candidate DLL next to it and `WINEDLLOVERRIDES="ncrypt=n"`. Check
`ncrypt-regression.log` and the loader trace. Expect 25 checks, zero failures.
Verify that the loaded NCrypt path is the regression directory, not system32.

## Source availability and redistribution

Keep the original copyright notices, LGPL-2.1 text and patch alongside the
binary. Provide the complete corresponding Wine source for the binary as
well, including the build recipe and any additional local changes used in
the build. An upstream commit link alone is not the same thing as supplying
corresponding source. One convenient way to make the source available
alongside the release is to archive the exact base checkout:

```bash
git -C "$WINE_SRC" archive --format=tar.gz \
    --prefix=wine-957ac7c/ \
    -o "$COMPAT/wine-957ac7c-source.tar.gz" \
    957ac7cfa4f533fe995b3cccdddf9646b25f16f0
```

Check for any additional source/submodule/build inputs not covered by that
archive and supply those as needed. The base source plus the included
patch and build recipe should reproduce the modified source; do not omit
upstream notices or the licenses of linked components. You can distribute
the complete source as a separate companion download alongside the mod
archive rather than requiring every player to download it. Review the
applicable LGPL terms before public distribution. This bundle does not
contain the complete Wine source tree or the compiled DLL yet.

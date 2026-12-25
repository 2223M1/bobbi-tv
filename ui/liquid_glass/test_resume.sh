#!/bin/sh
# Host-only surfaceless EGL regression; never writes the real /run directory.
set -eu
: "${HOST_CC:=cc}"
out=${1:?new test output directory required}
test ! -e "$out"
mkdir -p "$out/runtime"
source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# Standard compiler/linker flag variables permit local, uninstalled GL headers.
"$HOST_CC" -O2 -g0 ${CPPFLAGS:-} ${LDFLAGS:-} \
  "$source_dir/../../tests/native/glass_resume_frame.c" -o "$out/resume-test" \
  ${LDLIBS:--lGLESv2 -lEGL -ldl -lm}
mkdir -p "$out/runtime/gles2"
LIBGL_ALWAYS_SOFTWARE=1 MESA_GLES_VERSION_OVERRIDE=2.0 "$out/resume-test" "$out/runtime/gles2"
LIBGL_ALWAYS_SOFTWARE=1 MESA_GLES_VERSION_OVERRIDE=3.0 TEST_ES3=1 "$out/resume-test" "$out/runtime"

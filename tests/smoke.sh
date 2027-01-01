#!/usr/bin/env bash
# End-to-end check with a real Blender: convert a tiny model and build a preview page.
#   tests/smoke.sh path/to/convert3d
set -eu
BIN=$(readlink -f "${1:?usage: smoke.sh path/to/convert3d}")
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"

"$BIN" doctor
printf 'v 0 0 0\nv 1 0 0\nv 0 1 0\nv 0 0 1\nf 1 2 3\nf 1 2 4\nf 1 3 4\nf 2 3 4\n' > tet.obj

"$BIN" convert --overwrite --to glb tet.obj
[[ $(head -c4 tet.glb) == glTF ]] || { echo "tet.glb is not a glTF binary" >&2; exit 1; }

"$BIN" convert --overwrite --to fbx tet.glb
test -s tet.fbx

"$BIN" convert --overwrite --to wrl tet.glb
grep -q 'IndexedFaceSet' tet.wrl || { echo "tet.wrl has no mesh" >&2; exit 1; }

# One all-zero Gaussian splat, there and back.
{
  printf 'ply\nformat binary_little_endian 1.0\nelement vertex 1\n'
  printf 'property float %s\n' x y z f_dc_0 f_dc_1 f_dc_2 opacity scale_0 scale_1 scale_2 rot_0 rot_1 rot_2 rot_3
  printf 'end_header\n'
  head -c 56 /dev/zero
} > splat.ply
"$BIN" convert --overwrite --to spz splat.ply
"$BIN" convert --overwrite --to ply --out-dir back splat.spz
grep -aq 'element vertex 1$' back/splat.ply || { echo "the splat did not survive .spz" >&2; exit 1; }
"$BIN" convert --overwrite --to glb splat.spz
[[ $(head -c4 splat.glb) == glTF ]] || { echo "splat.glb is not a glTF binary" >&2; exit 1; }

page=$("$BIN" view --no-open tet.obj)
grep -q 'tet.obj' "$page" || { echo "the preview page does not name the model" >&2; exit 1; }
echo "smoke test passed"

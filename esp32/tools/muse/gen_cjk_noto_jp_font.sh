#!/bin/sh
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Regenerates components/muse/fonts/muse_font_cjk_noto_jp_16.c: Noto Sans CJK JP
# Regular at 16 px, 4 bpp, for printable ASCII, CJK punctuation, kana (excluding
# U+3031/U+3032 tall vertical repeat marks so line_height stays compact),
# fullwidth forms, common Japanese symbols, and 6,358 Japanese kanji (JIS X 0208
# Level 1 & 2 plus 2010 Joyo BMP additions). Needs curl, shasum, python3 and npx.
set -eu

HERE="$(cd "$(dirname "$0")/../.." && pwd)"
OUT="$HERE/components/muse/fonts/muse_font_cjk_noto_jp_16.c"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# Noto Sans CJK JP Regular 2.004, from a fixed noto-cjk commit; anything else
# that comes back stops the script before it writes the font.
COMMIT=f8d157532fbfaeda587e826d4cd5b21a49186f7c
SHA256=68a3fc98800b2a27b371f2fb79991daf3633bd89309d4ffaa6946fd587f375b5
curl -fsSL -o "$TMP/NotoSansCJKjp-Regular.otf" \
    "https://github.com/notofonts/noto-cjk/raw/$COMMIT/Sans/OTF/Japanese/NotoSansCJKjp-Regular.otf"
echo "$SHA256  $TMP/NotoSansCJKjp-Regular.otf" | shasum -a 256 -c - >/dev/null || {
    echo "NotoSansCJKjp-Regular.otf: SHA-256 is not $SHA256; not writing $OUT" >&2
    exit 1
}
KANJI=$(python3 -c '
cps = set()
for ku in range(16, 85):
    for ten in range(1, 95):
        try:
            ch = bytes([0xA0 + ku, 0xA0 + ten]).decode("euc_jp")
            if len(ch) == 1 and 0x4E00 <= ord(ch) <= 0x9FFF:
                cps.add(ord(ch))
        except UnicodeDecodeError:
            pass
# 2010 Joyo kanji BMP additions outside JIS X 0208 Level 1 & 2.
cps.update([0x525D, 0x5861, 0x9830])
s = sorted(cps)
ranges = []
a = b = s[0]
for c in s[1:]:
    if c == b + 1:
        b = c
    else:
        ranges.append(f"{hex(a)}-{hex(b)}" if a != b else hex(a))
        a = b = c
ranges.append(f"{hex(a)}-{hex(b)}" if a != b else hex(a))
print(",".join(ranges))')
npx -y lv_font_conv@1.5.3 --font "$TMP/NotoSansCJKjp-Regular.otf" --size 16 --bpp 4 \
    --format lvgl --lv-font-name muse_font_cjk_noto_jp_16 --no-compress --no-kerning \
    -r 0x20-0x7E \
    -r 0x3000-0x3030,0x3033-0x30FF \
    -r 0xFF00-0xFFEF \
    -r 0x00B0-0x00B1,0x00D7,0x00F7,0x2010-0x2027,0x203B,0x2190-0x2193,0x25A0-0x25CB,0x2605-0x2606 \
    -r "$KANJI" -o "$TMP/font.c"
# Noto's notice, above lv_font_conv's own header.
{ cat <<'EOF'
/*
 * Noto Sans CJK JP Regular 2.004 from Noto Sans CJK
 * (https://github.com/notofonts/noto-cjk), an unaltered subset converted for
 * LVGL by tools/muse/gen_cjk_noto_jp_font.sh.
 * © 2014-2021 Adobe (http://www.adobe.com/).
 * Licensed under the SIL Open Font License 1.1; see LICENSE-noto-cjk.txt.
 */

EOF
  sed -e 's|#include "lvgl/lvgl.h"|#include "lvgl.h"|' -e "s|$TMP/||g" "$TMP/font.c"; } > "$OUT"
echo "wrote $OUT"

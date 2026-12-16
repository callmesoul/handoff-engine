#!/bin/sh
set -eu

work=$(mktemp -d /tmp/handoff-vips.XXXXXX)
trap 'rm -rf "$work"' EXIT

vips --version
vips black "$work/input.png" 16 8 --bands=3
vips thumbnail "$work/input.png" "$work/thumbnail.webp" 8

loader=$(vipsheader -f vips-loader "$work/thumbnail.webp")
width=$(vipsheader -f width "$work/thumbnail.webp")
height=$(vipsheader -f height "$work/thumbnail.webp")
if [ "$loader" != webpload ] || [ "$width" != 8 ] || [ "$height" != 4 ]; then
    printf >&2 'WebP smoke failed: loader=%s dimensions=%sx%s\n' "$loader" "$width" "$height"
    exit 1
fi
vips getpoint "$work/thumbnail.webp" 0 0 >/dev/null
printf 'PASS vips decoded WebP thumbnail (%sx%s)\n' "$width" "$height"

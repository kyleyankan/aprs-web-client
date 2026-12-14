#!/usr/bin/env bash
# Build the data for the optional "Simple" street map (docker-compose.basemap.yml):
#
#     bash scripts/build_basemap.sh WEST,SOUTH,EAST,NORTH [STYLE] [FOLDER]
#
#     bash scripts/build_basemap.sh -100,38,-97,41            # a 3 by 3 degree box
#     bash scripts/build_basemap.sh -100,38,-97,41 grayscale
#
# STYLE is light (default), dark, white, grayscale or black.
# FOLDER is where the data goes (default: tiles/basemap in this project).
#
# It downloads, from the Protomaps project:
#   - the part of the daily OpenStreetMap build that covers your box
#     (about 1 GB for a box 250 miles across; detail to zoom 15),
#   - the fonts and icons the map is drawn with (about 15 MB),
#   - the style, which it writes as styles/STYLE.json.
# Everything runs in throwaway containers; nothing is installed on this machine.
# Run it again with another STYLE to change the look: the map data is kept.
#
# Map data © OpenStreetMap contributors (ODbL). Fonts: SIL Open Font License.
set -euo pipefail

PMTILES_IMAGE="protomaps/go-pmtiles:v1.31.2"
RENDER_IMAGE="maptiler/tileserver-gl:v5.7.0"
STYLE_PACKAGE="@protomaps/basemaps@5.7.2"
BUILDS_URL="https://build-metadata.protomaps.dev/builds.json"
BUILD_BASE="https://build.protomaps.com"
ASSETS_URL="https://codeload.github.com/protomaps/basemaps-assets/tar.gz/refs/heads/main"

usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

BBOX="${1:-}"
STYLE="${2:-light}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${3:-$APP_DIR/tiles/basemap}"

[[ "$BBOX" =~ ^-?[0-9.]+,-?[0-9.]+,-?[0-9.]+,-?[0-9.]+$ ]] || usage
case "$STYLE" in light | dark | white | grayscale | black) ;; *) usage ;; esac

step() { printf '\n==> %s\n' "$*"; }

mkdir -p "$OUT/styles" "$OUT/fonts" "$OUT/sprites"
OUT="$(cd "$OUT" && pwd)"

if [ -s "$OUT/region.pmtiles" ]; then
    step "Keeping the map data already in $OUT/region.pmtiles"
else
    step "Finding the latest OpenStreetMap build"
    build="$(docker run --rm --entrypoint node -e BUILDS_URL="$BUILDS_URL" "$RENDER_IMAGE" -e '
        fetch(process.env.BUILDS_URL).then((r) => r.json()).then((builds) => {
            console.log(builds.map((b) => b.key).sort().pop());
        });')"
    [[ "$build" =~ ^[0-9]{8}\.pmtiles$ ]] || { echo "Could not read the list of builds." >&2; exit 1; }
    echo "$build"

    step "Downloading the map data for $BBOX"
    docker run --rm --user "$(id -u):$(id -g)" -v "$OUT":/out "$PMTILES_IMAGE" \
        extract "$BUILD_BASE/$build" /out/region.pmtiles.part --bbox="$BBOX"
    mv "$OUT/region.pmtiles.part" "$OUT/region.pmtiles"
fi

step "Downloading fonts and icons"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
curl -fsSL --retry 3 -o "$tmp/assets.tar.gz" "$ASSETS_URL"
tar -xzf "$tmp/assets.tar.gz" -C "$tmp"
cp -R "$tmp"/basemaps-assets-*/fonts/. "$OUT/fonts/"
cp "$tmp"/basemaps-assets-*/sprites/v4/* "$OUT/sprites/"

step "Writing the $STYLE style"
# The style is printed by the container and saved here, so the container
# needs no write access to the folder.
docker run --rm --entrypoint sh -e HOME=/tmp -e STYLE="$STYLE" -e STYLE_PACKAGE="$STYLE_PACKAGE" "$RENDER_IMAGE" -c '
    mkdir -p /tmp/style && cd /tmp/style &&
    npm install --no-audit --no-fund --silent "$STYLE_PACKAGE" >&2 &&
    cat > make.mjs <<"EOF"
import { layers, namedFlavor } from "@protomaps/basemaps";
const style = process.env.STYLE;
console.log(JSON.stringify({
    version: 8,
    name: "Simple (" + style + ")",
    glyphs: "{fontstack}/{range}.pbf",
    sprite: style,
    sources: {
        protomaps: { type: "vector", url: "pmtiles://region.pmtiles", attribution: "© OpenStreetMap" },
    },
    layers: layers("protomaps", namedFlavor(style), { lang: "en" }),
}, null, 1));
EOF
    node make.mjs' > "$OUT/styles/$STYLE.json.part"
[ -s "$OUT/styles/$STYLE.json.part" ] || { echo "The style could not be written." >&2; exit 1; }
mv "$OUT/styles/$STYLE.json.part" "$OUT/styles/$STYLE.json"

cat > "$OUT/config.json" <<EOF
{
  "options": {
    "paths": {
      "root": "/data",
      "styles": "styles",
      "fonts": "fonts",
      "sprites": "sprites",
      "pmtiles": "",
      "mbtiles": ""
    }
  },
  "styles": {
    "simple": { "style": "$STYLE.json" }
  },
  "data": {
    "region": { "pmtiles": "region.pmtiles" }
  }
}
EOF

step "Done"
du -sh "$OUT" | awk '{print $1 "  " $2}'
cat <<EOF

Next, in .env:
  add docker-compose.basemap.yml to COMPOSE_FILE, and set
  TILE_CUSTOM_URL=http://basemap:8080/styles/simple/256/{z}/{x}/{y}.webp
  TILE_CUSTOM_NAME=Simple
  TILE_CUSTOM_ATTRIBUTION="© OpenStreetMap"
  TILE_CUSTOM_MAXZOOM=17
then: docker compose up -d
EOF

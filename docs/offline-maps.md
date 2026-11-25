# Offline maps

The map draws tiles that are stored on your own machine, so it keeps working with no internet.
While you are online the app can fetch and save them for you.

With no basemap selected, the map shows a Maidenhead grid, which needs no tiles at all.

## Saving tiles

**As you browse.** Pick a basemap at the top left of the map. Every tile you look at is saved. When
you stop panning, the app also saves the area around the view and the next two zoom levels in the
background, up to 1,500 tiles per view. A badge on the map shows progress.

**A whole area ahead of time.** Open **Offline maps**:

1. Pan and zoom the Map tab to the area you want.
2. Click **Use current map view**.
3. Choose the zoom levels. The page shows how many tiles that is and roughly how much space.
4. Click **Download**.

Tiles already saved are skipped, so running the same download again resumes one that was
interrupted. A single download is limited to 150,000 tiles; split a larger area into several.

## A dark map

Tick **Dark map** under Layers to darken the basemap: light paper turns dark, lines and labels turn
light, and colours keep their hue, so water stays blue. It is done in your browser with the tiles
you already have, so it needs no extra download or storage and works offline. Imagery is left as it
is. The choice is remembered in that browser; before you choose, it follows your device's dark setting.

## Seeing what you have

- **Stored offline** on the Offline maps page lists each downloaded area with its size and zoom
  range. **Show on map** outlines it.
- On the map, **Show saved tiles** (under Layers) shades saved tiles green and missing ones grey at
  the current zoom.

## Sources

The built-in sources are from the USGS National Map: **Topo**, **Imagery** and **Shaded Relief**.
They are public-domain US government data that may be downloaded in bulk, with detail to zoom 16.
Coverage is best in the United States.

OpenStreetMap's own tile servers do not allow bulk or offline downloading, so they are not included.

To add a source you are licensed to use, set `TILE_CUSTOM_URL` in `.env` (see
[Configuration](configuration.md#map)) and restart.

## Your own tiles

- **An MBTiles file:** put a raster MBTiles file in the `tiles` folder and set
  `MBTILES_PATH=/tiles/yourfile.mbtiles`. It appears as **My tiles**. Vector (`pbf`) MBTiles are not
  supported.
- **A tile folder:** files laid out as `tiles/{z}/{x}/{y}.png` are picked up the same way.

## Where tiles are kept

In `tiles/cache/` inside the project folder, one standard MBTiles file per source (or in
`$DATA_DIR/tiles` if you set that up; see [Running it on a server](server-deployment.md)). You can
copy these files to another install.

## Turning automatic saving off

Set `TILE_AUTOCACHE=false` to stop saving tiles as you view them, or `TILE_PREFETCH_DEPTH=-1` to
keep saving what you view but not the surrounding area.

# picture_immich

A Tesserae widget that paints full-bleed photos from one or more
Immich servers.

## What it does

- Connect any number of Immich libraries under
  **Widgets → Immich** in the Tesserae admin. Each library is a
  saved URL + API key.
- Add a cell on a page, pick the widget, pick a library, pick a mode.
- The cell paints one photo per render by default. API keys never leave
  the server; the panel client only sees a Tesserae-proxied
  preview URL.

## Modes

| Mode             | Behaviour                                             |
| ---------------- | ----------------------------------------------------- |
| `memory`         | "On this day in past years." Falls back to `random`   |
|                  | when Immich returns no memory for today's date.       |
| `random`         | A single random asset from the whole library.         |
| `albums_tags`    | A single random asset from the chosen albums and     |
|                  | tags (see below).                                     |

### Albums and tags (`albums_tags`)

Choose any number of albums and tags. **Match** decides how they combine:

- **Any album or tag** (default): a photo from any of them. The album or tag
  is picked weighted by its photo count, so every photo is about equally
  likely. An album includes other members' photos in a shared album.
- **Every album and tag**: only photos that are in every chosen album and
  carry every chosen tag (`/api/search/random` with `albumIds` and `tagIds`).
  Immich's search only returns photos owned by the API key's user, so in a
  shared album other members' photos are not found by Every. Use Any, or a
  key belonging to the photos' owner, to show them.

With Any and more than one album or tag, the widget needs each one's photo
count. Album counts come from one `/api/albums` call. A tag's count comes from
`/api/search/statistics`, which needs the `asset.statistics` permission;
without it the widget counts one page of 250 photos, so a bigger tag weighs as
250. Counts are kept for an hour.

The tag picker reads `/api/tags` and lists each tag by its full path
(`Displays/Kitchen`), since Immich tags can be nested; a parent tag includes
the tags under it. The API key needs the `tag.read` permission; without it the
picker shows "API key needs the tag.read permission" instead of your tags.
Pickers name the library after each album or tag only when more than one
library is connected.

Cells saved with the old `random_album` or `random_tag` modes open as Albums
and tags with their one album or tag. This needs Tesserae 0.499.3 or later. On
an older server those cells still show their photos, but the editor lists the
old mode as unavailable and hides the album and tag pickers until you choose
Albums and tags again.

### One photo a day

In **Random photo** or **Albums and tags**, turn on **Keep photo for the day**
to keep the same photo or Split view pair across refreshes and restarts.
The switch is off by default. **Change at** takes a 24-hour time (`HH:MM`)
in the Tesserae time zone and defaults to `08:00`. The first refresh at or
after that time picks again. The widget does not wake a sleeping frame.
When the clocks go back, the first occurrence counts. A time skipped by a
clock change moves forward by the length of the gap.

The widget tries to avoid the previous pick. A one-photo album can repeat.
A Lineups pin takes priority, and browsing leaves the daily pick alone.
**Today's memory** is unchanged, including its fallback to a random photo.

The widget saves only the day and Immich asset IDs in its data folder.
Each frame gets its own pick when Tesserae supplies a device ID. Renders
without one share a pick for the same library, filters, orientation and
schedule. Changing the caption, scale or resolution keeps the photo.
On refresh the widget checks the saved IDs with the existing asset detail
request. A deleted photo can be replaced before the next change time.

### Orientation

The default is **Any**. **Auto** shows each frame photos the shape of the cell
on that frame when the dashboard is on both portrait and landscape frames, and
any photo otherwise. **Match the frame** always does. Both keep square photos
too, and when no candidate has the shape, any photo is shown. Auto needs a
Tesserae server newer than 0.514.0; on 0.514.0 and older it behaves as Any.

**Portrait**, **Landscape** and **Square** are strict: a photo of another shape
is never shown. Immich's search can't filter by shape, so the widget filters
what Immich returns and asks again when a batch has none of the shape: up to 4
batches of 20 random photos, or up to 6 months of an album. If nothing of the
shape turns up, the cell says "No portrait photos found" instead of showing
another shape. In a large library where the shape is very rare this can happen
even though such photos exist; put them in an album or under a tag and point
the cell at that. A photo whose size Immich doesn't report is left out of a
fixed shape.

**Split view** starts with a photo from the selected mode. If a portrait
was picked for a wide cell, it pairs two different portraits side by side.
If a landscape was picked for a tall cell, it stacks two different landscapes.
A square photo, a photo that already suits the cell, or a pinned photo stays
single. The second photo comes from the same memory, library, album or tag
selection as the first. The search is bounded, so a cell can stay single even
when there are more matching photos elsewhere in a large collection.

Under **More options**, set **Gap between pair** from 0 to 100 pixels
(default 2) and **Divider colour** to Background, White or Black.
Set the gap to 0 to make the two panes touch. On small cells the gap can
take up at most half the width or height along the split.

The shape comes from Immich's photo size (an album's timeline `ratio`, so no
extra calls). Lineups lists, for each frame, only the photos that frame is
shown, and counts them the same way.

## Lineups

On the Lineups page and in the lineup editor, a step showing this widget lists
the photos it draws from, with previews and the real count: the chosen albums'
images (every member's, newest first) and the photos carrying the chosen tags,
each listed once, or today's memory. A random library (and a memory day with no memories) lists a
pool of random photos and the library's image total. **Show chosen** pins the
cell to one photo (the `pinned_asset` option, shown under Advanced); clear it to
go back to the mode. A pinned cell shows exactly that photo and picks nothing.

Listings are read from a small cache in the widget's data folder (an hour for
albums and tags, fifteen minutes for a random pool) and refilled with a
four-second limit on Immich, so a big album fills in over a few visits and a
slow or unreachable server never stalls the page. Lists stop at 1000 photos.
Previews come from Immich's small thumbnail through the widget's image route
(`?thumb=1`).

The widget still declares `"draw": true` for a random library; the host uses it
once the cell has no list to offer.

## Install (when published to the catalog)

Open **Settings → Widgets → Browse** in Tesserae and search for
*Picture, Immich*. Install the widget from its catalog entry.

## Manual install (development)

Package the widget files under a top-level `picture_immich` directory in a
ZIP, then select **Upload widget** under **Settings → Widgets**. Restart
Tesserae to load its admin and image routes. On hosts that load local
uploads before catalog widgets, the upload takes precedence over a catalog
copy with the same ID. Removing the upload and restarting returns to the
catalog copy if it is installed.

## Configuration

Each library record stores:

- `name` — friendly label shown in the cell editor's library dropdown.
- `url`  — base URL of the Immich server, no trailing slash.
- `api_key_secret` — your Immich API key, wrapped at rest with the
  same SecretBox that handles other Tesserae secrets.

Generate the API key from your Immich profile under
**Account Settings → API Keys**. A read-only scope is enough.
If you pick individual permissions instead of "All", the widget
needs `asset.read`, `asset.view`, `asset.download` (originals not
yet thumbnailed), `album.read` (album picker), `memory.read` (memory
mode), and `tag.read` (tag picker). Without
`tag.read` the tag picker shows "API key needs the tag.read
permission" instead of your tags.

**Keep faces in frame** is optional and uses Immich's `face.read` permission
on the existing library key. The widget declares `network:*` because library
hosts are configured by the operator. The face lookup goes only to the
selected library and does not follow redirects.

## Caption format

With **Caption format** blank the caption is the built-in one (date, place,
library name). To write your own, fill in a text with `{fields}`:

| Field | Value |
| --- | --- |
| `{YYYY}` `{YY}` | year, `2026` / `26` |
| `{MMMM}` `{MMM}` `{MM}` `{M}` | month, `August` / `Aug` / `08` / `8` |
| `{DD}` `{D}` | day of the month, `02` / `2` |
| `{city}` `{state}` `{country}` | place from the photo's GPS, as Immich names it |
| `{cc}` | the country as an ISO code (`NL`); the full name if it isn't in the table |
| `{library}` | the library's name |
| `{memory}` | `3 years ago`, memory mode only |

For example `{D}/{M}/{YYYY} - {city}, {state}, {cc}` gives
`2/8/2026 - Otterlo, Gelderland, NL`. The date is the day the photo was taken
where it was taken. Month names are English.

A field with nothing in it is left out, and so is the separator that went with
it: the text between two fields is printed only between two fields that are
both shown, using the separator after the last one shown. So without a state
the example reads `2/8/2026 - Otterlo, NL`, and without a city
`2/8/2026 - Gelderland, NL`. Text before the first field and after the last
one is always printed (`({city}, {cc})` gives `(NL)` when only the country
is known), and a format that shows nothing at all gives no caption. An
unknown `{word}` is printed as it is.

## Tested against

- Immich OpenAPI `3.0.0-rc.2` (Immich server `v2.7.x` and the v3
  release line). The widget hits these endpoints:
  `/api/server/ping`, `/api/memories?for=<date>`,
  `/api/search/random` (for whole-library random, and per-album
  random via `albumIds` as a fallback; falling back to the legacy
  `/api/assets/random` and `/api/albums/<id>` on pre-v3 servers),
  `/api/timeline/buckets` + `/api/timeline/bucket?albumId=` and
  `/api/assets/<id>` (per-album random: unlike `search/random`, the
  timeline covers every member's assets of a shared album; same
  `asset.read` permission as `search/random`),
  `/api/albums`, and
  `/api/assets/<id>/thumbnail?size=preview` (with a fallback
  cascade to `?size=thumbnail` then `/original`). If a future
  Immich release changes these paths, the widget will fail loudly
  and surface the upstream error on the cell.

## Photo size

With **Scale** set to **Fill (crop to cover)**, turn on **Keep faces in
frame** to position the crop using faces Immich has already detected.
The switch is off by default. It works with pinned photos and positions
each pane of **Split view** separately.

The crop leaves space above faces when possible. If a crop would cut
through a face even with the group as close to the edge as possible, that
photo uses **Fit**. Fill stays centred when there are no usable boxes,
Immich refuses or cannot answer the request, or the image dimensions do
not match the boxes. Photos marked as edited in Immich also stay centred
because the widget displays the unedited version.

For a selected photo that needs cropping, the widget reads
`GET /api/faces?id=<asset-id>` on the server. A second photo from an album
timeline may need an asset detail request to check for edits. The widget
does not run face detection or save face records. The browser receives
only positioning instructions alongside the usual photo data.

Set **Scale** to **Fit with blurred background** to show the whole photo
over a blurred copy that fills the available space.

Each photo is sized to the cell it is drawn in, so a 4K screen gets a 4K photo
and an 800 x 480 e-paper tag about 800 px, never the full original. Immich's
preview (1440 px on the short edge by default) is used when it covers the cell;
a bigger cell reads the original and scales it down to just cover the cell.
`/original` needs the `asset.download` permission on the API key.

Set **Resolution** to **Full** to read the original first, even when a preview
covers the cell. This can help on TVs and other large screens when Immich's
preview looks soft. The photo is still sized to the cell and never enlarged.
If the original cannot be read, the widget uses a preview. On older hosts that
do not pass a cell size, Full keeps up to 3840 px on the long edge; Standard
keeps the existing 2000 px limit. Lineups previews stay small in either mode.

## HEIC support

Most iPhone photos arrive as HEIC. The widget transcodes HEIC to
JPEG on the proxy path using `pillow-heif`, which ships in the
host Tesserae environment as of `v0.64.28`. No extra install
needed.

For older Tesserae hosts (`<= v0.64.27`), the widget detects the
missing decoder at import time and surfaces a friendly
"install pillow-heif" message on cells whose chosen asset is
HEIC. Run `pip install pillow-heif` inside that environment to
unlock the path.

Either way, once you've kicked off **Administration → Jobs →
Generate thumbnails → Missing** in Immich, every asset has a
`?size=preview` derivative and the widget pulls those instead;
the local HEIC transcode only runs for the brief window between
upload and processing.

## Testing

From a Tesserae checkout with its development dependencies installed, run
the widget suite against the host app. Use Node's module syntax check for
the browser client.

```sh
.venv/bin/python -m pytest -q /path/to/tesserae-widget-immich/tests
node --input-type=module --check < /path/to/tesserae-widget-immich/client.js
```

To check the rendered result, upload the widget to a test Tesserae instance
and connect an Immich test album containing at least two photos of each
orientation. Use photos you can share if you capture screenshots for review.

- In an 800 × 480 cell, draw two portraits from a portrait-only album with
  **Split view**. In a 480 × 800 cell, use a landscape-only album to verify
  the stacked layout.
- Try a zero gap, then a visible gap with both a white and a black divider.
  Try **Fit with blurred background** and check that the whole foreground
  photo stays visible in each pane.
- Use a one-photo album, then pin a photo from Lineups. Each should render a
  single photo. An existing cell with **Any** and **Fit** should still render
  a single photo with its usual scaling.

## License

AGPL-3.0-or-later, same as Tesserae.

# Changelog

## [Unreleased]

- Add an optional **Keep photo for the day** switch to Random photo and Albums and tags. A photo or Split view pair stays put across refreshes and restarts until the first refresh at or after the chosen time (08:00 by default, in the Tesserae time zone).
- Add **Keep faces in frame** to Fill, off by default. It uses saved Immich face boxes to keep people in view, switches to Fit when needed and keeps the centred crop if the key lacks `face.read`.
- Add a Split view choice under Orientation. When the photo picked is the opposite shape to the cell, it is paired with a second one: two portraits side by side in a wide cell, two landscapes stacked in a tall cell. The second photo comes from the same memory, library, album or tag selection. A square photo, one that already suits the cell, or a pinned photo stays single, as does a cell where no second photo is found. Gap between pair (0 to 100 pixels, default 2) and Divider colour (Background, White or Black) are under More options. (#15)
- Add Fit with blurred background to Scale: the whole photo over a blurred copy of itself that fills the rest of the cell. (#15)
- Each frame gets its own photo. Two frames of the same size on one dashboard used to show the identical random photo, because a dashboard is rendered once per panel size and copied to every frame of that size. The widget now asks for a render per frame (`render.per_device_id`). In a mode that holds one photo for the day the extra render draws the same photo. (#4)
- Add an Orientation option. The default is Any. Auto matches the cell's shape on each frame when a dashboard is on both portrait and landscape frames (needs Tesserae newer than 0.514.0). Portrait, Landscape and Square show only that shape.
- Pick several albums and tags in one Albums and tags mode, matched Any or Every. Pickers drop the library name when only one is connected. Every only finds photos owned by the API key's user. Old Random from album and Random from tag cells open in the new mode on Tesserae 0.499.3 or later.
- Add a Full resolution option that reads the original photo first for large screens. An original this server can't draw (a RAW file, one past Pillow's pixel limit) or one over 64 MB is skipped and the preview is shown instead.

// picture_immich, full-bleed Immich photo.
// Same call shape as picture_gallery: ``(shadow, ctx)``. We render
// into ``shadow.innerHTML`` directly and pick up the Spectra
// widget stylesheet so the error tile + bleed layout inherit the
// rest of Tesserae's look. Widget-specific tweaks (caption overlay)
// live inline below.

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function objectFitFor(scale) {
  switch (scale) {
    case "fill": return "cover";
    case "center": return "none";
    case "stretch": return "fill";
    case "blurred":
    case "fit":
    default: return "contain";
  }
}

function applyCrop(photo, crop) {
  if (!crop) return;
  const matches = (actual, expected) =>
    Number.isFinite(expected) && expected > 0 && Math.abs(actual / expected - 1) <= 0.01;
  const position = () => {
    // Compare the actual image after EXIF rotation and the actual pane.
    // A different preview or a pane that expanded after an error stays centred.
    const box = photo.getBoundingClientRect();
    const aspect = photo.naturalWidth / photo.naturalHeight;
    if (!matches(aspect, crop.aspect) || !matches(box.width / box.height, crop.frame)) return;
    if (crop.fit === true) {
      photo.style.objectFit = "contain";
    } else if ([crop.x, crop.y].every((v) => Number.isFinite(v) && v >= 0 && v <= 100)) {
      photo.style.objectPosition = `${crop.x}% ${crop.y}%`;
    }
  };
  if (photo.complete) position();
  else photo.addEventListener("load", position, { once: true });
}

const DIVIDER_COLOURS = new Map([
  ["background", "var(--surface-sunken)"],
  ["white", "#fff"],
  ["black", "#000"],
]);

function captionFor(data) {
  // A caption_format cell option is filled in on the server.
  if (typeof data.caption === "string") return data.caption;
  const parts = [];
  if (data.memory_year) {
    parts.push(`${data.memory_year} year${data.memory_year === 1 ? "" : "s"} ago`);
  }
  if (data.taken_at) {
    // taken_at is Immich's localDateTime (the wall-clock time where the
    // photo was taken, tagged as UTC), so format it as UTC or the date
    // shifts by the renderer's timezone.
    const dt = new Date(data.taken_at);
    if (!Number.isNaN(dt.getTime())) {
      parts.push(
        dt.toLocaleDateString(undefined, {
          day: "numeric", month: "short", year: "numeric", timeZone: "UTC",
        }),
      );
    }
  }
  if (data.location) parts.push(data.location);
  if (data.library_name) parts.push(data.library_name);
  return parts.join("  ·  ");
}

export default function render(shadow, ctx) {
  const data = ctx?.data ?? {};
  const opts = ctx?.cell?.options || {};
  const css = `<link rel="stylesheet" href="/static/style/spectra-widgets.css">`;

  if (data.error) {
    shadow.innerHTML = `
      ${css}
      <div class="w" data-widget="picture_immich">
        <div class="w-title"><i class="ph-bold ph-warning-circle"></i><h3>Immich</h3></div>
        <div class="w-body"><p class="u-muted">${escapeHtml(data.error)}</p></div>
      </div>`;
    return;
  }

  if (!data.image_url) {
    shadow.innerHTML = `
      ${css}
      <div class="w is-bleed" data-widget="picture_immich">
        <div class="bleed-empty">No photo to display.</div>
      </div>`;
    return;
  }

  const scale = data.scale || opts.scale || "fit";
  const fit = objectFitFor(scale);
  const paired = ["row", "column"].includes(data.pair_layout)
    && data.pair_primary_url && data.pair_mate_url;
  const layout = paired && data.pair_layout === "column" ? "column" : "row";
  const gap = Math.min(100, Math.max(0, Number(data.pair_gap ?? opts.pair_gap ?? 2) || 0));
  const divider = DIVIDER_COLOURS.get(opts.pair_divider) ?? DIVIDER_COLOURS.get("background");
  const showCaption = data.show_caption !== false && opts.show_caption !== false;
  const caption = showCaption ? captionFor(data) : "";
  const tile = (url) => {
    const src = escapeHtml(url);
    return `<div class="pi-tile">
      ${scale === "blurred" ? `<img class="pi-backdrop" src="${src}" alt="" aria-hidden="true">` : ""}
      <img class="pi-photo" src="${src}" alt="" loading="eager">
    </div>`;
  };

  shadow.innerHTML = `
    ${css}
    <style>
      .pi-frame { overflow: hidden; }
      .pi-tiles { position: absolute; inset: 0; display: flex; flex-direction: ${layout}; }
      .pi-tiles:has(.pi-tile + .pi-tile) {
        --pair-gap: min(calc(${gap}px / var(--c-zoom, 1)), 50%);
        gap: var(--pair-gap);
      }
      .pi-tiles:has(.pi-tile + .pi-tile)::after {
        content: "";
        position: absolute;
        inset: 0;
        margin: auto;
        width: ${layout === "row" ? "var(--pair-gap)" : "100%"};
        height: ${layout === "column" ? "var(--pair-gap)" : "100%"};
        background: ${divider};
        pointer-events: none;
      }
      .pi-tile { position: relative; flex: 1; min-width: 0; min-height: 0; overflow: hidden; }
      .pi-photo {
        position: relative;
        width: 100%;
        height: 100%;
        display: block;
        object-fit: ${fit};
      }
      .pi-backdrop {
        position: absolute;
        inset: 0;
        width: 100%;
        height: 100%;
        object-fit: cover;
        filter: blur(18px);
        transform: scale(1.1);
      }
      .pi-caption {
        position: absolute;
        left: 0;
        right: 0;
        bottom: 0;
        padding: 8px 14px;
        background: rgba(0, 0, 0, 0.55);
        color: #fff;
        font-size: 13px;
        line-height: 1.25;
        letter-spacing: 0.04em;
        text-shadow: 0 1px 2px rgba(0, 0, 0, 0.4);
      }
    </style>
    <div class="w is-bleed pi-frame" data-widget="picture_immich">
      <div class="pi-tiles">
        ${tile(paired ? data.pair_primary_url : data.image_url)}
        ${paired ? tile(data.pair_mate_url) : ""}
      </div>
      ${caption ? `<div class="pi-caption">${escapeHtml(caption)}</div>` : ""}
    </div>`;

  if (scale === "fill" && (data.crop || data.mate_crop)) {
    const photos = shadow.querySelectorAll(".pi-photo");
    applyCrop(photos[0], data.crop);
    if (paired) applyCrop(photos[1], data.mate_crop);
  }

  if (paired) {
    const tiles = shadow.querySelector(".pi-tiles");
    const primary = tiles.firstElementChild;
    const captionElement = shadow.querySelector(".pi-caption");
    for (const failed of [...tiles.children]) {
      const photo = failed.querySelector(".pi-photo");
      const removeFailed = () => {
        if (!shadow.contains(failed)) return;
        // Let the other pane expand with its current image. A replacement
        // request could still be loading when Tesserae captures the frame.
        failed.remove();
        if (failed === primary) captionElement?.remove();
        const remaining = tiles.querySelector(".pi-photo");
        if (remaining && (data.crop || data.mate_crop)) {
          remaining.style.objectFit = "";
          remaining.style.objectPosition = "";
        }
        if (!tiles.childElementCount) {
          tiles.outerHTML = '<div class="bleed-empty">No photo to display.</div>';
        }
      };
      photo.addEventListener("error", removeFailed, { once: true });
      if (photo.complete && !photo.naturalWidth) removeFailed();
    }
  }
}

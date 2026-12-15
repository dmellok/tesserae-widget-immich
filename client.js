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
  const src = escapeHtml(data.image_url);
  const showCaption = data.show_caption !== false && opts.show_caption !== false;
  const caption = showCaption ? captionFor(data) : "";

  // ``object-fit`` lives on the inline ``style`` attribute on
  // ``<img>`` so it outranks ``spectra-widgets.css`` ``.w.is-bleed
  // > img``, which otherwise hardcodes ``cover`` and ignores the
  // cell's scale option.
  shadow.innerHTML = `
    ${css}
    <style>
      .pi-frame { position: relative; overflow: hidden; }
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
      ${scale === "blurred" ? `<img class="pi-backdrop" src="${src}" alt="" aria-hidden="true">` : ""}
      <img src="${src}" alt="" loading="eager"
           style="position:relative;width:100%;height:100%;display:block;object-fit:${fit};object-position:center;">
      ${caption ? `<div class="pi-caption">${escapeHtml(caption)}</div>` : ""}
    </div>`;
}

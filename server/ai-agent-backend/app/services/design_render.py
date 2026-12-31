"""Draw a customer's image on a blank product photo, the way the website designer does.

No image generation: the customer's own pixels are placed on the store's real
mockup, tinted with the store's real colour. Pure functions, no I/O.
"""

import io

from PIL import Image, ImageChops, ImageOps

# Same default print areas as INITIAL_ZONE_BOUNDARIES in productcustomization.jsx,
# as fractions of the upright photo.
PRINT_AREAS = {
    "front": (0.30, 0.25, 0.70, 0.65),
    "back": (0.30, 0.25, 0.70, 0.75),
}
# A new design starts at 78% of its print area in the designer.
FILL = 0.78
# Multiplying by pure black hides every fold, so dark garments keep a little light.
DARKEST_CHANNEL = 34
OUTPUT_SIZE = 1024
MAX_SOURCE_PIXELS = 50_000_000


class DesignRenderError(ValueError):
    pass


def parse_hex_color(value: str) -> tuple[int, int, int]:
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(char * 2 for char in text)
    if len(text) != 6:
        raise DesignRenderError("Invalid colour code")
    try:
        return tuple(int(text[index:index + 2], 16) for index in (0, 2, 4))
    except ValueError as exc:
        raise DesignRenderError("Invalid colour code") from exc


def _open(data: bytes) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(data))
        if image.width * image.height > MAX_SOURCE_PIXELS:
            raise DesignRenderError("Image is too large")
        image.load()
        return image
    except DesignRenderError:
        raise
    except Exception as exc:  # Pillow raises many types for damaged files
        raise DesignRenderError("Image could not be read") from exc


def render_preview(
    mockup: bytes, mask: bytes, design: bytes, color: str, view: str = "front", flipped: bool = True,
) -> bytes:
    """JPEG of `design` on the garment. `flipped`: assets are stored upside down."""
    if view not in PRINT_AREAS:
        raise DesignRenderError("Unsupported view")
    red, green, blue = (max(DARKEST_CHANNEL, channel) for channel in parse_hex_color(color))
    base = _open(mockup).convert("RGB")
    cover = _open(mask).convert("L")
    if flipped:
        base, cover = ImageOps.flip(base), ImageOps.flip(cover)
    size = (OUTPUT_SIZE, OUTPUT_SIZE)
    base = base.resize(size, Image.Resampling.LANCZOS)
    cover = cover.resize(size, Image.Resampling.LANCZOS)

    tinted = ImageChops.multiply(base, Image.new("RGB", size, (red, green, blue)))
    garment = Image.composite(tinted, base, cover)

    art = ImageOps.exif_transpose(_open(design)).convert("RGBA")
    visible = art.getchannel("A").getbbox()
    if not visible:
        raise DesignRenderError("Image is empty")
    art = art.crop(visible)
    left, top, right, bottom = (edge * OUTPUT_SIZE for edge in PRINT_AREAS[view])
    ratio = min((right - left) * FILL / art.width, (bottom - top) * FILL / art.height)
    art = art.resize(
        (max(1, round(art.width * ratio)), max(1, round(art.height * ratio))), Image.Resampling.LANCZOS,
    )
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    layer.paste(art, (round((left + right - art.width) / 2), round((top + bottom - art.height) / 2)))

    # Let the fabric's folds show through the print.
    shade = base.convert("L").point(lambda value: min(255, round(value * 255 / 232)))
    ink = ImageChops.multiply(layer.convert("RGB"), Image.merge("RGB", (shade,) * 3))
    result = Image.composite(ink, garment, layer.getchannel("A"))

    output = io.BytesIO()
    result.save(output, format="JPEG", quality=90, optimize=True)
    return output.getvalue()

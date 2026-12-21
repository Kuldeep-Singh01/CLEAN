import base64
import hashlib
import io
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image
from google import genai

# Enables .avif support in Pillow (safe if Pillow already has native AVIF)
try:
    import pillow_avif  # noqa: F401
except ImportError:
    pass

SUPPORTED_EXTS = {".png", ".jpg", ".jpeg", ".avif", ".webp", ".tif", ".tiff"}


@dataclass
class PipelineConfig:
    """Runtime pipeline configuration supplied dynamically from UI / SQLite."""
    api_key: str
    api_version: str
    model: str
    image_size: str
    max_input_side: int
    max_retries: int
    overwrite_existing: bool
    output_count: int
    prompt: str


def create_client(api_key: str, api_version: str) -> genai.Client:
    """Creates a Gemini client using the API key and version saved in UI/SQLite."""
    # Clear process env vars so stale system env vars cannot silently override UI settings
    os.environ.pop("GOOGLE_API_KEY", None)
    os.environ.pop("GEMINI_API_KEY", None)
    os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)

    key = (api_key or "").strip().strip('"').strip("'")
    if not key:
        raise ValueError("API key is not set. Open Settings in the UI, enter your Google AI Studio API key, and click Save.")

    version = (api_version or "").strip() or "v1beta"
    return genai.Client(
        api_key=key,
        http_options={"api_version": version},
    )


def _encode_pil_for_model(img: Image.Image, max_input_side: int) -> tuple[Image.Image, str]:
    rgb = img.convert("RGB")
    limit = max(256, int(max_input_side))
    if max(rgb.size) > limit:
        rgb.thumbnail((limit, limit), Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=90)
    b64_data = base64.b64encode(buf.getvalue()).decode("utf-8")
    return rgb, b64_data


def prepare_input_bytes(image_bytes: bytes, max_input_side: int) -> tuple[Image.Image, str]:
    """Loads raw uploaded image bytes, caps resolution, and encodes as JPEG."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        return _encode_pil_for_model(img, max_input_side=max_input_side)


def extract_text_layer(
    client: genai.Client,
    img_b64: str,
    config: PipelineConfig,
) -> bytes:
    """Calls the configured Nano Banana model once to extract a transparent RGBA text PNG."""
    attempts = max(1, int(config.max_retries) + 1)
    active_prompt = (config.prompt or "").strip()
    active_model = (config.model or "").strip()
    active_size = (config.image_size or "").strip()

    if not active_model:
        raise ValueError("Model ID is empty. Set a valid Model ID in Settings.")
    if not active_prompt:
        raise ValueError("System prompt is empty. Set a prompt in Settings.")

    for attempt in range(1, attempts + 1):
        try:
            interaction = client.interactions.create(
                model=active_model,
                input=[
                    {"type": "text", "text": active_prompt},
                    {"type": "image", "data": img_b64, "mime_type": "image/jpeg"},
                ],
                response_format={
                    "type": "image",
                    "background": "transparent",
                    "mime_type": "image/png",
                    "image_size": active_size,
                },
            )
            if not interaction.output_image or not interaction.output_image.data:
                raise RuntimeError("API returned no image data.")
            return base64.b64decode(interaction.output_image.data)
        except Exception as e:
            err_text = str(e)
            # Don't waste retries on auth/permission/billing errors
            if any(code in err_text for code in ("400", "401", "403", "API_KEY_INVALID")):
                raise
            if attempt == attempts:
                raise
            print(f"  Attempt {attempt} failed ({e}); retrying in 3s...")
            time.sleep(3)
    raise RuntimeError("Unreachable")


def build_noise_layer_locally(orig_pil: Image.Image, text_png_bytes: bytes) -> np.ndarray:
    """Derives Layer 2 (noise + background) locally at $0 cost via alpha-mask inpainting."""
    text_rgba = cv2.imdecode(np.frombuffer(text_png_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
    if text_rgba is None or text_rgba.ndim != 3 or text_rgba.shape[2] < 4:
        raise ValueError("Returned text layer does not contain an RGBA alpha channel.")

    orig_bgr = cv2.cvtColor(np.array(orig_pil), cv2.COLOR_RGB2BGR)
    h, w = text_rgba.shape[:2]
    orig_resized = cv2.resize(orig_bgr, (w, h), interpolation=cv2.INTER_AREA)

    # Mask out extracted text strokes using the alpha channel
    alpha = text_rgba[:, :, 3]
    text_mask = (alpha > 30).astype(np.uint8) * 255
    text_mask = cv2.dilate(text_mask, np.ones((3, 3), np.uint8), iterations=1)

    # Fill thin text stroke gaps with surrounding stains/paper grain -> authentic noise layer
    return cv2.inpaint(orig_resized, text_mask, inpaintRadius=3, flags=cv2.INPAINT_TELEA)


def composite_text_on_white(text_png_bytes: bytes) -> Image.Image:
    """Composites the transparent RGBA text layer onto a solid white background ($0)."""
    text_img = Image.open(io.BytesIO(text_png_bytes)).convert("RGBA")
    white_bg = Image.new("RGBA", text_img.size, (255, 255, 255, 255))
    return Image.alpha_composite(white_bg, text_img).convert("RGB")


def compute_cache_key(image_bytes: bytes, config: PipelineConfig) -> str:
    """Deterministic SHA-256 cache key so identical runs skip duplicate Gemini API billing."""
    hasher = hashlib.sha256()
    hasher.update(image_bytes)
    hasher.update(b"|")
    hasher.update(config.model.strip().encode("utf-8"))
    hasher.update(b"|")
    hasher.update(config.image_size.strip().encode("utf-8"))
    hasher.update(b"|")
    hasher.update(str(int(config.max_input_side)).encode("utf-8"))
    hasher.update(b"|")
    hasher.update(config.prompt.strip().encode("utf-8"))
    return hasher.hexdigest()[:16]


def run_pipeline_on_bytes(
    image_bytes: bytes,
    output_dir: Path,
    config: PipelineConfig,
    client: genai.Client | None = None,
) -> dict[str, Any]:
    """
    Processes uploaded image bytes into up to 3 layers on disk using the runtime
    PipelineConfig (from UI / SQLite), with content-addressed caching.
    """
    started = time.perf_counter()
    output_dir.mkdir(parents=True, exist_ok=True)

    cache_key = compute_cache_key(image_bytes, config)
    layer_dir = output_dir / cache_key
    layer_dir.mkdir(parents=True, exist_ok=True)

    text_out = layer_dir / "layer1_text.png"
    noise_out = layer_dir / "layer2_noise.png"
    white_out = layer_dir / "layer3_text_white_bg.png"

    requested_count = max(1, min(3, int(config.output_count)))
    cache_hit = False

    # Prepare input (needed for dimensions and local noise layer generation)
    orig_pil, img_b64 = prepare_input_bytes(image_bytes, max_input_side=config.max_input_side)

    # Layer 1: Text (RGBA) via Nano Banana (or reuse from cache when overwrite_existing=False)
    if not config.overwrite_existing and text_out.exists():
        text_bytes = text_out.read_bytes()
        cache_hit = True
    else:
        active_client = client or create_client(
            api_key=config.api_key,
            api_version=config.api_version,
        )
        text_bytes = extract_text_layer(active_client, img_b64, config=config)
        text_out.write_bytes(text_bytes)

    with Image.open(io.BytesIO(text_bytes)) as text_img:
        out_w, out_h = text_img.size

    layers: list[dict[str, Any]] = [
        {
            "index": 0,
            "label": "Text (RGBA)",
            "suffix": "layer1_text",
            "checker": True,
            "path": text_out,
        }
    ]

    # Layer 2: Noise & BG ($0 local OpenCV)
    if requested_count >= 2:
        if config.overwrite_existing or not noise_out.exists():
            noise_bgr = build_noise_layer_locally(orig_pil, text_bytes)
            cv2.imwrite(str(noise_out), noise_bgr)
        layers.append(
            {
                "index": 1,
                "label": "Noise & BG",
                "suffix": "layer2_noise",
                "checker": False,
                "path": noise_out,
            }
        )

    # Layer 3: Text on solid white background ($0 local Pillow)
    if requested_count >= 3:
        if config.overwrite_existing or not white_out.exists():
            white_img = composite_text_on_white(text_bytes)
            white_img.save(white_out, format="PNG")
        layers.append(
            {
                "index": 2,
                "label": "White BG",
                "suffix": "layer3_text_white_bg",
                "checker": False,
                "path": white_out,
            }
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    return {
        "cache_key": cache_key,
        "cache_hit": cache_hit,
        "width": out_w,
        "height": out_h,
        "dims": f"{out_w}×{out_h}",
        "elapsed_ms": elapsed_ms,
        "model": config.model,
        "image_size": config.image_size,
        "prompt": config.prompt,
        "layers": layers,
    }
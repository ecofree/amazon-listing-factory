"""Publication sizing from the exact provider pixels."""
from __future__ import annotations

import hashlib
import re
import time
from io import BytesIO

from PIL import Image, UnidentifiedImageError, __version__ as PILLOW_VERSION

PUBLIC_IMAGE_SIZE = 1600
UPSCALE_BACKEND = 'pillow-lanczos-v1'
POSTPROCESS_POLICY = 'publication-processing-v1'


class ImageUpscaleError(RuntimeError):
    partial_output: bytes | None = None


def _resize_lanczos(source: Image.Image, target: int) -> bytes:
    image = source.convert('RGBA' if source.mode == 'RGBA' else 'RGB')
    if image.size != (target, target):
        image = image.resize((target, target), Image.Resampling.LANCZOS)
    output = BytesIO()
    image.save(output, format='PNG', optimize=True)
    return output.getvalue()


def upscale_for_publication(
    data: bytes, *, target_size: int = PUBLIC_IMAGE_SIZE, artifact_confirmation: dict | None = None, deadline: float | None = None,
) -> tuple[bytes, dict]:
    if artifact_confirmation is not None and (
        not isinstance(artifact_confirmation, dict)
        or not re.fullmatch('[0-9a-f]{64}', str(artifact_confirmation.get('parent_candidate_sha256', '')))
        or not str(artifact_confirmation.get('reason', '')).strip()
    ):
        raise ImageUpscaleError('Artifact recovery requires an exact candidate SHA and confirmation reason')
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ImageUpscaleError('image bytes are empty')
    try:
        target = max(PUBLIC_IMAGE_SIZE, int(target_size or PUBLIC_IMAGE_SIZE))
        started = time.monotonic()
        if deadline is not None and started >= deadline:
            raise ImageUpscaleError('Local finalization deadline exhausted before publication resize')
        with Image.open(BytesIO(data)) as source:
            width, height = source.size
            if width != height:
                raise ImageUpscaleError(f'generated image must be square before sizing: {width}x{height}')
            source.load()
            if artifact_confirmation is not None:
                output, branch = _resize_lanczos(source, target), 'explicit_artifact_recovery'
            elif source.size == (target, target) and source.format == 'PNG' and source.mode == 'RGB':
                output, branch = bytes(data), 'passthrough'
            elif width < target:
                output, branch = _resize_lanczos(source, target), 'resample_enlargement'
            else:
                output, branch = _resize_lanczos(source, target), 'downsample' if width > target else 'format_conversion'
            provenance = {'policy': POSTPROCESS_POLICY, 'branch': branch,
                'backend': UPSCALE_BACKEND,
                'input_sha256': hashlib.sha256(data).hexdigest(), 'output_sha256': hashlib.sha256(output).hexdigest(),
                'input_size': [width, height], 'output_size': [target, target],
                'pillow_version': PILLOW_VERSION, 'algorithm': 'unchanged' if branch == 'passthrough' else 'LANCZOS',
                'duration_seconds': round(time.monotonic() - started, 6)}
            if artifact_confirmation is not None:
                provenance['artifact_confirmation'] = {key: artifact_confirmation[key] for key in ('parent_candidate_sha256', 'reason')}
            return output, provenance
    except ImageUpscaleError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ImageUpscaleError(f'generated image cannot be prepared for publication: {type(exc).__name__}') from exc


def publication_dimensions(data: bytes) -> tuple[int, int]:
    try:
        with Image.open(BytesIO(data)) as image:
            return image.size
    except Exception as exc:
        raise ImageUpscaleError('publication image dimensions are unreadable: ' + type(exc).__name__) from exc

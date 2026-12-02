"""
PURPOSE:    Product-image derivatives: a sanitized main image + 800 px and 200 px WebP thumbnails, built in a process
            pool with a pixel cap (decompression-bomb guard) and a per-file time budget.
LAYER:      modules / media (CPU work)
DEPENDS ON: Pillow, concurrent.futures (process pool)
USED BY:    modules.media.pipeline (ProductImagePipeline.post_process)

SAFETY:
  - pixel cap BEFORE decoding: Image.open() reads only the header, so a 1 KB PNG claiming 100k x 100k pixels is
    rejected without allocating gigabytes; Pillow's own MAX_IMAGE_PIXELS is set to the same cap as a second guard.
  - metadata stripped: orientation from EXIF is applied, then the pixels are re-encoded WITHOUT EXIF / XMP / ICC
    text chunks (GPS location of the photographer never reaches the public bucket).
  - CPU isolation: decoding runs in worker processes, never in the event loop (a 40 MP decode would stall every
    consumer coroutine); a stuck decode is killed by recycling the pool after the timeout.
"""

from __future__ import annotations

import asyncio
import io
import multiprocessing
import warnings
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from app.common.static_data.upload_states import RejectReason

MAIN_MAX_SIDE = 2000
THUMB_SIZES = (800, 200)
WEBP_QUALITY = 82


class ImageRejectedError(Exception):
    """
    The image itself is unacceptable (never retried).

    SAFETY: raised inside a pool PROCESS and pickled back; pickle rebuilds exceptions as `cls(*self.args)`, so every
    constructor argument must be in `args` (with only the message there, unpickling fails and breaks the pool).
    """

    def __init__(self, code: RejectReason, message: str) -> None:
        super().__init__(code, message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True, slots=True)
class Derivatives:
    """Encoded outputs (WebP bytes) + original dimensions."""

    width: int
    height: int
    files: dict[str, bytes]  # name -> bytes: main, thumb_800, thumb_200


def _encode(img: Image.Image) -> bytes:
    out = io.BytesIO()
    # No `exif=` / `icc_profile=` / `xmp=` arguments: Pillow writes none, so all metadata is dropped.
    img.save(out, format="WEBP", quality=WEBP_QUALITY, method=4)
    return out.getvalue()


def build_derivatives(data: bytes, max_pixels: int) -> Derivatives:
    """Pure function (runs in a child process): bytes in, WebP bytes out, or ImageRejectedError."""
    Image.MAX_IMAGE_PIXELS = max_pixels  # second guard inside Pillow (warns > 1x, raises > 2x)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as img:
                width, height = img.size  # header only: nothing decoded yet
                if width * height > max_pixels:
                    raise ImageRejectedError(
                        RejectReason.IMAGE_TOO_LARGE, f"{width}x{height} px exceeds the {max_pixels:,} px cap"
                    )
                img.load()
                oriented = ImageOps.exif_transpose(img)
                has_alpha = oriented.mode in ("RGBA", "LA") or "transparency" in oriented.info
                base = oriented.convert("RGBA" if has_alpha else "RGB")
    except ImageRejectedError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ImageRejectedError(RejectReason.IMAGE_TOO_LARGE, str(exc)[:150]) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise ImageRejectedError(RejectReason.CORRUPT_IMAGE, f"cannot decode image: {type(exc).__name__}") from exc

    files: dict[str, bytes] = {}
    main = base.copy()
    main.thumbnail((MAIN_MAX_SIDE, MAIN_MAX_SIDE), Image.Resampling.LANCZOS)
    files["main"] = _encode(main)
    for size in THUMB_SIZES:
        thumb = base.copy()
        thumb.thumbnail((size, size), Image.Resampling.LANCZOS)
        files[f"thumb_{size}"] = _encode(thumb)
    return Derivatives(width=width, height=height, files=files)


class ImageProcessor:
    """Runs build_derivatives in a process pool with a per-file timeout (one instance per worker process)."""

    def __init__(self, workers: int, max_pixels: int, timeout_s: float) -> None:
        self.workers = workers
        self.max_pixels = max_pixels
        self.timeout_s = timeout_s
        self._pool: ProcessPoolExecutor | None = None

    def _get_pool(self) -> ProcessPoolExecutor:
        if self._pool is None:
            # SAFETY: never `fork` (Linux default before 3.14): the worker is multi-threaded (OTel exporter, botocore
            # pools) and forking a multi-threaded process can deadlock the child on a lock held by another thread
            # (Python warns: "use of fork() may lead to deadlocks"). forkserver forks from a clean single-threaded
            # server process; spawn (macOS/Windows default) starts fresh interpreters.
            method = "forkserver" if "forkserver" in multiprocessing.get_all_start_methods() else "spawn"
            self._pool = ProcessPoolExecutor(max_workers=self.workers, mp_context=multiprocessing.get_context(method))
        return self._pool

    async def derivatives(self, data: bytes) -> Derivatives:
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(self._get_pool(), build_derivatives, data, self.max_pixels)
        try:
            return await asyncio.wait_for(future, timeout=self.timeout_s)
        except TimeoutError as exc:
            self._recycle()  # the child may still be spinning on a pathological image: kill it
            raise ImageRejectedError(
                RejectReason.IMAGE_TIMEOUT, f"image processing exceeded {self.timeout_s:.0f} s"
            ) from exc

    def _recycle(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            for process in list(getattr(pool, "_processes", {}).values()):  # stdlib offers no per-task kill
                process.terminate()
            pool.shutdown(wait=False, cancel_futures=True)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._pool = None

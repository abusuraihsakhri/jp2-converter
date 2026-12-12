"""Memory-aware JP2 conversion. No full-image arrays or in-memory pyramid."""
import argparse
import logging
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import traceback
from dataclasses import dataclass

import psutil

MIB = 1024 * 1024
LOG = logging.getLogger(__name__)
JPEG_MAX_DIMENSION = 65500


@dataclass(frozen=True)
class Geometry:
    width: int
    height: int
    tile_width: int
    tile_height: int
    columns: int
    rows: int
    components: int
    precision: int


def _read_exact(file, count):
    data = file.read(count)
    if len(data) != count:
        raise ValueError("Truncated JPEG 2000 header.")
    return data


def read_geometry(input_path):
    """Read only SIZ; skip JP2 boxes using seeks, not allocations."""
    with open(input_path, "rb") as file:
        file_size = os.fstat(file.fileno()).st_size
        if _read_exact(file, 2) == b"\xff\x4f":
            file.seek(0)
            end = file_size
        else:
            file.seek(0)
            if _read_exact(file, 12) != b"\x00\x00\x00\x0cjP  \r\n\x87\n":
                raise ValueError("Not a supported JP2 or raw J2K codestream.")
            for _ in range(10000):
                start = file.tell()
                if start + 8 > file_size:
                    raise ValueError("No JPEG 2000 codestream box found.")
                length, kind = struct.unpack(">I4s", _read_exact(file, 8))
                header = 8
                if length == 1:
                    length = struct.unpack(">Q", _read_exact(file, 8))[0]
                    header = 16
                elif length == 0:
                    length = file_size - start
                end = start + length
                if length < header or end > file_size:
                    raise ValueError("Invalid or truncated JP2 box.")
                if kind == b"jp2c":
                    break
                file.seek(end)
            else:
                raise ValueError("Too many JP2 boxes.")
        if file.tell() + 6 > end or _read_exact(file, 4) != b"\xff\x4f\xff\x51":
            raise ValueError("Missing JPEG 2000 SOC/SIZ markers.")
        length = struct.unpack(">H", _read_exact(file, 2))[0]
        if length < 41 or file.tell() + length - 2 > end:
            raise ValueError("Invalid JPEG 2000 SIZ marker length.")
        data = _read_exact(file, length - 2)
        _, x, y, x0, y0, tw, th, tx0, ty0, components = struct.unpack(
            ">H8IH", data[:36]
        )
        if not 1 <= components <= 4 or length != 38 + 3 * components:
            raise ValueError("Only 1–4 component JPEG 2000 images are supported.")
        if not (x > x0 >= tx0 and y > y0 >= ty0 and tw > 0 and th > 0
                and x0 < tx0 + tw and y0 < ty0 + th):
            raise ValueError("Invalid JPEG 2000 tile geometry.")
        descriptors = [data[36 + 3*i:39 + 3*i] for i in range(components)]
        if any(s & 128 or (s & 127) >= 16 or dx == 0 or dy == 0
               for s, dx, dy in descriptors):
            raise ValueError("Only unsigned JPEG 2000 samples up to 16 bits are supported.")
        precision = max((s & 127) + 1 for s, _, _ in descriptors)
        cols = (x - tx0 + tw - 1) // tw
        rows = (y - ty0 + th - 1) // th
        return Geometry(x-x0, y-y0, min(tw, x-x0), min(th, y-y0),
                        cols, rows, components, precision)


def estimate_working_bytes(g, output_tile_size=256):
    """Heuristic, not a hard upper bound on native allocations.

    OpenJPEG decodes source tiles; libvips may cache three tile rows.
    Allow scratch space for native decode, output strips and TIFF offsets.
    """
    samples = g.components
    bps = 1 if g.precision <= 8 else 2
    tile_pixels = g.tile_width * g.tile_height
    decoder = 16 * tile_pixels * samples
    cache = min(3, g.rows) * g.columns * tile_pixels * samples * bps
    strips = 6 * g.width * min(g.height, output_tile_size) * samples * bps
    across = (g.width + output_tile_size - 1) // output_tile_size
    down = (g.height + output_tile_size - 1) // output_tile_size
    return 128*MIB + decoder + cache + strips + 32*across*down


def _budget():
    try:
        configured = int(os.environ.get("JP2_MEMORY_MB", "2048"))
    except ValueError as exc:
        raise ValueError("JP2_MEMORY_MB must be an integer number of MiB.") from exc
    if configured < 256:
        raise ValueError("JP2_MEMORY_MB must be at least 256.")
    budget = min(configured*MIB, psutil.virtual_memory().available - 512*MIB)
    if budget < 256*MIB:
        raise RuntimeError("Not enough available RAM to start conversion safely.")
    return budget


def _preflight(g, kind, tile_size, budget):
    if kind == "jpeg":
        if max(g.width, g.height) > JPEG_MAX_DIMENSION:
            raise ValueError("Slide exceeds standard JPEG dimensions (65500 pixels "
                             "per side). Choose pyramidal TIFF instead.")
        if g.precision > 8:
            raise ValueError("Standard JPEG would discard sample precision. "
                             "Choose lossless pyramidal TIFF instead.")
    estimate = estimate_working_bytes(g, tile_size)
    if estimate > budget:
        detail = ("This file uses one very large source tile; OpenJPEG may need "
                  "to decode the entire slide." if g.columns*g.rows == 1 else
                  "The source tile size or tile-row cache is too large.")
        raise RuntimeError(f"{detail} Estimated working memory: "
                           f"{estimate/MIB:.0f} MiB; budget: {budget/MIB:.0f} MiB. "
                           "Use a smaller-tiled source or increase JP2_MEMORY_MB "
                           "only if sufficient physical RAM is available.")


# Keep the DLL directory handle alive for the entire native worker lifetime.
_DLL_HANDLE = None


def _load_vips():
    global _DLL_HANDLE
    if os.name == "nt":
        configured = os.environ.get("JP2_VIPS_BIN")
        if configured:
            directory = Path(configured)
        else:
            candidates = sorted((Path(__file__).resolve().parent / ".vips").rglob("libvips-42.dll"))
            directory = candidates[0].parent if candidates else None
        if directory is not None and _DLL_HANDLE is None:
            _DLL_HANDLE = os.add_dll_directory(str(directory.resolve()))
            os.environ["PATH"] = str(directory.resolve()) + os.pathsep + os.environ.get("PATH", "")
    try:
        import pyvips
    except (ImportError, OSError) as exc:
        raise RuntimeError("Install full libvips with OpenJPEG support; see README.") from exc
    if not pyvips.type_find("VipsOperation", "jp2kload"):
        raise RuntimeError("This libvips build lacks OpenJPEG (jp2kload). "
                           "Remove pyvips-binary and install the full libvips build; see README.")
    return pyvips


def _encode(source, destination, kind, tile_size, quality, compression):
    """Only called in an isolated worker; heavy operations stay in libvips."""
    pyvips = _load_vips()
    pyvips.cache_set_max(0)
    pyvips.cache_set_max_mem(32*MIB)
    pyvips.cache_set_max_files(16)
    # Explicit loader prevents a fallback to another full-image decoder.
    image = pyvips.Image.jp2kload(source, access="sequential", memory=False,
                                  oneshot=False, fail_on="error")
    if kind == "jpeg":
        if image.hasalpha():
            image = image.flatten(background=[255] * (image.bands-1))
        if image.interpretation not in ("b-w", "srgb"):
            image = image.colourspace("srgb")
        image.jpegsave(destination, Q=quality, optimize_coding=False,
                       interlace=False, subsample_mode="off")
        return
    # Keep JPEG TIFF compression for typical 8-bit slides; use lossless
    # compression for higher precision and alpha.
    jpeg_compatible = (image.format == "uchar" and image.bands in (1, 3)
                       and image.interpretation in ("b-w", "srgb"))
    if compression == "auto":
        compression = "jpeg" if jpeg_compatible else "deflate"
    if compression == "jpeg" and not jpeg_compatible:
        raise ValueError("JPEG-compressed TIFF requires 8-bit grayscale or RGB. "
                         "Use JP2_TIFF_COMPRESSION=deflate.")
    options = dict(tile=True, tile_width=tile_size, tile_height=tile_size,
                   pyramid=True, subifd=True, bigtiff=True, depth="onetile",
                   region_shrink="mean", compression=compression)
    if compression == "jpeg":
        options["Q"] = quality
    image.tiffsave(destination, **options)


def _run_worker(source, destination, kind, tile_size, quality, compression,
                budget, error_path):
    env = os.environ.copy()
    env.update(VIPS_CONCURRENCY="2", OPJ_NUM_THREADS="1")
    args = [sys.executable, str(Path(__file__).resolve()), "--worker",
            str(source), str(destination), kind, str(tile_size),
            str(quality), compression]
    peak = 0
    with open(error_path, "wb") as stderr:
        with subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=stderr) as child:
            try:
                process = psutil.Process(child.pid)
                while child.poll() is None:
                    try:
                        rss = process.memory_info().rss
                        peak = max(peak, rss)
                        if rss > budget or psutil.virtual_memory().available < 128*MIB:
                            child.kill()
                            child.wait()
                            raise RuntimeError(
                                f"Conversion stopped by RAM guard "
                                f"(sampled worker RSS {rss/MIB:.0f} MiB; "
                                f"budget {budget/MIB:.0f} MiB, or system RAM low). "
                                "Use a smaller-tiled source or adjust JP2_MEMORY_MB.")
                    except psutil.NoSuchProcess:
                        break
                    try:
                        child.wait(timeout=0.05)
                    except subprocess.TimeoutExpired:
                        pass
                returncode = child.wait()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
    if returncode:
        with open(error_path, "rb") as stderr:
            stderr.seek(max(0, os.fstat(stderr.fileno()).st_size - 8192))
            message = stderr.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Conversion worker failed (exit {returncode}): "
                           f"{message or 'native decoder stopped unexpectedly'}")
    LOG.info("Conversion finished; sampled peak worker RSS %.1f MiB", peak/MIB)


def _convert(input_path, output_path, kind, tile_size, quality, compression):
    if not 16 <= tile_size <= 1024 or tile_size % 16:
        raise ValueError("TIFF tile size must be a multiple of 16, from 16 to 1024.")
    if not 1 <= quality <= 100:
        raise ValueError("JPEG quality must be between 1 and 100.")
    if compression not in ("auto", "jpeg", "deflate"):
        raise ValueError("TIFF compression must be auto, jpeg or deflate.")
    source, output = Path(input_path).resolve(), Path(output_path).resolve()
    if source == output:
        raise ValueError("Input and output must be different files.")
    budget = _budget()
    geometry = read_geometry(source)
    _preflight(geometry, kind, tile_size, budget)
    LOG.info("JP2 %dx%d; source tiles %dx%d (%dx%d grid); estimated %.1f MiB; "
             "worker budget %.1f MiB",
             geometry.width, geometry.height, geometry.tile_width,
             geometry.tile_height, geometry.columns, geometry.rows,
             estimate_working_bytes(geometry, tile_size)/MIB, budget/MIB)
    # Stage on the destination filesystem; never publish partial output.
    with tempfile.TemporaryDirectory(prefix=".jp2-convert-", dir=output.parent) as tmp:
        temporary = Path(tmp)/("image.tiff" if kind == "tiff" else "image.jpg")
        _run_worker(source, temporary, kind, tile_size, quality, compression,
                    budget, Path(tmp)/"worker.log")
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise RuntimeError("Conversion worker did not produce an output file.")
        os.replace(temporary, output)
    return output_path


def convert_jp2_to_pyramidal_tiff(input_path: str, output_path: str,
                                  tile_size: int = 256, *, quality: int = 90,
                                  compression=None):
    """Write tiled BigTIFF with SubIFDs (not certified OME-TIFF)."""
    compression = compression or os.environ.get("JP2_TIFF_COMPRESSION", "auto")
    return _convert(input_path, output_path, "tiff", tile_size, quality, compression)


def convert_jp2_to_jpeg(input_path: str, output_path: str, quality: int = 90):
    return _convert(input_path, output_path, "jpeg", 256, quality, "auto")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        source, dest, kind, tile_size, quality, compression = sys.argv[2:]
        try:
            _encode(source, dest, kind, int(tile_size), int(quality), compression)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            return 1
        return 0
    parser = argparse.ArgumentParser(description="Memory-aware JP2 converter")
    parser.add_argument("input")
    parser.add_argument("output", help=".tiff/.tif or .jpeg/.jpg")
    parser.add_argument("--tile-size", type=int, default=256)
    parser.add_argument("--quality", type=int, default=90)
    parser.add_argument("--compression", choices=("auto", "jpeg", "deflate"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        suffix = Path(args.output).suffix.lower()
        if suffix in (".tif", ".tiff"):
            convert_jp2_to_pyramidal_tiff(args.input, args.output, args.tile_size,
                                         quality=args.quality, compression=args.compression)
        elif suffix in (".jpg", ".jpeg"):
            convert_jp2_to_jpeg(args.input, args.output, args.quality)
        else:
            parser.error("Output must end with .tiff, .tif, .jpeg or .jpg.")
    except Exception as exc:
        LOG.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

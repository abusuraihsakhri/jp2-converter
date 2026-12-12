# JP2 Converter — memory-efficient backend

**Developed by Dr. Abu Suraih Sakhri**

Convert JPEG 2000 medical and scientific images to tiled pyramidal BigTIFF or standard JPEG with a React + Vite frontend and FastAPI backend.

## Installation

Use 64-bit Python 3.9+ (3.11 or 3.12 recommended), Git and Node.js. Clone the repository and install backend dependencies:

```bash
git clone https://github.com/abusuraihsakhri/jp2-converter.git
cd jp2-converter
python -m pip install -r backend/requirements.txt
```

On Windows use the existing run_backend.bat and run_frontend.bat scripts. Alternatively run the backend with python -m backend.main and start the frontend with npm install and npm run dev from the frontend directory. Open http://localhost:5173.

**Native codec setup:** the lightweight pyvips-binary wheel does not provide OpenJPEG in its web build. Install full libvips instead. If upgrading from a prior attempt, first run python -m pip uninstall -y pyvips-binary.

- Windows x64: run backend/install_vips.ps1 in PowerShell, or use run_backend.bat. The script downloads the official full libvips archive, verifies its pinned SHA-256 checksum, and extracts it into backend/.vips. For other architectures or a manual install, set JP2_VIPS_BIN to the directory containing the matching full libvips DLLs.
- Ubuntu/Debian: sudo apt-get install libvips-dev (with OpenJPEG support).
- macOS: install libvips with OpenJPEG support, e.g. brew install vips.
- Verify the selected native library with python -c "from backend.converter import _load_vips; _load_vips()".

There is deliberately no full-image Pillow/NumPy fallback.

## Direct CLI (recommended for large local slides)

Avoid the web upload and duplicate copy on disk:

```bash
python -m backend.converter slide.jp2 slide.tiff
python -m backend.converter slide.jp2 slide.tiff --compression deflate
python -m backend.converter small.jp2 small.jpg
```

The CLI reports source dimensions, JPEG 2000 tile geometry, estimated working memory, configured budget and sampled peak worker RSS.

## Memory architecture

- Read the JPEG 2000 SIZ marker from disk, without reading the compressed image into RAM.
- Use the native libvips/OpenJPEG tile decoder and a sequential, demand-driven output pipeline.
- Write 256 x 256 tiled BigTIFF with SubIFDs and a 2x image pyramid directly to disk. No full-image NumPy array or list of decoded pyramid levels.
- Use a baseline JPEG encoder without progressive encoding or whole-image Huffman optimization.
- Run each conversion in its own subprocess. Limit native concurrency to two libvips threads and one OpenJPEG thread. Disable the libvips operation cache (this does not disable internal decoder caches).
- Estimate source decoder, tile-row cache and output working memory before starting; monitor worker RSS every 50 ms and stop the worker if the configured budget is exceeded or available system RAM is critically low.
- Process only one web conversion at a time. Uploads are copied to disk in 1 MiB chunks; successful output is published atomically. Failed conversions remove staged output and uploaded input.
- Keep existing API endpoints and web workflow. Run only one Uvicorn worker; task state and queue are in-process.

## Configuration

| Environment variable | Default | Meaning |
| --- | --- | --- |
| JP2_MEMORY_MB | 2048 | Target worker RSS limit in MiB (minimum 256); further limited by available system RAM minus 512 MiB. |
| JP2_TIFF_COMPRESSION | auto | JPEG compression for 8-bit grayscale/RGB; lossless Deflate for other supported sample formats. Set deflate for lossless output. |

In Windows PowerShell:

```powershell
$env:JP2_MEMORY_MB = "3072"
$env:JP2_TIFF_COMPRESSION = "deflate"
python -m backend.converter slide.jp2 slide.tiff
```

In bash, use export JP2_MEMORY_MB=3072 and export JP2_TIFF_COMPRESSION=deflate.

The default JPEG quality is 90. Output tile size is configurable in the CLI with --tile-size (multiples of 16 from 16 to 1024). Downsampled layers use 2x2 averaging instead of the previous full-image Lanczos resizing.

## Important limits and scientific fidelity

A JPEG 2000 **source** tile is not the same as an output TIFF tile. OpenJPEG/libvips may decode an entire source tile at once and cache multiple tile rows. Very large untiled or coarsely tiled codestreams are rejected when the estimated working set exceeds the budget, rather than silently falling back to a full-slide decoder. Re-encode from the original scanner data with smaller tiles, or use a machine with adequate RAM for those files. The memory estimate is a heuristic, and the RSS guard is sampled, not a hard OS-level memory limit. Native allocations can briefly exceed it. Working memory depends on slide width, source tile geometry, codec behavior and output tile size.

Standard JPEG is limited to 65500 pixels per side and 8-bit samples; larger or higher-bit-depth slides should use TIFF. TIFF supports unsigned samples up to 16 bits and up to four components supported by the native codec. Libvips may expand sub-byte or sub-16-bit samples to the full storage range; verify numerical intensity conventions and color interpretation against the source. JPEG compression is lossy; use Deflate for quantitative research where appropriate. Deflate preserves decoded base-level values, not information previously lost during JP2 encoding. The pyramid is a generic tiled TIFF with SubIFDs, not a validated OME-TIFF with OME-XML. Scanner-specific metadata, physical calibration, ICC handling and QuPath/OpenSlide interoperability require verification on real slides before research or clinical use. The application does not infer missing calibration.

Provide adequate free disk space for uploads and outputs. This application is intended for local use; do not expose the unauthenticated server to public networks or upload patient-identifiable data to external services.

## Tests

```bash
python -m pip install -r backend/requirements.txt Pillow numpy tifffile imagecodecs
python -m unittest discover -s tests -v
```

Tests cover synthetic source tile geometry, memory preflight, oversized JPEG, malformed headers, atomic output failure, actual tiled lossless JP2 decoding, odd image dimensions, TIFF tiles/SubIFDs, JPEG output and 16-bit grayscale. Test fixtures are synthetic. The optional large-slide regression generates a 12,288 x 12,288 RGB tiled JP2 (432 MiB decoded) and converts it with a 384 MiB target worker budget, checking the reported peak RSS and output pyramid metadata. Run it with JP2_LARGE_TEST=1 (on PowerShell, $env:JP2_LARGE_TEST = "1"), then python -m unittest discover -s tests -p test_large_slide.py -v. For a real-slide benchmark run the direct CLI using an anonymized representative JP2, record sampled peak RSS and elapsed time, and validate the output in QuPath.

## Credits

Concept and development: Dr. Abu Suraih Sakhri · https://github.com/abusuraihsakhri

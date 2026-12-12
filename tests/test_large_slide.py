"""Optional real-codec memory regression: decoded source exceeds worker budget."""
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from backend import converter as c


@unittest.skipUnless(os.environ.get("JP2_LARGE_TEST") == "1",
                     "set JP2_LARGE_TEST=1 to run the large-slide benchmark")
class LargeSlideTest(unittest.TestCase):
    def test_tiled_slide_larger_than_worker_budget(self):
        import tifffile

        size = 12288
        cap_mib = 384
        raw_mib = size*size*3/c.MIB
        self.assertGreater(raw_mib, cap_mib)
        vips = c._load_vips()
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp)/"large.jp2", Path(tmp)/"large.tiff"
            xy = vips.Image.xyz(size, size)
            x, y = xy[0], xy[1]
            pattern = (x % 256).bandjoin([y % 256, (x+y) % 256])
            pattern = pattern.cast("uchar").copy(interpretation="srgb")
            pattern.jp2ksave(str(source), tile_width=512, tile_height=512, lossless=True)
            geometry = c.read_geometry(source)
            self.assertEqual((geometry.width, geometry.height), (size, size))
            self.assertGreater(geometry.columns, 1)
            self.assertGreater(geometry.rows, 1)
            with patch.dict(os.environ, {"JP2_MEMORY_MB": str(cap_mib)}):
                with self.assertLogs(c.LOG, level="INFO") as logs:
                    c.convert_jp2_to_pyramidal_tiff(str(source), str(output),
                                                   compression="deflate")
            report = "\n".join(logs.output)
            peak = re.search(r"sampled peak worker RSS ([0-9.]+) MiB", report)
            self.assertIsNotNone(peak, report)
            self.assertGreater(float(peak.group(1)), 0)
            self.assertLessEqual(float(peak.group(1)), cap_mib)
            print(f"\nLarge slide: {size}x{size}, raw RGB {raw_mib:.1f} MiB; "
                  f"sampled worker peak {peak.group(1)} MiB, budget {cap_mib} MiB")
            # Inspect metadata only: never load the large output into RAM.
            with tifffile.TiffFile(output) as tif:
                self.assertTrue(tif.is_bigtiff)
                page = tif.pages[0]
                self.assertTrue(page.is_tiled)
                self.assertEqual((page.imagewidth, page.imagelength), (size, size))
                self.assertGreaterEqual(len(page.pages), 5)

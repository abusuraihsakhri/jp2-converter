"""Header and real-codec regression tests (synthetic data only)."""
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from backend import converter as c


def siz(width, height, tw, th, components=3, bits=8):
    descriptors = bytes([bits-1, 1, 1])*components
    body = struct.pack(">H8IH", 0, width, height, 0, 0, tw, th, 0, 0, components)
    return b"\xff\x4f\xff\x51" + struct.pack(">H", 38+len(descriptors)) + body + descriptors


class HeaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"slide.j2k"

    def test_raw_geometry_and_memory_scaling(self):
        self.path.write_bytes(siz(100000, 100000, 512, 512))
        g = c.read_geometry(self.path)
        self.assertEqual((g.width, g.height, g.columns, g.rows),
                         (100000, 100000, 196, 196))
        self.assertLess(c.estimate_working_bytes(g), 2048*c.MIB)
        c._preflight(g, "tiff", 256, 2048*c.MIB)
        self.path.write_bytes(siz(100000, 200000, 512, 512))
        self.assertLess(c.estimate_working_bytes(c.read_geometry(self.path)),
                        c.estimate_working_bytes(g) + 20*c.MIB)

    def test_reject_giant_single_tile_before_worker(self):
        self.path.write_bytes(siz(100000, 100000, 100000, 100000))
        output = self.path.with_suffix(".tiff")
        with patch.object(c, "_budget", return_value=2048*c.MIB):
            with patch.object(c, "_run_worker") as worker:
                with self.assertRaisesRegex(RuntimeError, "one very large source tile"):
                    c.convert_jp2_to_pyramidal_tiff(str(self.path), str(output))
                worker.assert_not_called()
        self.assertFalse(output.exists())

    def test_jpeg_dimension_limit(self):
        self.path.write_bytes(siz(70000, 10000, 256, 256))
        with self.assertRaisesRegex(ValueError, "JPEG dimensions"):
            c._preflight(c.read_geometry(self.path), "jpeg", 256, 2048*c.MIB)

    def test_jpeg_high_bit_depth_rejected(self):
        self.path.write_bytes(siz(1000, 1000, 256, 256, 1, 16))
        with self.assertRaisesRegex(ValueError, "sample precision"):
            c._preflight(c.read_geometry(self.path), "jpeg", 256, 2048*c.MIB)

    def test_jp2_extended_box(self):
        stream = siz(1025, 769, 128, 128)
        signature = b"\x00\x00\x00\x0cjP  \r\n\x87\n"
        self.path.write_bytes(signature + struct.pack(">I4sQ", 1, b"jp2c",
                               len(stream)+16) + stream)
        self.assertEqual(c.read_geometry(self.path).columns, 9)

    def test_bad_header(self):
        self.path.write_bytes(b"\xff\x4f\xff\x51\x00\x10")
        with self.assertRaises(ValueError):
            c.read_geometry(self.path)

    def test_worker_failure_preserves_existing_output(self):
        self.path.write_bytes(siz(512, 512, 128, 128))
        out = self.path.with_suffix(".tiff")
        out.write_bytes(b"existing")
        def fail(*args):
            args[1].write_bytes(b"partial")
            raise RuntimeError("synthetic failure")
        with patch.object(c, "_budget", return_value=512*c.MIB):
            with patch.object(c, "_run_worker", side_effect=fail):
                with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                    c.convert_jp2_to_pyramidal_tiff(str(self.path), str(out))
        self.assertEqual(out.read_bytes(), b"existing")
        self.assertFalse(list(out.parent.glob(".jp2-convert-*")))


class CodecTests(unittest.TestCase):
    def setUp(self):
        import numpy as np
        from PIL import Image
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"rgb.jp2"
        y, x = np.indices((769, 1025))
        self.pixels = np.stack((x % 256, y % 256, (x+y) % 256), axis=2).astype("uint8")
        Image.fromarray(self.pixels).save(self.path, tile_size=(128, 128), irreversible=False)
        self.assertGreater(c.read_geometry(self.path).columns, 1)
        env = patch.dict(os.environ, {"JP2_MEMORY_MB": "512"})
        env.start()
        self.addCleanup(env.stop)

    def test_lossless_pyramid_and_odd_dimensions(self):
        import numpy as np
        import tifffile
        output = self.path.with_suffix(".tiff")
        c.convert_jp2_to_pyramidal_tiff(str(self.path), str(output), compression="deflate")
        with tifffile.TiffFile(output) as tif:
            self.assertTrue(tif.is_bigtiff)
            page = tif.pages[0]
            self.assertTrue(page.is_tiled)
            self.assertEqual((page.tilewidth, page.tilelength), (256, 256))
            np.testing.assert_array_equal(page.asarray(), self.pixels)
            self.assertGreaterEqual(len(page.pages), 2)
            previous = (page.imagewidth, page.imagelength)
            for level in page.pages:
                self.assertTrue(level.is_tiled)
                self.assertTrue(level.is_reduced)
                self.assertLess(level.imagewidth, previous[0])
                self.assertLess(level.imagelength, previous[1])
                previous = (level.imagewidth, level.imagelength)
            self.assertLessEqual(max(previous), 256)

    def test_jpeg_tiff(self):
        import tifffile
        output = self.path.with_suffix(".tiff")
        c.convert_jp2_to_pyramidal_tiff(str(self.path), str(output), compression="auto")
        with tifffile.TiffFile(output) as tif:
            page = tif.pages[0]
            self.assertEqual(int(page.compression), 7)
            self.assertEqual(page.asarray().shape, self.pixels.shape)

    def test_standard_jpeg(self):
        from PIL import Image
        output = self.path.with_suffix(".jpg")
        c.convert_jp2_to_jpeg(str(self.path), str(output))
        with Image.open(output) as image:
            self.assertEqual(image.size, (1025, 769))
            self.assertEqual(image.mode, "RGB")
            image.load()

    def test_16_bit_lossless(self):
        import numpy as np
        import tifffile
        from PIL import Image
        source = self.path.with_name("gray.jp2")
        pixels = np.arange(513*385, dtype="uint16").reshape(385, 513)
        # Pillow's tiled I;16 encoder can corrupt tile offsets. Generate a
        # valid tiled fixture with libvips and verify it independently before
        # comparing converter output (Pillow is used only as a tiny test decoder).
        # Isolate the fixture encoder from Pillow's already-loaded DLLs.
        # Production conversion also runs in an isolated native worker.
        raw = source.with_suffix(".raw")
        raw.write_bytes(pixels.tobytes())
        script = (
            "import sys; from pathlib import Path; "
            "from backend.converter import _load_vips; v = _load_vips(); "
            "im = v.Image.new_from_memory(Path(sys.argv[1]).read_bytes(), "
            "513, 385, 1, 'ushort').copy(interpretation='grey16'); "
            "im.jp2ksave(sys.argv[2], tile_width=128, tile_height=128, lossless=True)"
        )
        subprocess.run([sys.executable, "-c", script, str(raw), str(source)],
                       check=True, capture_output=True, text=True)
        self.assertGreater(c.read_geometry(source).columns, 1)
        with Image.open(source) as decoded:
            np.testing.assert_array_equal(np.asarray(decoded), pixels,
                                          err_msg="Invalid 16-bit JP2 test fixture")
        output = source.with_suffix(".tiff")
        c.convert_jp2_to_pyramidal_tiff(str(source), str(output))
        with tifffile.TiffFile(output) as tif:
            self.assertEqual(tif.pages[0].bitspersample, 16)
            np.testing.assert_array_equal(tif.pages[0].asarray(), pixels)


if __name__ == "__main__":
    unittest.main()

"""Qualify a built wheel and its installed runtime outside the source tree.

Standalone, with the target environment's Python, using -I and an external
working directory:

    python -I test_distribution.py /path/to/logifos.whl

Under pytest the same checks run when LOGIFOS_TEST_WHEEL names the wheel,
from a working directory outside the checkout, and are skipped otherwise.
"""

import base64
import csv
from email.parser import BytesParser
import hashlib
from importlib import metadata
import io
import os
from pathlib import Path
import re
import sys
import unittest
import zipfile


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -I test_distribution.py /path/to/logifos.whl")
    WHEEL_PATH = sys.argv.pop()
else:
    WHEEL_PATH = os.environ.get("LOGIFOS_TEST_WHEEL")

# The wheel must carry the version this checkout declares.
VERSION = re.search(r'^version = "([^"]+)"',
                    (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
                        encoding="utf-8"), re.M).group(1)
DIST_INFO = "logifos-{}.dist-info/".format(VERSION)
LICENSE_SHA256 = "2d0f8a412f45f64d0e2bba4f9592907371613f219fe01f2e7a88c0381a672d07"


@unittest.skipIf(WHEEL_PATH is None, "set LOGIFOS_TEST_WHEEL to qualify a wheel")
class DistributionSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wheel = zipfile.ZipFile(os.fspath(WHEEL_PATH))
        cls.addClassCleanup(cls.wheel.close)
        cls.names = cls.wheel.namelist()

    def test_wheel_contains_the_runtime_extension_and_metadata(self):
        self.assertEqual(len(self.names), len(set(self.names)), "duplicate wheel paths")
        licenses = [name for name in self.names if name == DIST_INFO + "licenses/LICENSE.txt"]
        self.assertEqual(len(licenses), 1, "wheel must carry the MIT notice")
        extensions = [name for name in self.names
                      if name.startswith("logifos/_logifos_native.")
                      and name.endswith((".so", ".pyd"))]
        self.assertEqual(len(extensions), 1, "wheel must carry the compiled extension")
        # maturin attaches the native crate's CycloneDX SBOM; a repaired
        # musllinux wheel carries more than one
        sboms = [name for name in self.names if name.startswith(DIST_INFO + "sboms/")]
        self.assertTrue(all(name.endswith(".json") for name in sboms), sboms)
        # auditwheel vendors the libraries a musllinux wheel may not assume
        # (libgcc_s) next to the package
        vendored = [name for name in self.names if name.startswith("logifos.libs/")]
        self.assertTrue(all(name.endswith(".so.1") for name in vendored), vendored)
        expected = {"logifos/__init__.py", "logifos/_runtime.py", "logifos/config.py",
                    "logifos/png.py", "logifos/results.py", "logifos/py.typed",
                    extensions[0], licenses[0]}
        expected.update(DIST_INFO + name for name in ("METADATA", "WHEEL", "RECORD"))
        expected.update(sboms)
        expected.update(vendored)
        self.assertEqual(set(self.names), expected)
        self.assertEqual(hashlib.sha256(self.wheel.read(licenses[0])).hexdigest(),
                         LICENSE_SHA256)

    def test_wheel_metadata_preserves_package_contract(self):
        info = BytesParser().parsebytes(self.wheel.read(DIST_INFO + "METADATA"))
        self.assertEqual(info["Name"], "logifos")
        self.assertEqual(info["Version"], VERSION)
        self.assertEqual(info["Requires-Python"], ">=3.9")
        self.assertEqual(info["License-Expression"], "MIT")
        wheel = BytesParser().parsebytes(self.wheel.read(DIST_INFO + "WHEEL"))
        self.assertEqual(wheel["Root-Is-Purelib"], "false")
        self.assertNotEqual(wheel["Tag"], "py3-none-any",
                            "the wheel carries the compiled extension")

    def test_record_covers_every_file_with_matching_hashes_and_sizes(self):
        record = DIST_INFO + "RECORD"
        rows = list(csv.reader(io.StringIO(self.wheel.read(record).decode("utf-8"))))
        self.assertEqual(len(rows), len(self.names))
        self.assertEqual({row[0] for row in rows}, set(self.names))
        for name, digest, size in rows:
            with self.subTest(path=name):
                if name == record:
                    self.assertEqual((digest, size), ("", ""))
                    continue
                data = self.wheel.read(name)
                expected = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                self.assertEqual(digest, "sha256=" + expected.rstrip(b"=").decode("ascii"))
                self.assertEqual(size, str(len(data)))

    def test_import_uses_the_installed_distribution_outside_checkout(self):
        import logifos

        checkout = Path(__file__).resolve().parents[1]
        self.assertNotIn(checkout, (Path.cwd().resolve(), *Path.cwd().resolve().parents))
        imported = Path(logifos.__file__).resolve()
        self.assertNotIn(checkout, (imported, *imported.parents))
        self.assertEqual(metadata.version("logifos"), VERSION)
        distribution = metadata.distribution("logifos")
        self.assertEqual(imported, Path(distribution.locate_file("logifos/__init__.py")).resolve())
        for name in ("__init__.py", "_runtime.py", "png.py"):
            installed = distribution.locate_file("logifos/" + name)
            self.assertEqual(installed.read_bytes(), self.wheel.read("logifos/" + name))
        installed_licenses = [file for file in distribution.files
                              if str(file).endswith("/LICENSE.txt")]
        self.assertEqual(len(installed_licenses), 1)
        self.assertEqual(hashlib.sha256(distribution.locate_file(installed_licenses[0]).read_bytes()).hexdigest(),
                         LICENSE_SHA256)

    def test_the_installed_extension_is_the_default_tier(self):
        import logifos

        context = logifos.NativeContext()
        self.assertEqual(context.tier, "extension")
        self.assertTrue(context.engine_version)
        capabilities = logifos.negotiate(context=context)
        self.assertEqual(capabilities.kind, "capabilities")
        self.assertEqual(capabilities.limits.request_bytes, 8388608)

    def test_installed_explicit_library_selection_refuses_missing_library(self):
        import logifos

        for fmt in (None, "svg", "png"):
            with self.subTest(format=fmt):
                options = {} if fmt is None else {"fmt": fmt}
                with self.assertRaises(logifos.NativeLibraryError):
                    logifos.render({}, library_path="", **options)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Runtime-side SVG to PNG conversion through the svgpng native renderer."""

import hashlib
import os
import struct

import pytest

import logifos


SVG = ('<svg xmlns="http://www.w3.org/2000/svg" width="10px" height="10px" '
       'viewBox="0 0 10 10"><rect width="10" height="10" fill="#000000"/></svg>')
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
def svgpng_library():
    selected = os.environ.get("LOGIFOS_SVGPNG_LIBRARY")
    if not selected or not os.path.isfile(selected):
        pytest.skip("set LOGIFOS_SVGPNG_LIBRARY to an existing svgpng native library")
    return selected


def png_dimensions(png):
    """Read the PNG signature and IHDR width/height."""
    assert png[:8] == PNG_SIGNATURE
    assert png[12:16] == b"IHDR"
    return struct.unpack(">II", png[16:24])


def svg_result(svg):
    contract = {
        "origin": "https://github.com/plurimath/plurimath-rs",
        "revision": "1b814417eca56434b3b47762617217d9a6b80475",
        "schema_path": "plurimath-facade/src/model.rs",
        "sha256": "6fc084ad002863b5910b556b8a18b3ebf666b147b8a4d700202460fa3402e7e1",
    }
    receipt = {
        "svg_sha256": hashlib.sha256(svg.encode("utf-8")).hexdigest(),
        "engine_version": "0.1.2",
        "fonts": [{"id": "stix", "sha256": "ab" * 32, "face_index": 0}],
        "formula_contract": contract,
    }
    return logifos.SvgResult.from_result({"svg": svg, "receipt": receipt})


def test_converts_an_svg_document_to_png_bytes_at_its_viewport(svgpng_library):
    result = logifos.png.render(SVG, library=svgpng_library)

    assert isinstance(result, logifos.PngResult)
    assert result.png[:8] == PNG_SIGNATURE
    assert [result.width, result.height] == [10, 10]
    assert png_dimensions(result.png) == (10, 10)
    assert bytes(result) == result.png


def test_selects_the_library_from_the_environment(svgpng_library):
    result = logifos.render_png(SVG)

    assert isinstance(result, logifos.PngResult)
    assert result.png[:8] == PNG_SIGNATURE
    assert [result.width, result.height] == [10, 10]


def test_carries_svgpngs_profile_scale_and_dimensions(svgpng_library):
    scaled = logifos.png.render(SVG, profile={"scale": "2"}, library=svgpng_library)
    assert [scaled.width, scaled.height] == [20, 20]
    assert png_dimensions(scaled.png) == (20, 20)

    sized = logifos.png.render(SVG, profile={"width": 30, "height": 30},
                               library=svgpng_library)
    assert [sized.width, sized.height] == [30, 30]
    assert png_dimensions(sized.png) == (30, 30)


def test_rounds_fractional_profile_dimensions_exactly(svgpng_library):
    rounded = logifos.png.render(SVG, profile={"scale": "1.25"}, library=svgpng_library)
    assert [rounded.width, rounded.height] == [13, 13]

    sized = logifos.png.render(SVG, profile={"width": 30}, library=svgpng_library)
    assert [sized.width, sized.height] == [30, 30]


def test_converts_a_render_result_through_svg_result_to_png(svgpng_library):
    result = svg_result(SVG)
    png = result.to_png(library=svgpng_library)

    assert isinstance(png, logifos.PngResult)
    assert png.png[:8] == PNG_SIGNATURE
    assert [png.width, png.height] == [10, 10]
    assert png_dimensions(png.png) == (10, 10)


def test_missing_library_raises_missing_dependency_error(monkeypatch):
    monkeypatch.delenv("LOGIFOS_SVGPNG_LIBRARY", raising=False)
    with pytest.raises(logifos.MissingDependencyError, match="LOGIFOS_SVGPNG_LIBRARY"):
        logifos.png.render(SVG)


def test_missing_library_file_raises_missing_dependency_error(tmp_path):
    with pytest.raises(logifos.MissingDependencyError, match="not found"):
        logifos.png.render(SVG, library=str(tmp_path / "absent.dylib"))


def test_unloadable_library_raises_native_library_error(tmp_path):
    bogus = tmp_path / "not-a-library.dylib"
    bogus.write_bytes(b"not a shared library")
    with pytest.raises(logifos.NativeLibraryError):
        logifos.png.render(SVG, library=str(bogus))


def test_profile_validation_errors():
    with pytest.raises(logifos.PngProfileError, match="profile must be a mapping"):
        logifos.png.render(SVG, profile=[])
    with pytest.raises(logifos.PngProfileError, match="profile must be a mapping"):
        logifos.png.render(SVG, profile={"width": 10, "unknown": 1})
    with pytest.raises(logifos.PngProfileError,
                       match="scale cannot be combined with width or height"):
        logifos.png.render(SVG, profile={"width": 10, "scale": "2"})
    with pytest.raises(logifos.PngProfileError, match="width must be a positive integer"):
        logifos.png.render(SVG, profile={"width": 0})
    with pytest.raises(logifos.PngProfileError, match="height must be a positive integer"):
        logifos.png.render(SVG, profile={"height": True})
    with pytest.raises(logifos.PngLimitError, match="width exceeds 32768"):
        logifos.png.render(SVG, profile={"width": 32769})
    with pytest.raises(logifos.PngProfileError,
                       match="scale must be a positive finite base-10 decimal string"):
        logifos.png.render(SVG, profile={"scale": "1e2"})
    with pytest.raises(logifos.PngProfileError, match="scale must be positive"):
        logifos.png.render(SVG, profile={"scale": "-1"})
    with pytest.raises(logifos.PngProfileError,
                       match="background must be transparent, #RRGGBB, or #RRGGBBAA"):
        logifos.png.render(SVG, profile={"background": "red"})
    with pytest.raises(logifos.PngProfileError,
                       match="background must be transparent, #RRGGBB, or #RRGGBBAA"):
        logifos.png.render(SVG, profile={"background": "#12345"})


def test_input_validation_errors():
    with pytest.raises(logifos.PngInputError, match="bytes or str"):
        logifos.png.render(123)
    with pytest.raises(logifos.PngInputError, match="UTF-8"):
        logifos.png.render(b"\xff\xfe")
    with pytest.raises(logifos.PngInputError, match="UTF-8"):
        logifos.png.render(b"<svg>\x00</svg>")
    with pytest.raises(logifos.PngForbiddenReferenceError,
                       match="DOCTYPE declarations are forbidden"):
        logifos.png.render('<!DOCTYPE svg><svg xmlns="http://www.w3.org/2000/svg"/>')
    with pytest.raises(logifos.PngInputError, match="Unterminated XML comment"):
        logifos.png.render("<!-- open")

"""Runtime-side SVG to PNG conversion through the claricle svgpng renderer.

The engine emits SVG and refuses PNG (``UNSUPPORTED_OUTPUT``); this module
converts an SVG document to PNG through the svgpng native C ABI (the
explicit-input SVG-to-PNG renderer, github.com/claricle/svgpng). The native
library is an optional dependency, loaded lazily on the first conversion and
never at import time.

Select the library with the ``library`` argument or the
``LOGIFOS_SVGPNG_LIBRARY`` environment variable. A logifos SVG carries glyph
outlines as paths and no text, so no font input is passed.
"""

from __future__ import annotations

from collections.abc import Mapping
import ctypes
from dataclasses import dataclass
from fractions import Fraction
import json
import math
import os
import re

from ._runtime import LogifosError, MissingDependencyError, NativeLibraryError


SVGPNG_LIBRARY_ENV = "LOGIFOS_SVGPNG_LIBRARY"

_SVG_BYTES = 16 * 1024 * 1024
_MAX_DIMENSION = 32_768
_MAX_PIXELS = 64_000_000
_MAX_STRIDE = _MAX_DIMENSION * 4
_MAX_BUFFER_BYTES = 256 * 1024 * 1024
_MAX_ROOT_NUMBER_BYTES = 1024
_MAX_ROOT_EXPONENT = 4096
_DIAGNOSTIC_LIMIT = 4 * 1024 * 1024

_PROFILE_KEYS = frozenset({"width", "height", "scale", "background"})
_DECIMAL_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)")
_SVG_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_LENGTH_RE = re.compile(f"({_SVG_NUMBER})(px|in|cm|mm|q|pt|pc|%)?")
_VIEW_BOX_RE = re.compile(
    f"{_SVG_NUMBER}(?:(?:[ \\t\\r\\n\\f\\v]*,[ \\t\\r\\n\\f\\v]*|[ \\t\\r\\n\\f\\v]+)"
    f"{_SVG_NUMBER}){{3}}")
_NUMBER_PARTS_RE = re.compile(
    r"(?P<sign>[+-]?)(?:(?P<int>\d+)(?:\.(?P<frac>\d*))?|\.(?P<leading>\d+))"
    r"(?:[eE](?P<exp>[+-]?\d+))?"
)
_BACKGROUND_RE = re.compile(r"#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?")
_DOCTYPE_RE = re.compile(rb"<!DOCTYPE(?:[ \t\r\n\f\v]|\[|>)")
_UNITS = {
    "px": Fraction(1),
    "in": Fraction(96),
    "cm": Fraction(4800, 127),
    "mm": Fraction(480, 127),
    "q": Fraction(120, 127),
    "pt": Fraction(4, 3),
    "pc": Fraction(16),
}


class PngError(LogifosError):
    """Base for SVGPNG profile, input, rendering and encoding failures."""


class PngInputError(PngError, ValueError):
    """The SVG input, profile or buffer arguments were rejected."""


class PngProfileError(PngInputError):
    """The render profile is malformed or out of range."""


class PngLimitError(PngInputError):
    """An input, profile or output exceeds the renderer's limits."""


class PngFontError(PngInputError):
    """A supplied font resource could not be used."""


class PngFontMetadataError(PngFontError):
    """Supplied font metadata does not match its bytes."""


class PngDuplicateFontError(PngFontError):
    """Two supplied font faces are identical."""


class PngMissingFamilyError(PngFontError):
    """A requested font family could not be resolved."""

    def __init__(self, message=None, requested_family=None):
        self.requested_family = requested_family
        super().__init__(message)


class PngMissingGlyphError(PngFontError):
    """A requested family is missing Unicode scalar values."""

    def __init__(self, message=None, requested_family=None, scalars=None):
        self.requested_family = requested_family
        self.scalars = scalars
        super().__init__(message)


class PngForbiddenReferenceError(PngInputError):
    """The SVG carries a forbidden external reference or DOCTYPE."""

    def __init__(self, message=None, reference_class=None, location=None):
        self.reference_class = reference_class
        self.location = location
        super().__init__(message)


class PngNativeError(PngError):
    """The SVGPNG native layer failed or returned an invalid result."""


class PngEncodingError(PngNativeError):
    """The PNG encoder failed."""


@dataclass(frozen=True)
class PngResult:
    """A PNG document converted from a logifos SVG through svgpng."""

    png: bytes
    width: int
    height: int

    def __bytes__(self):
        return self.png


# The C ABI structures, mirroring svgpng's renderer.h, rgba.h and encoder.h.
class _RenderOutput(ctypes.Structure):
    _fields_ = [
        ("pixels", ctypes.POINTER(ctypes.c_uint8)),
        ("pixels_length", ctypes.c_size_t),
        ("diagnostics", ctypes.POINTER(ctypes.c_uint8)),
        ("diagnostics_length", ctypes.c_size_t),
    ]


class _FontInput(ctypes.Structure):
    _fields_ = [
        ("bytes", ctypes.POINTER(ctypes.c_uint8)),
        ("length", ctypes.c_size_t),
        ("requested_family", ctypes.POINTER(ctypes.c_uint8)),
        ("family_length", ctypes.c_size_t),
        ("source_id", ctypes.POINTER(ctypes.c_uint8)),
        ("source_id_length", ctypes.c_size_t),
        ("fallback_order", ctypes.c_size_t),
    ]


class _RenderOptions(ctypes.Structure):
    _fields_ = [
        ("abi_version", ctypes.c_uint32),
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("background_rgba", ctypes.c_uint32),
        ("intrinsic_width", ctypes.c_double),
        ("intrinsic_height", ctypes.c_double),
        ("fit", ctypes.c_double),
        ("translate_x", ctypes.c_double),
        ("translate_y", ctypes.c_double),
    ]


class _PngOutput(ctypes.Structure):
    _fields_ = [
        ("bytes", ctypes.POINTER(ctypes.c_uint8)),
        ("length", ctypes.c_size_t),
    ]


_POINTER_MAX = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1

_RENDER_STATUS_ERRORS = {
    1: PngInputError,
    2: PngLimitError,
    3: PngFontMetadataError,
    4: PngDuplicateFontError,
    5: PngMissingFamilyError,
    6: PngMissingGlyphError,
    7: PngForbiddenReferenceError,
    8: PngNativeError,
    9: PngNativeError,
}
_RGBA_STATUS_ERRORS = {
    1: PngInputError,
    2: PngLimitError,
    3: PngLimitError,
    4: PngInputError,
    5: PngInputError,
}
_RGBA_STATUS_NAMES = {
    1: "invalid argument",
    2: "arithmetic overflow",
    3: "limit exceeded",
    4: "buffer too small",
    5: "overlapping buffers",
}
_PNG_STATUS_ERRORS = {
    1: PngInputError,
    2: PngLimitError,
    3: PngLimitError,
    4: PngInputError,
    5: PngEncodingError,
    6: PngEncodingError,
    7: PngNativeError,
}
_PNG_STATUS_NAMES = {
    1: "invalid argument",
    2: "arithmetic overflow",
    3: "limit exceeded",
    4: "buffer too small",
    5: "allocation failed",
    6: "encoding failed",
    7: "dependency version mismatch",
}

_REFERENCE_CLASSES = ("relative", "absolute", "file", "network", "scheme",
                      "css_import", "doctype")
_REFERENCE_LOCATIONS = ("image@href", "use@href", "feImage@href", "svg@href",
                        "style@url", "style@import", "attribute@url",
                        "document@doctype")


@dataclass(frozen=True)
class _Layout:
    width: int
    height: int
    intrinsic_width: Fraction
    intrinsic_height: Fraction
    scale: Fraction
    translate_x: Fraction
    translate_y: Fraction
    background: tuple

    @property
    def stride(self):
        return self.width * 4

    @property
    def buffer_bytes(self):
        return self.stride * self.height


def _parse_number(text):
    """Parse a decimal or scientific SVG number into an exact Fraction."""
    match = _NUMBER_PARTS_RE.fullmatch(text)
    if match is None:
        raise ValueError(f"not an SVG number: {text!r}")
    if match.group("leading") is not None:
        integer, fraction = "", match.group("leading")
    else:
        integer = match.group("int")
        fraction = match.group("frac") or ""
    number = Fraction(int(integer + fraction), 10 ** len(fraction))
    if match.group("sign") == "-":
        number = -number
    exponent = int(match.group("exp") or 0)
    if exponent > 0:
        number *= 10 ** exponent
    elif exponent < 0:
        number /= 10 ** (-exponent)
    return number


def _pixel_dimension(profile, key):
    if key not in profile:
        return None
    value = profile[key]
    if type(value) is not int or value <= 0:
        raise PngProfileError(f"{key} must be a positive integer")
    if value > _MAX_DIMENSION:
        raise PngLimitError(f"{key} exceeds {_MAX_DIMENSION}")
    return value


def _decimal_scale(value):
    if not isinstance(value, str) or _DECIMAL_RE.fullmatch(value) is None:
        raise PngProfileError("scale must be a positive finite base-10 decimal string")
    number = _parse_number(value)
    if number <= 0:
        raise PngProfileError("scale must be positive")
    return number


def _parse_background(value):
    if value == "transparent":
        return (0, 0, 0, 0)
    if not isinstance(value, str) or _BACKGROUND_RE.fullmatch(value) is None:
        raise PngProfileError("background must be transparent, #RRGGBB, or #RRGGBBAA")
    digits = value[1:]
    channels = [int(digits[index:index + 2], 16)
                for index in range(0, len(digits), 2)]
    alpha = channels[3] if len(channels) > 3 else 255
    return tuple([(channel * alpha + 127) // 255 for channel in channels[:3]] + [alpha])


def _root_number(value):
    parts = re.split(r"[eE]", value)
    exponent = int(parts[1]) if len(parts) > 1 else 0
    if len(value.encode("utf-8")) > _MAX_ROOT_NUMBER_BYTES or abs(exponent) > _MAX_ROOT_EXPONENT:
        raise PngLimitError("root numeric representation exceeds limits")
    try:
        finite = math.isfinite(float(value))
    except (OverflowError, ValueError):
        finite = False
    if not finite:
        raise PngProfileError("root numbers must be finite")
    return _parse_number(value)


def _root_length(value, percentage_base):
    if value is None:
        return None
    match = _LENGTH_RE.fullmatch(str(value).strip())
    if match is None:
        raise PngProfileError(f"unsupported root length: {value!r}")
    number = _root_number(match.group(1))
    if number <= 0:
        raise PngProfileError("root dimensions must be positive")
    unit = match.group(2)
    if unit == "%":
        return number * Fraction(percentage_base, 100)
    return number * _UNITS.get(unit, Fraction(1))


def _parse_view_box(value):
    if value is None:
        return None
    text = str(value).strip()
    if _VIEW_BOX_RE.fullmatch(text) is None:
        raise PngProfileError("viewBox must contain four finite numbers")
    values = [_root_number(part)
              for part in re.split(r"[ \t\r\n\f\v,]+", text)]
    if values[2] > 0 and values[3] > 0:
        return values
    return None


def _round_dimension(value):
    return max(math.floor(value + Fraction(1, 2)), 1)


def _check_bounds(width, height):
    if max(width, height) > _MAX_DIMENSION:
        raise PngLimitError(f"output dimension exceeds {_MAX_DIMENSION}")
    if width * height > _MAX_PIXELS:
        raise PngLimitError(f"output pixel count exceeds {_MAX_PIXELS}")
    if width * 4 > _MAX_STRIDE:
        raise PngLimitError(f"output row stride exceeds {_MAX_STRIDE}")
    if width * height * 4 > _MAX_BUFFER_BYTES:
        raise PngLimitError(f"output buffer exceeds {_MAX_BUFFER_BYTES} bytes")


class _RenderProfile:
    """Resolve parser-provided root attributes into a bounded raster canvas."""

    __slots__ = ("_width", "_height", "_scale", "_background")

    def __init__(self, profile=None):
        if profile is None:
            profile = {}
        if not isinstance(profile, Mapping) or any(
                key not in _PROFILE_KEYS for key in profile):
            raise PngProfileError(
                "profile must be a mapping with width, height, scale, background keys")
        if "scale" in profile and ("width" in profile or "height" in profile):
            raise PngProfileError("scale cannot be combined with width or height")
        self._width = _pixel_dimension(profile, "width")
        self._height = _pixel_dimension(profile, "height")
        self._scale = _decimal_scale(profile["scale"]) if "scale" in profile else None
        self._background = _parse_background(profile.get("background", "transparent"))

    def resolve(self, root_attributes):
        if not isinstance(root_attributes, Mapping) or any(
                not isinstance(key, str) for key in root_attributes):
            raise PngProfileError("root attributes must be a mapping with string keys")
        source_width, source_height = self._intrinsic_size(root_attributes)
        width, height = self._output_size(source_width, source_height)
        _check_bounds(width, height)
        scale = min(Fraction(width, 1) / source_width,
                    Fraction(height, 1) / source_height)
        translate_x = (Fraction(width, 1) - (source_width * scale)) / 2
        translate_y = (Fraction(height, 1) - (source_height * scale)) / 2
        return _Layout(width=width, height=height,
                       intrinsic_width=source_width, intrinsic_height=source_height,
                       scale=scale, translate_x=translate_x, translate_y=translate_y,
                       background=self._background)

    def _intrinsic_size(self, attributes):
        width = _root_length(attributes.get("width"), 300)
        height = _root_length(attributes.get("height"), 150)
        view_box = _parse_view_box(attributes.get("viewBox"))
        if width is not None and height is not None:
            return width, height
        if width is not None:
            if view_box is not None:
                return width, width * view_box[3] / view_box[2]
            return width, Fraction(150)
        if height is not None:
            if view_box is not None:
                return height * view_box[2] / view_box[3], height
            return Fraction(300), height
        if view_box is not None:
            return view_box[2], view_box[3]
        return Fraction(300), Fraction(150)

    def _output_size(self, width, height):
        if self._width is not None and self._height is not None:
            return self._width, self._height
        if self._width is not None:
            return self._width, _round_dimension(
                Fraction(self._width, 1) * height / width)
        if self._height is not None:
            return _round_dimension(
                Fraction(self._height, 1) * width / height), self._height
        factor = self._scale if self._scale is not None else Fraction(1)
        return _round_dimension(width * factor), _round_dimension(height * factor)


def _validate_input(svg):
    if isinstance(svg, str):
        try:
            data = svg.encode("utf-8")
        except UnicodeEncodeError as error:
            raise PngInputError("SVG must contain UTF-8 XML bytes") from error
    elif isinstance(svg, (bytes, bytearray, memoryview)):
        data = bytes(svg)
    else:
        raise PngInputError("SVG input must be bytes or str")
    if len(data) > _SVG_BYTES:
        raise PngLimitError(f"SVG exceeds {_SVG_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise PngInputError("SVG must contain UTF-8 XML bytes") from error
    if "\x00" in text:
        raise PngInputError("SVG must contain UTF-8 XML bytes")
    _scan_declarations(data)
    return data


def _scan_declarations(data):
    cursor = 0
    while True:
        opening = data.find(b"<", cursor)
        if opening == -1:
            return
        cursor = _token_end(data, opening)


def _token_end(data, opening):
    if data[opening:opening + 4] == b"<!--":
        return _closing(data, b"-->", opening + 4)
    if data[opening:opening + 9] == b"<![CDATA[":
        return _closing(data, b"]]>", opening + 9)
    if data[opening:opening + 2] == b"<?":
        return _closing(data, b"?>", opening + 2)
    if _DOCTYPE_RE.match(data, opening):
        raise PngForbiddenReferenceError(
            "XML DOCTYPE declarations are forbidden",
            reference_class="doctype", location="document@doctype")
    return opening + 1


def _closing(data, delimiter, start):
    index = data.find(delimiter, start)
    if index == -1:
        raise PngInputError("Unterminated XML comment, CDATA or instruction")
    return index + len(delimiter)


def _pointer_address(pointer):
    if not pointer:
        return 0
    address = ctypes.cast(pointer, ctypes.c_void_p).value
    return address or 0


def _copy_render_bytes(pointer, length, limit):
    if length > limit:
        raise PngLimitError("Renderer output exceeds limits")
    address = _pointer_address(pointer)
    if length <= 0 or address <= 0 or address > _POINTER_MAX - length:
        raise PngNativeError("Renderer returned an invalid output pointer")
    return ctypes.string_at(address, length)


def _copy_diagnostics(output):
    data = _copy_render_bytes(output.diagnostics, output.diagnostics_length,
                              _DIAGNOSTIC_LIMIT)
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError) as error:
        raise PngNativeError("Renderer returned malformed diagnostics") from error


def _error_family(value):
    if not isinstance(value, str):
        return None
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        return None
    if not 1 <= size <= 1024 or re.search(r"[\x00-\x1f\x7f-\x9f]", value):
        return None
    return value


def _error_scalars(value):
    if not isinstance(value, list) or len(value) > 256:
        return None
    for scalar in value:
        if (type(scalar) is not int or not 0 <= scalar <= 0x10FFFF
                or 0xD800 <= scalar <= 0xDFFF):
            return None
    return tuple(sorted(set(value)))


def _reference_error_details(detail):
    reference_class = detail.get("reference_class")
    location = detail.get("location")
    return {
        "reference_class": (reference_class
                            if isinstance(reference_class, str)
                            and reference_class in _REFERENCE_CLASSES else None),
        "location": (location if isinstance(location, str)
                     and location in _REFERENCE_LOCATIONS else None),
    }


def _render_error_details(status, output):
    if status not in (5, 6, 7):
        return {}
    try:
        diagnostics = _copy_diagnostics(output)
    except PngError:
        return {}
    detail = diagnostics.get("error") if isinstance(diagnostics, dict) else None
    if not isinstance(detail, dict):
        return {}
    if status == 7:
        return _reference_error_details(detail)
    fields = {"requested_family": _error_family(detail.get("requested_family"))}
    if status == 6:
        fields["scalars"] = _error_scalars(detail.get("scalars"))
    return fields


def _check_render_status(status, output):
    if status == 0:
        return
    error_type = _RENDER_STATUS_ERRORS.get(status, PngNativeError)
    details = _render_error_details(status, output)
    message = f"SVGPNG rendering failed (status {status})"
    if error_type is PngForbiddenReferenceError:
        raise error_type(message, **details)
    if error_type is PngMissingFamilyError or error_type is PngMissingGlyphError:
        raise error_type(message, **details)
    raise error_type(message)


def _check_rgba_status(status):
    if status == 0:
        return
    message = _RGBA_STATUS_NAMES.get(status, f"unknown status {status}")
    raise _RGBA_STATUS_ERRORS.get(status, PngNativeError)(
        f"SVGPNG RGBA conversion: {message}")


def _check_png_status(status):
    if status == 0:
        return
    message = _PNG_STATUS_NAMES.get(status, f"unknown status {status}")
    raise _PNG_STATUS_ERRORS.get(status, PngNativeError)(
        f"SVGPNG PNG encoding: {message}")


class _Library:
    """The bound svgpng C ABI functions of one loaded shared library."""

    def __init__(self, cdll):
        self._cdll = cdll
        pointer = ctypes.POINTER(ctypes.c_uint8)
        size = ctypes.c_size_t
        self.root_attributes = self._bind(
            "svgpng_v1_root_attributes",
            [pointer, size, ctypes.POINTER(_RenderOutput)], ctypes.c_int)
        self.render = self._bind(
            "svgpng_v1_render",
            [pointer, size, ctypes.POINTER(_FontInput), size,
             ctypes.POINTER(_RenderOptions), ctypes.POINTER(_RenderOutput)],
            ctypes.c_int)
        self.render_free = self._bind(
            "svgpng_v1_render_free", [ctypes.POINTER(_RenderOutput)], None)
        self.rgba_to_straight = self._bind(
            "svgpng_v1_rgba_to_straight",
            [pointer, size, size, pointer, size, size, size, size], ctypes.c_int)
        self.png_encode = self._bind(
            "svgpng_v1_png_encode",
            [pointer, size, size, size, size, ctypes.POINTER(_PngOutput)],
            ctypes.c_int)
        self.png_free = self._bind(
            "svgpng_v1_png_free", [ctypes.POINTER(_PngOutput)], None)

    def _bind(self, name, argtypes, restype):
        function = getattr(self._cdll, name)
        function.argtypes = argtypes
        function.restype = restype
        return function


_LIBRARIES = {}


def _library_path(library):
    if library is None:
        selected = os.environ.get(SVGPNG_LIBRARY_ENV)
        if not selected:
            raise MissingDependencyError(
                "PNG conversion needs the svgpng native library (claricle): "
                "pass library=... or set LOGIFOS_SVGPNG_LIBRARY")
        path = selected
    else:
        path = os.fsdecode(os.fspath(library))
        if not path:
            raise MissingDependencyError(
                "PNG conversion needs the svgpng native library (claricle): "
                "pass library=... or set LOGIFOS_SVGPNG_LIBRARY")
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise MissingDependencyError(
            f"SVGPNG native library not found: {path}; "
            "install svgpng or set LOGIFOS_SVGPNG_LIBRARY")
    return path


def _load_library(path):
    library = _LIBRARIES.get(path)
    if library is None:
        try:
            library = _Library(ctypes.CDLL(path))
        except (OSError, AttributeError, ValueError) as error:
            raise NativeLibraryError(
                f"cannot use SVGPNG native library: {error}") from error
        _LIBRARIES[path] = library
    return library


def _input_buffer(data):
    if data:
        return (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
    return (ctypes.c_uint8 * 1)()


def _root_attributes(lib, source):
    output = _RenderOutput()
    try:
        status = lib.root_attributes(_input_buffer(source), len(source),
                                     ctypes.byref(output))
        _check_render_status(status, output)
        attributes = _copy_diagnostics(output)
        if not isinstance(attributes, dict) or any(
                not isinstance(key, str) or not isinstance(value, str)
                for key, value in attributes.items()):
            raise PngNativeError("Renderer returned invalid root attributes")
        return attributes
    finally:
        lib.render_free(ctypes.byref(output))


def _render_pixels(lib, source, layout):
    output = _RenderOutput()
    try:
        options = _RenderOptions()
        options.abi_version = 1
        options.width = layout.width
        options.height = layout.height
        background = layout.background
        options.background_rgba = (
            (background[0] << 24) | (background[1] << 16)
            | (background[2] << 8) | background[3])
        options.intrinsic_width = float(layout.intrinsic_width)
        options.intrinsic_height = float(layout.intrinsic_height)
        options.fit = float(layout.scale)
        options.translate_x = float(layout.translate_x)
        options.translate_y = float(layout.translate_y)
        status = lib.render(_input_buffer(source), len(source), None, 0,
                            ctypes.byref(options), ctypes.byref(output))
        _check_render_status(status, output)
        if output.pixels_length != layout.buffer_bytes:
            raise PngNativeError("Renderer returned an invalid pixel buffer length")
        pixels = _copy_render_bytes(output.pixels, output.pixels_length,
                                    _MAX_BUFFER_BYTES)
        diagnostics = _copy_diagnostics(output)
        if not isinstance(diagnostics, dict):
            raise PngNativeError("Renderer returned invalid diagnostics")
        return pixels
    finally:
        lib.render_free(ctypes.byref(output))


def _rgba_to_straight(lib, pixels, width, height):
    length = len(pixels)
    source = ((ctypes.c_uint8 * length).from_buffer_copy(pixels)
              if length else (ctypes.c_uint8 * 1)())
    destination = ((ctypes.c_uint8 * length)()
                   if length else (ctypes.c_uint8 * 1)())
    stride = width * 4
    status = lib.rgba_to_straight(source, length, stride,
                                  destination, length, stride, width, height)
    _check_rgba_status(status)
    return bytes(destination[:length])


def _png_encode(lib, straight, width, height):
    output = _PngOutput()
    try:
        source = ((ctypes.c_uint8 * len(straight)).from_buffer_copy(straight)
                  if straight else (ctypes.c_uint8 * 1)())
        status = lib.png_encode(source, len(straight), width * 4,
                                width, height, ctypes.byref(output))
        _check_png_status(status)
        length = output.length
        if length <= 0:
            raise PngNativeError("PNG encoder returned an empty output")
        if length > _MAX_BUFFER_BYTES:
            raise PngLimitError("PNG encoder output exceeds limits")
        address = _pointer_address(output.bytes)
        if address <= 0 or address > _POINTER_MAX - length:
            raise PngNativeError("PNG encoder returned an invalid output pointer")
        return ctypes.string_at(address, length)
    finally:
        lib.png_free(ctypes.byref(output))


def render(svg, profile=None, library=None) -> PngResult:
    """Convert one SVG document (str or bytes) to a :class:`PngResult`.

    ``profile`` is svgpng's profile mapping: ``width`` and ``height`` in
    pixels, a decimal-string ``scale`` such as ``"4"`` (the layout is
    18 px/em, so ``"4"`` renders at the 72 px/em reference receipts rasterize
    at), or a ``background`` colour (``"transparent"``, ``#RRGGBB`` or
    ``#RRGGBBAA``). ``scale`` cannot be combined with ``width`` or ``height``.
    ``library`` selects the svgpng native shared library; without it,
    ``LOGIFOS_SVGPNG_LIBRARY`` is read. Raises :class:`MissingDependencyError`
    when no library is configured or found.
    """
    source = _validate_input(svg)
    settings = _RenderProfile(profile)
    lib = _load_library(_library_path(library))
    attributes = _root_attributes(lib, source)
    layout = settings.resolve(attributes)
    pixels = _render_pixels(lib, source, layout)
    straight = _rgba_to_straight(lib, pixels, layout.width, layout.height)
    png = _png_encode(lib, straight, layout.width, layout.height)
    return PngResult(png=png, width=layout.width, height=layout.height)

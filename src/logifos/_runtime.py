"""C ABI ownership, JSON envelopes and per-library runtime state."""

import base64
import ctypes
from ctypes.util import find_library
import hashlib
import json
import os

from .config import resolve_config
from .results import (BatchOutcome, BatchResult, Capabilities, ContractIdentity,
                      ErrorDetails, ParsedFormula, SvgResult)


_ABI_VERSION = 1
_SCHEMA_VERSION = 1
_REQUIRED_FEATURES = 1 | 2  # Buffer-v1 and JSON-v1.
_RENDER_MANY_CHUNK = 64  # page-sized batches that stay inside the response ceiling

# The compiled tier: the wheel's PyO3 extension over the engine transport.
# The ctypes tier below serves an external cdylib when the extension is
# absent, the way logifos-ruby falls back from its MRI extension.
try:
    from . import _logifos_native as _extension
except ImportError:  # pragma: no cover - the pure-Python fallback
    _extension = None


class LogifosError(Exception):
    """Base for native loading, transport and engine failures."""


class NativeLibraryError(LogifosError):
    """The selected library cannot be loaded or is incompatible."""


class MissingDependencyError(LogifosError):
    """An optional dependency a feature needs is not installed or configured."""


class ProtocolError(LogifosError):
    """The native response violates the supported envelope contract."""


class TransportError(LogifosError):
    """A transport failure with no JSON response."""

    def __init__(self, status):
        self.status = status
        self.code = {1: "INVALID_REQUEST", 2: "ALLOCATION_FAILED",
                     3: "INTERNAL_ERROR"}.get(status, "UNKNOWN_TRANSPORT_STATUS")
        super().__init__(f"{self.code} (transport status {status})")


class EngineError(LogifosError):
    """A typed native refusal; diagnostics retain code, message, path and stage."""

    def __init__(self, code, message, path, stage):
        self.code, self.message = code, message
        self.path, self.stage = path, stage
        super().__init__(f"{code} at {path or '/'} ({stage}): {message}")


class OperationNotImplementedError(EngineError, NotImplementedError):
    """The requested native operation is not implemented."""


class UnsupportedOutputError(EngineError):
    """The core does not provide the requested output."""


class InvalidRequestError(EngineError, ValueError):
    """The native decoder or request validator rejected the input."""


class ResourceLimitError(EngineError):
    """A per-call resource ceiling was exceeded."""


class FontError(EngineError):
    """Caller-supplied font resources could not be used."""


class ContractError(EngineError):
    """An external contract is unavailable or mismatched."""


_ERROR_TYPES = {
    "NOT_IMPLEMENTED": OperationNotImplementedError,
    "UNSUPPORTED_OUTPUT": UnsupportedOutputError,
    "RESOURCE_LIMIT": ResourceLimitError,
    **dict.fromkeys(("INVALID_UTF8", "INVALID_JSON", "INVALID_REQUEST",
                     "UNSUPPORTED_ABI", "UNSUPPORTED_SCHEMA", "UNKNOWN_OPTION",
                     "INVALID_SOURCE", "TRANSFORM_FAILED", "WIRE_FAILED",
                     "INVALID_FORMULA", "UNSUPPORTED_ALT_TEXT"),
                    InvalidRequestError),
    **dict.fromkeys(("INVALID_FONT", "FONT_HASH_MISMATCH", "MISSING_FONT",
                     "MISSING_GLYPH", "MISSING_METRICS"),
                    FontError),
    **dict.fromkeys(("UNPINNED_CONTRACT", "CONTRACT_MISMATCH",
                     "UNSUPPORTED_CONTRACT"),
                    ContractError),
}


class _Buffer(ctypes.Structure):
    _fields_ = [("ptr", ctypes.POINTER(ctypes.c_uint8)), ("len", ctypes.c_size_t)]


def _bytes(value):
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError("expected bytes, bytearray or memoryview")
    return bytes(value)


def font_resource(resource_id, data, face_index=0):
    """Encode caller bytes without loading, discovering or validating fonts."""
    data = _bytes(data)
    return {"id": resource_id, "sha256": hashlib.sha256(data).hexdigest(),
            "bytes_base64": base64.b64encode(data).decode("ascii"),
            "face_index": face_index}


def _reject_constant(value):
    raise ValueError("nonfinite JSON number")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _result(data):
    try:
        reply = json.loads(data.decode("utf-8"), parse_constant=_reject_constant,
                           object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as error:
        raise ProtocolError("native response is not valid UTF-8 JSON") from error
    if not isinstance(reply, dict) or any(
        type(reply.get(key)) is not int or reply[key] != 1
        for key in ("abi_version", "schema_version")
    ):
        raise ProtocolError("unsupported native response versions")
    if reply.get("ok") is True:
        if (set(reply) != {"abi_version", "schema_version", "ok", "result"}
                or not isinstance(reply["result"], dict)):
            raise ProtocolError("invalid native success envelope")
        return reply["result"]
    if reply.get("ok") is not False or set(reply) != {"abi_version", "schema_version", "ok", "error"}:
        raise ProtocolError("invalid native response envelope")
    failure = reply["error"]
    if not isinstance(failure, dict) or set(failure) != {"code", "message", "path", "stage"} or any(
        not isinstance(value, str) for value in failure.values()
    ):
        raise ProtocolError("invalid native refusal details")
    raise _ERROR_TYPES.get(failure["code"], EngineError)(**failure)


class NativeContext:
    """Own one engine transport: the compiled extension, or an external library.

    The wheel's PyO3 extension serves when it loaded and no path was selected.
    An explicit path, including LOGIFOS_LIBRARY_PATH, is authoritative for the
    ctypes tier; without either, the system loader is queried for logifos_ffi.
    """

    def __init__(self, library_path=None):
        if library_path is None:
            library_path = os.environ.get("LOGIFOS_LIBRARY_PATH")
        self._extension = None
        if library_path is None and _extension is not None:
            self.tier = "extension"
            self.library_path = getattr(_extension, "__file__", None)
            self.abi_version = int(_extension.abi_version())
            self.schema_version = int(_extension.schema_version())
            self.features = int(_extension.features())
            self.engine_version = _extension.engine_version()
            self._check_versions()
            self._extension = _extension
            return
        self.tier = "cdylib"
        explicit = library_path is not None
        if library_path is None:
            library_path = find_library("logifos_ffi")
        if not library_path:
            raise NativeLibraryError("select a native library with library_path or LOGIFOS_LIBRARY_PATH")
        self.library_path = os.fsdecode(os.fspath(library_path))
        if explicit:
            self.library_path = os.path.abspath(self.library_path)
        try:
            self._library = ctypes.CDLL(self.library_path)
            for name, result in (("logifos_abi_version", ctypes.c_uint32),
                                 ("logifos_schema_version", ctypes.c_uint32),
                                 ("logifos_features", ctypes.c_uint64),
                                 ("logifos_engine_version", ctypes.c_char_p)):
                function = getattr(self._library, name)
                function.argtypes, function.restype = [], result
            self.abi_version = self._library.logifos_abi_version()
            self.schema_version = self._library.logifos_schema_version()
            self.features = self._library.logifos_features()
            version = self._library.logifos_engine_version()
            self.engine_version = version.decode("utf-8")
            self._check_versions()
            self._request = self._library.logifos_request_v1
            self._request.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_size_t,
                                      ctypes.POINTER(_Buffer)]
            self._request.restype = ctypes.c_uint32
            self._free = self._library.logifos_buffer_free_v1
            self._free.argtypes, self._free.restype = [_Buffer], None
        except (OSError, AttributeError, ValueError) as error:
            raise NativeLibraryError(f"cannot use native library: {error}") from error

    def _check_versions(self):
        if self.abi_version != _ABI_VERSION or self.schema_version != _SCHEMA_VERSION:
            raise NativeLibraryError("native ABI and schema versions must both be 1")
        if self.features & _REQUIRED_FEATURES != _REQUIRED_FEATURES:
            raise NativeLibraryError("native library requires buffer-v1 and JSON-v1 features")
        if not self.engine_version:
            raise NativeLibraryError("native engine version is missing")

    def request_bytes(self, payload) -> bytes:
        """Copy a raw JSON envelope, raising for transport or buffer failures.

        The owned response is released before returning, including when copying
        fails. The input copy stays alive and unchanged until the call returns.
        """
        payload = _bytes(payload)
        if self._extension is not None:
            # The extension copies the reply into Python-owned bytes and frees
            # the transport allocation before returning; None is a refusal of
            # the arguments themselves, before any JSON response exists.
            reply = self._extension.request_v1(payload)
            if reply is None:
                raise TransportError(1)
            if not reply:
                raise ProtocolError("native transport returned an empty response")
            return bytes(reply)
        source = (ctypes.c_uint8 * len(payload)).from_buffer_copy(payload)
        response = _Buffer()
        status = self._request(source, len(payload), ctypes.byref(response))
        if status != 0:
            raise TransportError(status)
        try:
            if not response.ptr or response.len == 0:
                raise ProtocolError("native transport returned an empty response")
            return ctypes.string_at(response.ptr, response.len)
        finally:
            self._free(response)
            response.ptr, response.len = None, 0

    def request(self, payload):
        """Send a JSON object or exact bytes and return its result or raise."""
        if isinstance(payload, dict):
            payload = json.dumps(payload, ensure_ascii=False, allow_nan=False,
                                 separators=(",", ":")).encode("utf-8")
        return _result(self.request_bytes(payload))

    def negotiate(self, *, options=None) -> Capabilities:
        """Query capabilities with options scoped to this call."""
        request = {"abi_version": 1, "schema_version": 1, "op": "negotiate"}
        if options is not None:
            request["options"] = options
        return Capabilities.from_result(self.request(request))

    def parse(self, source, *, options=None) -> ParsedFormula:
        """Parse a MathML document into the Formula wire model and its contract."""
        request = {"abi_version": 1, "schema_version": 1, "op": "parse",
                   "format": "mathml", "source": source}
        if options is not None:
            request["options"] = options
        return ParsedFormula.from_result(self.request(request))

    def parse_latex(self, source, *, options=None) -> ParsedFormula:
        """Parse a LaTeX source document into the Formula wire model and its contract."""
        request = {"abi_version": 1, "schema_version": 1, "op": "parse",
                   "format": "latex", "source": source}
        if options is not None:
            request["options"] = options
        return ParsedFormula.from_result(self.request(request))

    def render(self, formula, fmt="svg", *, formula_contract=None, options=None) -> SvgResult:
        """Forward the caller's model, identity and options without conversion.

        A missing identity is sent as null for the core to refuse. Rendering
        requires an implemented native operation and a qualified caller model.
        ``formula_contract`` accepts a ``ContractIdentity`` or its mapping.
        """
        if isinstance(formula_contract, ContractIdentity):
            formula_contract = formula_contract.to_dict()
        request = {"abi_version": 1, "schema_version": 1, "op": "render",
                   "formula": formula, "formula_contract": formula_contract,
                   "output": fmt}
        if options is not None:
            request["options"] = options
        return SvgResult.from_result(self.request(request))

    def render_mathml(self, source, *, fonts, fmt="svg", options=None, config=None) -> SvgResult:
        """Parse a MathML document and render it under the parsed contract.

        ``fonts`` is a list of ``logifos.font_resource`` mappings; the
        fallback order defaults to their ids. ``config`` is a render
        configuration (a mapping or the path to a configuration file). The
        resolved options travel to the parse too, so the mathjax profile
        reads the source in MathJax's display convention (rs#304).
        """
        resolved = resolve_config(options, config)
        parsed = self.parse(source, options=self._parse_options(options, config))
        return self.render(parsed.model, fmt, formula_contract=parsed.formula_contract,
                           options=self._render_options(resolved, None, fonts))

    def render_latex(self, source, *, fonts, fmt="svg", options=None, config=None) -> SvgResult:
        """Parse a LaTeX source document and render it under the parsed contract.

        ``fonts`` and ``config`` are those of :meth:`render_mathml`.
        """
        resolved = resolve_config(options, config)
        parsed = self.parse_latex(source, options=self._parse_options(options, config))
        return self.render(parsed.model, fmt, formula_contract=parsed.formula_contract,
                           options=self._render_options(resolved, None, fonts))

    def batch(self, items, *, options=None) -> BatchResult:
        """Run parse and render items under one shared options block.

        Each item answers with its typed result or its typed refusal, in
        request order; a refused item never stops the others.
        """
        request = {"abi_version": 1, "schema_version": 1, "op": "batch",
                   "items": list(items)}
        if options is not None:
            request["options"] = options
        return BatchResult.from_result(self.request(request))

    def render_many(self, sources, *, fonts, fmt="svg", options=None, config=None,
                    format="mathml"):
        """Parse and render many sources in page-sized batches, in source order.

        A batch parse (limits only: parse reads no fonts) then a batch render
        under the shared options and font set. Each outcome carries the
        rendered SVG or the typed refusal of its source; a refused source
        never stops the others. A chunk refused a resource limit is retried
        per source.
        """
        sources = list(sources)
        outcomes = []
        for start in range(0, len(sources), _RENDER_MANY_CHUNK):
            chunk = sources[start:start + _RENDER_MANY_CHUNK]
            try:
                parsed = self._render_chunk(chunk, fonts, fmt, options, config, format)
            except ResourceLimitError:
                parsed = []
                for source in chunk:
                    try:
                        parsed.extend(self._render_chunk(
                            [source], fonts, fmt, options, config, format))
                    except EngineError as error:
                        parsed.append(BatchOutcome(
                            ok=False, result=None,
                            error=ErrorDetails(code=error.code, message=error.message,
                                               path=error.path, stage=error.stage)))
            outcomes.extend(parsed)
        return outcomes

    def _render_chunk(self, sources, fonts, fmt, options, config, format):
        outcomes = [None] * len(sources)
        parse_options = self._parse_options(options, config)
        parsed = self.batch(
            [{"op": "parse", "format": format, "source": source} for source in sources],
            options=parse_options)
        render_indexes, render_items = [], []
        for index, outcome in enumerate(parsed.items):
            if not outcome.ok:
                outcomes[index] = outcome
                continue
            if not isinstance(outcome.result, ParsedFormula):
                raise ProtocolError("a parse item did not return a formula")
            render_indexes.append(index)
            render_items.append({
                "op": "render", "formula": outcome.result.model,
                "formula_contract": outcome.result.formula_contract.to_dict(),
                "output": fmt})
        if render_items:
            rendered = self.batch(render_items,
                                  options=self._render_options(options, config, fonts))
            for index, outcome in zip(render_indexes, rendered.items):
                outcomes[index] = outcome
        return outcomes

    @staticmethod
    def _parse_options(options, config):
        """The parse half's options: the limits and the design block.

        Parse reads no fonts, so the fonts and the rest of the render
        options (``fallback_order``) stay on the render half; the design
        block travels so the mathjax profile reads each source in MathJax's
        display convention (rs#304).
        """
        parse_options = {}
        if isinstance(options, dict) and "limits" in options:
            parse_options["limits"] = options["limits"]
        resolved = resolve_config(options, config)
        if isinstance(resolved, dict) and "design" in resolved:
            parse_options["design"] = resolved["design"]
        return parse_options or None

    @staticmethod
    def _render_options(options, config, fonts):
        render_options = dict(resolve_config(options, config) or {})
        render_options["fonts"] = fonts
        render_options.setdefault("fallback_order", [font["id"] for font in fonts])
        return render_options

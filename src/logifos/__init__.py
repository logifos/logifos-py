"""Length-delimited native transport for the Logifos engine."""

from ._runtime import (
    ContractError,
    EngineError,
    FontError,
    InvalidRequestError,
    LogifosError,
    MissingDependencyError,
    NativeContext,
    NativeLibraryError,
    OperationNotImplementedError,
    ProtocolError,
    ResourceLimitError,
    TransportError,
    UnsupportedOutputError,
    font_resource,
)
from .config import ConfigError, load_config, resolve_config, validate_config
from .results import (BatchOutcome, BatchResult, Capabilities, ContractIdentity,
                      ErrorDetails, Limits, ParsedFormula, Receipt, ReceiptFont, SvgResult)
from . import png
from .png import (PngDuplicateFontError, PngEncodingError, PngError, PngFontError,
                  PngFontMetadataError, PngForbiddenReferenceError, PngInputError,
                  PngLimitError, PngMissingFamilyError, PngMissingGlyphError,
                  PngNativeError, PngProfileError, PngResult)


def _context(context, library_path):
    if context is not None:
        if library_path is not None:
            raise ValueError("choose context or library_path")
        if not isinstance(context, NativeContext):
            raise TypeError("context must be a NativeContext")
        return context
    return NativeContext(library_path)


def render_png(svg, profile=None, library=None) -> PngResult:
    """Convert an SVG document to PNG through the svgpng native renderer.

    Equivalent to :func:`logifos.png.render`: ``profile`` carries width,
    height, scale and background; ``library`` selects the svgpng native
    shared library, defaulting to ``LOGIFOS_SVGPNG_LIBRARY``.
    """
    return png.render(svg, profile=profile, library=library)


def negotiate(*, context=None, library_path=None, options=None) -> Capabilities:
    """Return capabilities from the selected native library."""
    return _context(context, library_path).negotiate(options=options)


def parse(source, *, options=None, context=None, library_path=None) -> ParsedFormula:
    """Parse a MathML document into the typed Formula model and contract."""
    return _context(context, library_path).parse(source, options=options)


def parse_latex(source, *, options=None, context=None, library_path=None) -> ParsedFormula:
    """Parse a LaTeX source document into the typed Formula model and contract."""
    return _context(context, library_path).parse_latex(source, options=options)


def render(formula, fmt="svg", *, formula_contract=None, options=None,
           config=None, context=None, library_path=None) -> SvgResult:
    """Send a render request; native refusals raise EngineError subclasses.

    Returns the typed SVG result. config carries a render configuration (a
    mapping, or the path to a configuration file) into the request's design
    block.
    """
    return _context(context, library_path).render(
        formula, fmt, formula_contract=formula_contract,
        options=resolve_config(options, config)
    )


def render_mathml(source, *, fonts, fmt="svg", options=None, config=None,
                  context=None, library_path=None) -> SvgResult:
    """Parse MathML and render it under the parsed contract identity.

    fonts is a list of logifos.font_resource mappings; the fallback order
    defaults to their ids.
    """
    return _context(context, library_path).render_mathml(
        source, fonts=fonts, fmt=fmt, options=options, config=config
    )


def render_latex(source, *, fonts, fmt="svg", options=None, config=None,
                 context=None, library_path=None) -> SvgResult:
    """Parse LaTeX and render it under the parsed contract identity.

    fonts is a list of logifos.font_resource mappings; the fallback order
    defaults to their ids.
    """
    return _context(context, library_path).render_latex(
        source, fonts=fonts, fmt=fmt, options=options, config=config
    )


def batch(items, *, options=None, context=None, library_path=None) -> BatchResult:
    """Run parse and render items under one shared options block.

    Each item answers with its typed result or its typed refusal, in request
    order.
    """
    return _context(context, library_path).batch(items, options=options)


def render_many(sources, *, fonts, fmt="svg", options=None, config=None,
                format="mathml", context=None, library_path=None):
    """Parse and render many sources in page-sized batches, in source order.

    Returns one BatchOutcome per source: the rendered SVG or the typed
    refusal of that source. fonts and config are those of render_mathml.
    """
    return _context(context, library_path).render_many(
        sources, fonts=fonts, fmt=fmt, options=options, config=config, format=format
    )

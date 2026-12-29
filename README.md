# logifos-py

`logifos` connects Python to the Logifos engine. The wheel carries a compiled
PyO3 extension over the engine's transport — the Python counterpart of
logifos-ruby's magnus extension — so a plain install negotiates, parses and
renders without any external library. A ctypes tier over the C ABI remains for
an explicitly selected `logifos_ffi` cdylib.

## Tiers

1. **The extension (default).** `logifos._logifos_native` is built with maturin
   from `native/`, delegating to `logifos-ffi`'s `python` feature at a pinned
   engine revision. It carries the transport queries and the v1 request;
   request semantics stay in the engine's facade.
2. **The cdylib (explicit).** `NativeContext(library_path=...)`, or
   `LOGIFOS_LIBRARY_PATH`, selects an external `logifos_ffi` shared library
   through ctypes; without either, the system loader is searched.

```python
import logifos

engine = logifos.NativeContext()          # the extension tier
assert engine.tier == "extension"
capabilities = logifos.negotiate(context=engine)
assert {"parse", "render"} <= set(capabilities.implemented_operations)
assert capabilities.limits.request_bytes == 8_388_608

result = logifos.render_mathml("<math><ms>x</ms></math>",
                               fonts=[logifos.font_resource("main", font_bytes)],
                               context=engine)
svg = result.svg
```

Construction checks ABI version 1, schema version 1, an engine version and the
buffer-v1/JSON-v1 feature bits before transport use, on either tier. Unknown
feature bits are ignored; the package version is independent of ABI and schema
versions. An explicit `library_path` selects that exact file, including
relative file names, and never falls back to the extension. Loading or
compatibility failure raises `NativeLibraryError` without searching elsewhere.

Each context retains its transport (the extension, or the library and its
matching allocator). Contexts can coexist, and constructing one does not change
another. Every response is copied into Python-owned bytes and released exactly
once before JSON decoding. No native response pointer escapes the call.

## Requests, results and resources

Each operation returns a typed result object whose attributes are read by name
— never a raw wire dictionary:

* `logifos.Capabilities` — `kind`, `abi_versions`, `schema_versions`,
  `implemented_operations`, `outputs`, `formula_contract` (a
  `logifos.ContractIdentity`: `origin`, `revision`, `schema_path`, `sha256`),
  `syntax_contract` and `limits` (a `logifos.Limits` with one attribute per
  limit: `request_bytes`, `json_depth`, `source_bytes`, `tree_nodes`,
  `tree_depth`, `font_count`, `font_bytes`, `total_font_bytes`,
  `response_bytes`, `glyphs`, `batch_items`).
* `logifos.ParsedFormula` — `model` (the Formula wire model) and
  `formula_contract`.
* `logifos.SvgResult` — `svg` (the document; `bytes(result)` encodes it as
  UTF-8) and `receipt`, a `logifos.Receipt` naming what produced the
  document: `svg_sha256` (the document's UTF-8 bytes), `engine_version`,
  `fonts` (the `logifos.ReceiptFont` faces the layout drew on, in
  `fallback_order`, each with `id`, `sha256` and `face_index`) and the
  `formula_contract` identity; `receipt.to_dict()` is the wire mapping, and
  `receipt.verify(svg)` returns `True` when the SHA-256 of the document's
  UTF-8 bytes equals `svg_sha256` (no engine call).
* `logifos.BatchResult` — `items`, a tuple of `logifos.BatchOutcome` in
  request order; each outcome carries `ok`, `result` (a `ParsedFormula` or
  `SvgResult`) and `error` (a `logifos.ErrorDetails`: `code`, `message`,
  `path`, `stage`).

`logifos.negotiate(...)` and `engine.negotiate(...)` return `Capabilities`.
`logifos.parse(source, ...)` and `engine.parse(source, options=None)` parse a
MathML document and return a `ParsedFormula`. `logifos.render(formula, ...)`
and `engine.render(formula, fmt="svg", formula_contract=identity, options=options)`
return an `SvgResult`; `formula_contract` accepts a `ContractIdentity` or its
mapping. `logifos.render_mathml(source, fonts=..., ...)` and
`engine.render_mathml(source, fonts=..., fmt="svg", options=None, config=None)`
parse the MathML document and render it under the contract the parse returned,
so the model and the contract always agree; the fallback order defaults to the
fonts' ids. `logifos.parse_latex(source, ...)` / `engine.parse_latex(source)`
parse LaTeX through plurimath's conversion boundary into the same Formula
model, and `logifos.render_latex(source, fonts=..., ...)` /
`engine.render_latex(...)` render the LaTeX source end to end under the
contract its parse returned. `logifos.batch(items, options=..., ...)` /
`engine.batch(items, options=None)` run parse and render items under one
shared options block and return a `BatchResult` whose `items` hold one
`BatchOutcome` per request item, in order; a refused item never stops the
others. `logifos.render_many(sources, fonts=..., ...)` /
`engine.render_many(sources, fonts=..., fmt="svg", options=None, config=None,
format="mathml")` parse and render many sources in chunks of 64, in source
order, each outcome the rendered SVG or that source's refusal; a chunk refused
a resource limit is retried per source. A result that does not match the wire
shape raises `ProtocolError`.

The render forwards the caller's model and immutable external contract
descriptor to the engine's layout and SVG emitter. The model and contract come
from a parse of the same engine, so caller and artifact always agree. PNG
requests raise `UnsupportedOutputError`; omitting the identity sends null and
receives the core's `InvalidRequestError`. Negotiation supplies no qualified
formula identity, so the runtime never invents one.

`engine.request(message)` is the raw wire entrance: it accepts a dictionary or
exact `bytes`, `bytearray` or `memoryview` and returns the decoded `result`
mapping. It raises an `EngineError` subclass with `code`, `message`, `path` and
`stage`. Dictionary requests use UTF-8 without Unicode normalization; byte
requests preserve their exact length, including embedded NULs, for native
decoding. `engine.request_bytes(data)` is the low-level transport: it returns
the complete JSON envelope as owned bytes, including refusal envelopes. It
raises for transport or buffer failures.

Options are per call and use the native envelope keys: `font_size_px`, `display`,
`color`, `limits`, `fonts` and `fallback_order`. The binding does not mutate them
or retain resources between calls. Create a wire font resource from caller bytes
with `logifos.font_resource(resource_id, data, face_index=0)`. It computes SHA-256
and padded base64; pass the returned mapping in `fonts=` (or `options["fonts"]`,
listing its ID in `options["fallback_order"]`). No fonts are bundled, discovered
or fetched; a render without fonts refuses `FontError` (`MISSING_FONT`).

Other native refusals map to `InvalidRequestError`, `ResourceLimitError`,
`FontError`, `ContractError` or the base `EngineError`. Transport failures raise
`TransportError` with numeric `status` and symbolic `code`; malformed native
responses raise `ProtocolError`. The package carries the `py.typed` marker and
its public functions are annotated for type checkers.

The module functions `logifos.negotiate`, `logifos.parse`, `logifos.parse_latex`,
`logifos.render`, `logifos.render_mathml`, `logifos.render_latex`,
`logifos.batch` and `logifos.render_many` accept either `context=engine` or
`library_path=...`.
Without either they construct a context using the selection rules above. There
is no mutable process-wide context.

### Render configuration

The design of a render — the spacing, the MATH-table constants the layout
reads, the canvas and the alternative text — travels in the request's
`design` block. Author it as a file and hand it to a render call as `config=`:

```yaml
# design.yaml (a JSON document is also a valid YAML document)
version: 1
math_constants:
  fraction_rule_thickness: 0.08   # any of the 51 MATH constants, in em
  axis_height: 0.28
spacing:
  scale: 1.2                      # multiplies the operator dictionary's spacing
structures:
  fraction:
    bar: false                    # the per-structure behavior defaults
canvas:
  padding_px: 4
  background: "#ffffff"
alt_text: mathml                  # the SVG <desc> carries the MathML spelling
```

```python
result = logifos.render(model, formula_contract=contract,
                        options=options, config="design.json")
svg = result.svg
```

`config=` accepts a mapping or the path to a configuration file (read with the
standard library's JSON parser). A field the configuration does not name keeps
the font's own value, so an empty file changes nothing. `logifos.load_config`
and `logifos.validate_config` check the closed set of fields (`version`,
`math_constants`, `typography`, `script_scale_percent`,
`script_script_scale_percent`, `spacing`, `structures`, `canvas`,
`alt_text`, `profile`) and raise `ConfigError` on
an unknown field or an unsupported version; the engine validates every
constant name and value inside, refusing typed with the field's path —
`InvalidRequestError` at `/options/design/math_constants/<name>` for a name it
does not know. Pass either `config=` or `options["design"]`, never both.

### PNG output

The engine emits SVG (`fmt="svg"`); a PNG request is refused
`UnsupportedOutputError` (`UNSUPPORTED_OUTPUT`) by the engine's contract. A
rendered document converts to PNG through the claricle `svgpng` native renderer
(github.com/claricle/svgpng), the explicit-input SVG-to-PNG renderer. The
native library is optional and is not bundled in the wheel — supply it with
the `library` argument or `LOGIFOS_SVGPNG_LIBRARY`. It is loaded lazily on the
first conversion, so importing `logifos` probes nothing:

```python
result = logifos.render_mathml(mathml, fonts=fonts)
png = result.to_png()              # a logifos.PngResult
open("formula.png", "wb").write(png.png)
png.width  # => the viewport in CSS pixels
```

Convert any SVG document (str or bytes) with
`logifos.png.render(svg, profile=None, library=None)` (also available as
`logifos.render_png`); `logifos.SvgResult#to_png(profile=None, library=None)`
is the same conversion on a render result. Both return a `logifos.PngResult`
with `png` (bytes), `width` and `height`. Without a configured library the
call raises `logifos.MissingDependencyError`; a library that cannot be loaded
raises `logifos.NativeLibraryError`. The svgpng renderer's statuses surface as
typed `logifos.PngError` subclasses (`PngInputError`, `PngProfileError`,
`PngLimitError`, `PngForbiddenReferenceError`, `PngNativeError`,
`PngEncodingError` and the font error classes).

`profile` is svgpng's profile mapping: `width` and `height` in pixels (positive
integers, each up to 32768, 64,000,000 pixels in total), a decimal-string
`scale` such as `"4"` (the layout is 18 px/em, so `"4"` renders at the 72 px/em
reference receipts rasterize at), or a `background` colour (`"transparent"`,
`#RRGGBB`, or `#RRGGBBAA`, premultiplied as svgpng does). `scale` cannot be
combined with `width` or `height`. Without a profile the output is the
viewport the SVG root declares, in CSS pixels, resolved from its `width`,
`height` and `viewBox` attributes (defaulting to 300×150). A logifos SVG
carries glyph outlines as paths and no text, so no font input is needed; the
caller's font bytes therefore do not travel to svgpng.

To select a library explicitly:

```python
png = logifos.png.render(svg, profile={"scale": "2"},
                         library="/path/to/svgpng.so")
```

```sh
export LOGIFOS_SVGPNG_LIBRARY=/path/to/svgpng.dylib
```

## Wheels

PyPI carries wheels only (no sdist), each with the engine compiled in; one
wheel per platform serves every Python 3.9 or later (`cp39-abi3`):

* macOS: `universal2` (x86_64 and arm64 in one wheel).
* Linux manylinux2014: x86_64, aarch64, armv7l, i686, ppc64le, s390x.
* Linux musllinux_1_2: x86_64, aarch64, armv7l, i686.
* Windows: win32, win_amd64, win_arm64.

The desktop runners (Linux x86_64 and aarch64, macOS on both arches, Windows
x64, x86 and arm64) replay the test suite through the installed wheel, the
ctypes tier included; the musllinux x86_64 and aarch64 wheels install and run
inside Alpine. The publish workflow asserts all fourteen are staged before the
upload.

## Installed-package checks

CI builds the engine cdylib at the revision `native/Cargo.toml` pins and sets
`LOGIFOS_TEST_LIBRARY` to it, so the ctypes tier's integration checks run
against the same engine as the compiled tier. Without it they are skipped, and
the compiled-tier and fixed-response checks still run. With the package
installed (editable or from a wheel), from the checkout:

```sh
LOGIFOS_TEST_LIBRARY=/path/to/liblogifos_ffi.so python -m pytest tests -q
```

A built wheel is qualified from outside the source checkout: install it into a
separate virtual environment, name it with `LOGIFOS_TEST_WHEEL`, and run the
same suite from another directory, or use the standalone form with isolated
imports:

```sh
python -m pip install dist/*.whl pytest
cd "$(mktemp -d)"
LOGIFOS_TEST_WHEEL=/path/to/logifos-0.1.1-*.whl \
LOGIFOS_TEST_LIBRARY=/path/to/liblogifos_ffi.so \
  python -m pytest -p no:cacheprovider "$checkout/tests" -q
python -I "$checkout/tests/test_distribution.py" /path/to/logifos-0.1.1-*.whl
```

Here `checkout` names the source checkout. The distribution checks compare the
wheel and the installed distribution with this checkout's `pyproject.toml`;
without `LOGIFOS_TEST_WHEEL` they are skipped. The fixed responses test Python
encoding and ownership only. Native tests establish negotiation, UTF-8 byte
limits, typed refusals, per-call options, independent contexts and repeated
cleanup.

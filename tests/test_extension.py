"""The compiled extension tier: the bundled engine answers the transport.

These run only when the wheel's PyO3 extension is importable; the ctypes
tier's checks in test_render.py cover the external-library fallback.
"""

import json

import pytest

import logifos
from logifos import _runtime


pytestmark = pytest.mark.skipif(
    _runtime._extension is None, reason="the compiled extension is not built"
)


@pytest.fixture
def context():
    return logifos.NativeContext()


def test_the_extension_is_the_default_tier(context):
    assert context.tier == "extension"
    assert (context.abi_version, context.schema_version) == (1, 1)
    # Buffer-v1 and JSON-v1 are required; the engine also advertises render.
    assert context.features & 3 == 3
    assert context.engine_version


def test_an_explicit_path_still_selects_the_ctypes_tier(tmp_path):
    with pytest.raises(logifos.NativeLibraryError):
        logifos.NativeContext(str(tmp_path / "missing-library"))


def test_negotiate_advertises_the_engine_operations(context):
    result = logifos.negotiate(context=context)
    assert isinstance(result, logifos.Capabilities)
    assert result.kind == "capabilities"
    assert {"parse", "render"} <= set(result.implemented_operations)


def test_a_mathml_parse_round_trips_through_the_extension(context):
    result = context.parse("<math><ms>x</ms></math>")
    assert isinstance(result, logifos.ParsedFormula)
    assert result.model
    assert result.formula_contract.sha256


def test_a_fontless_render_refuses_typed(context):
    parsed = context.parse("<math><mi>x</mi></math>")
    with pytest.raises(logifos.FontError) as caught:
        context.render(parsed.model, formula_contract=parsed.formula_contract)
    assert caught.value.code == "MISSING_FONT"


def test_empty_bytes_refuse_at_the_decode_stage(context):
    with pytest.raises(logifos.InvalidRequestError) as caught:
        context.request(b"")
    assert (caught.value.code, caught.value.stage) == ("INVALID_JSON", "decode")


def test_the_tier_copies_and_owns_the_response_bytes(context):
    payload = json.dumps({
        "abi_version": 1, "schema_version": 1, "op": "negotiate",
    }).encode("utf-8")
    first = context.request_bytes(payload)
    second = context.request_bytes(payload)
    assert first == second and isinstance(first, bytes)

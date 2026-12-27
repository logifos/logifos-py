"""Installed-package transport checks against a caller-selected native library."""

import base64
from concurrent.futures import ThreadPoolExecutor
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil

import pytest

import logifos
from logifos import _runtime


@pytest.fixture
def library_path():
    selected = os.environ.get('LOGIFOS_TEST_LIBRARY')
    if not selected:
        pytest.skip('set LOGIFOS_TEST_LIBRARY to exercise native transport')
    return Path(selected).resolve(strict=True)


@pytest.fixture
def native(library_path):
    return logifos.NativeContext(library_path)


@pytest.fixture
def capabilities(native):
    return logifos.negotiate(context=native)


@pytest.fixture
def contract():
    # A fresh descriptor exercises envelope validation, not model qualification.
    return {'origin': 'urn:test:formula', 'revision': 'a' * 40,
            'schema_path': 'formula.schema.json', 'sha256': 'b' * 64}


@pytest.fixture
def parsed(native, capabilities):
    result = native.parse('<math><mi>x</mi></math>')
    assert result.formula_contract == capabilities.formula_contract
    return result


@pytest.fixture
def fonts():
    # A well-formed envelope whose bytes are not a font: negotiation and the
    # contract check accept it, only the layout's font provider refuses it.
    return {'fonts': [logifos.font_resource('math', bytearray(b'\x00\xff\x01fresh-resource'),
                                            face_index=2)],
            'fallback_order': ['math']}


def test_negotiate_native_capabilities(native, capabilities):
    assert (native.abi_version, native.schema_version, native.features & 7) == (1, 1, 7)
    assert native.engine_version
    assert isinstance(capabilities, logifos.Capabilities)
    assert capabilities.kind == 'capabilities'
    assert capabilities.abi_versions == (1,)
    assert capabilities.schema_versions == (1,)
    assert capabilities.implemented_operations == ('negotiate', 'parse', 'render', 'batch')
    assert capabilities.outputs == ('svg',)
    assert isinstance(capabilities.formula_contract, logifos.ContractIdentity)
    assert capabilities.syntax_contract is None
    assert capabilities.limits.request_bytes == 8388608


def test_parse_native_returns_the_model_under_the_negotiated_contract(parsed, capabilities):
    assert isinstance(parsed, logifos.ParsedFormula)
    assert parsed.formula_contract == capabilities.formula_contract
    assert set(parsed.model) == {'class', 'fields'}


@pytest.fixture
def font_path():
    selected = os.environ.get('LOGIFOS_TEST_FONT')
    if not selected:
        pytest.skip('set LOGIFOS_TEST_FONT to render through a real face')
    return Path(selected).resolve(strict=True)


def test_render_receipt_names_the_document_engine_faces_and_contract(native, parsed, font_path):
    data = font_path.read_bytes()
    fonts = [logifos.font_resource('audit', data), logifos.font_resource('alt', data)]
    result = native.render_mathml('<math><mi>x</mi></math>', fonts=fonts,
                                  options={'fallback_order': ['alt', 'audit']})
    receipt = result.receipt
    assert isinstance(receipt, logifos.Receipt)
    assert receipt.svg_sha256 == hashlib.sha256(result.svg.encode('utf-8')).hexdigest()
    assert receipt.engine_version == native.engine_version
    assert receipt.fonts == (logifos.ReceiptFont('alt', hashlib.sha256(data).hexdigest(), 0),
                             logifos.ReceiptFont('audit', hashlib.sha256(data).hexdigest(), 0))
    assert receipt.formula_contract == parsed.formula_contract
    assert receipt.verify(result.svg) is True
    assert receipt.verify(result.svg.replace('<svg', '<svg ', 1)) is False


def test_render_outcomes_carry_the_receipt(native, font_path):
    fonts = [logifos.font_resource('audit', font_path.read_bytes())]
    outcomes = native.render_many(['<math><mi>x</mi></math>', '<math>'], fonts=fonts)
    assert [outcome.ok for outcome in outcomes] == [True, False]
    receipt = outcomes[0].result.receipt
    assert receipt.svg_sha256 == hashlib.sha256(outcomes[0].result.svg.encode('utf-8')).hexdigest()
    assert receipt.engine_version == native.engine_version


@pytest.mark.parametrize('payload,code', [(b'', 'INVALID_JSON'), (b'\xff', 'INVALID_UTF8'),
                                        (b'{}\x00', 'INVALID_JSON'),
                                        (b'{"op":"a","op":"b"}', 'INVALID_JSON')])
def test_bytes_native_preserves_exact_length_and_refusal(native, payload, code):
    with pytest.raises(logifos.InvalidRequestError) as caught:
        native.request(payload)
    assert (caught.value.code, caught.value.stage, caught.value.path) == (code, 'decode', '')


def test_bytes_native_raw_envelope_and_input_independence(native):
    payload = bytearray(b'{"abi_version":1,"schema_version":1,"op":"negotiate"}')
    original = bytes(payload)
    reply = native.request_bytes(memoryview(payload))
    assert payload == original
    payload[:] = b'x' * len(payload)
    assert type(reply) is bytes and json.loads(reply)['ok'] is True
    assert not reply.endswith(b'\x00')


def test_unicode_native_counts_utf8_bytes(native):
    # a decomposed e-acute: four characters, nine UTF-8 bytes
    request = {'abi_version': 1, 'schema_version': 1, 'op': 'parse', 'format': 'mathml',
               'source': 'αé𝛽', 'options': {'limits': {'source_bytes': 8}}}
    assert len(request['source']) == 4 and len(request['source'].encode('utf-8')) == 9
    with pytest.raises(logifos.ResourceLimitError) as caught:
        native.request(request)
    assert (caught.value.code, caught.value.path) == ('RESOURCE_LIMIT', '/source')
    # Nine bytes pass the limit; the text is still not MathML.
    request['options']['limits']['source_bytes'] = 9
    with pytest.raises(logifos.InvalidRequestError) as caught:
        native.request(request)
    assert (caught.value.code, caught.value.path) == ('INVALID_SOURCE', '/source')
    assert 'parse failed' in caught.value.message


def test_missing_fraction_child_parses_and_the_wire_takes_an_empty_row(native, fonts):
    # plurimath's parser accepts an arity-1 mfrac and spells the missing
    # child null; the wire decode reads the null slot as an empty row, so
    # the render proceeds past the model to the font check (the fixture's
    # invalid face refuses there).
    parsed = native.parse('<math><mfrac><mi>a</mi></mfrac></math>')
    fraction = parsed.model['fields']['value'][0]
    assert fraction['class'] == 'Math::Function::Frac'
    assert fraction['fields']['parameter_two'] is None
    with pytest.raises(logifos.FontError) as caught:
        native.render(parsed.model, formula_contract=parsed.formula_contract, options=fonts)
    assert (caught.value.code, caught.value.path, caught.value.stage) == (
        'INVALID_FONT', '/options/fonts', 'contract')


@pytest.mark.parametrize('fmt,pinned,with_fonts,exception,code,path', [
    # the font count is checked before the contract and the model
    ('svg', False, False, logifos.FontError, 'MISSING_FONT', '/options/fonts'),
    ('png', False, False, logifos.UnsupportedOutputError, 'UNSUPPORTED_OUTPUT', '/output'),
    ('svg', False, True, logifos.ContractError, 'UNSUPPORTED_CONTRACT', '/formula_contract'),
    ('svg', True, True, logifos.InvalidRequestError, 'INVALID_FORMULA', '/formula'),
])
def test_refusal_native_render_details(native, capabilities, contract, fonts, fmt, pinned,
                                       with_fonts, exception, code, path):
    with pytest.raises(exception) as caught:
        logifos.render({'opaque': 'α'}, fmt, context=native,
                       formula_contract=capabilities.formula_contract if pinned else contract,
                       options=fonts if with_fonts else None)
    error = caught.value
    assert (error.code, error.path, error.stage) == (code, path, 'contract')
    assert error.message and error.code in str(error)


def test_refusal_native_missing_contract_is_not_invented(native):
    with pytest.raises(logifos.InvalidRequestError) as caught:
        native.render({})
    assert caught.value.path == '/formula_contract'


@pytest.mark.parametrize('sha256,code,path', [
    (None, 'INVALID_FONT', '/options/fonts'),
    ('0' * 64, 'FONT_HASH_MISMATCH', '/options/fonts/0/sha256'),
])
def test_refusal_native_font_bytes(native, parsed, fonts, sha256, code, path):
    assert native.negotiate(options=fonts).kind == 'capabilities'
    if sha256:
        fonts['fonts'][0]['sha256'] = sha256
    with pytest.raises(logifos.FontError) as caught:
        native.render(parsed.model, formula_contract=parsed.formula_contract, options=fonts)
    assert (caught.value.code, caught.value.path) == (code, path)


def test_config_design_reaches_the_wire(native, parsed, fonts):
    # A design the engine accepts proceeds past validation to the font
    # check: the configuration entrance carried it verbatim.
    options = logifos.resolve_config(dict(fonts),
                                     {'structures': {'big_operator': {'grow': False}}})
    with pytest.raises(logifos.FontError) as caught:
        native.render(parsed.model, formula_contract=parsed.formula_contract,
                      options=options)
    assert caught.value.code == 'INVALID_FONT'
    # A bad design value refuses at its typed path.
    bad = logifos.resolve_config(dict(fonts),
                                 {'structures': {'big_operator': {'grow': 'yes'}}})
    with pytest.raises(logifos.InvalidRequestError) as caught:
        native.render(parsed.model, formula_contract=parsed.formula_contract, options=bad)
    assert (caught.value.code, caught.value.path) == (
        'INVALID_REQUEST', '/options/design/structures/big_operator/grow')


def test_bytes_native_font_identity_and_per_call_options(native):
    data = bytearray(b'\x00\xff\x01fresh-resource')
    font = logifos.font_resource('math', data, face_index=2)
    assert base64.b64decode(font['bytes_base64'], validate=True) == data
    assert font['sha256'] == hashlib.sha256(data).hexdigest()
    assert font['face_index'] == 2
    options = {'fonts': [font], 'fallback_order': ['math'], 'color': '#102030'}
    before = json.dumps(options)
    assert native.negotiate(options=options).kind == 'capabilities'
    assert json.dumps(options) == before
    assert native.negotiate().limits.source_bytes == 65536
    assert native.negotiate(options={'limits': {'source_bytes': 4}}).limits.source_bytes == 4
    assert native.negotiate().limits.source_bytes == 65536
    with pytest.raises(logifos.InvalidRequestError) as caught:
        native.negotiate(options={'unknown': True})
    assert caught.value.code == 'UNKNOWN_OPTION'


def test_independent_contexts_native_libraries(library_path, tmp_path, monkeypatch):
    copy = tmp_path / library_path.name
    shutil.copyfile(library_path, copy)
    left, right = logifos.NativeContext(library_path), logifos.NativeContext(copy)
    assert left._library._handle != right._library._handle
    assert left._free is not right._free
    monkeypatch.setenv('LOGIFOS_LIBRARY_PATH', str(copy))
    with pytest.raises(logifos.NativeLibraryError):
        logifos.NativeContext(tmp_path / 'missing-library')
    assert left.negotiate() == right.negotiate()
    assert logifos.negotiate(library_path=library_path) == logifos.negotiate()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(lambda context: context.negotiate().kind == 'capabilities',
                            [left, right] * 20))


def test_repeated_cleanup_native_success_refusal_and_copy_failure(native, contract, monkeypatch):
    original_free = native._free
    freed = []

    def record_free(buffer):
        freed.append((ctypes.cast(buffer.ptr, ctypes.c_void_p).value, buffer.len))
        original_free(buffer)

    monkeypatch.setattr(native, '_free', record_free)
    for _ in range(200):
        assert native.negotiate().kind == 'capabilities'
        with pytest.raises(logifos.FontError):
            native.render({}, formula_contract=contract)
    assert len(freed) == 400 and all(ptr and size for ptr, size in freed)
    with monkeypatch.context() as patch:
        def copy_failure(*args):
            raise MemoryError('copy failed')
        patch.setattr(_runtime.ctypes, 'string_at', copy_failure)
        with pytest.raises(MemoryError):
            native.negotiate()
    assert len(freed) == 401
    assert native.negotiate().kind == 'capabilities'
    assert len(freed) == 402

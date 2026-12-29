"""Focused checks of the Python binding using fixed ABI responses."""

import ctypes
import hashlib
import json
import os

import pytest

import logifos
from logifos import _runtime


class Function:
    def __init__(self, callback):
        self.callback = callback

    def __call__(self, *args):
        return self.callback(*args)


class Library:
    """Return predetermined transport bytes and track their ownership."""

    def __init__(self, response=b'{}', *, abi=1, schema=1, features=3, status=0):
        if isinstance(response, (list, tuple)):
            self.responses, self.response = list(response), None
        else:
            self.responses, self.response = None, response
        self.status = status
        self.live, self.freed, self.inputs = {}, [], []
        self.logifos_abi_version = Function(lambda: abi)
        self.logifos_schema_version = Function(lambda: schema)
        self.logifos_features = Function(lambda: features)
        self.logifos_engine_version = Function(lambda: b'test-version')
        self.logifos_request_v1 = Function(self.request)
        self.logifos_buffer_free_v1 = Function(self.free)

    def request(self, source, length, out):
        self.inputs.append(ctypes.string_at(source, length))
        if self.status:
            return self.status
        payload = self.responses.pop(0) if self.responses is not None else self.response
        storage = (ctypes.c_uint8 * len(payload)).from_buffer_copy(payload)
        address = ctypes.addressof(storage)
        self.live[address] = storage
        buffer = ctypes.cast(out, ctypes.POINTER(_runtime._Buffer)).contents
        buffer.ptr = ctypes.cast(storage, ctypes.POINTER(ctypes.c_uint8))
        buffer.len = len(payload)
        return 0

    def free(self, buffer):
        address = ctypes.cast(buffer.ptr, ctypes.c_void_p).value
        assert buffer.len == len(self.live.pop(address))
        self.freed.append((address, buffer.len))


def envelope(result):
    return json.dumps({'abi_version': 1, 'schema_version': 1,
                       'ok': True, 'result': result}, ensure_ascii=False).encode('utf-8')


CONTRACT = {'origin': 'https://example.invalid/formula', 'revision': 'a' * 40,
            'schema_path': 'formula.json', 'sha256': 'b' * 64}


def receipt(svg):
    return {'svg_sha256': hashlib.sha256(svg.encode('utf-8')).hexdigest(),
            'engine_version': '0.1.2',
            'fonts': [{'id': 'stix', 'sha256': 'ab' * 32, 'face_index': 0}],
            'formula_contract': CONTRACT}


def rendered(svg):
    return {'svg': svg, 'receipt': receipt(svg)}


def refusal(code='RESOURCE_LIMIT', message='limit', path='', stage='contract'):
    return json.dumps({'abi_version': 1, 'schema_version': 1, 'ok': False,
                       'error': {'code': code, 'message': message, 'path': path,
                                 'stage': stage}}).encode('utf-8')


def bind(monkeypatch, library):
    monkeypatch.setattr(_runtime.ctypes, 'CDLL', lambda path: library)
    return logifos.NativeContext('selected-library')


def test_negotiate_ctypes_signatures_and_unknown_feature_bits(monkeypatch):
    library = Library(features=3 | (1 << 48))
    context = bind(monkeypatch, library)
    assert context.features == 3 | (1 << 48)
    assert context.engine_version == 'test-version'
    assert library.logifos_request_v1.argtypes == [
        ctypes.POINTER(ctypes.c_uint8), ctypes.c_size_t,
        ctypes.POINTER(_runtime._Buffer)]
    assert library.logifos_request_v1.restype is ctypes.c_uint32
    assert library.logifos_buffer_free_v1.argtypes == [_runtime._Buffer]
    assert library.logifos_buffer_free_v1.restype is None
    assert library.logifos_features.restype is ctypes.c_uint64
    assert library.logifos_engine_version.restype is ctypes.c_char_p


@pytest.mark.parametrize('settings', [{'abi': 2}, {'schema': 2}, {'features': 1},
                                     {'features': 2}, {'features': 0}])
def test_negotiate_rejects_incompatible_libraries(monkeypatch, settings):
    library = Library(**settings)
    with pytest.raises(logifos.NativeLibraryError):
        bind(monkeypatch, library)
    assert not library.inputs


def test_negotiate_missing_export_is_a_library_error(monkeypatch):
    library = Library()
    del library.logifos_buffer_free_v1
    with pytest.raises(logifos.NativeLibraryError):
        bind(monkeypatch, library)


@pytest.mark.parametrize('use_environment', [False, True])
def test_negotiate_explicit_path_never_falls_back(monkeypatch, use_environment):
    attempted = []

    def fail(path):
        attempted.append(path)
        raise OSError('unavailable')

    def forbidden(name):
        pytest.fail('explicit selection must not search for a different library')

    monkeypatch.setattr(_runtime.ctypes, 'CDLL', fail)
    monkeypatch.setattr(_runtime, 'find_library', forbidden)
    monkeypatch.setenv('LOGIFOS_LIBRARY_PATH', 'environment-library')
    selected = 'environment-library' if use_environment else 'requested-library'
    with pytest.raises(logifos.NativeLibraryError):
        logifos.NativeContext(None if use_environment else selected)
    assert attempted == [os.path.abspath(selected)]


def test_negotiate_empty_explicit_path_is_an_error(monkeypatch):
    monkeypatch.setenv('LOGIFOS_LIBRARY_PATH', 'other-library')
    with pytest.raises(logifos.NativeLibraryError):
        logifos.NativeContext('')


@pytest.mark.parametrize('status,code', [(1, 'INVALID_REQUEST'), (2, 'ALLOCATION_FAILED'),
                                        (3, 'INTERNAL_ERROR'), (77, 'UNKNOWN_TRANSPORT_STATUS')])
def test_refusal_transport_status_has_no_json_or_cleanup(monkeypatch, status, code):
    library = Library(status=status)
    context = bind(monkeypatch, library)
    with pytest.raises(logifos.TransportError) as caught:
        context.request(b'{}')
    assert (caught.value.status, caught.value.code) == (status, code)
    assert not library.live and not library.freed


@pytest.mark.parametrize('response', [b'\xff', b'{}', b'{"abi_version":1,"abi_version":1}',
                                     b'{"abi_version":true,"schema_version":1}',
                                     b'{"abi_version":1,"schema_version":1,"ok":false,"error":{}}',
                                     envelope({'number': float('nan')}), b''])
def test_refusal_malformed_response_is_freed(monkeypatch, response):
    library = Library(response)
    context = bind(monkeypatch, library)
    with pytest.raises(logifos.ProtocolError):
        context.request(b'{}')
    assert not library.live and len(library.freed) == 1


def test_bytes_unicode_svg_adapter_and_unchanged_options(monkeypatch):
    # Fixed text exercises encoding only; it is not an engine render baseline.
    svg = '<svg xmlns="http://www.w3.org/2000/svg"><title>α\x00𝛽</title></svg>'
    library = Library(envelope(rendered(svg)))
    context = bind(monkeypatch, library)
    formula = {'opaque': 'αe\u0301𝛽'}
    options = {'color': '#123456', 'fonts': [logifos.font_resource('math', b'\x00\xff')],
               'fallback_order': ['math']}
    before = json.dumps(options)
    result = logifos.render(formula, context=context, formula_contract={'opaque': True},
                            options=options)
    assert type(result) is logifos.SvgResult
    assert result.svg == svg and bytes(result) == svg.encode('utf-8')
    assert type(result.receipt) is logifos.Receipt
    assert result.receipt.svg_sha256 == hashlib.sha256(svg.encode('utf-8')).hexdigest()
    assert result.receipt.engine_version == '0.1.2'
    assert result.receipt.fonts == (logifos.ReceiptFont('stix', 'ab' * 32, 0),)
    assert result.receipt.formula_contract == logifos.ContractIdentity(**CONTRACT)
    assert result.receipt.to_dict() == receipt(svg)
    assert result.receipt.verify(svg) is True
    assert result.receipt.verify(svg + ' ') is False
    assert result.receipt.verify('') is False
    wire = json.loads(library.inputs[0])
    assert wire['formula'] == formula and wire['options'] == options
    assert '𝛽'.encode('utf-8') in library.inputs[0]
    assert json.dumps(options) == before
    assert not library.live and len(library.freed) == 1


@pytest.mark.parametrize('result', [{'kind': 'svg', 'media_type': 'image/svg+xml',
                                    'encoding': 'utf-8', **rendered('<svg/>')},
                                   {'svg': 1, 'receipt': receipt('<svg/>')},
                                   {**rendered('<svg/>'), 'metrics': {}}, {}, {'svg': '<svg/>'}])
def test_render_refuses_a_malformed_svg_result(monkeypatch, result):
    context = bind(monkeypatch, Library(envelope(result)))
    with pytest.raises(logifos.ProtocolError, match='render result'):
        logifos.render({}, context=context, formula_contract={'opaque': True})


@pytest.mark.parametrize('bad', [{key: value for key, value in receipt('<svg/>').items()
                                 if key != 'svg_sha256'},
                                {**receipt('<svg/>'), 'engine_version': 1},
                                {**receipt('<svg/>'), 'fonts': 'stix'},
                                {**receipt('<svg/>'), 'extra': 1}])
def test_render_refuses_a_malformed_receipt(monkeypatch, bad):
    context = bind(monkeypatch, Library(envelope({'svg': '<svg/>', 'receipt': bad})))
    with pytest.raises(logifos.ProtocolError, match='render receipt'):
        logifos.render({}, context=context, formula_contract={'opaque': True})


@pytest.mark.parametrize('font', [{'id': 'stix'},
                                  {'id': 'stix', 'sha256': 'ab' * 32, 'face_index': '0'},
                                  {'id': 'stix', 'sha256': 'ab' * 32, 'face_index': 0, 'extra': 1}])
def test_render_refuses_a_malformed_receipt_font(monkeypatch, font):
    context = bind(monkeypatch, Library(envelope(rendered_font(font))))
    with pytest.raises(logifos.ProtocolError, match='receipt font'):
        logifos.render({}, context=context, formula_contract={'opaque': True})


def rendered_font(font):
    return {'svg': '<svg/>', 'receipt': {**receipt('<svg/>'), 'fonts': [font]}}


LIMITS = {'request_bytes': 8388608, 'json_depth': 32, 'source_bytes': 65536,
          'tree_nodes': 100000, 'tree_depth': 128, 'font_count': 16,
          'font_bytes': 4194304, 'total_font_bytes': 4194304,
          'response_bytes': 8388608, 'glyphs': 100000, 'batch_items': 1024}
CAPABILITIES = {'kind': 'capabilities', 'abi_versions': [1], 'schema_versions': [1],
                'implemented_operations': ['negotiate', 'parse', 'render', 'batch'],
                'outputs': ['svg'], 'formula_contract': CONTRACT,
                'syntax_contract': None, 'limits': LIMITS}


def test_negotiate_returns_typed_capabilities(monkeypatch):
    context = bind(monkeypatch, Library(envelope(CAPABILITIES)))
    capabilities = logifos.negotiate(context=context, options={'color': '#123456'})
    assert type(capabilities) is logifos.Capabilities
    assert capabilities.kind == 'capabilities'
    assert (capabilities.abi_versions, capabilities.schema_versions) == ((1,), (1,))
    assert capabilities.implemented_operations == ('negotiate', 'parse', 'render', 'batch')
    assert capabilities.outputs == ('svg',)
    assert type(capabilities.formula_contract) is logifos.ContractIdentity
    assert capabilities.formula_contract.to_dict() == CONTRACT
    assert capabilities.syntax_contract is None
    assert type(capabilities.limits) is logifos.Limits
    assert capabilities.limits.request_bytes == 8388608


@pytest.mark.parametrize('result', [{'kind': 'capabilities'},
                                   {**CAPABILITIES, 'kind': 'other'},
                                   {**CAPABILITIES, 'outputs': 'svg'},
                                   {**CAPABILITIES, 'formula_contract': {}},
                                   {**CAPABILITIES, 'limits': {}}])
def test_negotiate_refuses_malformed_capabilities(monkeypatch, result):
    context = bind(monkeypatch, Library(envelope(result)))
    with pytest.raises(logifos.ProtocolError, match='malformed'):
        logifos.negotiate(context=context)


def test_parse_sends_the_mathml_and_returns_the_typed_model(monkeypatch):
    parsed = {'model': {'class': 'Math::Formula', 'fields': {}}, 'formula_contract': CONTRACT}
    library = Library(envelope(parsed))
    context = bind(monkeypatch, library)
    result = context.parse('<math><mi>x</mi></math>')
    assert type(result) is logifos.ParsedFormula
    assert result.model == parsed['model']
    assert result.formula_contract.to_dict() == CONTRACT
    wire = json.loads(library.inputs[0])
    assert wire['op'] == 'parse' and wire['format'] == 'mathml'
    assert wire['source'] == '<math><mi>x</mi></math>'


def test_render_mathml_parses_and_renders_under_the_parsed_contract(monkeypatch):
    parsed = {'model': {'class': 'Math::Formula', 'fields': {}}, 'formula_contract': CONTRACT}
    library = Library([envelope(parsed), envelope(rendered('<svg/>'))])
    context = bind(monkeypatch, library)
    fonts = [logifos.font_resource('main', b'\x00\xff')]
    result = logifos.render_mathml('<math><mi>x</mi></math>', fonts=fonts, context=context)
    assert result.svg == '<svg/>'
    first, second = (json.loads(payload) for payload in library.inputs)
    assert first['op'] == 'parse'
    assert second['op'] == 'render'
    assert second['formula'] == parsed['model']
    assert second['formula_contract'] == CONTRACT
    assert second['options']['fonts'] == fonts
    assert second['options']['fallback_order'] == ['main']


def test_render_mathml_passes_the_design_profile_to_the_parse(monkeypatch):
    parsed = {'model': {'class': 'Math::Formula', 'fields': {}}, 'formula_contract': CONTRACT}
    library = Library([envelope(parsed), envelope(rendered('<svg/>'))])
    context = bind(monkeypatch, library)
    fonts = [logifos.font_resource('main', b'\x00\xff')]
    context.render_mathml('<math><msup><mi>x</mi><mn>2</mn></msup></math>',
                          fonts=fonts, config={'profile': 'mathjax'})
    first, second = (json.loads(payload) for payload in library.inputs)
    assert first['options'] == {'design': {'version': 1, 'profile': 'mathjax'}}
    assert second['options']['design'] == {'version': 1, 'profile': 'mathjax'}


def test_render_mathml_keeps_the_render_options_off_the_parse(monkeypatch):
    parsed = {'model': {'class': 'Math::Formula', 'fields': {}}, 'formula_contract': CONTRACT}
    library = Library([envelope(parsed), envelope(rendered('<svg/>'))])
    context = bind(monkeypatch, library)
    fonts = [logifos.font_resource('main', b'\x00\xff')]
    context.render_mathml('<math><mi>x</mi></math>', fonts=fonts,
                          options={'fallback_order': ['main'], 'limits': {'source_bytes': 4096}})
    first, second = (json.loads(payload) for payload in library.inputs)
    assert first['options'] == {'limits': {'source_bytes': 4096}}
    assert second['options']['fallback_order'] == ['main']
    assert second['options']['fonts'][0]['id'] == 'main'


def test_parse_latex_sends_the_latex_format_and_returns_the_typed_model(monkeypatch):
    parsed = {'model': {'class': 'Math::Formula', 'fields': {}}, 'formula_contract': CONTRACT}
    library = Library(envelope(parsed))
    context = bind(monkeypatch, library)
    result = logifos.parse_latex('x + 1', context=context)
    assert type(result) is logifos.ParsedFormula
    assert result.model == parsed['model']
    wire = json.loads(library.inputs[0])
    assert wire['op'] == 'parse' and wire['format'] == 'latex'
    assert wire['source'] == 'x + 1'


def test_render_latex_parses_and_renders_under_the_parsed_contract(monkeypatch):
    parsed = {'model': {'class': 'Math::Formula', 'fields': {}}, 'formula_contract': CONTRACT}
    library = Library([envelope(parsed), envelope(rendered('<svg/>'))])
    context = bind(monkeypatch, library)
    fonts = [logifos.font_resource('main', b'\x00\xff')]
    result = logifos.render_latex('x + 1', fonts=fonts, context=context)
    assert result.svg == '<svg/>'
    first, second = (json.loads(payload) for payload in library.inputs)
    assert first['op'] == 'parse' and first['format'] == 'latex'
    assert second['op'] == 'render'
    assert second['formula'] == parsed['model']
    assert second['formula_contract'] == CONTRACT
    assert second['options']['fonts'] == fonts
    assert second['options']['fallback_order'] == ['main']


def test_render_accepts_a_typed_contract_identity(monkeypatch):
    library = Library(envelope(rendered('<svg/>')))
    context = bind(monkeypatch, library)
    identity = logifos.ContractIdentity(**CONTRACT)
    result = context.render({}, formula_contract=identity)
    assert result.svg == '<svg/>'
    assert json.loads(library.inputs[0])['formula_contract'] == identity.to_dict()


def test_results_parse_the_engine_wire_shapes():
    parsed = logifos.ParsedFormula.from_result({'model': {}, 'formula_contract': CONTRACT})
    assert parsed.formula_contract == logifos.ContractIdentity(**CONTRACT)
    with pytest.raises(logifos.ProtocolError, match='parse result'):
        logifos.ParsedFormula.from_result({'model': []})
    with pytest.raises(logifos.ProtocolError, match='contract identity'):
        logifos.ContractIdentity.from_result({'origin': 1})
    with pytest.raises(logifos.ProtocolError, match='limits'):
        logifos.Limits.from_result({'request_bytes': 1})


def test_independent_contexts_keep_allocator_pairs(monkeypatch):
    first, second = Library(b'first'), Library(b'second')
    contexts = iter([first, second])
    monkeypatch.setattr(_runtime.ctypes, 'CDLL', lambda path: next(contexts))
    left, right = logifos.NativeContext('left'), logifos.NativeContext('right')
    for _ in range(20):
        assert left.request_bytes(b'a\x00b') == b'first'
        assert right.request_bytes(b'\xff') == b'second'
    assert first.inputs == [b'a\x00b'] * 20
    assert second.inputs == [b'\xff'] * 20
    assert len(first.freed) == len(second.freed) == 20
    assert not first.live and not second.live


def test_bytes_context_and_path_are_mutually_exclusive(monkeypatch):
    context = bind(monkeypatch, Library())
    with pytest.raises(ValueError, match='context or library_path'):
        logifos.render({}, context=context, library_path='other')


def test_unsupported_alt_text_refusal_is_an_invalid_request(monkeypatch):
    refusal = json.dumps({
        'abi_version': 1, 'schema_version': 1, 'ok': False,
        'error': {'code': 'UNSUPPORTED_ALT_TEXT', 'message': 'speech narration is empty',
                  'path': '/options/design/alt_text', 'stage': 'contract'}}).encode()
    context = bind(monkeypatch, Library(refusal))
    with pytest.raises(logifos.InvalidRequestError) as caught:
        context.render({}, formula_contract=CONTRACT)
    assert (caught.value.code, caught.value.path) == ('UNSUPPORTED_ALT_TEXT', '/options/design/alt_text')


PARSED = {'model': {'class': 'Math::Formula', 'fields': {}}, 'formula_contract': CONTRACT}
PARSE_FAILURE = {'code': 'INVALID_SOURCE', 'message': 'parse failed', 'path': '/source',
                 'stage': 'contract'}


def test_batch_sends_items_under_one_options_block_and_returns_typed_outcomes(monkeypatch):
    library = Library(envelope({'items': [
        {'ok': True, 'result': PARSED},
        {'ok': False, 'error': PARSE_FAILURE}]}))
    context = bind(monkeypatch, library)
    items = [{'op': 'parse', 'format': 'mathml', 'source': '<math/>'},
             {'op': 'parse', 'format': 'latex', 'source': r'\frac{a}{'}]
    result = logifos.batch(items, options={'limits': {'batch_items': 4}}, context=context)
    assert type(result) is logifos.BatchResult
    first, second = result.items
    assert first.ok is True and first.error is None
    assert type(first.result) is logifos.ParsedFormula
    assert first.result.model == PARSED['model']
    assert first.result.formula_contract.to_dict() == CONTRACT
    assert second.ok is False and second.result is None
    assert type(second.error) is logifos.ErrorDetails
    assert (second.error.code, second.error.message, second.error.path, second.error.stage) == (
        'INVALID_SOURCE', 'parse failed', '/source', 'contract')
    wire = json.loads(library.inputs[0])
    assert wire['op'] == 'batch' and wire['items'] == items
    assert wire['options'] == {'limits': {'batch_items': 4}}


def test_batch_outcome_carries_an_svg_result(monkeypatch):
    library = Library(envelope({'items': [{'ok': True, 'result': rendered('<svg/>')}]}))
    context = bind(monkeypatch, library)
    outcome = context.batch([{'op': 'render', 'formula': {}, 'formula_contract': CONTRACT,
                              'output': 'svg'}]).items[0]
    assert outcome.ok is True and outcome.error is None
    assert type(outcome.result) is logifos.SvgResult and outcome.result.svg == '<svg/>'
    assert outcome.result.receipt == logifos.Receipt.from_result(receipt('<svg/>'))


@pytest.mark.parametrize('result', [
    {},
    {'items': 'x'},
    {'items': [{'ok': True}]},
    {'items': [{'ok': True, 'result': {}}]},
    {'items': [{'ok': True, 'result': {'model': [], 'formula_contract': CONTRACT}}]},
    {'items': [{'ok': True, 'result': rendered('<svg/>'), 'error': None}]},
    {'items': [{'ok': 'yes', 'result': rendered('<svg/>')}]},
    {'items': [{'ok': False}]},
    {'items': [{'ok': False, 'error': {'code': 'INVALID_SOURCE'}}]},
    {'items': [{'ok': False, 'error': {**PARSE_FAILURE, 'path': None}}]},
])
def test_batch_refuses_malformed_results(monkeypatch, result):
    context = bind(monkeypatch, Library(envelope(result)))
    with pytest.raises(logifos.ProtocolError, match='malformed'):
        context.batch([{'op': 'parse', 'format': 'mathml', 'source': '<math/>'}])


def test_render_many_runs_a_batch_parse_then_a_batch_render_and_keeps_source_order(monkeypatch):
    parse_items = [
        {'ok': True, 'result': {'model': {'class': 'Math::Formula', 'index': 0},
                                'formula_contract': CONTRACT}},
        {'ok': False, 'error': PARSE_FAILURE},
        {'ok': True, 'result': {'model': {'class': 'Math::Formula', 'index': 2},
                                'formula_contract': CONTRACT}},
    ]
    render_items = [
        {'ok': True, 'result': rendered('<svg data-i="0"/>')},
        {'ok': True, 'result': rendered('<svg data-i="2"/>')},
    ]
    library = Library([envelope({'items': parse_items}), envelope({'items': render_items})])
    context = bind(monkeypatch, library)
    fonts = [logifos.font_resource('main', b'\x00\xff')]
    outcomes = logifos.render_many(
        ['<math><mi>a</mi></math>', '<math>', '<math><mi>b</mi></math>'],
        fonts=fonts, options={'color': '#000000', 'limits': {'batch_items': 16}},
        context=context)
    first, second = (json.loads(payload) for payload in library.inputs)
    assert first['op'] == 'batch' and first['options'] == {'limits': {'batch_items': 16}}
    assert first['items'] == [
        {'op': 'parse', 'format': 'mathml', 'source': '<math><mi>a</mi></math>'},
        {'op': 'parse', 'format': 'mathml', 'source': '<math>'},
        {'op': 'parse', 'format': 'mathml', 'source': '<math><mi>b</mi></math>'}]
    assert second['op'] == 'batch' and second['options']['color'] == '#000000'
    assert second['options']['fonts'] == fonts
    assert second['options']['fallback_order'] == ['main']
    assert second['items'] == [
        {'op': 'render', 'formula': {'class': 'Math::Formula', 'index': 0},
         'formula_contract': CONTRACT, 'output': 'svg'},
        {'op': 'render', 'formula': {'class': 'Math::Formula', 'index': 2},
         'formula_contract': CONTRACT, 'output': 'svg'}]
    assert [outcome.ok for outcome in outcomes] == [True, False, True]
    assert outcomes[0].result.svg == '<svg data-i="0"/>'
    assert outcomes[1].result is None and outcomes[1].error.code == 'INVALID_SOURCE'
    assert outcomes[2].result.svg == '<svg data-i="2"/>'


def test_render_many_passes_the_design_profile_to_the_batch_parse(monkeypatch):
    parse_items = [{'ok': True, 'result': {'model': {'class': 'Math::Formula', 'fields': {}},
                                            'formula_contract': CONTRACT}}]
    render_items = [{'ok': True, 'result': rendered('<svg/>')}]
    library = Library([envelope({'items': parse_items}), envelope({'items': render_items})])
    context = bind(monkeypatch, library)
    fonts = [logifos.font_resource('main', b'\x00\xff')]
    context.render_many(['<math><msup><mi>x</mi><mn>2</mn></msup></math>'],
                        fonts=fonts, config={'profile': 'mathjax'})
    first, second = (json.loads(payload) for payload in library.inputs)
    assert first['options'] == {'design': {'version': 1, 'profile': 'mathjax'}}
    assert second['options']['design'] == {'version': 1, 'profile': 'mathjax'}


def test_render_many_sends_the_requested_format_and_output(monkeypatch):
    library = Library([
        envelope({'items': [{'ok': True, 'result': PARSED}]}),
        envelope({'items': [{'ok': True, 'result': rendered('<svg/>')}]}),
    ])
    context = bind(monkeypatch, library)
    outcomes = context.render_many(['x + 1'], fonts=[logifos.font_resource('main', b'\x00')],
                                   fmt='svg', format='latex')
    assert outcomes[0].ok is True
    first, second = (json.loads(payload) for payload in library.inputs)
    assert first['items'][0] == {'op': 'parse', 'format': 'latex', 'source': 'x + 1'}
    assert second['items'][0]['output'] == 'svg'


def test_render_many_falls_back_per_source_when_a_chunk_refuses_a_resource_limit(monkeypatch):
    parsed = {'model': {'class': 'Math::Formula'}, 'formula_contract': CONTRACT}
    library = Library([
        refusal(),
        envelope({'items': [{'ok': True, 'result': parsed}]}),
        envelope({'items': [{'ok': True, 'result': rendered('<svg/>')}]}),
        envelope({'items': [{'ok': False, 'error': PARSE_FAILURE}]}),
        envelope({'items': [{'ok': True, 'result': parsed}]}),
        envelope({'items': [{'ok': True, 'result': rendered('<svg data-i="b"/>')}]}),
    ])
    context = bind(monkeypatch, library)
    outcomes = context.render_many(
        ['<math><mi>a</mi></math>', '<math>', '<math><mi>b</mi></math>'],
        fonts=[logifos.font_resource('main', b'\x00')])
    assert [outcome.ok for outcome in outcomes] == [True, False, True]
    assert outcomes[0].result.svg == '<svg/>'
    assert outcomes[1].error.code == 'INVALID_SOURCE'
    assert outcomes[2].result.svg == '<svg data-i="b"/>'
    requests = [json.loads(payload) for payload in library.inputs]
    assert [len(request['items']) for request in requests] == [3, 1, 1, 1, 1, 1]


def test_render_many_turns_a_single_source_refusal_into_a_failed_outcome(monkeypatch):
    library = Library([
        refusal(),
        refusal(code='RESOURCE_LIMIT', message='too large'),
    ])
    context = bind(monkeypatch, library)
    outcomes = context.render_many(['<math/>'], fonts=[logifos.font_resource('main', b'\x00')])
    assert len(outcomes) == 1 and outcomes[0].ok is False and outcomes[0].result is None
    assert (outcomes[0].error.code, outcomes[0].error.message) == ('RESOURCE_LIMIT', 'too large')


def test_render_many_chunks_sources_at_page_size(monkeypatch):
    sources = ['<math/>'] * 65
    library = Library([
        envelope({'items': [{'ok': True, 'result': PARSED}] * 64}),
        envelope({'items': [{'ok': True, 'result': rendered('<svg/>')}] * 64}),
        envelope({'items': [{'ok': True, 'result': PARSED}]}),
        envelope({'items': [{'ok': True, 'result': rendered('<svg/>')}]}),
    ])
    context = bind(monkeypatch, library)
    outcomes = context.render_many(sources, fonts=[logifos.font_resource('main', b'\x00')])
    assert len(outcomes) == 65 and all(outcome.ok for outcome in outcomes)
    requests = [json.loads(payload) for payload in library.inputs]
    assert [len(request['items']) for request in requests] == [64, 64, 1, 1]
    assert context.render_many([], fonts=[]) == []


def test_batch_results_parse_the_wire_shapes():
    result = logifos.BatchResult.from_result({'items': [
        {'ok': True, 'result': rendered('<svg/>')},
        {'ok': False, 'error': PARSE_FAILURE}]})
    assert [outcome.ok for outcome in result.items] == [True, False]
    assert type(result.items[0].result) is logifos.SvgResult
    assert result.items[1].error == logifos.ErrorDetails(**PARSE_FAILURE)
    with pytest.raises(logifos.ProtocolError, match='batch result'):
        logifos.BatchResult.from_result({'items': None})
    with pytest.raises(logifos.ProtocolError, match='error details'):
        logifos.ErrorDetails.from_result({'code': 'X'})

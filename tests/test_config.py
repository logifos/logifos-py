"""The render configuration entrance: files, mappings, conflicts."""

import json

import pytest

from logifos import ConfigError, load_config, resolve_config, validate_config


def write_config(tmp_path, text):
    path = tmp_path / "design.json"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_config_reads_the_design_block(tmp_path):
    design = {
        "version": 1,
        "math_constants": {"axis_height": 0.3},
        "spacing": {"scale": 1.5},
        "canvas": {"padding_px": 4, "background": "#ffffff"},
        "alt_text": "mathml",
    }
    path = write_config(tmp_path, json.dumps(design))
    assert load_config(path) == design


def test_load_config_treats_an_empty_file_as_the_empty_design(tmp_path):
    assert load_config(write_config(tmp_path, "")) == {"version": 1}


def test_validate_config_stringifies_keys_and_defaults_the_version():
    design = validate_config({"math_constants": {"axis_height": 0.25}})
    assert design == {"version": 1, "math_constants": {"axis_height": 0.25}}


def test_validate_config_accepts_the_profile_preset():
    assert validate_config({"profile": "mathjax"}) == {"version": 1, "profile": "mathjax"}


def test_validate_config_refuses_an_unknown_field():
    with pytest.raises(ConfigError, match="unknown configuration field: 'typograpy'"):
        validate_config({"typograpy": {}})


def test_validate_config_accepts_every_family_of_the_design_surface():
    design = validate_config({
        "typography": {"axis_height_em": 0.28},
        "script_scale_percent": 70,
        "script_script_scale_percent": 50,
        "structures": {"fraction": {"bar": False}},
    })
    assert design == {
        "version": 1,
        "typography": {"axis_height_em": 0.28},
        "script_scale_percent": 70,
        "script_script_scale_percent": 50,
        "structures": {"fraction": {"bar": False}},
    }


def test_validate_config_refuses_a_non_mapping():
    with pytest.raises(ConfigError, match="must be a mapping"):
        validate_config([1, 2])


def test_validate_config_refuses_an_unsupported_version():
    with pytest.raises(ConfigError, match="unsupported configuration version: 2"):
        validate_config({"version": 2})


def test_resolve_config_passes_options_through_without_a_config():
    options = {"font_size_px": 24.0}
    assert resolve_config(options, None) is options


def test_resolve_config_merges_a_mapping(tmp_path):
    merged = resolve_config({"font_size_px": 24.0}, {"canvas": {"padding_px": 1}})
    assert merged == {"font_size_px": 24.0,
                      "design": {"version": 1, "canvas": {"padding_px": 1}}}


def test_resolve_config_merges_a_file_path(tmp_path):
    path = write_config(tmp_path, json.dumps({"canvas": {"padding_px": 2}}))
    merged = resolve_config({}, path)
    assert merged == {"design": {"version": 1, "canvas": {"padding_px": 2}}}


def test_resolve_config_never_mutates_the_callers_options():
    options = {"font_size_px": 24.0}
    resolve_config(options, {})
    assert options == {"font_size_px": 24.0}


def test_resolve_config_refuses_a_config_beside_an_authored_design():
    with pytest.raises(ValueError, match="not both"):
        resolve_config({"design": {"version": 1}}, {})


def test_resolve_config_refuses_an_unsupported_config_argument():
    with pytest.raises(TypeError, match="must be a mapping"):
        resolve_config({}, 42)

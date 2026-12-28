"""The render configuration: the design block of a render request.

A configuration is authored as a mapping and carried verbatim into the
request's ``design`` block. The engine owns the validation of every name
and value inside it (a typed refusal with the field's path); this module
owns the closed set of top-level fields and the conflict rules.
"""

import json

# The closed set of the engine's design surface. The engine owns the
# validation of every name and value inside a field; this set only names
# the fields that exist, so a typo refuses here instead of travelling.
KEYS = frozenset({
    "version", "math_constants", "typography", "script_scale_percent",
    "script_script_scale_percent", "spacing", "structures", "canvas", "alt_text",
    "profile",
})


class ConfigError(Exception):
    """A configuration is not a valid design block."""


def load_config(path):
    """Read a configuration file; an empty file is the empty design.

    The file is a JSON document, which is also a valid YAML document.
    """
    with open(path, encoding="utf-8") as source:
        text = source.read()
    return validate_config(json.loads(text) if text.strip() else {})


def validate_config(config):
    """Return the design mapping with string keys and a default version."""
    if not isinstance(config, dict):
        raise ConfigError("the configuration must be a mapping")
    design = {str(key): value for key, value in config.items()}
    unknown = sorted(set(design) - KEYS)
    if unknown:
        raise ConfigError(f"unknown configuration field: {unknown[0]!r}")
    version = design.get("version", 1)
    if version != 1:
        raise ConfigError(f"unsupported configuration version: {version!r}")
    design["version"] = 1
    return design


def resolve_config(options, config):
    """Merge a configuration into render options without mutating either.

    ``config`` is a mapping or the path to a configuration file. A
    configuration beside an authored ``design`` inside the options is a
    conflict, never an override.
    """
    if config is None:
        return options
    if isinstance(config, (str, bytes)) or hasattr(config, "__fspath__"):
        config = load_config(config)
    elif not isinstance(config, dict):
        raise TypeError("config must be a mapping or the path to a configuration file")
    design = validate_config(config)
    if options is not None and "design" in options:
        raise ValueError("pass either a config or options['design'], not both")
    return {**(options or {}), "design": design}

"""Typed results of the Logifos runtime operations.

Every operation returns an immutable result object with named attributes —
:class:`Capabilities`, :class:`ParsedFormula`, :class:`SvgResult` or
:class:`BatchResult` (with :class:`BatchOutcome` and :class:`ErrorDetails`
per item), with :class:`ContractIdentity` and :class:`Limits` nested inside —
instead of a raw wire dictionary. A result that does not match the wire
contract raises ``ProtocolError``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Union


def _malformed(message):
    from ._runtime import ProtocolError
    return ProtocolError(message)


@dataclass(frozen=True)
class ContractIdentity:
    """The Formula contract a parse recorded and a render asserts."""

    origin: str
    revision: str
    schema_path: str
    sha256: str

    @classmethod
    def from_result(cls, result):
        """Read the identity from a wire result, refusing any other shape."""
        fields = {"origin", "revision", "schema_path", "sha256"}
        if (not isinstance(result, dict) or set(result) != fields
                or any(not isinstance(value, str) for value in result.values())):
            raise _malformed("the contract identity is malformed")
        return cls(**result)

    def to_dict(self):
        """The wire mapping a render request carries."""
        return {"origin": self.origin, "revision": self.revision,
                "schema_path": self.schema_path, "sha256": self.sha256}


@dataclass(frozen=True)
class Limits:
    """The per-call resource ceilings the engine advertises, by name."""

    request_bytes: int
    json_depth: int
    source_bytes: int
    tree_nodes: int
    tree_depth: int
    font_count: int
    font_bytes: int
    total_font_bytes: int
    response_bytes: int
    glyphs: int
    batch_items: int

    @classmethod
    def from_result(cls, result):
        """Read the limits from a wire result, refusing any other shape."""
        if (not isinstance(result, dict) or set(result) != set(cls.__dataclass_fields__)
                or any(type(value) is not int for value in result.values())):
            raise _malformed("the limits are malformed")
        return cls(**result)


@dataclass(frozen=True)
class Capabilities:
    """What the engine advertises: operations, outputs, contract and limits."""

    kind: str
    abi_versions: tuple
    schema_versions: tuple
    implemented_operations: tuple
    outputs: tuple
    formula_contract: ContractIdentity
    syntax_contract: Optional[ContractIdentity]
    limits: Limits

    @classmethod
    def from_result(cls, result):
        """Read the capabilities from a wire result, refusing any other shape."""
        fields = {"kind", "abi_versions", "schema_versions", "implemented_operations",
                  "outputs", "formula_contract", "syntax_contract", "limits"}
        arrays = ("abi_versions", "schema_versions", "implemented_operations", "outputs")
        if (not isinstance(result, dict) or set(result) != fields
                or result["kind"] != "capabilities"
                or any(not isinstance(result[name], list) for name in arrays)
                or not isinstance(result["formula_contract"], dict)
                or not isinstance(result["limits"], dict)
                or (result["syntax_contract"] is not None
                    and not isinstance(result["syntax_contract"], dict))):
            raise _malformed("the capabilities result is malformed")
        syntax_contract = result["syntax_contract"]
        return cls(
            kind=result["kind"],
            abi_versions=tuple(result["abi_versions"]),
            schema_versions=tuple(result["schema_versions"]),
            implemented_operations=tuple(result["implemented_operations"]),
            outputs=tuple(result["outputs"]),
            formula_contract=ContractIdentity.from_result(result["formula_contract"]),
            syntax_contract=(None if syntax_contract is None
                             else ContractIdentity.from_result(syntax_contract)),
            limits=Limits.from_result(result["limits"]),
        )


@dataclass(frozen=True)
class ParsedFormula:
    """A parsed MathML document: the Formula wire model and its contract."""

    model: dict
    formula_contract: ContractIdentity

    @classmethod
    def from_result(cls, result):
        """Read the parse result from a wire result, refusing any other shape."""
        if (not isinstance(result, dict) or set(result) != {"model", "formula_contract"}
                or not isinstance(result["model"], dict)
                or not isinstance(result["formula_contract"], dict)):
            raise _malformed("the parse result is malformed")
        return cls(model=result["model"],
                   formula_contract=ContractIdentity.from_result(result["formula_contract"]))


@dataclass(frozen=True)
class SvgResult:
    """The rendered SVG document."""

    svg: str

    @classmethod
    def from_result(cls, result):
        """Read the SVG document from a wire result, refusing any other shape."""
        if (not isinstance(result, dict) or set(result) != {"svg"}
                or not isinstance(result["svg"], str)):
            raise _malformed("the render result is malformed")
        return cls(svg=result["svg"])

    def __bytes__(self):
        return self.svg.encode("utf-8")


@dataclass(frozen=True)
class ErrorDetails:
    """One batch item's typed refusal: code, message, JSON path and stage."""

    code: str
    message: str
    path: str
    stage: str

    @classmethod
    def from_result(cls, result):
        """Read a refusal from a wire item, refusing any other shape."""
        if (not isinstance(result, dict) or set(result) != set(cls.__dataclass_fields__)
                or any(not isinstance(value, str) for value in result.values())):
            raise _malformed("the error details are malformed")
        return cls(**result)


@dataclass(frozen=True)
class BatchOutcome:
    """One batch item's outcome: its typed result, or its typed refusal."""

    ok: bool
    result: Optional[Union[ParsedFormula, SvgResult]]
    error: Optional[ErrorDetails]

    @classmethod
    def from_result(cls, result):
        """Read an outcome from a wire item, refusing any other shape."""
        if not isinstance(result, dict) or "ok" not in result:
            raise _malformed("the batch outcome is malformed")
        if result["ok"] is True and set(result) == {"ok", "result"} and isinstance(result["result"], dict):
            value = result["result"]
            if set(value) == {"svg"}:
                return cls(ok=True, result=SvgResult.from_result(value), error=None)
            if set(value) == {"model", "formula_contract"}:
                return cls(ok=True, result=ParsedFormula.from_result(value), error=None)
        elif result["ok"] is False and set(result) == {"ok", "error"}:
            return cls(ok=False, result=None, error=ErrorDetails.from_result(result["error"]))
        raise _malformed("the batch outcome is malformed")


@dataclass(frozen=True)
class BatchResult:
    """One outcome per batch item, in request order."""

    items: tuple

    @classmethod
    def from_result(cls, result):
        """Read the batch result from a wire result, refusing any other shape."""
        if (not isinstance(result, dict) or set(result) != {"items"}
                or not isinstance(result["items"], list)):
            raise _malformed("the batch result is malformed")
        return cls(items=tuple(BatchOutcome.from_result(item) for item in result["items"]))

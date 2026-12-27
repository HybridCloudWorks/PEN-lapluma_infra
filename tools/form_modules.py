#!/usr/bin/env python3
"""Validate the form modules in contracts/modules (PEN-lapluma_app ADR-021).

A module is one subject area of forms as data: its roles, its questions, the documents its scanner
rules recognize, and the published source of every blank. The app ships the same bytes, so each file
is pinned by SHA-256 here and there.

    python tools/form_modules.py            # validate every module

Standard library only. When jsonschema is installed the JSON Schema is applied as well; the checks
below cover what matters either way, because CI does not install it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MODULES_DIR = ROOT / "contracts/modules"
SCHEMA_PATH = ROOT / "contracts/schemas/form-module.schema.json"

# The adopted bytes of each module. The app repository pins the same digests in
# tests/tools/test_form_modules.py; a module changes in both repositories together.
PINNED_SHA256 = {
    "immigration": "bc5ea0fedd20efd77ee79e6568d5b034a6ba088ce17bf27957498f09979c6bb4",
}

# Relationships every module can use. Kept in step with Relationship.Kind in the app.
SHARED_RELATIONSHIPS = frozenset({"SPOUSE_OF", "PARENT_OF", "CHILD_OF", "SIBLING_OF", "GUARDIAN_OF"})

# A quantified group that is itself quantified, such as (a+)+, can take exponential time on a page of
# recognized text. Module patterns never need one.
NESTED_QUANTIFIER = re.compile(r"\([^()]*[+*][^()]*\)[+*{]")


def load_modules(directory: Path = MODULES_DIR) -> dict[str, dict[str, Any]]:
    return {
        path.stem: json.loads(path.read_text(encoding="utf-8")) for path in sorted(directory.glob("*.json"))
    }


def namespaces(modules: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Blueprint namespace -> the module that owns it."""
    return {ns: module_id for module_id, module in modules.items() for ns in module["namespaces"]}


def _duplicates(values: list[str]) -> list[str]:
    return sorted({value for value in values if values.count(value) > 1})


def validate_module(module_id: str, module: dict[str, Any]) -> list[str]:
    failures: list[str] = []

    def require(condition: bool, message: str) -> None:
        if not condition:
            failures.append(f"module {module_id}: {message}")

    try:
        import jsonschema
    except ImportError:
        pass
    else:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        for error in jsonschema.Draft202012Validator(schema).iter_errors(module):
            location = "/".join(str(part) for part in error.path) or "root"
            failures.append(f"module {module_id} [{location}]: {error.message}")
        if failures:
            return failures

    require(module["moduleId"] == module_id, "file name and moduleId differ")
    require(
        module["dataClass"] != "HEALTH" or module["status"] == "PREVIEW",
        "a HEALTH module must stay PREVIEW until ADR-021's requirements for patient information exist",
    )

    for key, name in (
        ("sources", "sourceId"), ("roles", "code"), ("relationships", "code"),
        ("documentTypes", "code"), ("identifiers", "code"), ("recognizers", "recognizerId"),
        ("packages", "packageCode"),
    ):
        repeated = _duplicates([item[name] for item in module[key]])
        require(not repeated, f"{key} repeats {repeated}")

    sources = {source["sourceId"] for source in module["sources"]}
    for source in module["sources"]:
        require(source["url"].startswith("https://"), f"source {source['sourceId']} is not https")
        require(
            source["reuse"] in {"US_GOVERNMENT_WORK", "AUTHORED_FROM_STANDARD"},
            f"source {source['sourceId']} has no reuse basis",
        )

    relationships = {item["code"]: item for item in module["relationships"]}
    require(
        not (set(relationships) & SHARED_RELATIONSHIPS), "redefines a relationship every module shares"
    )
    for relationship in relationships.values():
        inverse = relationship.get("inverse")
        if inverse is not None:
            require(
                relationships.get(inverse, {}).get("inverse") == relationship["code"],
                f"{relationship['code']} and its inverse {inverse} do not point at each other",
            )

    roles = {role["code"] for role in module["roles"]}
    for role in module["roles"]:
        match = role.get("matchesRelationship")
        require(
            match is None or match in relationships or match in SHARED_RELATIONSHIPS,
            f"role {role['code']} matches unknown relationship {match}",
        )

    identifiers = {item["code"] for item in module["identifiers"]}
    for identifier in module["identifiers"]:
        try:
            re.compile(identifier["pattern"])
        except re.error as error:
            require(False, f"identifier {identifier['code']} has a bad pattern: {error}")
        require(
            not NESTED_QUANTIFIER.search(identifier["pattern"]),
            f"identifier {identifier['code']} nests quantifiers",
        )
    document_types = {item["code"] for item in module["documentTypes"]}
    for recognizer in module["recognizers"]:
        name = recognizer["recognizerId"]
        require(recognizer["documentType"] in document_types, f"recognizer {name} has unknown documentType")
        require(set(recognizer.get("anyIdentifier", [])) <= identifiers, f"recognizer {name} has unknown identifier")
        require(
            any(recognizer.get(key) for key in ("anyText", "anyIdentifier", "mrzDocumentCodes")),
            f"recognizer {name} has nothing to look for",
        )

    used_sources: set[str] = set()
    for package in module["packages"]:
        starter = package.get("starter")
        if starter is None:
            continue
        code = package["packageCode"]
        used_sources |= {starter["sourceId"]} | {f["sourceId"] for f in starter["fields"] if "sourceId" in f}
        require(
            set(starter["requiredRoles"]) | {f["role"] for f in starter["fields"]} <= roles,
            f"{code} names an unknown role",
        )
        require(
            starter["evidenceFallbackRole"] in starter["requiredRoles"],
            f"{code} falls back to a role the case may not have",
        )
        blanks = [f"{field['role']}:{field['canonicalPath']}" for field in starter["fields"]]
        require(not _duplicates(blanks), f"{code} repeats {_duplicates(blanks)}")
        paths = {field["canonicalPath"] for field in starter["fields"]}
        asked = [question["canonicalPath"] for question in starter["questions"]]
        require(set(asked) == paths, f"{code} blanks and questions differ: {sorted(paths ^ set(asked))}")
        require(not _duplicates(asked), f"{code} asks {_duplicates(asked)} twice")
        for question in starter["questions"]:
            for language in ("en", "es"):
                placeholders = re.findall(r"\{[^}]*\}", question["prompt"][language])
                require(placeholders == ["{person}"], f"{code} {question['questionId']} ({language}) must name {{person}} once")
            require(
                (question["inputKind"] == "CHOICE") == bool(question.get("choices")),
                f"{code} {question['questionId']} choices do not match its kind",
            )
    require(used_sources <= sources, f"cites unknown sources {sorted(used_sources - sources)}")
    require(sources <= used_sources, f"lists sources nothing cites: {sorted(sources - used_sources)}")
    return failures


def validate_all(directory: Path = MODULES_DIR, pins: dict[str, str] | None = None) -> list[str]:
    pins = PINNED_SHA256 if pins is None else pins
    modules = load_modules(directory)
    failures: list[str] = []
    if set(modules) != set(pins):
        failures.append(f"module files and pins differ: {sorted(set(modules) ^ set(pins))}")
    for module_id, module in modules.items():
        digest = hashlib.sha256((directory / f"{module_id}.json").read_bytes()).hexdigest()
        if module_id in pins and digest != pins[module_id]:
            failures.append(
                f"module {module_id} no longer matches its adopted digest; change it in both "
                "repositories and update both pins"
            )
        failures.extend(validate_module(module_id, module))
    if failures:
        return failures
    for key, name in (("namespaces", None), ("packages", "packageCode")):
        claimed = [item if name is None else item[name] for m in modules.values() for item in m[key]]
        if _duplicates(claimed):
            failures.append(f"two modules claim the same {key}: {_duplicates(claimed)}")
    return failures


def main() -> int:
    failures = validate_all()
    for failure in failures:
        print(f"ERROR: {failure}", file=sys.stderr)
    if failures:
        return 1
    for module_id, module in load_modules().items():
        starters = [package["starter"] for package in module["packages"] if "starter" in package]
        blanks = sum(len(starter["fields"]) for starter in starters)
        print(f"PASS: {module_id} ({module['status']}): {len(module['packages'])} packages, {blanks} sourced blanks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

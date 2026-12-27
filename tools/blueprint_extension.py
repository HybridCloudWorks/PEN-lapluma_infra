#!/usr/bin/env python3
"""Turn an organization's own form into an ordinary Blueprint (PEN-lapluma_app ADR-021).

An organization's form extends a standard one. Its extension.json says only what is different: its own
questions, wording, what it leaves out, what it requires and the order. This tool combines the two once.
Nothing that fills, reviews or exports a form needs to know an extension was involved.

    python tools/blueprint_extension.py resolve <extension.json>   # write blueprint.json beside it
    python tools/blueprint_extension.py check                      # every committed pair still agrees

Standard library only.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any

try:
    from blueprint_cli import RESERVED_NAMESPACES, BlueprintValidator
except ImportError:
    from tools.blueprint_cli import RESERVED_NAMESPACES, BlueprintValidator

ROOT = Path(__file__).resolve().parents[1]
BLUEPRINTS_DIR = ROOT / "blueprints"
ALLOWED_KEYS = frozenset({
    "$schema", "namespace", "blueprintId", "revision", "title", "issuer", "extends", "sources", "relabel",
    "omit", "require", "sections", "fields", "evidenceRequirements", "order", "syntheticFixtures",
})
REQUIRED_KEYS = ("namespace", "blueprintId", "revision", "title", "issuer", "extends")
# An organization's own questions live here, so they can never be mistaken for a standard one.
OWN_PREFIX = "org."


class ExtensionError(Exception):
    """The extension asks for something an organization's form may not do."""


def _refuse_if(condition: bool, message: str) -> None:
    if condition:
        raise ExtensionError(message)


def _repeats(values: list[str]) -> list[str]:
    return sorted({value for value in values if values.count(value) > 1})


def resolve(extension: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    """The organization's form as a complete Blueprint. Raises ExtensionError, naming the first problem."""
    unknown = sorted(set(extension) - ALLOWED_KEYS)
    _refuse_if(bool(unknown), f"unknown keys {unknown}")
    missing = [key for key in REQUIRED_KEYS if key not in extension]
    _refuse_if(bool(missing), f"missing {missing}")

    base_name = f"{base['namespace']}/{base['blueprintId']}"
    pinned = extension["extends"]
    _refuse_if(pinned.get("blueprint") != base_name, f"extends {pinned.get('blueprint')}, not {base_name}")
    _refuse_if(
        pinned.get("revision") != base["revision"],
        f"pins revision {pinned.get('revision')} of {base_name}, which is now at {base['revision']}; "
        "review what changed, then publish a new revision of this form",
    )
    # ADR-003: an agency's own form is reproduced exactly or not at all.
    _refuse_if(base["accessScope"] != "SHARED_STANDARD", f"{base_name} is not a standard form and cannot be extended")
    _refuse_if(extension["namespace"] in RESERVED_NAMESPACES, f"namespace '{extension['namespace']}' is reserved")

    fields = {field["canonicalPath"]: copy.deepcopy(field) for field in base["fields"]}
    own_sources = {source["sourceId"] for source in extension.get("sources", [])}
    clash = own_sources & {source["sourceId"] for source in base["sources"]}
    _refuse_if(bool(clash), f"redefines sources {sorted(clash)}")

    relabel = {item["canonicalPath"]: item["label"] for item in extension.get("relabel", [])}
    omit, require = extension.get("omit", []), extension.get("require", [])
    named = [item["canonicalPath"] for item in extension.get("relabel", [])]
    for key, paths in (("relabel", named), ("omit", omit), ("require", require)):
        _refuse_if(bool(_repeats(paths)), f"{key} repeats {_repeats(paths)}")
        strangers = [path for path in paths if path not in fields]
        _refuse_if(bool(strangers), f"{key} names {strangers}, which {base_name} does not have")
    both = sorted(set(omit) & (set(require) | set(relabel)))
    _refuse_if(bool(both), f"leaves out {both} and also changes them")

    for path, label in relabel.items():
        fields[path]["standardLabel"] = fields[path]["label"]
        fields[path]["label"] = label
    for path in require:
        _refuse_if("[]" in path, f"cannot require {path}: a list may be empty")
        fields[path]["required"] = True
    for path in omit:
        _refuse_if(bool(fields[path].get("required")), f"cannot leave out {path}, which {base_name} requires")
        del fields[path]
    for path, field in fields.items():
        depends_on = field.get("condition", {}).get("field")
        _refuse_if(depends_on in omit, f"cannot leave out {depends_on}: {path} is only asked because of it")

    for field in extension.get("fields", []):
        path = field["canonicalPath"]
        _refuse_if(not path.startswith(OWN_PREFIX), f"own question {path} must start with '{OWN_PREFIX}'")
        _refuse_if(path in fields, f"adds {path} twice")
        _refuse_if(
            field.get("source", {}).get("sourceId") not in own_sources,
            f"own question {path} must cite one of the organization's own documents",
        )
        fields[path] = copy.deepcopy(field)

    sections = {section["sectionId"]: copy.deepcopy(section) for section in base.get("sections", [])}
    for section in extension.get("sections", []):
        _refuse_if(section["sectionId"] in sections, f"redefines section {section['sectionId']}")
        sections[section["sectionId"]] = copy.deepcopy(section)
    for path, field in fields.items():
        _refuse_if(field.get("sectionId") not in sections, f"{path} is in no section of the form")
    used = {field["sectionId"] for field in fields.values()}
    # A section left with no questions goes too, unless it says something the reader has to see.
    kept = [name for name, section in sections.items() if name in used or section.get("description")]
    order = extension.get("order", kept)
    _refuse_if(sorted(order) != sorted(kept), f"order must list each of {kept} once")
    position = {name: index for index, name in enumerate(order)}

    base_sources = [
        source for source in base["sources"]
        if any(field["source"]["sourceId"] == source["sourceId"] for field in fields.values())
    ]
    return {
        "$schema": base["$schema"],
        "namespace": extension["namespace"],
        "blueprintId": extension["blueprintId"],
        "moduleId": base["moduleId"],
        "revision": extension["revision"],
        "extends": copy.deepcopy(pinned),
        "title": extension["title"],
        "issuer": extension["issuer"],
        "preparationMode": base["preparationMode"],
        "artifactType": base["artifactType"],
        "accessScope": "INSTITUTION_PRIVATE",
        "sources": base_sources + copy.deepcopy(extension.get("sources", [])),
        "sections": [sections[name] for name in order],
        "fields": sorted(fields.values(), key=lambda field: position[field["sectionId"]]),
        "validationRules": copy.deepcopy(base.get("validationRules", [])),
        "evidenceRequirements": copy.deepcopy(
            base["evidenceRequirements"] + extension.get("evidenceRequirements", [])
        ),
        "syntheticFixtures": copy.deepcopy(extension.get("syntheticFixtures", [])),
    }


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def standard_forms(directory: Path = BLUEPRINTS_DIR) -> dict[str, dict[str, Any]]:
    loaded = [_load(path) for path in sorted((directory / "standard").glob("**/blueprint.json"))]
    return {f"{form['namespace']}/{form['blueprintId']}": form for form in loaded}


def resolve_file(path: Path, bases: dict[str, dict[str, Any]]) -> str:
    """The resolved Blueprint as it is committed. Raises ExtensionError when it is not a valid one."""
    extension = _load(path)
    name = extension.get("extends", {}).get("blueprint")
    if name not in bases:
        raise ExtensionError(f"extends unknown standard form {name}")
    try:
        blueprint = resolve(extension, bases[name])
    except KeyError as error:
        raise ExtensionError(f"an entry is missing {error}") from error
    failures = BlueprintValidator().validate_data(blueprint, source_name=str(path))
    if failures:
        raise ExtensionError("; ".join(failures))
    return json.dumps(blueprint, indent=2, ensure_ascii=False) + "\n"


def check_all(directory: Path = BLUEPRINTS_DIR) -> list[str]:
    """Every committed extension still resolves to the Blueprint committed beside it."""
    failures: list[str] = []
    bases = standard_forms(directory)
    for path in sorted(directory.glob("**/extension.json")):
        name = path.relative_to(directory)
        try:
            expected = resolve_file(path, bases)
        except ExtensionError as error:
            failures.append(f"{name}: {error}")
            continue
        target = path.with_name("blueprint.json")
        if not target.is_file() or target.read_text(encoding="utf-8") != expected:
            failures.append(f"{name}: blueprint.json is out of date; run tools/blueprint_extension.py resolve")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="blueprint_extension.py", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("resolve", help="write blueprint.json beside an extension").add_argument("extension")
    commands.add_parser("check", help="check every committed extension")
    args = parser.parse_args(argv)
    if args.command == "check":
        failures = check_all()
    else:
        path, failures = Path(args.extension), []
        try:
            path.with_name("blueprint.json").write_text(resolve_file(path, standard_forms()), encoding="utf-8")
            print(f"Wrote {path.with_name('blueprint.json')}")
        except ExtensionError as error:
            failures = [f"{path}: {error}"]
    for failure in failures:
        print(f"ERROR: {failure}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Form modules (PEN-lapluma_app ADR-021) and the per-field sources they rely on."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from blueprint_cli import BlueprintValidator
from form_modules import MODULES_DIR, load_modules, validate_all, validate_module

ROOT = Path(__file__).resolve().parents[1]


class FormModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = copy.deepcopy(load_modules()["immigration"])

    def failures(self) -> str:
        return "\n".join(validate_module("immigration", self.module))

    def test_the_committed_modules_pass(self) -> None:
        self.assertEqual(validate_all(), [])

    def test_a_changed_module_is_caught_by_its_pin(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "immigration.json"
            path.write_text((MODULES_DIR / "immigration.json").read_text(encoding="utf-8") + "\n", encoding="utf-8")
            self.assertIn("no longer matches its adopted digest", "\n".join(validate_all(Path(scratch))))

    def test_a_blank_nobody_asks_about_is_refused(self) -> None:
        self.module["packages"][0]["starter"]["questions"].pop()
        self.assertIn("blanks and questions differ", self.failures())

    def test_an_unknown_source_is_refused(self) -> None:
        self.module["packages"][0]["starter"]["fields"][0]["sourceId"] = "somewhere"
        self.assertIn("cites unknown sources ['somewhere']", self.failures())

    def test_an_unknown_role_is_refused(self) -> None:
        self.module["packages"][0]["starter"]["fields"][0]["role"] = "NEIGHBOR"
        self.assertIn("unknown role", self.failures())

    def test_a_health_module_cannot_be_switched_on(self) -> None:
        self.module["dataClass"] = "HEALTH"
        self.assertIn("must stay PREVIEW", self.failures())
        self.module["status"] = "PREVIEW"
        self.assertEqual(self.failures(), "")

    def test_a_slow_pattern_is_refused(self) -> None:
        self.module["identifiers"][0]["pattern"] = r"(\d+)+X"
        self.assertIn("nests quantifiers", self.failures())

    def test_one_sided_inverses_are_refused(self) -> None:
        del self.module["relationships"][1]["inverse"]
        self.assertIn("do not point at each other", self.failures())


class FieldSourceTests(unittest.TestCase):
    """A blueprint that declares its sources must account for every field."""

    def setUp(self) -> None:
        path = ROOT / "blueprints/institutional/scholarship-app/blueprint.json"
        self.blueprint = json.loads(path.read_text(encoding="utf-8"))
        self.blueprint["sources"] = [{
            "sourceId": "form", "authority": "Made-up office", "title": "Made-up form",
            "url": "https://example.org/form", "reuse": "ORGANIZATION_OWNED",
        }]
        for number, field in enumerate(self.blueprint["fields"], 1):
            field["source"] = {"sourceId": "form", "location": f"Item {number}"}

    def failures(self) -> str:
        return "\n".join(BlueprintValidator().validate_data(self.blueprint))

    def test_a_fully_sourced_blueprint_passes(self) -> None:
        self.assertEqual(self.failures(), "")

    def test_a_field_without_a_source_is_refused(self) -> None:
        del self.blueprint["fields"][1]["source"]
        self.assertIn("does not say where on its source", self.failures())

    def test_a_field_citing_an_undeclared_source_is_refused(self) -> None:
        self.blueprint["fields"][1]["source"]["sourceId"] = "elsewhere"
        self.assertIn("cites unknown source 'elsewhere'", self.failures())

    def test_a_document_with_no_right_to_reuse_is_refused(self) -> None:
        self.blueprint["sources"][0]["reuse"] = "COPYRIGHTED"
        self.assertIn("cannot be a source", self.failures())


if __name__ == "__main__":
    unittest.main()

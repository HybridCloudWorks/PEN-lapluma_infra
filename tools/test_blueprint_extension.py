"""An organization's own form is a standard one plus what it changed (PEN-lapluma_app ADR-021)."""

from __future__ import annotations

import copy
import json
import unittest
from typing import Any

from blueprint_extension import BLUEPRINTS_DIR, ExtensionError, check_all, resolve, standard_forms

EXAMPLE = BLUEPRINTS_DIR / "institutional/example-clinic-intake/extension.json"


class BlueprintExtensionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.forms = standard_forms()
        self.base = self.forms["health/patient-intake"]
        self.extension = json.loads(EXAMPLE.read_text(encoding="utf-8"))

    def resolved(self) -> dict[str, dict[str, Any]]:
        return {field["canonicalPath"]: field for field in resolve(self.extension, self.base)["fields"]}

    def refused(self, message: str) -> None:
        with self.assertRaises(ExtensionError) as caught:
            resolve(self.extension, self.base)
        self.assertIn(message, str(caught.exception))

    def test_the_committed_example_is_up_to_date(self) -> None:
        self.assertEqual(check_all(), [])

    def test_shared_questions_keep_their_meaning(self) -> None:
        standard = {field["canonicalPath"]: field for field in self.base["fields"]}
        for path, field in self.resolved().items():
            if path.startswith("org."):
                continue
            with self.subTest(path=path):
                for key in ("type", "source", "sectionId", "maxLength", "condition", "attributedRole"):
                    self.assertEqual(field.get(key), standard[path].get(key))

    def test_its_own_wording_keeps_the_standard_one_beside_it(self) -> None:
        field = self.resolved()["health.visit.reason"]
        self.assertEqual(field["label"], "What brings you in today?")
        self.assertEqual(field["standardLabel"], "Reason for the visit")

    def test_the_result_is_private_and_says_what_it_came_from(self) -> None:
        form = resolve(self.extension, self.base)
        self.assertEqual(form["accessScope"], "INSTITUTION_PRIVATE")
        self.assertEqual(form["extends"], {"blueprint": "health/patient-intake", "revision": 1})
        self.assertEqual(form["moduleId"], "health")

    def test_the_standard_form_is_not_changed(self) -> None:
        before = copy.deepcopy(self.base)
        resolve(self.extension, self.base)
        self.assertEqual(self.base, before)

    def test_a_required_question_cannot_be_left_out(self) -> None:
        self.extension["omit"].append("person.birth.date")
        self.refused("cannot leave out person.birth.date")

    def test_a_question_others_depend_on_cannot_be_left_out(self) -> None:
        self.extension["omit"].append("health.insurance.status")
        self.refused("cannot leave out health.insurance.status")

    def test_an_added_question_cannot_pose_as_a_standard_one(self) -> None:
        self.extension["fields"][0]["canonicalPath"] = "person.birth.date"
        self.refused("must start with 'org.'")

    def test_an_added_question_must_cite_the_organizations_document(self) -> None:
        self.extension["fields"][0]["source"]["sourceId"] = "uscdi"
        self.refused("must cite one of the organization's own documents")

    def test_a_standard_source_cannot_be_redefined(self) -> None:
        self.extension["sources"][0]["sourceId"] = "uscdi"
        self.refused("redefines sources ['uscdi']")

    def test_a_new_edition_of_the_standard_never_applies_by_itself(self) -> None:
        self.base["revision"] = 2
        self.refused("which is now at 2")

    def test_an_official_form_cannot_be_extended(self) -> None:
        self.base["accessScope"] = "SHARED_OFFICIAL"
        self.refused("is not a standard form")

    def test_a_shared_namespace_cannot_be_taken(self) -> None:
        self.extension["namespace"] = "health"
        self.refused("is reserved")

    def test_unknown_keys_and_questions_are_refused(self) -> None:
        self.extension["require"] = ["person.shoe.size"]
        self.refused("person.shoe.size")
        self.extension["overrideTypes"] = {}
        self.refused("unknown keys ['overrideTypes']")

    def test_an_added_question_needs_a_section(self) -> None:
        self.extension["fields"][0]["sectionId"] = "nowhere"
        self.refused("in no section")

    def test_required_statements_stay_on_the_records_release(self) -> None:
        release = self.forms["health/records-release"]
        extension = {
            "namespace": "example_clinic", "blueprintId": "release", "revision": 1, "title": "Release",
            "issuer": "Made-up clinic", "extends": {"blueprint": "health/records-release", "revision": 1},
        }
        rights = [section for section in resolve(extension, release)["sections"] if section["sectionId"] == "rights"]
        self.assertEqual(rights, [section for section in release["sections"] if section["sectionId"] == "rights"])
        extension["order"] = ["patient", "sharing", "signature"]
        with self.assertRaises(ExtensionError):
            resolve(extension, release)


if __name__ == "__main__":
    unittest.main()

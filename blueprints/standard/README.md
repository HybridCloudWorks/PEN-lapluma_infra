# Standard forms

Forms Foliocliq wrote from published sources, for subjects where no single official form exists. An
institution sees one only when it is granted, and can extend it with its own questions
([ADR-021](https://github.com/HybridCloudWorks/PEN-lapluma_app/blob/main/docs/wiki/adr/ADR-021-shared-tools-and-form-modules.md)).

`contracts/modules/<module>.json` holds the questions. Each blueprint here holds the form. CI checks that
the two agree.

## Health

**Preview only. Do not use these with real patient information.** ADR-021 lists what has to exist first.
Everything in the fixtures is made up.

| Form | Built from | Why this one | Right to use it |
|---|---|---|---|
| `patient-intake` | [USCDI Version 7, July 2026](https://isp.healthit.gov/sites/default/files/2026-07/USCDI-Version-7-July-2026.pdf), from HHS | We found no official US intake form. USCDI is the federal list of data that health record systems exchange, so an answer has a known place to go | Our own form. It uses the standard's data elements |
| `medicine-list` | [Form FDA 3664, My Medicine Record](https://www.fda.gov/media/73856/download) | It is official, written for patients, and useful at nearly every visit | [FDA's website policy](https://www.fda.gov/about-fda/about-website/website-policies) puts its content in the public domain unless marked otherwise |
| `records-release` | [45 CFR 164.508(c)](https://www.ecfr.gov/current/title-45/subtitle-A/subchapter-C/part-164/subpart-E/section-164.508) | The federal rule lists exactly what a valid permission has to contain | Our own form. The rule is federal law |

Left out on purpose:

- **CMS-1500** (professional claims). The committee that maintains it publishes under an American Medical
  Association copyright notice, and we found no permission to reproduce it.
- **UB-04** (hospital claims). Using its content needs a license from the American Hospital Association.

Before these are used:

- A lawyer or compliance professional has to review `records-release`, above all the "Your rights" text.
  States can require more, and substance use disorder records have their own federal rule (42 CFR Part 2).
- Someone who runs a clinic's front desk should try `patient-intake`. The standard says what the data is,
  not which questions a clinic needs first.
- The Spanish needs a professional medical translator.

The forms collect and never interpret. They have no scores, no warnings and no advice. A signature is
always the patient's or their representative's to give.

**Medicines, conditions and allergies repeat.** The interview asks one question for one answer, so those
lists are on the form but not in the interview yet.

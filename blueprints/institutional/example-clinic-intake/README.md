# Worked example: a clinic's own form

**Example Riverside Clinic is made up.** So is its form.

The clinic has a one-page "New patient form" with 15 lines. Twelve of them are already on our
[patient intake](../../standard/health/patient-intake/blueprint.json). The clinic adds three.

`extension.json` is what the clinic writes. `blueprint.json` is the finished form that
`tools/blueprint_extension.py` makes from it. CI fails if the two ever disagree.

| Line on the clinic's form | Standard question | What the clinic did |
|---|---|---|
| 1. What brings you in today? | Reason for the visit | Its own wording, asked first |
| 2. Last name, first name, middle initial | Last name, First name, Middle name or initial | Nothing |
| 3. Date of birth, sex | Date of birth, Sex | Nothing |
| 4. Language, interpreter, help you need | Preferred language, Interpreter needed, Support needed for the visit | Nothing |
| 5. Address, best phone, email | Current address, Phone number, Email address | "Best phone number", now required |
| 6. May we leave a voicemail? | | **Added**, required |
| 7. Emergency contact | Name of the person to contact | Its own wording |
| 8. Relationship and phone of that person | Relationship to the patient, How to reach them | Nothing |
| 9. Do you have insurance? | Has health insurance | Nothing |
| 10. Insurance company, member ID, group number | Insurance company, Member ID, Group number | Nothing |
| 11. Medicines you take | Medicine, How much, How and when it is taken | Nothing |
| 12. Allergies | Medicine, food or other substance, What happened | Nothing |
| 13. Health conditions | Condition | Nothing |
| 14. Best time for appointments | | **Added** |
| 15. How did you hear about us? | | **Added** |
| Not on the clinic's form | Previous name, When a condition began, Relationship to the policy holder | Left out |

Because the shared questions mean the same thing on both forms, an answer given on the standard intake is
the right answer here too. Filling this form from saved answers is app work that has not been done.

What the clinic cannot do: change what a standard question means, leave out the reason for the visit,
the name or the date of birth, or publish for anyone but itself. The tool refuses and says why.

The visual editor planned for later will write this same `extension.json`.

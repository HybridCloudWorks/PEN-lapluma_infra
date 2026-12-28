#!/usr/bin/env python3
"""Tests for the demo cleanup tool. No test runs a cloud command: `gcloud` and `az` are played by
`FakeClouds`, which answers from a small made-up estate and forgets what it is told to delete."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import cleanup_cloud
from cleanup_cloud import AZURE_ORDER, GCP_ORDER, Azure, CleanupError, Cloud, Google, Item, environment, load_target, main

STAGING = "project-27d49bcd-4a1d-4d7a-8a7"
SUBSCRIPTION = "00000000-0000-0000-0000-000000000001"
SERVICES = "apigateway run pubsub storage sqladmin secretmanager artifactregistry compute servicenetworking iam monitoring".split()


class FakeClouds:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.fail: dict[str, str] = {}
        self.services = [f"{name}.googleapis.com" for name in SERVICES] + [f"lp-gateway-api-staging-1x2y.apigateway.{STAGING}.cloud.goog"]
        self.state = "ACTIVE"
        self.gone: set[str] = set()
        self.lists = {
            "auth list": [{"account": "owner@example.com", "status": "ACTIVE"}, {"account": "other@example.com", "status": ""}],
            "projects list": [{"projectId": STAGING}],
            "api-gateway gateways list": [{"name": "projects/p/locations/us-central1/gateways/lp-gateway-staging"}],
            "api-gateway apis list": [{"name": "projects/p/locations/global/apis/lp-gateway-api-staging"}],
            "api-gateway api-configs list": [{"name": "projects/p/locations/global/apis/a/configs/lp-cfg-staging-1"}],
            "monitoring policies list": [{"name": "projects/p/alertPolicies/77", "displayName": "Cloud Run 5xx Errors Spike (staging)"}],
            "run services list": [{"metadata": {"name": "lp-core-api-staging", "labels": {"cloud.googleapis.com/location": "us-central1"}}}],
            "run jobs list": [{"metadata": {"name": "lp-db-migration-staging", "labels": {"cloud.googleapis.com/location": "us-central1"}}}],
            "pubsub subscriptions list": [{"name": "projects/p/subscriptions/lp-process-worker-sub-staging"}],
            "pubsub topics list": [{"name": "projects/p/topics/lp-document-uploaded-staging"}],
            "storage buckets list": [{"name": f"lp-documents-staging-{STAGING}", "soft_delete_policy": {"retentionDurationSeconds": "604800"}}],
            "sql instances list": [{"name": "lp-postgres-staging-9f5d4205", "settings": {}}],
            "secrets list": [{"name": "projects/1/secrets/lp-db-password-staging"}],
            "artifacts repositories list": [{"name": "projects/p/locations/us-central1/repositories/lapluma-services-staging"}],
            "compute networks list": [{"name": "lp-vpc-staging"}, {"name": "default"}],
            "services vpc-peerings list": [{"service": "services/servicenetworking.googleapis.com"}],
            "compute networks subnets list": [{"name": "lp-snet-staging", "region": "https://x/regions/us-central1"}, {"name": "default", "region": "x/us-central1"}],
            "compute addresses list": [{"name": "lp-sql-range-staging"}],
            "compute instances list": [],
            "compute disks list": [],
            "iam service-accounts list": [
                {"email": f"lp-core-api-staging@{STAGING}.iam.gserviceaccount.com"},
                {"email": f"lp-deployer-staging@{STAGING}.iam.gserviceaccount.com"},
                {"email": "832133379721-compute@developer.gserviceaccount.com"},
            ],
            "iam workload-identity-pools list": [{"name": "projects/1/locations/global/workloadIdentityPools/gh-pool-staging", "state": "ACTIVE"}],
        }
        self.bindings = [
            {"role": "roles/cloudsql.client", "members": [f"serviceAccount:lp-core-api-staging@{STAGING}.iam.gserviceaccount.com", "user:owner@example.com"]},
            {"role": "roles/run.viewer", "members": [f"deleted:serviceAccount:lp-old-api@{STAGING}.iam.gserviceaccount.com?uid=9"]},
            {"role": "roles/editor", "members": [f"serviceAccount:lp-deployer-staging@{STAGING}.iam.gserviceaccount.com"]},
        ]
        self.groups = [
            {"name": "rg-lapluma-dev", "location": "southcentralus", "tags": {"system": "lapluma"}},
            {"name": "rg-website-prod", "location": "eastus", "tags": {"system": "website"}},
            {"name": "lapluma-notes", "location": "eastus", "tags": None},
        ]
        self.deleted_vaults = [
            {"name": "kv-lapluma-abc123", "properties": {"location": "southcentralus", "purgeProtectionEnabled": True, "scheduledPurgeDate": "2027-03-01"}},
            {"name": "kv-lapluma-def456", "properties": {"location": "southcentralus"}},
            {"name": "kv-website", "properties": {"location": "eastus"}},
        ]

    def __call__(self, command: list[str]) -> tuple[int, str, str]:
        self.commands.append(command)
        words = [part for part in command[1:] if not part.startswith("-")]
        text = " ".join(words)
        for start, error in self.fail.items():
            if text.startswith(start):
                return 1, "", error
        if command[0] == "gcloud":
            return self.gcloud(command, words, text)
        return self.az(command, text)

    def answer(self, value: object) -> tuple[int, str, str]:
        return 0, json.dumps(value), ""

    def gcloud(self, command: list[str], words: list[str], text: str) -> tuple[int, str, str]:
        if text.startswith("projects describe"):
            if words[2] != STAGING:
                return 1, "", "The caller does not have permission"
            return self.answer({"projectId": STAGING, "projectNumber": "832133379721", "lifecycleState": self.state})
        if text == "services list":
            return self.answer([{"config": {"name": name}} for name in self.services])
        if text.startswith("projects get-iam-policy"):
            return self.answer({"bindings": self.bindings})
        if text in self.lists:
            return self.answer([entry for entry in self.lists[text] if self.name_of(entry) not in self.gone])
        if text.startswith("projects delete"):
            self.state = "DELETE_REQUESTED"
        elif text.startswith("projects remove-iam-policy-binding"):
            member = next(part.split("=", 1)[1] for part in command if part.startswith("--member="))
            for binding in self.bindings:
                binding["members"] = [entry for entry in binding["members"] if entry != member]
        elif text.startswith("storage rm"):
            self.gone.add(words[2].removeprefix("gs://"))
        elif text.startswith("services vpc-peerings delete"):
            self.gone.add("servicenetworking.googleapis.com")
        elif "delete" in words:
            self.gone.add(words[words.index("delete") + 1])
        else:
            raise AssertionError(f"unexpected command: {command}")
        return 0, "", ""

    @staticmethod
    def name_of(entry: dict) -> str:
        name = entry.get("name") or entry.get("email") or entry.get("service") or entry.get("account") or entry.get("projectId") or entry["metadata"]["name"]
        return name if "@" in name else name.rsplit("/", 1)[-1]

    def az(self, command: list[str], text: str) -> tuple[int, str, str]:
        if text.startswith("account show"):
            return self.answer({"id": SUBSCRIPTION, "name": "Demo"})
        if text.startswith("group list"):
            return self.answer(self.groups)
        if text.startswith("resource list"):
            return self.answer([{"type": "Microsoft.OperationalInsights/workspaces", "name": "log-lapluma-dev"}])
        if text.startswith("lock list"):
            return self.answer([])
        if text.startswith("keyvault list-deleted"):
            return self.answer(self.deleted_vaults if "vault" in command else [])
        if text.startswith("group delete"):
            self.groups = [group for group in self.groups if group["name"] != command[command.index("--name") + 1]]
        elif text.startswith("keyvault purge"):
            self.deleted_vaults = [vault for vault in self.deleted_vaults if vault["name"] != command[command.index("--name") + 1]]
        else:
            raise AssertionError(f"unexpected command: {command}")
        return 0, "", ""

    @property
    def changes(self) -> list[list[str]]:
        return [command for command in self.commands if not Cloud.verb(command)]


class CleanupTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeClouds()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.plan = self.folder / "plan.json"

    def run_tool(self, *arguments: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(list(arguments), Cloud(self.fake))
        return code, out.getvalue()

    def preview(self, *arguments: str) -> tuple[int, str]:
        return self.run_tool("preview", "--target", "lapluma", "--project", STAGING, "--plan", str(self.plan), *arguments)

    def phrase(self, output: str) -> str:
        found = re.search(r'--confirm "([^"]+)"', output)
        assert found, output
        return found.group(1)

    def delete(self, confirm: str) -> tuple[int, str]:
        return self.run_tool("delete", "--plan", str(self.plan), "--confirm", confirm, "--report", str(self.folder / "report.md"))

    def planned(self) -> set[str]:
        return {entry["name"] for entry in json.loads(self.plan.read_text())["delete"]}


class PreviewTests(CleanupTestCase):
    def test_preview_changes_nothing(self) -> None:
        code, output = self.preview("--azure-subscription", SUBSCRIPTION)
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.changes, [])
        self.assertIn("nothing was changed", output)

    def test_no_command_means_preview(self) -> None:
        self.run_tool("--target", "lapluma", "--project", STAGING, "--plan", str(self.plan))
        self.assertEqual(self.fake.changes, [])
        self.assertTrue(self.plan.exists())

    def test_the_default_target_is_the_current_name_and_leaves_the_old_projects_alone(self) -> None:
        self.run_tool("preview", "--plan", str(self.plan))
        asked = {command[3] for command in self.fake.commands if command[1:3] == ["projects", "describe"]}
        self.assertEqual(asked, {"foliocliq-dev", "foliocliq-staging", "foliocliq-pilot"})

    def test_every_name_the_terraform_makes_is_one_the_tool_would_delete(self) -> None:
        """A resource renamed or added in Terraform without telling the cleanup tool fails here."""
        target = load_target("foliocliq")["gcp"]
        patterns = target["resourceNames"] + target["deployIdentityNames"]
        attribute = re.compile(r'^\s*(?:name|account_id|repository_id|secret_id|api_id|gateway_id|workload_identity_pool_id)\s*=\s*"([^"]+)"', re.M)
        block = re.compile(r'^resource "(google_[a-z0-9_]+)" "[^"]+" \{\n(.*?)^\}', re.M | re.S)
        # Inside something else that goes with them.
        nested = {"google_sql_database", "google_sql_user", "google_iam_workload_identity_pool_provider"}
        checked = 0
        for path in (cleanup_cloud.ROOT / "infra" / "terraform").rglob("*.tf"):
            for kind, body in block.findall(path.read_text(encoding="utf-8")):
                if kind in nested:
                    continue
                # Only the resource's own attributes, not those of blocks inside it.
                own = "\n".join(line for line in body.splitlines() if re.match(r"^  \S", line))
                for name in attribute.findall(own):
                    checked += 1
                    self.assertTrue(cleanup_cloud.matches(patterns, name.replace("${var.environment}", "staging")), f"{path.name}: {kind} {name}")
        self.assertGreater(checked, 20)

    def test_lists_every_kind_the_terraform_makes(self) -> None:
        self.preview()
        kinds = {entry["kind"] for entry in json.loads(self.plan.read_text())["delete"]}
        self.assertEqual(kinds, set(GCP_ORDER) - {"project", "identity pool"})

    def test_deploy_identity_stays_unless_asked_for(self) -> None:
        self.preview()
        self.assertFalse([name for name in self.planned() if "deployer" in name or "gh-pool" in name])
        self.preview("--include-identity")
        self.assertTrue([name for name in self.planned() if "deployer" in name])
        self.assertIn("gh-pool-staging", self.planned())

    def test_other_peoples_things_are_reported_and_never_planned(self) -> None:
        self.fake.lists["storage buckets list"].append({"name": "saul-website-backup"})
        _, output = self.preview()
        self.assertNotIn("saul-website-backup", self.planned())
        self.assertIn("saul-website-backup", output.split("## Not ours")[1].split("##")[0])

    def test_people_keep_their_roles(self) -> None:
        self.preview("--include-identity")
        self.assertFalse([name for name in self.planned() if name.startswith("user:")])

    def test_leftover_grants_of_deleted_accounts_are_found(self) -> None:
        self.preview()
        self.assertTrue([name for name in self.planned() if name.startswith("deleted:serviceAccount:lp-old-api")])

    def test_a_service_that_is_off_is_never_asked(self) -> None:
        self.fake.services.remove("sqladmin.googleapis.com")
        self.preview()
        self.assertFalse([command for command in self.fake.commands if "sql" in command])

    def test_a_project_already_deleted_is_reported_as_lingering(self) -> None:
        self.fake.state = "DELETE_REQUESTED"
        code, output = self.preview()
        self.assertEqual(code, 0)
        self.assertIn("30 days", output.split("## Lingers")[1])
        self.assertEqual(self.planned(), set())

    def test_signed_out_stops_instead_of_finding_nothing(self) -> None:
        self.fake.fail["projects describe"] = "reason: CREDENTIALS_MISSING"
        code, output = self.preview()
        self.assertEqual(code, 2)
        self.assertIn("gcloud auth login", output)

    def test_unreadable_places_are_not_called_empty(self) -> None:
        code, output = self.run_tool("preview", "--target", "lapluma", "--plan", str(self.plan))
        self.assertEqual(code, 0)
        self.assertIn("may be incomplete", output)
        self.assertIn("Signed in to Google Cloud as owner@example.com, which can see 1 project.", output)

    def test_seeing_nothing_is_not_called_finding_nothing(self) -> None:
        self.fake.fail["projects list"] = "PERMISSION_DENIED"
        code, output = self.run_tool("preview", "--target", "lapluma", "--project", "lapluma-dev-gcp", "--plan", str(self.plan))
        self.assertEqual(code, 3)
        self.assertIn("says nothing about what exists", output)
        self.assertNotIn("Found nothing", output)
        self.assertIn("which can't list projects", output)

    def test_a_failed_listing_stops_the_preview(self) -> None:
        self.fake.fail["sql instances list"] = "PERMISSION_DENIED"
        self.assertEqual(self.preview()[0], 2)
        self.assertFalse(self.plan.exists())

    def test_projects_outside_the_list_are_refused(self) -> None:
        code, output = self.run_tool("preview", "--project", "someone-elses-project", "--plan", str(self.plan))
        self.assertEqual(code, 2)
        self.assertEqual(self.fake.commands, [])
        self.assertIn("refused", output)


class ProjectScopeTests(CleanupTestCase):
    def test_a_project_with_only_our_things_can_go_whole(self) -> None:
        self.preview("--scope", "project")
        self.assertEqual(self.planned(), {STAGING})

    def test_one_foreign_thing_blocks_it(self) -> None:
        for noun in ("storage buckets list", "compute instances list", "monitoring policies list", "iam workload-identity-pools list"):
            with self.subTest(noun=noun):
                self.fake = FakeClouds()
                self.fake.lists[noun].append({"name": "not-ours"})
                _, output = self.preview("--scope", "project")
                self.assertEqual(self.planned(), set())
                self.assertIn("NOT offered", output)
                self.assertIn("aren't ours", output)

    def test_an_unexpected_service_blocks_it(self) -> None:
        self.fake.services.append("aiplatform.googleapis.com")
        _, output = self.preview("--scope", "project")
        self.assertEqual(self.planned(), set())
        self.assertIn("aiplatform", output)
        self.assertIn("can't look inside", output)

    def test_the_trace_intake_service_does_not_block_it(self) -> None:
        self.fake.services.append("telemetry.googleapis.com")
        self.preview("--scope", "project")
        self.assertEqual(self.planned(), {STAGING})

    def test_delete_whole_project(self) -> None:
        _, output = self.preview("--scope", "project")
        code, _ = self.delete(self.phrase(output))
        self.assertEqual(code, 0)
        self.assertEqual([command[1:4] for command in self.fake.changes], [["projects", "delete", STAGING]])


class DeleteTests(CleanupTestCase):
    def test_a_wrong_phrase_deletes_nothing(self) -> None:
        self.preview()
        for wrong in ("", "yes", "DELETE", "DELETE 1 lapluma 00000000"):
            self.assertEqual(self.delete(wrong)[0], 2)
        self.assertEqual(self.fake.changes, [])

    def test_a_new_resource_since_the_preview_stops_it(self) -> None:
        _, output = self.preview()
        self.fake.lists["secrets list"].append({"name": "projects/1/secrets/lp-new"})
        code, answer = self.delete(self.phrase(output))
        self.assertEqual(code, 2)
        self.assertIn("new: secret lp-new", answer)
        self.assertEqual(self.fake.changes, [])

    def test_an_edited_plan_stops_it(self) -> None:
        _, output = self.preview()
        plan = json.loads(self.plan.read_text())
        plan["delete"].pop()
        self.plan.write_text(json.dumps(plan))
        self.assertEqual(self.delete(self.phrase(output))[0], 2)
        self.assertEqual(self.fake.changes, [])

    def test_deletes_exactly_the_plan_in_order_and_reports(self) -> None:
        _, output = self.preview("--azure-subscription", SUBSCRIPTION)
        planned = json.loads(self.plan.read_text())["delete"]
        code, _ = self.delete(self.phrase(output))
        self.assertEqual(code, 0)
        self.assertEqual(len(self.fake.changes), len(planned))
        gcp = [command for command in self.fake.changes if command[0] == "gcloud"]
        text = [" ".join(command) for command in gcp]

        def at(piece: str) -> int:
            return next(index for index, line in enumerate(text) if piece in line)

        self.assertLess(at("gateways delete"), at("api-configs delete"))
        self.assertLess(at("api-configs delete"), at("apis delete"))
        self.assertLess(at("sql instances delete"), at("vpc-peerings delete"))
        self.assertLess(at("vpc-peerings delete"), at("addresses delete"))
        self.assertLess(at("subnets delete"), at("networks delete"))
        report = (self.folder / "report.md").read_text(encoding="utf-8")
        self.assertIn("Deleted: ", report)
        self.assertIn("LaPluma Staging enterprise application", report)

    def test_a_refused_delete_is_reported_and_the_rest_goes_on(self) -> None:
        _, output = self.preview()
        self.fake.fail["services vpc-peerings delete"] = "Producer services are still using this connection"
        code, _ = self.delete(self.phrase(output))
        self.assertEqual(code, 1)
        report = (self.folder / "report.md").read_text(encoding="utf-8")
        self.assertIn("FAILED", report)
        self.assertIn("still using", report)
        self.assertTrue([command for command in self.fake.changes if "service-accounts" in command])

    def test_verify_tells_gone_from_cannot_tell(self) -> None:
        _, output = self.preview()
        self.delete(self.phrase(output))
        self.assertEqual(self.run_tool("verify", "--plan", str(self.plan))[0], 0)
        self.fake.fail["projects describe"] = "PERMISSION_DENIED"
        code, answer = self.run_tool("verify", "--plan", str(self.plan))
        self.assertEqual(code, 1)
        self.assertIn("CAN'T TELL", answer)
        self.assertNotIn("Gone:", answer)


class AzureTests(CleanupTestCase):
    def azure(self) -> tuple[int, str]:
        return self.run_tool("preview", "--target", "lapluma", "--no-gcp", "--azure-subscription", SUBSCRIPTION, "--plan", str(self.plan))

    def test_only_groups_with_both_tag_and_name(self) -> None:
        _, output = self.azure()
        self.assertEqual(self.planned(), {"rg-lapluma-dev", "kv-lapluma-def456"})
        self.assertIn("lapluma-notes", output.split("## Not ours")[1].split("##")[0])
        self.assertNotIn("rg-website-prod", output)

    def test_purge_protected_vault_is_reported_with_its_date(self) -> None:
        _, output = self.azure()
        self.assertIn("2027-03-01", output.split("## Lingers")[1])

    def test_a_subscription_given_by_name_is_refused(self) -> None:
        code, _ = self.run_tool("preview", "--no-gcp", "--azure-subscription", "Demo", "--plan", str(self.plan))
        self.assertEqual(code, 2)


class GuardTests(unittest.TestCase):
    def test_a_quota_project_set_on_this_computer_is_ignored(self) -> None:
        with patch.dict("os.environ", {"CLOUDSDK_BILLING_QUOTA_PROJECT": "some-other-project"}):
            self.assertEqual(environment()["CLOUDSDK_BILLING_QUOTA_PROJECT"], "LEGACY")

    def test_nothing_changes_before_arming(self) -> None:
        fake = FakeClouds()
        with self.assertRaises(CleanupError):
            Cloud(fake).change(["gcloud", "projects", "delete", STAGING])
        self.assertEqual(fake.commands, [])

    def test_read_refuses_anything_that_is_not_a_read(self) -> None:
        fake = FakeClouds()
        for command in (["gcloud", "projects", "delete", STAGING], ["az", "group", "delete", "--name", "x"], ["gcloud", "services", "enable", "run.googleapis.com"]):
            with self.assertRaises(CleanupError):
                Cloud(fake).read(command)
        self.assertEqual(fake.commands, [])

    def test_every_kind_has_a_delete_command_inside_its_own_scope(self) -> None:
        for cloud, kinds, build in (("gcp", GCP_ORDER, Google.command), ("azure", AZURE_ORDER, Azure.command)):
            for kind in kinds:
                command = build(Item(cloud, "the-scope", kind, "the-scope" if kind == "project" else "the-name", extra="x"))
                self.assertTrue(any("the-scope" in part for part in command), command)

    def test_no_entra_command_exists(self) -> None:
        source = Path(cleanup_cloud.__file__).read_text(encoding="utf-8")
        self.assertNotRegex(source, r'"az", "(ad|rest)"')
        self.assertNotIn("graph.microsoft.com", source)

    def test_targets_never_match_the_shared_tenant_or_website(self) -> None:
        for name in json.loads(cleanup_cloud.TARGETS_FILE.read_text(encoding="utf-8"))["targets"]:
            target = load_target(name)
            patterns = target["gcp"]["resourceNames"] + target["gcp"]["deployIdentityNames"] + target["azure"]["softDeletedNames"]
            for other in ("hybridcloudworks", "hcw-website", "website-prod", "default", "lpsomething"):
                self.assertFalse(cleanup_cloud.matches(patterns, other), other)


if __name__ == "__main__":
    unittest.main()

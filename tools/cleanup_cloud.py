#!/usr/bin/env python3
"""Find, and only on request delete, this product's demo resources in Google Cloud and Azure.

Three commands, in order:

  preview  Reads what exists, changes nothing, prints it, and saves a plan file. This is the default.
  delete   Deletes exactly what a plan file lists, after the owner types that plan's phrase.
  verify   Reads again and reports what is gone, what is left, and what lingers after a delete.

What keeps it safe:

  - It only looks inside the projects and subscriptions named in infra/cleanup/targets.json or, for
    Azure, on the command line. It only deletes names that file matches. Anything else it finds in
    a named project is reported and left alone.
  - Every cloud command goes through one of two methods. `read` refuses any command that is not a
    known read. `change` refuses everything until `delete` has checked the plan and the phrase.
  - `delete` takes a new inventory first. If anything appeared or disappeared since the preview,
    it stops, because the owner approved a different list.
  - It has no Microsoft Entra command at all. Entra items are printed for the owner.

It signs in to nothing. It uses whatever account `gcloud` and `az` are already signed in with.
Standard library only, like every other tool here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
TARGETS_FILE = ROOT / "infra" / "cleanup" / "targets.json"
PLAN_VERSION = 1

GROUP_RESOURCE = "resource"
GROUP_IDENTITY = "deploy identity"

# Deleted in this order: a gateway before its config, a subscription before its topic, the database
# before the network it sits on.
GCP_ORDER = (
    "api gateway",
    "api gateway config",
    "api gateway api",
    "alert policy",
    "cloud run service",
    "cloud run job",
    "pubsub subscription",
    "pubsub topic",
    "storage bucket",
    "sql instance",
    "secret",
    "artifact repository",
    "vpc peering",
    "address range",
    "subnet",
    "network",
    "role grant",
    "service account",
    "identity pool",
    "project",
)
AZURE_ORDER = ("resource group", "deleted key vault", "deleted managed hsm")

# Google makes these in every project. They are neither ours nor a sign of someone else's work.
GOOGLE_DEFAULTS = (
    re.compile(r"^default$"),
    re.compile(r"-compute@developer\.gserviceaccount\.com$"),
    re.compile(r"@appspot\.gserviceaccount\.com$"),
    re.compile(r"_cloudbuild$"),
)

# Services this product turns on, plus the ones Google turns on in a new project. Anything else in
# a project means something this tool cannot see may live there, so the project is not deletable.
EXPECTED_SERVICES = frozenset(
    f"{name}.googleapis.com"
    for name in (
        "analyticshub apigateway artifactregistry bigquery bigqueryconnection bigquerydatapolicy "
        "bigquerydatatransfer bigquerymigration bigqueryreservation bigquerystorage cloudapis "
        "cloudasset cloudresourcemanager cloudtrace compute containerregistry dataform dataplex "
        "datastore iam iamcredentials logging monitoring oslogin pubsub run secretmanager "
        "servicecontrol servicemanagement servicenetworking serviceusage sql-component sqladmin "
        "storage storage-api storage-component sts telemetry vpcaccess"
    ).split()
)


class CleanupError(Exception):
    """A safety rule or a cloud command said no."""


class NotReady(CleanupError):
    """gcloud or az is missing or signed out, so nothing it says can be trusted."""


# ---------------------------------------------------------------------------------------------
# Running gcloud and az
# ---------------------------------------------------------------------------------------------
READ_VERBS = frozenset({"list", "describe", "get-iam-policy", "show", "list-deleted"})
CHANGE_VERBS = frozenset({"delete", "rm", "purge", "remove-iam-policy-binding", "create", "update", "enable", "disable", "set"})
SIGNED_OUT = re.compile(r"CREDENTIALS_MISSING|gcloud auth login|az login|No active account|do not currently have an active account", re.I)
NOT_FOUND = re.compile(r"NOT_FOUND|not found|does not exist|could not be found|ResourceGroupNotFound", re.I)

Execute = Callable[[list[str]], "tuple[int, str, str]"]


def execute(command: list[str]) -> tuple[int, str, str]:
    # shutil.which finds gcloud.cmd and az.cmd on Windows, which subprocess does not do by itself.
    program = shutil.which(command[0])
    if program is None:
        return 127, "", f"{command[0]} is not installed or not on PATH"
    done = subprocess.run([program, *command[1:]], capture_output=True, text=True, encoding="utf-8", check=False, env=environment())
    return done.returncode, done.stdout, done.stderr


def environment() -> dict[str, str]:
    """gcloud can be set to charge every call to one project (billing/quota_project). If this account
    can't use that project, every other project looks unreachable too, so the setting is ignored here."""
    return {**os.environ, "CLOUDSDK_BILLING_QUOTA_PROJECT": "LEGACY"}


class Cloud:
    """The only place a cloud command is run."""

    def __init__(self, run: Execute = execute) -> None:
        self._run = run
        self._armed = False

    @staticmethod
    def verb(command: Iterable[str]) -> str:
        words = []
        for part in command:
            if part.startswith("-"):
                break
            words.append(part)
        if CHANGE_VERBS.intersection(words):
            return ""
        return next((word for word in words if word in READ_VERBS), "")

    def read(self, command: list[str]) -> Any:
        """Returns parsed JSON, or None when the thing does not exist."""
        if not self.verb(command):
            raise CleanupError(f"refused: not a known read command: {' '.join(command)}")
        extra = ["--format=json", "--quiet"] if command[0] == "gcloud" else ["--output", "json", "--only-show-errors"]
        code, out, err = self._run([*command, *extra])
        if code == 0:
            return json.loads(out) if out.strip() else []
        if SIGNED_OUT.search(err):
            login = "gcloud auth login" if command[0] == "gcloud" else "az login"
            raise NotReady(f"{command[0]} isn't signed in. Run {login}, then try again")
        if code == 127:
            raise NotReady(err)
        if NOT_FOUND.search(err):
            return None
        raise CleanupError(f"{' '.join(command[:6])} failed: {last_lines(err)}")

    def arm(self) -> None:
        self._armed = True

    def change(self, command: list[str]) -> str:
        """Runs one delete. Returns an empty string, or why it failed."""
        if not self._armed:
            raise CleanupError("refused: nothing may be deleted before the plan and its phrase are checked")
        extra = ["--quiet"] if command[0] == "gcloud" else ["--only-show-errors"]
        code, _, err = self._run([*command, *extra])
        if code == 0 or NOT_FOUND.search(err):
            return ""
        return last_lines(err)


def last_lines(text: str) -> str:
    return " ".join(line.strip() for line in text.strip().splitlines()[-3:]) or "no message"


# ---------------------------------------------------------------------------------------------
# What was found
# ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Item:
    cloud: str
    scope: str  # project or subscription
    kind: str
    name: str
    group: str = GROUP_RESOURCE
    extra: str = ""  # region, parent, role: whatever its delete command needs
    note: str = ""

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        return (self.cloud, self.scope, self.kind, self.name, self.extra)

    def line(self) -> str:
        where = f" ({self.extra})" if self.extra else ""
        return f"{self.kind}: {self.name}{where}" + (f". {self.note}" if self.note else "")


@dataclass
class Inventory:
    delete: list[Item] = field(default_factory=list)
    keep: list[Item] = field(default_factory=list)  # ours, but this scope leaves it
    foreign: list[Item] = field(default_factory=list)  # not ours, never touched
    lingering: list[str] = field(default_factory=list)  # survives a delete, or already deleted
    notes: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)  # projects or subscriptions we could not look into
    asked: int = 0  # how many projects and subscriptions we tried

    def merge(self, other: "Inventory") -> None:
        for name in ("delete", "keep", "foreign", "lingering", "notes", "unreadable"):
            getattr(self, name).extend(getattr(other, name))
        self.asked += other.asked


def matches(patterns: Iterable[str], name: str) -> bool:
    return any(re.search(pattern, name) for pattern in patterns)


def short(name: str) -> str:
    return name.rstrip("/").rsplit("/", 1)[-1]


def region_of(name: str) -> str:
    found = re.search(r"/(?:locations|regions)/([^/]+)", name)
    return found.group(1) if found else ""


# ---------------------------------------------------------------------------------------------
# Google Cloud
# ---------------------------------------------------------------------------------------------
class Google:
    def __init__(self, cloud: Cloud, target: dict[str, Any], scope: str, include_identity: bool) -> None:
        self.cloud = cloud
        self.names = target["resourceNames"]
        self.identities = target["deployIdentityNames"]
        self.alerts = target["alertNames"]
        self.projects = target["projects"]
        self.scope = scope
        self.include_identity = include_identity

    def inventory(self, only: list[str] | None = None) -> Inventory:
        result = Inventory()
        for project in only or self.projects:
            if project not in self.projects:
                raise CleanupError(f"refused: project {project} is not in {TARGETS_FILE.name}")
            result.merge(self.project(project))
            result.asked += 1
        if result.unreadable:
            result.notes.append(self.who())
        return result

    def who(self) -> str:
        """Which account looked, and how much it can see: the first thing to check when a project is missing."""
        active = [entry["account"] for entry in self.cloud.read(["gcloud", "auth", "list"]) or [] if entry.get("status") == "ACTIVE"]
        try:
            seen = len(self.cloud.read(["gcloud", "projects", "list"]) or [])
        except CleanupError:
            return f"Signed in to Google Cloud as {', '.join(active) or 'an unknown account'}, which can't list projects."
        return f"Signed in to Google Cloud as {', '.join(active) or 'an unknown account'}, which can see {seen} project{'' if seen == 1 else 's'}."

    def project(self, project: str) -> Inventory:
        found = Inventory()
        try:
            about = self.cloud.read(["gcloud", "projects", "describe", project])
        except NotReady:
            raise
        except CleanupError as error:
            # Google answers "permission denied" for a project that does not exist, too.
            found.unreadable.append(project)
            found.notes.append(f"{project}: this account can't see it, or it doesn't exist. {error}")
            return found
        if about is None:
            found.notes.append(f"{project}: doesn't exist.")
            return found
        state = about.get("lifecycleState", "")
        if state != "ACTIVE":
            found.lingering.append(
                f"{project}: already {state}. Google removes it 30 days after it was deleted, and its ID can never be used again."
            )
            return found

        number = str(about.get("projectNumber", ""))
        services = {entry["config"]["name"] for entry in self.cloud.read(["gcloud", "services", "list", "--enabled", f"--project={project}"]) or []}
        items = list(self._list(project, number, services, found))

        # API Gateway publishes each API as a service of its own, named under the project.
        unknown = sorted(name for name in services - EXPECTED_SERVICES if not name.endswith(f".apigateway.{project}.cloud.goog"))
        if unknown:
            found.notes.append(f"{project}: also uses {', '.join(unknown)}. This tool doesn't list what is in those.")

        foreign = [item for item in items if self.owner(item) == "other"]
        found.foreign.extend(foreign)
        ours = [item for item in items if self.owner(item) in (GROUP_RESOURCE, GROUP_IDENTITY)]

        if self.scope == "project":
            if foreign or unknown:
                found.keep.extend(ours)
                why = f"it holds {len(foreign)} thing{'' if len(foreign) == 1 else 's'} that aren't ours" if foreign else "it uses services this tool can't look inside"
                found.notes.append(f"{project}: NOT offered for deletion as a whole, because {why}. Use --scope resources.")
                return found
            found.delete.append(Item("gcp", project, "project", project, extra=number, note=f"Takes the {len(ours)} items below with it. Recoverable for 30 days; the ID can never be used again"))
            found.notes.append(f"{project}: BigQuery and Datastore contents aren't listed here. Look at the project's dashboard before you approve this.")
            found.keep.extend(ours)
            return found

        for item in ours:
            identity = self.owner(item) == GROUP_IDENTITY
            (found.delete if not identity or self.include_identity else found.keep).append(item)
        return found

    def owner(self, item: Item) -> str:
        if item.kind in ("role grant", "vpc peering"):
            return item.group
        if item.kind in ("virtual machine", "disk"):
            return "other"
        if item.kind == "alert policy":
            return GROUP_RESOURCE if matches(self.alerts, item.name) else "other"
        base = item.name.split("@", 1)[0]
        if matches(self.identities, base):
            return GROUP_IDENTITY
        if matches(self.names, base):
            return GROUP_RESOURCE
        return "default" if any(pattern.search(item.name) for pattern in GOOGLE_DEFAULTS) else "other"

    def _list(self, project: str, number: str, services: set[str], found: Inventory) -> Iterable[Item]:
        flag = f"--project={project}"

        def on(service: str) -> bool:
            # A list command against a service that is off offers to turn it on. Never ask it.
            return f"{service}.googleapis.com" in services

        def make(kind: str, name: str, extra: str = "", note: str = "", group: str = GROUP_RESOURCE) -> Item:
            return Item("gcp", project, kind, name, group, extra, note)

        if on("apigateway"):
            for gateway in self.cloud.read(["gcloud", "api-gateway", "gateways", "list", flag]) or []:
                yield make("api gateway", short(gateway["name"]), region_of(gateway["name"]), "Its web address is lost; a new gateway gets a new one")
            for api in self.cloud.read(["gcloud", "api-gateway", "apis", "list", flag]) or []:
                api_name = short(api["name"])
                for config in self.cloud.read(["gcloud", "api-gateway", "api-configs", "list", f"--api={api_name}", flag]) or []:
                    yield make("api gateway config", short(config["name"]), api_name)
                yield make("api gateway api", api_name)
        if on("monitoring"):
            for entry in self.cloud.read(["gcloud", "monitoring", "policies", "list", flag]) or []:
                yield make("alert policy", entry.get("displayName", ""), short(entry["name"]))
        if on("run"):
            for kind, noun in (("cloud run service", "services"), ("cloud run job", "jobs")):
                for entry in self.cloud.read(["gcloud", "run", noun, "list", flag]) or []:
                    meta = entry["metadata"]
                    yield make(kind, meta["name"], meta.get("labels", {}).get("cloud.googleapis.com/location", ""))
        if on("pubsub"):
            for entry in self.cloud.read(["gcloud", "pubsub", "subscriptions", "list", flag]) or []:
                yield make("pubsub subscription", short(entry["name"]))
            for entry in self.cloud.read(["gcloud", "pubsub", "topics", "list", flag]) or []:
                yield make("pubsub topic", short(entry["name"]))
        if on("storage") or on("storage-api") or on("storage-component"):
            for entry in self.cloud.read(["gcloud", "storage", "buckets", "list", flag]) or []:
                kept = entry.get("soft_delete_policy", {}).get("retentionDurationSeconds")
                days = int(kept) // 86400 if kept else 0
                yield make("storage bucket", entry["name"], note="With every file in it" + (f"; Google keeps a recoverable copy for {days} days" if days else ""))
        if on("sqladmin"):
            for entry in self.cloud.read(["gcloud", "sql", "instances", "list", flag]) or []:
                protected = entry.get("settings", {}).get("deletionProtectionEnabled")
                yield make("sql instance", entry["name"], note="With its databases and backups. " + ("DELETION PROTECTION IS ON: turn it off by hand first" if protected else "The name can't be used again for about a week"))
        if on("secretmanager"):
            for entry in self.cloud.read(["gcloud", "secrets", "list", flag]) or []:
                yield make("secret", short(entry["name"]), note="All versions, for good")
        if on("artifactregistry"):
            for entry in self.cloud.read(["gcloud", "artifacts", "repositories", "list", flag]) or []:
                yield make("artifact repository", short(entry["name"]), region_of(entry["name"]), "With every image in it")
        if on("compute"):
            for entry in self.cloud.read(["gcloud", "compute", "networks", "list", flag]) or []:
                name = entry["name"]
                if on("servicenetworking") and matches(self.names, name):
                    for peering in self.cloud.read(["gcloud", "services", "vpc-peerings", "list", f"--network={name}", flag]) or []:
                        yield make("vpc peering", peering.get("service", "").rsplit("/", 1)[-1] or "servicenetworking.googleapis.com", name, "Google can refuse this for a few days after the database is gone; run delete again later")
                yield make("network", name)
            for entry in self.cloud.read(["gcloud", "compute", "networks", "subnets", "list", flag]) or []:
                yield make("subnet", entry["name"], short(entry.get("region", "")), "Google can refuse this for an hour or two after the services are gone; run delete again later")
            for noun, kind in (("instances", "virtual machine"), ("disks", "disk")):
                # We never make these, so any that exist belong to something else.
                for entry in self.cloud.read(["gcloud", "compute", noun, "list", flag]) or []:
                    yield make(kind, entry["name"], short(entry.get("zone", "")))
            for entry in self.cloud.read(["gcloud", "compute", "addresses", "list", "--global", flag]) or []:
                yield make("address range", entry["name"])
        if on("iam"):
            for entry in self.cloud.read(["gcloud", "iam", "service-accounts", "list", flag]) or []:
                yield make("service account", entry["email"], note="Recoverable for 30 days")
            for entry in self.cloud.read(["gcloud", "iam", "workload-identity-pools", "list", "--location=global", "--show-deleted", flag]) or []:
                name = short(entry["name"])
                if entry.get("state") == "DELETED":
                    found.lingering.append(f"{project}: identity pool {name} is deleted but its ID stays reserved for 30 days. Undelete it, or wait, before a rebuild that uses the same ID.")
                else:
                    yield make("identity pool", name, note="Its ID stays reserved for 30 days")
        policy = self.cloud.read(["gcloud", "projects", "get-iam-policy", project]) or {}
        for binding in policy.get("bindings", []):
            for member in binding.get("members", []):
                account = member.removeprefix("deleted:").split(":", 1)[-1].split("@", 1)[0].split("?", 1)[0]
                if not member.startswith(("serviceAccount:", "deleted:serviceAccount:")) or "@" not in member:
                    continue
                if matches(self.identities, account):
                    yield make("role grant", member, binding["role"], group=GROUP_IDENTITY)
                elif matches(self.names, account):
                    yield make("role grant", member, binding["role"])

    @staticmethod
    def command(item: Item) -> list[str]:
        flag = f"--project={item.scope}"
        name, extra = item.name, item.extra
        return {
            "api gateway": lambda: ["gcloud", "api-gateway", "gateways", "delete", name, f"--location={extra}", flag],
            "api gateway config": lambda: ["gcloud", "api-gateway", "api-configs", "delete", name, f"--api={extra}", flag],
            "api gateway api": lambda: ["gcloud", "api-gateway", "apis", "delete", name, flag],
            "alert policy": lambda: ["gcloud", "monitoring", "policies", "delete", extra, flag],
            "cloud run service": lambda: ["gcloud", "run", "services", "delete", name, f"--region={extra}", flag],
            "cloud run job": lambda: ["gcloud", "run", "jobs", "delete", name, f"--region={extra}", flag],
            "pubsub subscription": lambda: ["gcloud", "pubsub", "subscriptions", "delete", name, flag],
            "pubsub topic": lambda: ["gcloud", "pubsub", "topics", "delete", name, flag],
            "storage bucket": lambda: ["gcloud", "storage", "rm", "--recursive", f"gs://{name}", flag],
            "sql instance": lambda: ["gcloud", "sql", "instances", "delete", name, flag],
            "secret": lambda: ["gcloud", "secrets", "delete", name, flag],
            "artifact repository": lambda: ["gcloud", "artifacts", "repositories", "delete", name, f"--location={extra}", flag],
            "vpc peering": lambda: ["gcloud", "services", "vpc-peerings", "delete", f"--service={name}", f"--network={extra}", flag],
            "address range": lambda: ["gcloud", "compute", "addresses", "delete", name, "--global", flag],
            "subnet": lambda: ["gcloud", "compute", "networks", "subnets", "delete", name, f"--region={extra}", flag],
            "network": lambda: ["gcloud", "compute", "networks", "delete", name, flag],
            "role grant": lambda: ["gcloud", "projects", "remove-iam-policy-binding", item.scope, f"--member={name}", f"--role={extra}", "--all"],
            "service account": lambda: ["gcloud", "iam", "service-accounts", "delete", name, flag],
            "identity pool": lambda: ["gcloud", "iam", "workload-identity-pools", "delete", name, "--location=global", flag],
            "project": lambda: ["gcloud", "projects", "delete", name],
        }[item.kind]()


# ---------------------------------------------------------------------------------------------
# Azure
# ---------------------------------------------------------------------------------------------
class Azure:
    def __init__(self, cloud: Cloud, target: dict[str, Any]) -> None:
        self.cloud = cloud
        self.tag = target["tag"]
        self.groups = target["resourceGroupNames"]
        self.soft = target["softDeletedNames"]

    def inventory(self, subscriptions: list[str]) -> Inventory:
        found = Inventory()
        found.asked = len(subscriptions)
        for subscription in subscriptions:
            flag = ["--subscription", subscription]
            account = self.cloud.read(["az", "account", "show", *flag])
            if account is None:
                found.unreadable.append(subscription)
                found.notes.append(f"{subscription}: this account can't see that subscription.")
                continue
            if account.get("id", "").lower() != subscription.lower():
                raise CleanupError("refused: name the Azure subscription by its ID, not by its display name")
            found.notes.append(f"{subscription}: the subscription named “{account.get('name', '')}”.")
            for group in self.cloud.read(["az", "group", "list", *flag]) or []:
                tagged = (group.get("tags") or {}).get(self.tag["name"]) == self.tag["value"]
                named = matches(self.groups, group["name"])
                if tagged and named:
                    inside = self.cloud.read(["az", "resource", "list", "--resource-group", group["name"], *flag]) or []
                    locks = self.cloud.read(["az", "lock", "list", "--resource-group", group["name"], *flag]) or []
                    note = f"With its {len(inside)} resources"
                    if locks:
                        note += f". LOCKED ({', '.join(lock['name'] for lock in locks)}): remove the lock by hand first"
                    found.delete.append(Item("azure", subscription, "resource group", group["name"], extra=group.get("location", ""), note=note))
                    for entry in inside:
                        found.keep.append(Item("azure", subscription, entry["type"], entry["name"], extra=group["name"]))
                        if entry["type"].lower() == "microsoft.operationalinsights/workspaces":
                            found.lingering.append(f"Log workspace {entry['name']}: its name stays reserved for 14 days after the group is deleted.")
                elif tagged or "lapluma" in group["name"].lower() or "foliocliq" in group["name"].lower():
                    found.foreign.append(Item("azure", subscription, "resource group", group["name"], note="Looks related, but doesn't have both the tag and the expected name"))
            for kind, resource_type in (("deleted key vault", "vault"), ("deleted managed hsm", "hsm")):
                for entry in self.cloud.read(["az", "keyvault", "list-deleted", "--resource-type", resource_type, *flag]) or []:
                    if not matches(self.soft, entry["name"]):
                        continue
                    about = entry.get("properties", {})
                    if about.get("purgeProtectionEnabled"):
                        found.lingering.append(f"{kind} {entry['name']}: purge protection keeps it until {about.get('scheduledPurgeDate', 'its retention ends')}. Nobody can shorten that" + (", and it bills until then." if resource_type == "hsm" else "."))
                    else:
                        found.delete.append(Item("azure", subscription, kind, entry["name"], extra=about.get("location", ""), note="Purged for good; frees the name"))
        return found

    @staticmethod
    def command(item: Item) -> list[str]:
        flag = ["--subscription", item.scope]
        if item.kind == "resource group":
            return ["az", "group", "delete", "--name", item.name, "--yes", *flag]
        if item.kind == "deleted key vault":
            return ["az", "keyvault", "purge", "--name", item.name, "--location", item.extra, *flag]
        if item.kind == "deleted managed hsm":
            return ["az", "keyvault", "purge", "--hsm-name", item.name, "--location", item.extra, *flag]
        raise CleanupError(f"no delete command for {item.kind}")


# ---------------------------------------------------------------------------------------------
# Plan, phrase, report
# ---------------------------------------------------------------------------------------------
def load_target(name: str, path: Path = TARGETS_FILE) -> dict[str, Any]:
    targets = json.loads(path.read_text(encoding="utf-8"))["targets"]
    if name not in targets:
        raise CleanupError(f"no target named {name}; {path.name} has {', '.join(sorted(targets))}")
    return targets[name]


def in_order(items: Iterable[Item]) -> list[Item]:
    order = {kind: index for index, kind in enumerate((*GCP_ORDER, *AZURE_ORDER))}
    return sorted(items, key=lambda item: (item.cloud != "gcp", item.scope, order.get(item.kind, 99), item.name, item.extra))


def fingerprint(options: dict[str, Any], items: Iterable[Item]) -> str:
    text = json.dumps([options, sorted(item.key for item in items)], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def phrase(options: dict[str, Any], items: list[Item]) -> str:
    return f"DELETE {len(items)} {options['target']} {fingerprint(options, items)}"


def take_inventory(cloud: Cloud, options: dict[str, Any]) -> tuple[Inventory, dict[str, Any]]:
    target = load_target(options["target"])
    found = Inventory()
    if options["gcp"]:
        found.merge(Google(cloud, target["gcp"], options["scope"], options["includeIdentity"]).inventory(options["projects"] or None))
    if options["azureSubscriptions"]:
        found.merge(Azure(cloud, target["azure"]).inventory(options["azureSubscriptions"]))
    found.delete = in_order(found.delete)
    return found, target


def section(title: str, lines: list[str]) -> list[str]:
    return ["", f"## {title}", "", *([f"- {line}" for line in lines] or ["- None"])]


def render(title: str, options: dict[str, Any], found: Inventory, target: dict[str, Any], results: list[str] | None = None) -> str:
    def grouped(items: Iterable[Item]) -> list[str]:
        return [f"[{item.scope}] {item.line()}" for item in items]

    lines = [f"# {title}", "", f"Target {options['target']}, scope {options['scope']}, {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC."]
    if results is not None:
        lines += section("What happened", results)
    lines += section("Would be deleted" if results is None else "Still there", grouped(found.delete))
    lines += section("Ours, inside those or left in place", grouped(found.keep))
    lines += section("Not ours, never touched", grouped(found.foreign))
    lines += section("Lingers after a delete", found.lingering)
    lines += section("Notes", found.notes)
    lines += section("For the owner to do by hand", target["ownerChecklist"])
    return "\n".join(lines) + "\n"


def read_plan(path: Path) -> tuple[dict[str, Any], list[Item]]:
    plan = json.loads(path.read_text(encoding="utf-8"))
    if plan.get("version") != PLAN_VERSION:
        raise CleanupError("that plan was made by a different version of this tool; run preview again")
    return plan["options"], [Item(**entry) for entry in plan["delete"]]


def preview(cloud: Cloud, options: dict[str, Any], plan_path: Path) -> int:
    found, target = take_inventory(cloud, options)
    print(render("Cleanup preview: nothing was changed", options, found, target))
    plan_path.write_text(json.dumps({"version": PLAN_VERSION, "options": options, "delete": [asdict(item) for item in found.delete]}, indent=2) + "\n", encoding="utf-8")
    if found.unreadable and len(found.unreadable) == found.asked:
        print(f"Couldn't look inside any of the {found.asked} places named above, so this says nothing about what exists. Sign in with the account that owns them and run it again.")
        return 3
    if found.unreadable:
        print(f"Couldn't look inside {len(found.unreadable)} of the places named above, so this list may be incomplete: {', '.join(found.unreadable)}.")
    if not found.delete:
        print("Found nothing to delete" + (" in the places it could read." if found.unreadable else "."))
        return 3 if found.unreadable else 0
    print(f"Plan saved to {plan_path}. To delete exactly the {len(found.delete)} items under “Would be deleted”:")
    print(f'  python tools/cleanup_cloud.py delete --plan {plan_path} --confirm "{phrase(options, found.delete)}"')
    return 0


def delete(cloud: Cloud, plan_path: Path, typed: str, report_path: Path) -> int:
    options, planned = read_plan(plan_path)
    if typed != phrase(options, planned):
        raise CleanupError("the phrase doesn't match this plan. Nothing was deleted. Run preview and copy the phrase it prints")
    now, _ = take_inventory(cloud, options)
    before, after = {item.key for item in planned}, {item.key for item in now.delete}
    if before != after:
        changed = [f"  new: {key[2]} {key[3]}" for key in sorted(after - before)] + [f"  gone: {key[2]} {key[3]}" for key in sorted(before - after)]
        raise CleanupError("the list changed since the preview. Nothing was deleted. Run preview again.\n" + "\n".join(changed))

    cloud.arm()
    results = []
    failed = 0
    for item in in_order(now.delete):
        command = (Google if item.cloud == "gcp" else Azure).command(item)
        print(f"Deleting {item.kind} {item.name} ...", flush=True)
        problem = cloud.change(command)
        failed += bool(problem)
        results.append(f"{'FAILED' if problem else 'Deleted'}: [{item.scope}] {item.kind} {item.name}" + (f". {problem}" if problem else ""))
    left, target = take_inventory(cloud, options)
    report = render("Cleanup report", options, left, target, results)
    report_path.write_text(report, encoding="utf-8")
    print(report)
    print(f"Report saved to {report_path}.")
    if failed or left.delete or left.unreadable:
        print("Some items are, or may be, still there. Run preview, then delete again with the new phrase.")
        return 1
    return 0


def verify(cloud: Cloud, plan_path: Path) -> int:
    options, planned = read_plan(plan_path)
    left, target = take_inventory(cloud, options)
    remaining = {item.key for item in left.delete}

    def state(item: Item) -> str:
        if item.scope in left.unreadable:
            return "CAN'T TELL"
        return "STILL THERE" if item.key in remaining else "Gone"

    results = [f"{state(item)}: [{item.scope}] {item.kind} {item.name}" for item in planned]
    print(render("Cleanup check: nothing was changed", options, left, target, results))
    return 1 if left.delete or any(item.scope in left.unreadable for item in planned) else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    look = commands.add_parser("preview", help="list what would be deleted; changes nothing")
    look.add_argument("--target", default="foliocliq", help="which entry of infra/cleanup/targets.json (default: %(default)s)")
    look.add_argument("--scope", choices=("resources", "project"), default="resources", help="resources: our resources, keep the project. project: the whole project, only if everything in it is ours")
    look.add_argument("--include-identity", action="store_true", help="with --scope resources, also the deploy accounts and identity pools")
    look.add_argument("--project", action="append", default=[], help="only this Google Cloud project; it must be in targets.json (repeatable)")
    look.add_argument("--no-gcp", action="store_true", help="skip Google Cloud")
    look.add_argument("--azure-subscription", action="append", default=[], metavar="ID", help="also look in this Azure subscription (repeatable)")
    look.add_argument("--plan", type=Path, default=Path("cleanup-plan.json"))
    remove = commands.add_parser("delete", help="delete exactly what a plan lists")
    remove.add_argument("--plan", type=Path, required=True)
    remove.add_argument("--confirm", required=True, help="the phrase preview printed for this plan")
    remove.add_argument("--report", type=Path, default=Path("cleanup-report.md"))
    check = commands.add_parser("verify", help="read again and report what is gone")
    check.add_argument("--plan", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None, cloud: Cloud | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or (arguments[0].startswith("-") and arguments[0] not in ("-h", "--help")):
        arguments.insert(0, "preview")
    args = build_parser().parse_args(arguments)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    cloud = cloud or Cloud()
    try:
        if args.command == "delete":
            return delete(cloud, args.plan, args.confirm, args.report)
        if args.command == "verify":
            return verify(cloud, args.plan)
        options = {
            "target": args.target,
            "scope": args.scope,
            "includeIdentity": args.include_identity,
            "gcp": not args.no_gcp,
            "projects": sorted(set(args.project)),
            "azureSubscriptions": sorted(set(args.azure_subscription)),
        }
        return preview(cloud, options, args.plan)
    except (CleanupError, FileNotFoundError, json.JSONDecodeError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

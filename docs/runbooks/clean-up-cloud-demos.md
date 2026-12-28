# Runbook: Clean Up the Demo Cloud Resources

How to remove what this product runs in Google Cloud and Azure, with
[`tools/cleanup_cloud.py`](../../tools/cleanup_cloud.py). Everything it covers is demo data, so
nothing is backed up first.

> The tool deletes nothing until you run `delete` with a plan file and that plan's phrase. The
> person who owns the cloud accounts runs it. No workflow does, and none should.

---

## 1. What it will and won't touch

[`infra/cleanup/targets.json`](../../infra/cleanup/targets.json) is the whole list: the Google Cloud
projects it may look in, the names it may delete there, and the Azure tag and names it looks for. It
has two targets:

- **`foliocliq`**, the default: what this repository builds now.
- **`lapluma`**: what ran before the rename. Use it with `--target lapluma`, once, as step 8 of
  [Wipe and Redeploy](wipe-and-redeploy.md) says. Delete the target from the file when *verify* shows
  everything gone.

| | What happens |
|---|---|
| Our resources in a listed project | Listed under *Would be deleted* |
| Deploy accounts and identity pools | Kept, unless you add `--include-identity`. A deleted pool's ID stays reserved for 30 days, so a rebuild in the same project would fail |
| Anything else in a listed project | Listed under *Not ours, never touched* |
| A project that isn't listed | Refused |
| An Azure group without both our tag and our name pattern | Never touched; reported if its name looks related |
| Microsoft Entra | Never read or changed. The report lists what to remove by hand, and the tenant, its domain and every other app stay |

## 2. Before you start

1. Install the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install), and the
   [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli) if you want Azure checked.
2. Sign in with an account that owns the projects: `gcloud auth login`, and `az login` for Azure.
3. **Check:** `gcloud projects list` shows the projects in `targets.json`.

Commands below are for a terminal in the repository root. On Windows, `python` may be `py`.

## 3. Preview

```powershell
python tools/cleanup_cloud.py preview
```

To check Azure too, add `--azure-subscription <subscription ID>` for each subscription that could
hold something of ours. `az account list --output table` shows the IDs. They go in the plan file,
which Git ignores, and never in this repository.

**Check:** read *Would be deleted* line by line. Every line should be a demo you can lose. If the
last lines say it couldn't look inside a project, sign in with an account that can and run it again.
A project it can't read may be gone already, or may belong to another account: Google answers both
the same way. The last note names the account that looked and how many projects it can see. A quota
project set in your gcloud configuration can't get in the way: the tool ignores it.

| You want | Add |
|---|---|
| One project only | `--project <project ID>` |
| The whole project gone, not only what's in it | `--scope project`. Refused if the project holds anything that isn't ours |
| The deploy identity gone too | `--include-identity` |

## 4. Delete

Preview ends by printing the exact command, with a phrase that fits only that list:

```powershell
python tools/cleanup_cloud.py delete --plan cleanup-plan.json --confirm "DELETE 31 foliocliq 1a2b3c4d"
```

It lists everything again first. If anything appeared or disappeared since the preview, it stops and
deletes nothing. If one item is refused, it says so and carries on with the rest.

**Check:** the report it prints, also saved as `cleanup-report.md`, shows nothing under *Still
there*. Two things often need a second round:

- **The network.** Cloud Run keeps its addresses in the subnet for an hour or two after the services
  go, and Google can hold the database's network link for a few days. Run preview and delete again
  later. An empty network costs nothing.
- **Deletion protection.** Pilot databases have it. Turn it off by hand, on purpose.

## 5. What outlives a delete

| Thing | How long | What it means |
|---|---|---|
| Google Cloud project | 30 days, then gone | You can restore it until then. Its ID can never be used again, by anyone |
| Identity pool | 30 days | The same ID can't be created again until then; undelete it instead |
| Cloud SQL instance name | About a week | Ours ends in random characters, so a rebuild isn't blocked |
| Files in the documents bucket | 7 days | Google keeps a recoverable copy |
| Azure key vault | 7 to 90 days | Keeps its name. The tool purges it unless purge protection is on; then nobody can |
| Azure Managed HSM | 7 to 90 days | Keeps its name, and keeps billing until purged |
| Azure log workspace name | 14 days | The same name brings the old workspace back |
| Terraform state | Until you delete it | HCP Terraform and local state still describe what's gone. Delete the workspace last, after *Still there* is empty |
| Gateway web address | Gone at once | A new gateway gets a new address, so the app must be pointed at it |

## 6. Verify

```powershell
python tools/cleanup_cloud.py verify --plan cleanup-plan.json
```

It changes nothing and says *Gone*, *STILL THERE* or *CAN'T TELL* for each item in the plan. After
that, work through *For the owner to do by hand* at the end of the report.

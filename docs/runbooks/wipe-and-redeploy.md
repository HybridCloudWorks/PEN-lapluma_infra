# Runbook: Wipe and Redeploy

How to build the Foliocliq staging environment from nothing and then remove the old LaPluma one.
Everything in the old environment is demo data and nobody uses it, so nothing is migrated.

> **Build first, wipe last.** The new environment goes into a new Google Cloud project, so the old
> one stays available to compare with until the new one passes its checks. Nothing here has a deadline.

Every step is the owner's to run. Each ends with a check: don't start the next step until it passes.
Only staging is built. Dev and pilot were never needed for this stage, and each one costs money.

Run the commands in PowerShell 7 from the root of this repository, except where a step says Cloud
Shell. You need the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install),
[Terraform](https://developer.hashicorp.com/terraform/install), the
[GitHub CLI](https://cli.github.com/), and Python 3.

| Step | What | Where |
|---|---|---|
| 1 | Merge both name changes | GitHub |
| 2 | New Google Cloud project | PowerShell |
| 3 | Secrets | Cloud Shell |
| 4 | First build | HCP Terraform |
| 5 | Sign-in app | Microsoft Entra |
| 6 | Real images and address | GitHub, HCP Terraform |
| 7 | Point the app at it | App repository |
| 8 | Remove the old environment | PowerShell |
| 9 | Rename the repositories | GitHub |
| 10 | Move to foliocliq.com | After you buy it |

---

## 1. Merge both name changes

Merge this repository's change and the app's on the same day. They share contract versions, problem
types and the sign-in address, and each side refuses the other's old values. Merging deploys nothing
to Google Cloud. It does republish both documentation sites.

**Check:** *Foundation validation* is green on `main` here, and *iOS release validation* is green on
`main` in the app repository.

## 2. New Google Cloud project

> Linking the billing account is what lets this project cost money: about $27 a month while the
> database runs, and under $2 while it's paused ([costs](environment-power-and-cost-management.md)).

```powershell
gcloud auth login
gcloud projects create foliocliq-staging --name="Foliocliq Staging"
gcloud config set project foliocliq-staging
$billing = (gcloud billing projects describe project-27d49bcd-4a1d-4d7a-8a7 --format="value(billingAccountName)") -replace "^billingAccounts/", ""
gcloud billing projects link foliocliq-staging --billing-account=$billing
gcloud services enable apigateway.googleapis.com artifactregistry.googleapis.com cloudresourcemanager.googleapis.com compute.googleapis.com iam.googleapis.com iamcredentials.googleapis.com monitoring.googleapis.com pubsub.googleapis.com run.googleapis.com secretmanager.googleapis.com servicecontrol.googleapis.com servicemanagement.googleapis.com servicenetworking.googleapis.com sqladmin.googleapis.com storage.googleapis.com sts.googleapis.com --project=foliocliq-staging
gcloud components install beta --quiet
gcloud beta services identity create --service=apigateway.googleapis.com --project=foliocliq-staging
```

Sign in with the account that owns the old staging project, because `$billing` is
read from it, so both projects use the same billing account. The owner is a Gmail account, so
the project has no organization above it. If your account belongs to one, add
`--organization=<ID>` from `gcloud organizations list`.

Project IDs are unique across all of Google Cloud. If `foliocliq-staging` is taken, pick another ID and
use it wherever this runbook says `foliocliq-staging` as a project. Then change it in
`infra/cleanup/targets.json` and in the default of `infra/scripts/manage-environment.ps1`.

Then let HCP Terraform into the project:

```powershell
gcloud auth application-default login
terraform -chdir=infra/terraform/bootstrap/tfc-oidc init
terraform -chdir=infra/terraform/bootstrap/tfc-oidc apply -var="project_id=foliocliq-staging"
```

This one keeps its state on your computer. Keep the `terraform.tfstate` it writes; Git ignores it.

**Check:** `gcloud projects describe foliocliq-staging` says `ACTIVE`, and the apply printed three
`TFC_GCP_*` values. You need them in step 4.

## 3. Secrets

In [Cloud Shell](https://shell.cloud.google.com), create the session signing key exactly as
[section 3.1 of the session-token runbook](session-tokens-and-saml-identity-providers.md#31-session-signing-key)
says, with `ENV=staging` and `PROJECT=foliocliq-staging`. Make a new key; don't copy the old one.

The sign-in list starts empty, because the sign-in app needs an address that doesn't exist yet:

```bash
printf '[]' | gcloud secrets create fc-saml-idps-staging --project=foliocliq-staging --replication-policy=automatic --data-file=-
```

**Check:** `gcloud secrets list --project=foliocliq-staging` shows `fc-session-signing-key-staging` and
`fc-saml-idps-staging`.

## 4. First build

> **Lock the workspace `lapluma-staging` first** (**Settings > Locking**). It reads the same folder on
> `main`, so its next plan replaces the old environment with a Foliocliq one, inside the project your
> website uses. Never apply that plan; discard it if one is waiting.

In HCP Terraform, organization `hcw`, create the workspace **foliocliq-staging** with the same settings
as `lapluma-staging`: this repository, working directory `infra/terraform/environments/staging`,
auto-apply off. Give it these variables:

| Kind | Name | Value |
|---|---|---|
| Environment | the three `TFC_GCP_*` | From step 2 |
| Terraform | `project_id` | `foliocliq-staging` |
| Terraform | `session_token_issuer` | `https://pending.invalid` |
| Terraform | `first_build` | `true` |

`first_build` starts the services on a public placeholder, because no image has been pushed yet. The
issuer is a stand-in until the gateway has an address.

Start a run and read the plan. It must only add: nothing changed, nothing destroyed. Then apply. The
database takes about fifteen minutes. If it stops because an account or permission it just made isn't
visible yet, start the run again; Terraform carries on where it stopped.

**Check:** the run finished, and its `gateway_url` output is an `https://fc-gateway-staging-…` address.
This is the new address of the backend. Write it down.

Then pause the database, which nothing uses yet:

```powershell
./infra/scripts/manage-environment.ps1 -Action pause
```

## 5. Sign-in app

In the [Microsoft Entra admin center](https://entra.microsoft.com), in the hybridcloudworks.com tenant.

> Add to this tenant; change nothing else in it. Your website's admin sign-in and your Windows PC
> depend on it. **LaPluma Staging** stays as it is until step 8.

1. **Enterprise apps > New application > Create your own application.** Name it **Foliocliq Staging**
   and choose the option for an app that isn't in the gallery.
2. **Properties:** set *Assignment required* to **Yes**, and *Visible to users* to **No**.
3. **Single sign-on > SAML > Basic SAML Configuration.** Leave *Sign on URL* and *Relay State* empty.
   - *Identifier (Entity ID)*: `<gateway_url>/auth/saml/metadata`
   - *Reply URL*: `<gateway_url>/auth/saml/acs/tenant_hybridcloudworks`
4. **SAML Certificates > Edit:** *Sign SAML assertion*, SHA-256. Download *Certificate (Base64)*.
5. **Users and groups:** add yourself. For the App Review account, follow
   [section 6](session-tokens-and-saml-identity-providers.md#6-app-review-and-testflight-reviewer-account)
   with the new app name. You can keep the reviewer user and assign it here too.
6. In Cloud Shell, write `saml-idps.json` as
   [section 3.2](session-tokens-and-saml-identity-providers.md#32-saml-identity-providers) shows, with
   `idpType` `EntraIdSaml` and this app's three values, and add it as a new version:

   ```bash
   gcloud secrets versions add fc-saml-idps-staging --project=foliocliq-staging --data-file=saml-idps.json
   shred -u saml-idps.json
   ```

**Check:** `gcloud secrets versions list fc-saml-idps-staging --project=foliocliq-staging` shows
version 2, enabled.

## 6. Real images and address

1. Prepare the deploy identity, then run the four `gh variable set` commands it prints. They replace
   the old project's values:

   ```powershell
   ./infra/scripts/setup-deploy-identity.ps1 -Environment staging -ProjectId foliocliq-staging -WhatIf
   ./infra/scripts/setup-deploy-identity.ps1 -Environment staging -ProjectId foliocliq-staging
   ```

2. Let the same account pause and resume the database from GitHub:

   ```powershell
   $deployer = "serviceAccount:fc-deployer-staging@foliocliq-staging.iam.gserviceaccount.com"
   gcloud projects add-iam-policy-binding foliocliq-staging --member=$deployer --role=roles/cloudsql.admin --condition=None
   gcloud projects add-iam-policy-binding foliocliq-staging --member=$deployer --role=roles/apigateway.viewer --condition=None
   ```

3. Run *Deploy to GCP Cloud Run* for `staging` from `main`.
4. In the HCP workspace set `session_token_issuer` to the `gateway_url` from step 4, with no slash at
   the end, and delete `first_build`. Start a run. The plan must change only the three services, the
   gateway and its config. Apply.

**Check:** the table in
[section 4 of the session-token runbook](session-tokens-and-saml-identity-providers.md#4-bringing-an-environment-online)
passes against `gateway_url`, and *Staging Environment Power Management* with `status` succeeds.

## 7. Point the app at it

In the app repository, on a new branch:

```powershell
python tools/set-backend-hosts.py --staging <gateway_url>
```

It updates every place the app keeps the address: the build settings, the environment list, the
release manifest and the tests. Open a pull request and merge it once *iOS release validation* passes.

**Check:** `python tools/set-backend-hosts.py --check` passes. On a device or simulator running the
staging build, sign in with your hybridcloudworks.com account and open a case.

The new Apple app ID, signing profile and store record are separate; the app repository's
`docs/wiki/adr/ADR-020-foliocliq-product-name.md` lists those steps. A simulator doesn't need them.

## 8. Remove the old environment

Only after step 7's check passes.

1. See what's there. This changes nothing:

   ```powershell
   python tools/cleanup_cloud.py preview --target lapluma --scope project
   ```

   Add `--azure-subscription <subscription ID>` for each Azure subscription you have. This repository
   never deployed to Azure as far as its records show, so expect nothing there.
2. Read the list. `--scope project` takes a whole project, and refuses any that holds something this
   product didn't make. **The old staging project is one: your website uses it too, so never delete
   that project itself.** Its LaPluma parts have a preview of their own:

   ```powershell
   python tools/cleanup_cloud.py preview --target lapluma --project project-27d49bcd-4a1d-4d7a-8a7 --include-identity
   ```

   `lapluma-dev-gcp` holds nothing else, so it can go whole, and it doesn't have to wait for step 7.
3. Delete with the command the preview printed. [Clean Up the Demo Cloud
   Resources](clean-up-cloud-demos.md) explains the report, and what outlives a delete.
4. By hand, from the end of that report: the HCP workspace `lapluma-staging`, and in Entra **LaPluma
   Staging** and the **LaPluma App Review** group. Nothing else in Entra.

**Check:** `python tools/cleanup_cloud.py verify --plan cleanup-plan.json` says *Gone* for every line.
Then sign in to the app, to your website's admin page and to your PC once more. All three must still
work.

You can undo a deleted project for 30 days with `gcloud projects undelete <project ID>`.

## 9. Rename the repositories

Any day, but not while a deploy is running. The deploy identity is tied to the repository's number,
not its name, so deploys keep working.

1. Rename on GitHub: `PEN-lapluma_app` to `Work-foliocliq_app`, and `PEN-lapluma_infra` to
   `Work-foliocliq_infra`. Never create anything under the old names again: GitHub redirects old links
   only while they stay free.
2. In a clone of each repository, on a new branch:

   ```powershell
   git remote set-url origin https://github.com/HybridCloudWorks/Work-foliocliq_infra   # or _app
   git grep -lI "PEN-lapluma_" -- . ":!CHANGELOG.md" | ForEach-Object {
     $path = Join-Path $PWD $_
     $text = [IO.File]::ReadAllText($path) -replace 'PEN-lapluma_(app|infra)', 'Work-foliocliq_$1'
     [IO.File]::WriteAllText($path, $text)
   }
   ```

   Open a pull request in each. The checks that look for a repository's name change with it.
3. The documentation sites move to `hybridcloudworks.github.io/Work-foliocliq_infra/` and `…_app/`. The
   old addresses stop working and don't redirect.
4. In HCP Terraform, check that the workspace still points at the renamed repository.

**Check:** `git grep "PEN-lapluma_"` finds only `CHANGELOG.md`, both documentation sites open at their
new addresses, and *Deploy to GCP Cloud Run* for staging still succeeds.

## 10. Move to foliocliq.com

Only once you own the domain. Until then the app and backend use no address on it.

1. **Sign-in:** in Entra, **Custom domain names > Add**, `foliocliq.com`, and add the TXT record it asks
   for. Don't make it the primary domain. Then create the test users on it, such as
   `reviewer@foliocliq.com`, assign them to **Foliocliq Staging**, and add `foliocliq.com` to
   `allowedDomains` in a new version of `fc-saml-idps-staging`. Start a new core API revision by running
   the deploy workflow.
2. **The app:** `python tools/set-backend-hosts.py --domain foliocliq.com` in the app repository sets
   the privacy, support and passkey addresses. Passkeys also need Apple's association file at
   `https://foliocliq.com/.well-known/apple-app-site-association`.
3. **The backend's address** can stay as Google made it. Putting it on the domain needs a load
   balancer, which costs more than the rest of staging together, so leave that for the pilot. When you
   do it, `session_token_issuer` is the only setting to change here, and the Entra app's two addresses
   change with it.

**Check:** sign in to the app as `reviewer@foliocliq.com`.

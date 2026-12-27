# Foliocliq Lean GCP Infrastructure as Code (Terraform)

This directory contains the modular, production-grade, and cost-optimized Terraform infrastructure for Foliocliq on Google Cloud Platform, delivering on task **INF-16** and implementing the approved **Lean Managed GCP Architecture**.

## Architecture & Security Invariants

1. **Zero Static Deployment Keys**:
   - Authenticated via GitHub Actions OIDC Workload Identity Federation (`modules/iam`). No long-lived service account JSON keys exist.
2. **Least Privilege & Role Isolation**:
   - `core-api` & `workflow-api`: Authorized for Cloud SQL and private storage buckets. They reach Cloud SQL over Direct VPC egress on its private address; the instance has no public IPv4 address and accepts encrypted connections only (`ssl_mode = "ENCRYPTED_ONLY"`).
   - `workflow-api` signs Cloud Storage upload URLs as itself through IAM `signBlob`, holding `roles/iam.serviceAccountTokenCreator` on its own service account only.
   - `processing-worker`: Strictly isolated from the database. Denied Cloud SQL roles, credentials, and database network routes. Operates purely through signed storage objects and Pub/Sub messages. Internal ingress; its only invoker is the push subscription's OIDC identity (`fc-ps-invoker-<env>`).
   - `acquisition-runner`: Authorized to stage official forms in `fc-artifacts` and trigger Pub/Sub notifications.
3. **Authenticated Edge and Second Lock**:
   - API Gateway requires a Foliocliq session JWT (`securityDefinitions.foliocliq_session`, built from `session_token_issuer` and `session_token_audience`) on every route except health, readiness, `/.well-known/jwks.json`, and the SAML endpoints. Both APIs validate the same token again.
   - The signing key and SAML IdP certificates live in Secret Manager (`fc-session-signing-key-<env>`, `fc-saml-idps-<env>`). They are created outside Terraform so key material never enters state, and `terraform apply` fails until both exist. See [`docs/runbooks/session-tokens-and-saml-identity-providers.md`](../../docs/runbooks/session-tokens-and-saml-identity-providers.md).
4. **Cost Optimization (<$100/mo Total Pilot Footprint)**:
   - **Cloud SQL PostgreSQL 16**: Defaults to `db-g1-small` (1 shared vCPU, 1.7 GB RAM) for Pilot at ~$25–$35/month (vs. legacy $100–$130/month) with SSD storage auto-grow and automated backups.
   - **Scale-to-Zero Compute**: Cloud Run v2 services (`core-api`, `workflow-api`, `processing-worker`) are configured with `min_instance_count = 0` and `cpu_idle = true`, keeping low-traffic pilot compute within GCP's 2M monthly free requests tier.
   - **Zero Cloud NAT Costs**: Direct IAM Unix sockets and Direct VPC Egress eliminate the ~$32.40/month idle Cloud NAT gateway charge.
   - **Storage Lifecycle Policies**: 1-day auto-deletion for temporary scratch chunks; 30-day Nearline transition for retained evidence.
   - **Serverless Event Bus**: Pub/Sub topic and subscription with exponential backoff and dead-letter queue (`fc-processing-dlq`).

## Directory Layout

```text
infra/terraform/
├── modules/
│   ├── iam/           # Workload Identity Federation & service accounts
│   ├── network/       # VPC, subnet, and Private Services Access for Cloud SQL
│   ├── storage/       # GCS buckets (artifacts, documents, scratch) + lifecycle
│   ├── database/      # Cloud SQL PostgreSQL 16 + Secret Manager credentials
│   ├── messaging/     # Pub/Sub topics, subscriptions, and DLQ
│   ├── compute/       # Cloud Run v2 services with scale-to-zero
│   └── gateway/       # Google API Gateway config and endpoint
└── environments/
    ├── dev/           # Ephemeral development environment
    ├── staging/       # Pre-pilot integration validation
    └── pilot/         # Supervised pilot environment
```

## How to Plan and Apply

1. Copy `terraform.tfvars.example` to `terraform.tfvars` in your target environment:
   ```bash
   cd infra/terraform/environments/pilot
   cp terraform.tfvars.example terraform.tfvars
   ```
2. Initialize and validate:
   ```bash
   terraform init
   terraform validate
   ```
3. Plan:
   ```bash
   terraform plan -out=tfplan
   ```

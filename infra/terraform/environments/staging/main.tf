terraform {
  required_version = ">= 1.5.0"

  cloud {
    organization = "hcw"
    workspaces {
      name = "foliocliq-staging"
    }
  }

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
    google-beta = {
      source  = "hashicorp/google-beta"
      version = "~> 6.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

provider "google-beta" {
  project = var.project_id
  region  = var.region
}

locals {
  # Google's public sample, which answers on every path. Same default as modules/compute.
  placeholder_image = "us-docker.pkg.dev/cloudrun/container/hello"
}

module "iam" {
  source      = "../../modules/iam"
  project_id  = var.project_id
  environment = var.environment
}

module "network" {
  source      = "../../modules/network"
  project_id  = var.project_id
  environment = var.environment
  region      = var.region
}

module "storage" {
  source                     = "../../modules/storage"
  project_id                 = var.project_id
  environment                = var.environment
  region                     = var.region
  core_api_sa_email          = module.iam.core_api_sa_email
  workflow_api_sa_email      = module.iam.workflow_api_sa_email
  processing_worker_sa_email = module.iam.processing_worker_sa_email
  acquisition_sa_email       = module.iam.acquisition_sa_email
}

module "database" {
  source                 = "../../modules/database"
  project_id             = var.project_id
  environment            = var.environment
  region                 = var.region
  vpc_network_id         = module.network.vpc_id
  private_vpc_connection = module.network.private_vpc_connection
  db_tier                = "db-g1-small"
  availability_type      = "ZONAL"
}

# Push delivery to the worker with an OIDC token for the invoker account, and a notification on the
# quarantine bucket that feeds it (INF-28).
module "messaging" {
  source                  = "../../modules/messaging"
  environment             = var.environment
  processing_worker_url   = module.compute.processing_worker_url
  pubsub_invoker_sa_email = module.iam.pubsub_invoker_sa_email
  quarantine_bucket_name  = module.storage.quarantine_bucket_name
}

module "compute" {
  source                     = "../../modules/compute"
  project_id                 = var.project_id
  environment                = var.environment
  region                     = var.region
  core_api_image             = var.first_build ? local.placeholder_image : "${var.region}-docker.pkg.dev/${var.project_id}/foliocliq-services-${var.environment}/core-api:latest"
  workflow_api_image         = var.first_build ? local.placeholder_image : "${var.region}-docker.pkg.dev/${var.project_id}/foliocliq-services-${var.environment}/workflow-api:latest"
  processing_worker_image    = var.first_build ? local.placeholder_image : "${var.region}-docker.pkg.dev/${var.project_id}/foliocliq-services-${var.environment}/processing-worker:latest"
  core_api_sa_email          = module.iam.core_api_sa_email
  workflow_api_sa_email      = module.iam.workflow_api_sa_email
  processing_worker_sa_email = module.iam.processing_worker_sa_email
  gateway_sa_email           = module.iam.gateway_sa_email
  pubsub_invoker_sa_email    = module.iam.pubsub_invoker_sa_email
  db_connection_name         = module.database.instance_connection_name
  db_private_ip              = module.database.instance_private_ip
  vpc_network                = module.network.vpc_name
  vpc_subnetwork             = module.network.subnet_name
  quarantine_bucket_name     = module.storage.quarantine_bucket_name
  session_token_issuer       = var.session_token_issuer
  session_token_audience     = var.session_token_audience
  session_token_jwks_uri     = var.session_token_jwks_uri
}

module "gateway" {
  source                 = "../../modules/gateway"
  project_id             = var.project_id
  environment            = var.environment
  region                 = var.region
  core_api_url           = module.compute.core_api_url
  workflow_api_url       = module.compute.workflow_api_url
  gateway_sa_email       = module.iam.gateway_sa_email
  session_token_issuer   = var.session_token_issuer
  session_token_audience = var.session_token_audience
  session_token_jwks_uri = var.session_token_jwks_uri
}

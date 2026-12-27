variable "project_id" {
  description = "GCP Project ID for staging"
  type        = string
}

variable "region" {
  description = "Deployment region"
  type        = string
  default     = "us-central1"
}

variable "environment" {
  description = "Environment name"
  type        = string
  default     = "staging"
}

variable "first_build" {
  description = "True only for the first apply in a new project: the image repository is still empty, so the services start on a placeholder until the deploy workflow has pushed the real images"
  type        = bool
  default     = false
}

variable "session_token_issuer" {
  description = "Issuer of Foliocliq session tokens and this environment's public API base URL: https://<API Gateway hostname> (terraform output gateway_url) or the custom domain in front of it, no trailing slash"
  type        = string
}

variable "session_token_audience" {
  description = "Audience of Foliocliq session tokens, shared by both APIs and API Gateway"
  type        = string
  default     = "foliocliq-api-staging"
}

variable "session_token_jwks_uri" {
  description = "Optional override for the session-token JWK Set. Empty means <session_token_issuer>/.well-known/jwks.json"
  type        = string
  default     = ""
}

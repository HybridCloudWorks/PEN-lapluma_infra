locals {
  # The core API serves its public signing keys here; the path is anonymous below so the gateway
  # can fetch them through itself.
  session_token_jwks_uri = var.session_token_jwks_uri != "" ? var.session_token_jwks_uri : "${var.session_token_issuer}/.well-known/jwks.json"
}

resource "google_api_gateway_api" "api" {
  provider = google-beta
  api_id   = "fc-gateway-api-${var.environment}"
}

resource "google_api_gateway_api_config" "api_cfg" {
  provider             = google-beta
  api                  = google_api_gateway_api.api.api_id
  api_config_id_prefix = "fc-cfg-${var.environment}-"

  gateway_config {
    backend_config {
      google_service_account = var.gateway_sa_email != "" ? var.gateway_sa_email : null
    }
  }

  openapi_documents {
    document {
      path = "spec.yaml"
      contents = base64encode(<<-EOF
swagger: "2.0"
info:
  title: "Foliocliq API Gateway (${var.environment})"
  description: "Unified public ingress for Foliocliq Core and Workflow services"
  version: "1.0.0"
schemes:
  - "https"
produces:
  - "application/json"
# Every operation requires a Foliocliq session token (an RS256 JWT minted by the core API after a
# verified SAML sign-in) unless it opts out with `security: []`. Only health, readiness, the
# public signing keys, and the sign-in endpoints a caller uses before holding a token opt out:
# the three SAML endpoints and the code-for-token exchange at /auth/token.
securityDefinitions:
  foliocliq_session:
    authorizationUrl: ""
    flow: "implicit"
    type: "oauth2"
    x-google-issuer: "${var.session_token_issuer}"
    x-google-jwks_uri: "${local.session_token_jwks_uri}"
    x-google-audiences: "${var.session_token_audience}"
security:
  - foliocliq_session: []
paths:
  /.well-known/jwks.json:
    get:
      summary: "Session Token Signing Keys"
      operationId: "sessionTokenJwks"
      security: []
      x-google-backend:
        address: "${var.core_api_url}/.well-known/jwks.json"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "JWK Set"
  /catalog/health:
    get:
      summary: "Catalog Health"
      operationId: "catalogHealthLegacy"
      security: []
      x-google-backend:
        address: "${var.core_api_url}/health"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "OK"
  /catalog/healthz:
    get:
      summary: "Catalog Health Probe"
      operationId: "catalogHealth"
      security: []
      x-google-backend:
        address: "${var.core_api_url}/health"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "OK"
  /catalog/ready:
    get:
      summary: "Catalog Readiness Probe"
      operationId: "catalogReady"
      security: []
      x-google-backend:
        address: "${var.core_api_url}/ready"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Ready"
  /workflow/health:
    get:
      summary: "Workflow Health"
      operationId: "workflowHealthLegacy"
      security: []
      x-google-backend:
        address: "${var.workflow_api_url}/health"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "OK"
  /workflow/healthz:
    get:
      summary: "Workflow Health Probe"
      operationId: "workflowHealth"
      security: []
      x-google-backend:
        address: "${var.workflow_api_url}/health"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "OK"
  /auth/saml/metadata:
    get:
      summary: "SAML Metadata"
      operationId: "samlMetadata"
      security: []
      produces:
        - "application/samlmetadata+xml"
      x-google-backend:
        address: "${var.core_api_url}/auth/saml/metadata"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Metadata"
  /auth/saml/login:
    get:
      summary: "SAML Login"
      operationId: "samlLogin"
      security: []
      parameters:
        - name: "domain"
          in: "query"
          required: true
          type: "string"
        - name: "provider"
          in: "query"
          required: false
          type: "string"
        - name: "redirect_uri"
          in: "query"
          required: true
          type: "string"
        - name: "code_challenge"
          in: "query"
          required: true
          type: "string"
        - name: "code_challenge_method"
          in: "query"
          required: true
          type: "string"
        - name: "state"
          in: "query"
          required: true
          type: "string"
      x-google-backend:
        address: "${var.core_api_url}/auth/saml/login"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '302':
          description: "Redirect to the IdP with SAMLRequest and RelayState"
        '400':
          description: "Bad Request"
        '503':
          description: "Sign-in Not Configured"
  /auth/saml/acs/{tenantId}:
    post:
      summary: "SAML Assertion Consumer Service"
      operationId: "samlAcs"
      security: []
      parameters:
        - name: "tenantId"
          in: "path"
          required: true
          type: "string"
      x-google-backend:
        address: "${var.core_api_url}"
        jwt_audience: "${var.core_api_url}"
        path_translation: APPEND_PATH_TO_ADDRESS
      responses:
        '302':
          description: "Redirect to the app with a one-time code, or with error=access_denied"
        '400':
          description: "Bad Request"
        '503':
          description: "Sign-in Not Configured"
  /auth/token:
    post:
      summary: "Sign-in Code Exchange"
      operationId: "authToken"
      security: []
      x-google-backend:
        address: "${var.core_api_url}/auth/token"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Session Token"
        '400':
          description: "Bad Request"
        '503':
          description: "Sign-in Not Configured"
  /v1/catalog/categories:
    get:
      summary: "Catalog Categories"
      operationId: "catalogCategories"
      x-google-backend:
        address: "${var.core_api_url}/v1/catalog/categories"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Hierarchy"
  /v1/catalog/packages:
    get:
      summary: "Catalog Packages"
      operationId: "catalogPackages"
      parameters:
        - name: "categoryCode"
          in: "query"
          required: false
          type: "string"
        - name: "subcategoryCode"
          in: "query"
          required: false
          type: "string"
        - name: "activationState"
          in: "query"
          required: false
          type: "string"
      x-google-backend:
        address: "${var.core_api_url}/v1/catalog/packages"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Packages"
  /v1/library/collections:
    get:
      summary: "Document Collections"
      operationId: "gatewayListCollections"
      x-google-backend:
        address: "${var.core_api_url}/v1/library/collections"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Collections"
  /v1/cases:
    get:
      summary: "Workflow Cases"
      operationId: "gatewayListCases"
      x-google-backend:
        address: "${var.workflow_api_url}/v1/cases"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Cases"
  /v1/session:
    get:
      summary: "Workflow Session Context"
      operationId: "gatewaySession"
      x-google-backend:
        address: "${var.workflow_api_url}/v1/session"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Session"
  /v1/clients:
    get:
      summary: "Client Directory"
      operationId: "gatewayListClients"
      parameters:
        - name: "query"
          in: "query"
          required: false
          type: "string"
        - name: "cursor"
          in: "query"
          required: false
          type: "string"
      x-google-backend:
        address: "${var.workflow_api_url}/v1/clients"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Clients"
    post:
      summary: "Create Client"
      operationId: "gatewayCreateClient"
      parameters:
        - name: "Idempotency-Key"
          in: "header"
          required: false
          type: "string"
        - name: "body"
          in: "body"
          required: true
          schema:
            type: "object"
      x-google-backend:
        address: "${var.workflow_api_url}/v1/clients"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '201':
          description: "Client Created"
        '400':
          description: "Bad Request"
        '409':
          description: "Conflict"
        '422':
          description: "Validation Error"
  /v1/cases/{caseId}/workspace:
    get:
      summary: "Get Case Workspace"
      operationId: "gatewayGetCaseWorkspace"
      parameters:
        - name: "caseId"
          in: "path"
          required: true
          type: "string"
      x-google-backend:
        address: "${var.workflow_api_url}"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: APPEND_PATH_TO_ADDRESS
      responses:
        '200':
          description: "Case Workspace"
        '404':
          description: "Not Found"
  /v1/cases/{caseId}/sections/{sectionId}/commit:
    post:
      summary: "Commit Section Values"
      operationId: "gatewayCommitSection"
      parameters:
        - name: "caseId"
          in: "path"
          required: true
          type: "string"
        - name: "sectionId"
          in: "path"
          required: true
          type: "string"
        - name: "Idempotency-Key"
          in: "header"
          required: false
          type: "string"
        - name: "If-Match"
          in: "header"
          required: false
          type: "string"
        - name: "body"
          in: "body"
          required: true
          schema:
            type: "object"
      x-google-backend:
        address: "${var.workflow_api_url}"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: APPEND_PATH_TO_ADDRESS
      responses:
        '200':
          description: "Section Committed"
        '400':
          description: "Bad Request"
        '404':
          description: "Not Found"
        '409':
          description: "Conflict"
        '412':
          description: "Version Conflict"
  /v1/library/blueprints:
    get:
      summary: "List Document Blueprints"
      operationId: "gatewayListBlueprints"
      parameters:
        - name: "query"
          in: "query"
          required: false
          type: "string"
      x-google-backend:
        address: "${var.core_api_url}/v1/library/blueprints"
        jwt_audience: "${var.core_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '200':
          description: "Blueprints"
  /v1/library/blueprints/{namespace}/{blueprintId}:
    get:
      summary: "Get Document Blueprint"
      operationId: "gatewayGetBlueprint"
      parameters:
        - name: "namespace"
          in: "path"
          required: true
          type: "string"
        - name: "blueprintId"
          in: "path"
          required: true
          type: "string"
        - name: "revision"
          in: "query"
          required: false
          type: "integer"
      x-google-backend:
        address: "${var.core_api_url}"
        jwt_audience: "${var.core_api_url}"
        path_translation: APPEND_PATH_TO_ADDRESS
      responses:
        '200':
          description: "Blueprint"
        '404':
          description: "Not Found"
  /v1/library/blueprints/{namespace}/{blueprintId}/guidance:
    get:
      summary: "Get Document Blueprint Guidance"
      operationId: "gatewayGetBlueprintGuidance"
      parameters:
        - name: "namespace"
          in: "path"
          required: true
          type: "string"
        - name: "blueprintId"
          in: "path"
          required: true
          type: "string"
      x-google-backend:
        address: "${var.core_api_url}"
        jwt_audience: "${var.core_api_url}"
        path_translation: APPEND_PATH_TO_ADDRESS
      responses:
        '200':
          description: "Blueprint Guidance"
        '404':
          description: "Not Found"
  /v1/documents/upload-sessions:
    post:
      summary: "Create Upload Session"
      operationId: "gatewayCreateUploadSession"
      parameters:
        - name: "Idempotency-Key"
          in: "header"
          required: false
          type: "string"
      x-google-backend:
        address: "${var.workflow_api_url}/v1/documents/upload-sessions"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: CONSTANT_ADDRESS
      responses:
        '201':
          description: "Upload Session Created"
        '400':
          description: "Bad Request"
        '422':
          description: "Validation Error"
  /v1/documents/upload-sessions/{sessionId}/complete:
    post:
      summary: "Complete Upload Session"
      operationId: "gatewayCompleteUploadSession"
      parameters:
        - name: "sessionId"
          in: "path"
          required: true
          type: "string"
        - name: "Idempotency-Key"
          in: "header"
          required: false
          type: "string"
      x-google-backend:
        address: "${var.workflow_api_url}"
        jwt_audience: "${var.workflow_api_url}"
        path_translation: APPEND_PATH_TO_ADDRESS
      responses:
        '200':
          description: "Upload Complete"
        '400':
          description: "Bad Request"
        '422':
          description: "Validation Error"
EOF
      )
    }
  }

  lifecycle {
    create_before_destroy = true
  }
}

resource "google_api_gateway_gateway" "gw" {
  provider   = google-beta
  api_config = google_api_gateway_api_config.api_cfg.id
  gateway_id = "fc-gateway-${var.environment}"
  region     = var.region
}

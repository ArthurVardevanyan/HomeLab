# pr-agent GCP integration.
#
# The pr-agent Deployment reads its GitHub App credentials from GCP Secret
# Manager (jw instance) via External Secrets Operator. ESO authenticates with
# Workload Identity Federation: it mints a token for the pr-agent Kubernetes
# ServiceAccount, exchanges it at STS through the okd-homelab-wif pool, and
# lands on the pr-agent GSA below. No long-lived keys are stored in-cluster.
#
# The three jw_-prefixed secrets are created EMPTY here; jw imports the actual
# values out-of-band (gcloud / console) so the secret material never lands in
# terraform state. If a secret already exists in the project, `terraform import`
# it before apply.

# jw's email address, read from Vault so the IAM grants below stay in sync with
# the source of truth. The secret/ mount is a versioned (v2) KV engine, which
# rejects raw paths, so use the v2-aware data source (mount + name; the secret
# lives at mount "secret", path "jw", key "email"). The upstream-deprecated
# ephemeral alternative can't feed the Google provider's member argument (not a
# write-only attribute), so the data source is the practical choice here.
# Pre-versioning secrets are still served on raw paths via the compat layer,
# hence the older vault_generic_secret sources in main.tf keep working.
data "vault_kv_secret_v2" "jw" {
  mount = "secret"
  name  = "jw"
}

resource "google_service_account" "pr_agent" {
  project      = "homelab-${local.project_id}"
  account_id   = "pr-agent"
  display_name = "pr-agent"
}

# Let the pr-agent Kubernetes ServiceAccount impersonate this GSA via the
# okd-homelab-wif pool. Subject format: system:serviceaccount:<ns>:<sa>.
resource "google_service_account_iam_member" "pr_agent_wif" {
  service_account_id = google_service_account.pr_agent.id
  role               = "roles/iam.workloadIdentityUser"
  member             = "principal://iam.googleapis.com/projects/${local.homelab_project_num}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.okd_homelab_wif.workload_identity_pool_id}/subject/system:serviceaccount:pr-agent:pr-agent"
}

# --- jw's GitHub App credentials (empty containers; values imported separately) ---

resource "google_secret_manager_secret" "jw_github_app" {
  project   = "homelab-${local.project_id}"
  secret_id = "jw_github_app"
  labels    = {}

  replication {
    auto {}
  }
}

resource "google_secret_manager_secret" "jw_github_pk" {
  project   = "homelab-${local.project_id}"
  secret_id = "jw_github_pk"
  labels    = {}

  replication {
    auto {}
  }
}

resource "google_secret_manager_secret" "jw_webhook" {
  project   = "homelab-${local.project_id}"
  secret_id = "jw_webhook"
  labels    = {}

  replication {
    auto {}
  }
}

# ESO's read path: the pr-agent GSA may read (but not write) the secrets.
resource "google_secret_manager_secret_iam_member" "jw_github_app_pr_agent" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_github_app.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.pr_agent.email}"
}

resource "google_secret_manager_secret_iam_member" "jw_github_pk_pr_agent" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_github_pk.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.pr_agent.email}"
}

resource "google_secret_manager_secret_iam_member" "jw_webhook_pr_agent" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_webhook.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.pr_agent.email}"
}

# jw may add new secret versions (import the values) and view secret metadata;
# reading the payload itself requires secretAccessor, which only the pr-agent
# GSA holds (see the ESO read-path grants above).
resource "google_secret_manager_secret_iam_member" "jw_github_app_adder" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_github_app.secret_id
  role      = "roles/secretmanager.secretVersionAdder"
  member    = "user:${data.vault_kv_secret_v2.jw.data["email"]}"
}

resource "google_secret_manager_secret_iam_member" "jw_github_pk_adder" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_github_pk.secret_id
  role      = "roles/secretmanager.secretVersionAdder"
  member    = "user:${data.vault_kv_secret_v2.jw.data["email"]}"
}

resource "google_secret_manager_secret_iam_member" "jw_webhook_adder" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_webhook.secret_id
  role      = "roles/secretmanager.secretVersionAdder"
  member    = "user:${data.vault_kv_secret_v2.jw.data["email"]}"
}

resource "google_secret_manager_secret_iam_member" "jw_github_app_viewer" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_github_app.secret_id
  role      = "roles/secretmanager.viewer"
  member    = "user:${data.vault_kv_secret_v2.jw.data["email"]}"
}

resource "google_secret_manager_secret_iam_member" "jw_github_pk_viewer" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_github_pk.secret_id
  role      = "roles/secretmanager.viewer"
  member    = "user:${data.vault_kv_secret_v2.jw.data["email"]}"
}

resource "google_secret_manager_secret_iam_member" "jw_webhook_viewer" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_webhook.secret_id
  role      = "roles/secretmanager.viewer"
  member    = "user:${data.vault_kv_secret_v2.jw.data["email"]}"
}

# pr-agent GCP integration (jw instance).
#
# The pr-agent-jw Deployment reads its GitHub App credentials from GCP Secret
# Manager via External Secrets Operator, authenticated with Workload Identity
# Federation. ESO v1.2.0 uses the STS-exchanged token directly as the WIF
# principal (GSA impersonation would need ESO 2.5.0), so secretAccessor is
# granted to the dedicated pr-agent-jw ServiceAccount's principal — never the
# main instance's shared pr-agent SA. No long-lived keys are stored in-cluster.
#
# The three jw_-prefixed secrets are created EMPTY here; jw imports the values
# out-of-band so the secret material never lands in terraform state. If a
# secret already exists in the project, `terraform import` it before apply.

# WIF principal for the dedicated pr-agent-jw ServiceAccount (okd-homelab-wif
# pool; google.subject = assertion.sub).
locals {
  pr_agent_jw_wif_principal = "principal://iam.googleapis.com/projects/${local.homelab_project_num}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.okd_homelab_wif.workload_identity_pool_id}/subject/system:serviceaccount:pr-agent:pr-agent-jw"
}

# jw's email address, read from Vault so the IAM grants below stay in sync with
# the source of truth. The secret/ mount is a versioned (v2) KV engine, which
# rejects raw paths, so use the v2-aware data source (mount + name; the secret
# lives at mount "secret", path "jw", key "email"). The upstream-deprecated
# ephemeral alternative can't feed the Google provider's member argument (not a
# write-only attribute), so the data source is the practical choice here.
# Pre-versioning secrets are still served on raw paths via the compat layer,
# hence the older vault_generic_secret sources in main.tf keep working.
#
# NOTE: this reads the whole secret/jw KV into state; only "email" is used.
# Keep secret/jw to non-sensitive keys, or move email to its own Vault path.
data "vault_kv_secret_v2" "jw" {
  mount = "secret"
  name  = "jw"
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

# ESO read path: the pr-agent-jw WIF principal may read (not write) these.
resource "google_secret_manager_secret_iam_member" "jw_github_app_pr_agent" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_github_app.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.pr_agent_jw_wif_principal
}

resource "google_secret_manager_secret_iam_member" "jw_github_pk_pr_agent" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_github_pk.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.pr_agent_jw_wif_principal
}

resource "google_secret_manager_secret_iam_member" "jw_webhook_pr_agent" {
  project   = "homelab-${local.project_id}"
  secret_id = google_secret_manager_secret.jw_webhook.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.pr_agent_jw_wif_principal
}

# jw may add new secret versions (import the values) and view secret metadata;
# reading the payload itself requires secretAccessor, which only the WIF
# principal holds (see the ESO read-path grants above).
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

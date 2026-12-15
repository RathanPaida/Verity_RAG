# Protection rules of the GitHub environment: who must approve, and that only release tags may deploy. Without
# them the environment exists but approves everything. Managed here when var.github_reviewers is set, which needs a
# GITHUB_TOKEN with administration rights on the repository; otherwise set both rules by hand (infra/README.md).

locals {
  github_parts = split("/", var.github_repository)
  github       = length(var.github_reviewers) > 0 ? 1 : 0
}

provider "github" {
  owner = local.github_parts[0]
}

data "github_user" "reviewers" {
  for_each = toset(var.github_reviewers)
  username = each.value
}

resource "github_repository_environment" "this" {
  count               = local.github
  repository          = local.github_parts[1]
  environment         = var.environment
  prevent_self_review = length(var.github_reviewers) > 1
  reviewers {
    users = [for u in data.github_user.reviewers : u.id]
  }
  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "release_tags" {
  count       = local.github
  repository  = local.github_parts[1]
  environment = github_repository_environment.this[0].environment
  tag_pattern = "v*"
}

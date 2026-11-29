# The EA repo's deploy (its BAO_TOKEN: Deploy workflow and `make app-up`). Written here from the
# plan (EA vague 4, section 1.2), NOT copied from the live vault: compare with
# `make vault-cli args="policy read ea-deploy"` before
#   make vault-cli args="policy write ea-deploy -" < openbao/policies/ea-deploy.hcl
#
# infra/env is read today (EA_DB_PASSWORD, EA_S3_SECRET_KEY, and EA_DIGEST_S3_SECRET_KEY for
# `make s3-provision app=ea-digest`); infra/ea is EA's own (the pipelines worker's secrets,
# PIPELINES_INVENTORY_TOKEN included). Never infra/homelab-inventory: the Portainer key stays here.
# renew-self / lookup-self come from the default policy.
path "infra/data/env" { capabilities = ["read"] }
path "infra/data/ea" { capabilities = ["read"] }

# The only ENV below is the broker's in-cluster service URL; BuildKit's
# SecretsUsedInArgOrEnv check flags any ENV by name pattern, so skip that check
# here rather than leave a warning in every build log.
# check=skip=SecretsUsedInArgOrEnv

# clonerefs + github-token-broker git credential helper.
#
# The image replaces `decoration_config.utility_images.clonerefs` on Prow jobs
# that clone private repositories. clonerefs still performs the clone; only the
# credential comes from the broker, so no PAT / SSH key / App private key is
# mounted into the Pod that runs pull-request code.
#
# Both images are pinned by tag: bump the ARG, rebuild, and re-run
# test/smoke.sh. There is no multi-arch manifest for the upstream clonerefs
# image, so this build is linux/amd64 only.
#
#   docker build --platform linux/amd64 -t prow-clonerefs-broker:dev .

ARG CLONEREFS_IMAGE=ghcr.io/ti-community-infra/prow/clonerefs:v20250901-6582ce2de
ARG BROKER_HELPER_IMAGE=ghcr.io/pingcap-qe/ee-apps/github-token-broker-git-credential:v2026.10.25-6-g9218dd0

FROM ${BROKER_HELPER_IMAGE} AS broker

FROM ${CLONEREFS_IMAGE}

LABEL org.opencontainers.image.description="clonerefs that authenticates git through github-token-broker instead of a standing credential"
LABEL org.opencontainers.image.licenses=MIT
LABEL org.opencontainers.image.source=https://github.com/PingCAP-QE/ee-apps

# Trust the broker's serving CA. Prow's decoration cannot add volumes or env to
# utility containers, so the CA has to be baked in. Source of truth is the
# `github-token-broker-ca` ConfigMap in the broker's namespace; see ca/README.md
# for how to refresh it.
COPY ca/pingcap-internal-services-ca.crt /usr/local/share/ca-certificates/pingcap-internal-services-ca.crt
RUN update-ca-certificates

COPY --from=broker /ko-app/git-credential /ko-app/git-credential
COPY entrypoint.sh /ko-app/entrypoint.sh
RUN chmod 0755 /ko-app/entrypoint.sh

# Cluster-local address from the broker serving certificate's SAN:
# github-token-broker.github-token-broker.svc.cluster.local
ENV TOKEN_BROKER_URL=https://github-token-broker.github-token-broker.svc.cluster.local

ENTRYPOINT ["/ko-app/entrypoint.sh"]

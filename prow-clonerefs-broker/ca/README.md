# Broker serving CA

`pingcap-internal-services-ca.crt` is baked into the image because Prow's pod
decoration cannot add volumes or environment variables to utility containers
(`clonerefs` is one), so the image cannot read the CA from a ConfigMap at
runtime.

## Source of truth

The certificate is the `ca.crt` key of the `github-token-broker-ca` ConfigMap in
the broker's namespace (`github-token-broker`), and it signs the broker serving
certificate whose SAN is
`github-token-broker.github-token-broker.svc.cluster.local`.

## Refresh

When the internal services CA rotates, the broker starts serving a certificate
signed by the new CA and images with the old CA fail TLS verification. Refresh
and rebuild:

```sh
kubectl -n github-token-broker get configmap github-token-broker-ca \
  -o jsonpath='{.data.ca\.crt}' > ca/pingcap-internal-services-ca.crt

docker build --platform linux/amd64 -t prow-clonerefs-broker:dev .
./test/smoke.sh        # exercises the helper end to end
```

The repository only publishes the image from `main`, so the refreshed CA
reaches clusters on the next merge to `main` (or the next tagged release).

## Where the trust comes from at runtime

`update-ca-certificates` in the Dockerfile adds the file to
`/etc/ssl/certs`, which is the bundle Go and git use by default. No environment
variable is needed, which is why the image works without any decoration support.

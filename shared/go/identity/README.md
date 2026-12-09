# Shared Go identity middleware

Use `identity.Middleware` to verify credentials and attach a principal to a
standard `net/http` request. `identity.FromContext` reads the principal.
`NewOIDCCredentials` shares discovery and the public-key cache while verifying
distinct audiences for browser and machine credentials. Services using
Kubernetes can supply a TokenReview client to `NewServiceAccountVerifier`.

Set `HTTPOptions.BrowserTokenHeader` to the header populated by your Gateway.
Use `BrowserMode` to select the requests that accept or require browser
credentials. A missing browser mode accepts bearer credentials only. The
forwarded token header is removed before the request reaches the service.
`BrowserIDTokenFromContext` exposes a verified token for delegated authorization.

The service handles missing or rejected identities and applies authorization.
Use `CredentialPresented` to limit an explicitly configured local fallback
to requests without credentials. The middleware leaves unverified requests
without a principal and never derives an identity from user-asserted headers.

Within ee-apps, consumers can depend on this module through a relative
`replace` in their own `go.mod`. Remember to include the shared directory in
the consumer's CI and image-build triggers.

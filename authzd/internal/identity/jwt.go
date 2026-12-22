package identity

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"time"
	"unicode"

	"github.com/jwx-go/jwkfetch/v4"
	"github.com/lestrrat-go/httprc/v3"
	"github.com/lestrrat-go/jwx/v4/jwt"
)

type Principal struct {
	Subject               string
	GoogleWorkspaceDomain string
	GoogleWorkspaceEmail  string
}

const googleIssuer = "https://accounts.google.com"

var workspaceDomainPattern = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$`)

type JWTConfig struct {
	ExcludedAudiences     []string
	JWKSURL               string
	Issuer                string
	Audiences             []string
	PrincipalPrefix       string
	SubjectClaim          string
	GoogleWorkspaceDomain string
}

type JWTVerifier struct {
	config JWTConfig
	cache  *jwkfetch.Cache
}

func NewJWTVerifier(ctx context.Context, cfg JWTConfig) (*JWTVerifier, error) {
	if cfg.Issuer == "" || len(cfg.Audiences) == 0 || cfg.PrincipalPrefix == "" {
		return nil, errors.New("issuer, audience, and principal prefix are required")
	}
	for _, audience := range cfg.Audiences {
		if audience == "" || strings.TrimSpace(audience) != audience {
			return nil, errors.New("audiences must contain nonempty values without surrounding whitespace")
		}
		if slices.Contains(cfg.ExcludedAudiences, audience) {
			return nil, errors.New("accepted and excluded audiences must be distinct")
		}
	}
	cfg.Audiences = slices.Clone(cfg.Audiences)
	cfg.ExcludedAudiences = slices.Clone(cfg.ExcludedAudiences)
	issuer, err := url.Parse(cfg.Issuer)
	if err != nil || issuer.Scheme != "https" || issuer.Host == "" || issuer.User != nil || issuer.RawQuery != "" || issuer.Fragment != "" {
		return nil, errors.New("issuer must be a trusted HTTPS URL without credentials or query parameters")
	}
	if !strings.HasPrefix(cfg.PrincipalPrefix, "user:") && !strings.HasPrefix(cfg.PrincipalPrefix, "workload:") {
		return nil, errors.New("principal prefix must identify a user or workload")
	}
	if cfg.SubjectClaim == "" {
		cfg.SubjectClaim = "sub"
	}
	if cfg.GoogleWorkspaceDomain != "" && (cfg.Issuer != googleIssuer ||
		!strings.HasPrefix(cfg.PrincipalPrefix, "user:") || cfg.SubjectClaim != "sub" ||
		!workspaceDomainPattern.MatchString(cfg.GoogleWorkspaceDomain)) {
		return nil, errors.New("Google Workspace membership requires a Google user credential and a lowercase DNS domain")
	}
	u, err := url.Parse(cfg.JWKSURL)
	if err != nil || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || (u.Scheme != "https" && !(u.Scheme == "http" && isLoopbackHost(u.Hostname()))) {
		return nil, errors.New("JWKS URL must use HTTPS (HTTP is allowed only for loopback tests)")
	}
	client := &http.Client{
		Timeout: 10 * time.Second,
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if len(via) >= 5 || req.URL.Scheme != u.Scheme || !strings.EqualFold(req.URL.Host, u.Host) {
				return http.ErrUseLastResponse
			}
			return nil
		},
	}
	cache, err := jwkfetch.NewCache(ctx, httprc.NewClient(),
		jwkfetch.WithHTTPClient(jwkfetch.WrapHTTPClientDefaults(client)),
		jwkfetch.WithMaxBodySize(1<<20),
	)
	if err != nil {
		return nil, fmt.Errorf("create JWKS cache: %w", err)
	}
	if err := cache.Register(ctx, cfg.JWKSURL, jwkfetch.WithWaitReady(true)); err != nil {
		_ = cache.Shutdown(context.Background())
		return nil, errors.New("register JWKS endpoint")
	}
	return &JWTVerifier{config: cfg, cache: cache}, nil
}

func isLoopbackHost(host string) bool {
	if strings.EqualFold(host, "localhost") {
		return true
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}

func (v *JWTVerifier) Verify(ctx context.Context, raw string) (Principal, error) {
	if strings.TrimSpace(raw) == "" {
		return Principal{}, errors.New("missing identity token")
	}
	keys, err := v.cache.Lookup(ctx, v.config.JWKSURL)
	if err != nil {
		return Principal{}, errors.New("identity key set unavailable")
	}
	token, err := jwt.ParseString(raw,
		jwt.WithKeySet(keys),
		jwt.WithIssuer(v.config.Issuer),
		jwt.WithRequiredClaim("exp"),
		jwt.WithRequiredClaim("sub"),
	)
	if err != nil {
		return Principal{}, errors.New("identity token validation failed")
	}
	audiences, _ := token.Audience()
	// Signature, issuer, expiry and required claims have already been checked.
	// Accept any configured audience, but never a token that also targets the
	// opposite trust domain, even when one of its audiences is accepted here.
	accepted := false
	for _, audience := range audiences {
		if slices.Contains(v.config.ExcludedAudiences, audience) {
			return Principal{}, errors.New("identity token spans browser and machine audiences")
		}
		accepted = accepted || slices.Contains(v.config.Audiences, audience)
	}
	if !accepted {
		return Principal{}, errors.New("identity token audience is not accepted")
	}
	value, ok := token.Field(v.config.SubjectClaim)
	if !ok {
		return Principal{}, errors.New("identity token is missing its configured subject claim")
	}
	subject, ok := value.(string)
	if !ok || strings.TrimSpace(subject) == "" || strings.ContainsAny(subject, "\r\n") {
		return Principal{}, errors.New("identity token has an invalid subject claim")
	}
	principal := Principal{Subject: v.config.PrincipalPrefix + subject}
	if domain := v.config.GoogleWorkspaceDomain; domain != "" {
		if email := googleWorkspaceEmail(token, domain); email != "" {
			principal.GoogleWorkspaceDomain = domain
			// OpenFGA user identifiers must not be interpreted as usersets or wildcards.
			if !strings.ContainsAny(email, ":#*") && !strings.ContainsFunc(email, func(c rune) bool {
				return unicode.IsSpace(c) || unicode.IsControl(c)
			}) {
				principal.GoogleWorkspaceEmail = strings.ToLower(email)
			}
		}
	}
	return principal, nil
}

// googleWorkspaceEmail reads only claims from an already verified Google ID token.
func googleWorkspaceEmail(token jwt.Token, domain string) string {
	rawHD, _ := token.Field("hd")
	hd, _ := rawHD.(string)
	rawEmail, _ := token.Field("email")
	email, _ := rawEmail.(string)
	rawVerified, _ := token.Field("email_verified")
	verified, _ := rawVerified.(bool)
	localPart, emailDomain, _ := strings.Cut(email, "@")
	if verified && localPart != "" && strings.EqualFold(hd, domain) && strings.EqualFold(emailDomain, domain) {
		return email
	}
	return ""
}

func (v *JWTVerifier) Close(ctx context.Context) error {
	return v.cache.Shutdown(ctx)
}

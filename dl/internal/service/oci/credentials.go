package oci

import (
	"context"
	"fmt"
	"strings"

	"golang.org/x/oauth2/google"
	"oras.land/oras-go/v2/registry/remote/auth"
)

func (s *ocisrvc) registryCredential(ctx context.Context, host string) (auth.Credential, error) {
	host, err := normalizeRegistryHost(host)
	if err != nil {
		return auth.EmptyCredential, err
	}
	s.mu.RLock()
	useADC := s.artifactRegistryADC && strings.HasSuffix(host, "-docker.pkg.dev")
	static := *s.credential
	s.mu.RUnlock()
	if !useADC {
		return static, nil
	}

	s.mu.Lock()
	if s.garTokenSource == nil {
		// The reusable source outlives individual requests and refreshes tokens.
		source, err := google.DefaultTokenSource(context.Background(), "https://www.googleapis.com/auth/cloud-platform")
		if err != nil {
			s.mu.Unlock()
			return auth.EmptyCredential, fmt.Errorf("initialize GAR credentials: %w", err)
		}
		s.garTokenSource = source
	}
	source := s.garTokenSource
	s.mu.Unlock()
	token, err := source.Token()
	if err != nil {
		return auth.EmptyCredential, fmt.Errorf("refresh GAR credentials: %w", err)
	}
	if token == nil || token.AccessToken == "" {
		return auth.EmptyCredential, fmt.Errorf("empty GAR access token")
	}
	return auth.Credential{Username: "oauth2accesstoken", Password: token.AccessToken}, nil
}

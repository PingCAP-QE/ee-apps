package oci

import (
	"context"
	"errors"
	"io"
	"log"
	"os"
	"path/filepath"
	"testing"

	"golang.org/x/oauth2"
	"oras.land/oras-go/v2/registry/remote/auth"
)

func TestRegistryCredentials(t *testing.T) {
	for _, tc := range []struct {
		name, config, host, username, password string
	}{
		{"opt in GAR", "artifact_registry_adc: true", "us-docker.pkg.dev", "oauth2accesstoken", "short-lived-token"},
		{"static default", "", "us-docker.pkg.dev", "robot", "static-password"},
		{"Harbor unchanged", "artifact_registry_adc: true", "hub.pingcap.net", "robot", "static-password"},
		{"suffix boundary", "artifact_registry_adc: true", "us-docker.pkg.dev.example.com", "robot", "static-password"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			file := filepath.Join(t.TempDir(), "oci.yaml")
			writeCredentialConfig(t, file, tc.config)
			s := New(log.New(io.Discard, "", 0), &file, []string{tc.host}).(*ocisrvc)
			s.garTokenSource = oauth2.StaticTokenSource(&oauth2.Token{AccessToken: "short-lived-token"})
			got, err := registryCredential(s, tc.host)
			if err != nil || got.Username != tc.username || got.Password != tc.password {
				t.Fatalf("unexpected registry credential selection (error=%v)", err)
			}
		})
	}
}

func TestGARCredentialFailureDoesNotUseStaticPassword(t *testing.T) {
	file := filepath.Join(t.TempDir(), "oci.yaml")
	writeCredentialConfig(t, file, "artifact_registry_adc: true")
	s := New(log.New(io.Discard, "", 0), &file, []string{"us-docker.pkg.dev"}).(*ocisrvc)
	s.garTokenSource = failedTokenSource{}
	got, err := registryCredential(s, "us-docker.pkg.dev")
	if err == nil || got != auth.EmptyCredential {
		t.Fatal("ADC failure must return an error and no fallback credential")
	}
}

func TestGAREmptyTokenDoesNotUseStaticPassword(t *testing.T) {
	file := filepath.Join(t.TempDir(), "oci.yaml")
	writeCredentialConfig(t, file, "artifact_registry_adc: true")
	s := New(log.New(io.Discard, "", 0), &file, []string{"us-docker.pkg.dev"}).(*ocisrvc)
	s.garTokenSource = oauth2.StaticTokenSource(&oauth2.Token{})
	got, err := registryCredential(s, "us-docker.pkg.dev")
	if err == nil || got != auth.EmptyCredential {
		t.Fatal("empty ADC token must return an error and no fallback credential")
	}
}

func TestReloadRegistryCredentialMode(t *testing.T) {
	file := filepath.Join(t.TempDir(), "oci.yaml")
	writeCredentialConfig(t, file, "")
	s := New(log.New(io.Discard, "", 0), &file, []string{"us-docker.pkg.dev"}).(*ocisrvc)
	s.garTokenSource = oauth2.StaticTokenSource(&oauth2.Token{AccessToken: "short-lived-token"})
	for _, tc := range []struct{ config, want string }{
		{"artifact_registry_adc: true", "short-lived-token"},
		{"artifact_registry_adc: false", "static-password"},
	} {
		writeCredentialConfig(t, file, tc.config)
		if err := s.Reload(context.Background(), file); err != nil {
			t.Fatal(err)
		}
		got, err := registryCredential(s, "us-docker.pkg.dev")
		if err != nil || got.Password != tc.want {
			t.Fatalf("credential mode did not reload (error=%v)", err)
		}
	}
}

func registryCredential(s *ocisrvc, host string) (auth.Credential, error) {
	repo, err := s.GetTargetRepo(host + "/project/package")
	if err != nil {
		return auth.EmptyCredential, err
	}
	return repo.Client.(*auth.Client).Credential(context.Background(), host)
}

func writeCredentialConfig(t *testing.T, file, mode string) {
	t.Helper()
	if err := os.WriteFile(file, []byte("username: robot\npassword: static-password\n"+mode+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
}

type failedTokenSource struct{}

func (failedTokenSource) Token() (*oauth2.Token, error) {
	return nil, errors.New("ADC unavailable")
}

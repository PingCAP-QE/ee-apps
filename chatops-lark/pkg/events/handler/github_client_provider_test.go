package handler

import (
	"context"
	"reflect"
	"testing"

	"github.com/google/go-github/v68/github"
)

type stubGitHubClientProvider struct {
	repo        string
	permissions map[string]string
	client      *github.Client
}

func (s *stubGitHubClientProvider) newClient(repo string, permissions map[string]string) *github.Client {
	s.repo = repo
	s.permissions = permissions
	return s.client
}

func TestNewRegistryImageGitHubClientScopesToWorkflowRepository(t *testing.T) {
	provider := &stubGitHubClientProvider{client: github.NewClient(nil)}
	ctx := context.WithValue(context.Background(), ctxKeyGitHubClient, gitHubClientProvider(provider))

	gc, downloadClient, err := newRegistryImageGitHubClient(ctx, registryImageWorkflowConfig{
		Owner: "tidbcloud",
		Repo:  "docker-image-controller",
	})
	if err != nil {
		t.Fatalf("newRegistryImageGitHubClient() error = %v", err)
	}
	if gc == nil {
		t.Fatal("github client is nil")
	}
	if provider.repo != "tidbcloud/docker-image-controller" {
		t.Fatalf("client repo = %q", provider.repo)
	}
	if !reflect.DeepEqual(provider.permissions, registryImagePermissions) {
		t.Fatalf("client permissions = %#v, want %#v", provider.permissions, registryImagePermissions)
	}
	if downloadClient == nil {
		t.Fatal("download client is nil")
	}
	if downloadClient.Transport != nil {
		t.Fatal("the artifact download client must not carry the GitHub API auth transport")
	}
}

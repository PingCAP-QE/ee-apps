// Package token reads the pod's own service account token so that outbound
// calls can be authenticated by the service receiving them.
//
// The token is not a secret shared between services: it is issued by this
// cluster's API server to this pod, has a short expiry, and is verified by the
// receiving side with a TokenReview. Nothing here is a key the authorization
// plane and a business service both hold.
package token

import (
	"fmt"
	"os"
	"strings"
)

// DefaultPath is where the kubelet projects a pod's own token. It is the
// standard location created by the default `kube-api-access-*` volume, with a
// short expiry that the kubelet rotates in place.
const DefaultPath = "/var/run/secrets/kubernetes.io/serviceaccount/token"

// Source reads a service account token from disk.
//
// It reads on every call instead of caching: the kubelet replaces the file when
// the token nears expiry, and a cached copy would hand out a token that has
// already been rotated away.
type Source struct {
	path string
}

// NewSource returns a Source for path. An empty path selects DefaultPath.
func NewSource(path string) *Source {
	if path == "" {
		path = DefaultPath
	}
	return &Source{path: path}
}

// Path is the file this source reads, for diagnostics.
func (s *Source) Path() string {
	return s.path
}

// Bearer returns an Authorization header value ("Bearer <token>").
func (s *Source) Bearer() (string, error) {
	raw, err := os.ReadFile(s.path)
	if err != nil {
		return "", fmt.Errorf("read service account token %s: %w", s.path, err)
	}
	value := strings.TrimSpace(string(raw))
	if value == "" {
		return "", fmt.Errorf("service account token %s is empty", s.path)
	}
	return "Bearer " + value, nil
}

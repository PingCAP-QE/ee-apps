package logserver

import (
	"crypto/sha256"
	"fmt"
	"net/http"
	"slices"
	"time"

	"sigs.k8s.io/controller-runtime/pkg/client"

	api "github.com/PingCAP-QE/ee-apps/mac-builder-operator/api/v1alpha1"
	"github.com/PingCAP-QE/ee-apps/mac-builder-operator/internal/logauth"
)

// Authorizer returns a storage identity and HTTP status. Only a verified
// MacBuild UID can select a log, even when Kubernetes reuses a build name.
type Authorizer func(r *http.Request, namespace, name string) (string, int)

// Authorize resolves assignments with the manager's uncached API reader.
// Never infer the agent from headers added by the Service proxy.
func Authorize(policyFile string, builds client.Reader) Authorizer {
	var replay logauth.ReplayGuard
	return func(r *http.Request, namespace, name string) (string, int) {
		if r.Header.Get(logauth.Header) == "" {
			return "", http.StatusUnauthorized
		}
		// A ConfigMap projection is atomically replaced on grant updates.
		keys, err := logauth.LoadKeys(policyFile)
		if err != nil {
			return "", http.StatusUnauthorized
		}
		now := time.Now()
		grant, uid, attempt, err := keys.Verify(r, now)
		if err != nil || !replay.Accept(r.Header.Get(logauth.Header), now) {
			return "", http.StatusUnauthorized
		}
		read := r.Method == http.MethodGet
		readerKey := len(grant.ReadUIDs) > 0
		if grant.Namespace != namespace || read != readerKey {
			return "", http.StatusForbidden
		}
		var build api.MacBuild
		if err := builds.Get(r.Context(), client.ObjectKey{Namespace: namespace, Name: name}, &build); err != nil || build.UID == "" {
			return "", http.StatusForbidden
		}
		current := string(build.UID)
		if read {
			if !slices.Contains(grant.ReadUIDs, current) {
				return "", http.StatusForbidden
			}
		} else if current != uid || !assigned(&build, grant.Agent, attempt) {
			return "", http.StatusForbidden
		}
		// Hash a versioned UID to separate new objects from legacy name-based logs.
		return fmt.Sprintf("uid.%x", sha256.Sum256([]byte(current))), http.StatusOK
	}
}

func assigned(build *api.MacBuild, agent string, attempt int32) bool {
	status := build.Status
	switch status.Phase {
	case api.PhasePreparing, api.PhaseBuilding, api.PhasePublishing:
	default:
		return false
	}
	a := status.Assignment
	return build.DeletionTimestamp == nil && attempt > 0 && a != nil && a.AgentName == agent &&
		a.Attempt == attempt && status.WorkerID != nil && *status.WorkerID == agent
}

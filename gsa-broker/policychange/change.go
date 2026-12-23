// Package policychange plans edits against a trusted source version.
// It cannot write the source, mutate the ledger or issue credentials.
package policychange

import (
	"encoding/json"
	"errors"
	"math"
	"slices"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

type Edit struct {
	Action       string     `json:"action"`
	Upstream     string     `json:"upstream"`
	Advisory     string     `json:"advisory,omitempty"`
	Revision     string     `json:"revision,omitempty"`
	LeaseSeconds int64      `json:"leaseSeconds,omitempty"`
	RenewBefore  int64      `json:"renewBefore,omitempty"`
	NotAfter     *time.Time `json:"notAfter,omitempty"`
}

// Observation comes from the scoped controller, never the request body.
// Clean means the controller has durably revoked and finished cleanup.
type Observation struct {
	Version       string
	UpstreamID    int64
	Advisory      string
	At            time.Time
	Paused, Clean bool
	Generation    uint64
}

var invalid = errors.New("invalid GSA edit or stale observation")

func Apply(raw []byte, edit Edit, obs Observation, now time.Time) ([]byte, error) {
	cfg, err := onboarding.ParseConfig(raw)
	if err != nil || obs.At.After(now) || now.Sub(obs.At) > 3*time.Minute || obs.Advisory != edit.Advisory {
		return nil, invalid
	}
	for i := range cfg.Discovery {
		p := &cfg.Discovery[i]
		if p.UpstreamID != obs.UpstreamID || p.Upstream != edit.Upstream {
			continue
		}
		switch edit.Action {
		case "pause", "resume":
			if edit.Advisory == "" || edit.LeaseSeconds != 0 || edit.RenewBefore != 0 || edit.Revision != "" || edit.NotAfter != nil {
				return nil, invalid
			}
			for _, r := range cfg.Registrations {
				if r.UpstreamID == p.UpstreamID && r.GHSA == edit.Advisory {
					return nil, invalid
				}
			}
			paused := slices.Contains(p.Paused, edit.Advisory)
			if edit.Action == "pause" {
				if paused {
					return nil, invalid
				}
				p.Paused = append(p.Paused, edit.Advisory)
			} else {
				if !paused || !obs.Paused || !obs.Clean || (!p.NotAfter.IsZero() && !p.NotAfter.After(now)) {
					return nil, invalid
				}
				if obs.Generation < p.Resume[edit.Advisory] {
					return nil, invalid
				}
				n := obs.Generation
				if n == math.MaxUint64 {
					return nil, invalid
				}
				p.Paused = slices.DeleteFunc(p.Paused, func(v string) bool { return v == edit.Advisory })
				if p.Resume == nil {
					p.Resume = make(map[string]uint64)
				}
				p.Resume[edit.Advisory] = n + 1
			}
		case "revise":
			// Preserve a longer lease only while it matches the current source.
			changedLease := edit.LeaseSeconds != p.LeaseSeconds
			if edit.Advisory != "" || edit.Revision == p.Revision || (changedLease && edit.LeaseSeconds > 86400) {
				return nil, invalid
			}
			if edit.NotAfter != nil {
				if !edit.NotAfter.After(now) {
					return nil, invalid
				}
				p.NotAfter = edit.NotAfter.UTC()
			}
			p.Revision = edit.Revision
			p.LeaseSeconds = edit.LeaseSeconds
			p.RenewBefore = edit.RenewBefore
		default:
			return nil, invalid
		}
		if cfg.Validate() != nil {
			return nil, invalid
		}
		return json.Marshal(cfg)
	}
	return nil, invalid
}

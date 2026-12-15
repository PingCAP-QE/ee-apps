// Package buildplan resolves an approved private PR into a reviewable build
// request. It never grants GitHub access, submits CI jobs or publishes artifacts.
package buildplan

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"regexp"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

type Source interface {
	Identity(context.Context) (onboarding.User, error)
	Repo(context.Context, string) (onboarding.Repository, error)
	Advisory(context.Context, onboarding.Registration) (onboarding.Advisory, error)
	Pull(context.Context, string, int) (onboarding.Pull, error)
	Commit(context.Context, string, string) (onboarding.Commit, error)
}

type Request struct {
	OperationID string
	PR          int
	ExpectedSHA string
	RequestedBy string
}

type Plan struct {
	ID                  string                  `json:"id"`
	Intent              string                  `json:"intent"`
	Scenario            string                  `json:"scenario"`
	RequestedBy         string                  `json:"requested_by"`
	CreatedAt           time.Time               `json:"created_at"`
	ExpiresAt           time.Time               `json:"expires_at"`
	Registration        onboarding.Registration `json:"registration"`
	ApprovalFingerprint string                  `json:"approval_fingerprint"`
	BotID               int64                   `json:"bot_user_id"`
	PR                  int                     `json:"pr"`
	HeadRef             string                  `json:"head_ref"`
	HeadSHA             string                  `json:"head_sha"`
	Tree                string                  `json:"tree"`
	BaseRef             string                  `json:"base_ref"`
	BaseSHA             string                  `json:"base_sha"`
	Component           string                  `json:"component"`
	Platform            string                  `json:"platform"`
	Profile             string                  `json:"profile"`
	Registry            string                  `json:"registry"`
	Tests               string                  `json:"tests"`
}

var sha = regexp.MustCompile(`^[0-9a-f]{40}$`)

// Resolve requires fresh controller readiness and independently verifies the
// bot, advisory membership, fork identity and exact PR head. Metadata checks do
// not execute candidate code. A plan does not itself authorize CI submission.
func Resolve(ctx context.Context, cfg onboarding.Config, policy Policy, records map[string]*onboarding.Record, source Source, req Request, now time.Time) (Plan, error) {
	fail := func(code string) (Plan, error) { return Plan{}, errors.New(code) }
	if err := policy.Validate(); err != nil {
		return Plan{}, err
	}
	if err := cfg.Validate(); err != nil {
		return fail("invalid_registration_config")
	}
	if req.PR <= 0 || !sha.MatchString(req.ExpectedSHA) || req.RequestedBy == "" {
		return fail("invalid_build_request")
	}
	var registration *onboarding.Registration
	for i := range cfg.Registrations {
		if cfg.Registrations[i].OperationID == req.OperationID {
			registration = &cfg.Registrations[i]
		}
	}
	if registration == nil {
		return fail("registration_missing")
	}
	r := *registration
	// The initial product/platform is deliberately fixed, not selected by a
	// caller-controlled clone URL or image/registry override.
	if r.Upstream != "pingcap/tidb" {
		return fail("unsupported_component")
	}
	if !r.Enabled || !now.Before(r.ExpiresAt) || r.ApprovedAt.After(now.Add(30*time.Second)) {
		return fail("registration_inactive")
	}
	record := records[r.OperationID]
	if record == nil || record.State != onboarding.AccessReady || record.Reason != "" || record.BotID != cfg.BotID || record.Fingerprint != r.Fingerprint() || record.Registration.Fingerprint() != r.Fingerprint() {
		return fail("access_not_ready")
	}
	if record.VerifiedAt.IsZero() || record.VerifiedAt.After(now.Add(30*time.Second)) || now.Sub(record.VerifiedAt) > 3*time.Minute {
		return fail("access_verification_stale")
	}
	u, err := source.Identity(ctx)
	if err != nil {
		return Plan{}, err
	}
	if u.ID != cfg.BotID {
		return fail("source_identity_mismatch")
	}
	upstream, err := source.Repo(ctx, r.Upstream)
	if err != nil {
		return Plan{}, err
	}
	if upstream.ID != r.UpstreamID || upstream.FullName != r.Upstream {
		return fail("upstream_identity_mismatch")
	}
	a, err := source.Advisory(ctx, r)
	if err != nil {
		return Plan{}, err
	}
	if a.GHSA != r.GHSA || a.State != "draft" || a.Fork == nil || a.Fork.ID != r.ForkID || a.Fork.FullName != r.Fork || !a.Fork.Private {
		return fail("advisory_scope_mismatch")
	}
	member := false
	for _, user := range a.Users {
		if user.ID == cfg.BotID {
			member = true
		}
	}
	if !member {
		return fail("source_collaborator_removed")
	}
	fork, err := source.Repo(ctx, r.Fork)
	if err != nil {
		return Plan{}, err
	}
	if fork.ID != r.ForkID || fork.FullName != r.Fork || !fork.Private {
		return fail("fork_identity_mismatch")
	}
	p, err := source.Pull(ctx, r.Fork, req.PR)
	if err != nil {
		return Plan{}, err
	}
	if p.Number != req.PR || p.State != "open" || p.Head.Repo == nil || p.Head.Repo.ID != r.ForkID || p.Head.SHA != req.ExpectedSHA || p.Head.Ref == "" || p.Base.Repo == nil || p.Base.Repo.ID != r.ForkID || !sha.MatchString(p.Base.SHA) || p.Base.Ref == "" {
		return fail("pull_pin_mismatch")
	}
	commit, err := source.Commit(ctx, r.Fork, req.ExpectedSHA)
	if err != nil {
		return Plan{}, err
	}
	if commit.SHA != req.ExpectedSHA || !sha.MatchString(commit.Tree.SHA) {
		return fail("commit_tree_mismatch")
	}
	id := make([]byte, 12)
	if _, err := rand.Read(id); err != nil {
		return fail("request_id_unavailable")
	}
	expires := now.Add(15 * time.Minute)
	if r.ExpiresAt.Before(expires) {
		expires = r.ExpiresAt
	}
	return Plan{ID: "g" + hex.EncodeToString(id), Intent: "build", Scenario: "gsa", RequestedBy: req.RequestedBy, CreatedAt: now.UTC(), ExpiresAt: expires.UTC(), Registration: r, ApprovalFingerprint: r.Fingerprint(), BotID: cfg.BotID, PR: req.PR, HeadRef: p.Head.Ref, HeadSHA: req.ExpectedSHA, Tree: commit.Tree.SHA, BaseRef: p.Base.Ref, BaseSHA: p.Base.SHA, Component: "tidb", Platform: "linux/amd64", Profile: "release", Registry: policy.ScenarioRegistries["gsa"], Tests: "not_run"}, nil
}

package buildplan

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

type fakeSource struct {
	user           onboarding.User
	upstream, fork onboarding.Repository
	advisory       onboarding.Advisory
	pull           onboarding.Pull
	commit         onboarding.Commit
	calls          int
}

func (f *fakeSource) Identity(context.Context) (onboarding.User, error) {
	f.calls++
	return f.user, nil
}
func (f *fakeSource) Repo(_ context.Context, name string) (onboarding.Repository, error) {
	f.calls++
	if name == f.upstream.FullName {
		return f.upstream, nil
	}
	return f.fork, nil
}
func (f *fakeSource) Advisory(context.Context, onboarding.Registration) (onboarding.Advisory, error) {
	f.calls++
	return f.advisory, nil
}
func (f *fakeSource) Pull(context.Context, string, int) (onboarding.Pull, error) {
	f.calls++
	return f.pull, nil
}
func (f *fakeSource) Commit(context.Context, string, string) (onboarding.Commit, error) {
	f.calls++
	return f.commit, nil
}

func fixture() (onboarding.Config, map[string]*onboarding.Record, *fakeSource, Request, time.Time) {
	now := time.Date(2026, 12, 15, 0, 0, 0, 0, time.UTC)
	r := onboarding.Registration{OperationID: "approved-001", ApprovedBy: "operator", ApprovedAt: now.Add(-time.Hour), ExpiresAt: now.Add(time.Hour), Enabled: true, UpstreamID: 10, Upstream: "pingcap/tidb", GHSA: "GHSA-aaaa-bbbb-cccc", ForkID: 20, Fork: "example/private-fork", InviterIDs: []int64{1}}
	cfg := onboarding.Config{BotID: 2, AdminID: 1, AdminTokenFile: "/management", InvitationTokenFile: "/invitation", SourceTokenFile: "/source", Registrations: []onboarding.Registration{r}}
	record := &onboarding.Record{Registration: r, Fingerprint: r.Fingerprint(), BotID: 2, State: onboarding.AccessReady, VerifiedAt: now.Add(-time.Minute)}
	f := &fakeSource{user: onboarding.User{ID: 2}, upstream: onboarding.Repository{ID: 10, FullName: r.Upstream}, fork: onboarding.Repository{ID: 20, FullName: r.Fork, Private: true}}
	f.advisory = onboarding.Advisory{GHSA: r.GHSA, State: "draft", Fork: &f.fork, Users: []onboarding.User{f.user}}
	f.pull.Number = 1
	f.pull.State = "open"
	f.pull.Head.Repo = &f.fork
	f.pull.Head.Ref = "patch"
	f.pull.Head.SHA = strings.Repeat("a", 40)
	f.pull.Base.Repo = &f.fork
	f.pull.Base.Ref = "release-8.5"
	f.pull.Base.SHA = strings.Repeat("b", 40)
	f.commit.SHA = f.pull.Head.SHA
	f.commit.Tree.SHA = strings.Repeat("c", 40)
	return cfg, map[string]*onboarding.Record{r.OperationID: record}, f, Request{OperationID: r.OperationID, PR: 1, ExpectedSHA: f.pull.Head.SHA, RequestedBy: "operator"}, now
}

func testPolicy() Policy {
	return Policy{ScenarioRegistries: map[string]string{"dev": "us-docker.pkg.dev/build-project/dev", "hotfix": "us-docker.pkg.dev/build-project/hotfix", "gsa": "us-docker.pkg.dev/build-project/security"}}
}

func TestResolvePinsApprovedPrivatePullWithoutMutations(t *testing.T) {
	cfg, records, f, req, now := fixture()
	p, err := Resolve(context.Background(), cfg, testPolicy(), records, f, req, now)
	if err != nil {
		t.Fatal(err)
	}
	if p.HeadSHA != req.ExpectedSHA || p.Tree != f.commit.Tree.SHA || p.Tests != "not_run" || p.Intent != "build" || p.ExpiresAt != now.Add(15*time.Minute) {
		t.Fatalf("unexpected plan: %+v", p)
	}
	second, err := Resolve(context.Background(), cfg, testPolicy(), records, f, req, now)
	if err != nil || p.ID == second.ID {
		t.Fatal("attempts need distinct opaque candidate IDs")
	}
	data, err := p.MarshalDocument()
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		PipelineRun struct {
			Metadata struct{ Name, Namespace string }
			Spec     struct {
				Params       []struct{ Name, Value string }
				TaskRunSpecs []struct{ PipelineTaskName, ServiceAccountName string }
				Workspaces   []struct {
					Name   string
					Secret map[string]string
				}
			}
		} `json:"pipeline_run"`
	}
	if err := json.Unmarshal(data, &doc); err != nil {
		t.Fatal(err)
	}
	run := doc.PipelineRun
	if run.Metadata.Name != "gsa-"+p.ID || run.Metadata.Namespace != "ee-cd" {
		t.Fatal("unexpected target")
	}
	params := map[string]string{}
	for _, v := range run.Spec.Params {
		params[v.Name] = v.Value
	}
	if params["scenario"] != "gsa" || params["expected-tree"] != p.Tree || params["git-revision"] != req.ExpectedSHA || params["git-ref"] != req.ExpectedSHA || params["registry"] != p.Registry || params["publisher-url"] != "" || params["image-publisher-url"] != "" || params["git-auth-app"] != "false" {
		t.Fatal("unsafe build inputs")
	}
	if strings.Contains(string(data), `"/management"`) || strings.Contains(string(data), `"/invitation"`) || strings.Contains(string(data), `"/source"`) {
		t.Fatal("credential paths leaked into build plan")
	}
}

func TestResolveRejectsInactiveOrUnreadyOperationsBeforeGitHub(t *testing.T) {
	for _, name := range []string{"expired", "disabled", "missing", "revoked", "blocked", "reason", "stale", "future", "fingerprint", "bot", "changed-approval", "bad-sha", "bad-pr"} {
		t.Run(name, func(t *testing.T) {
			cfg, records, f, req, now := fixture()
			r := records[req.OperationID]
			switch name {
			case "expired":
				cfg.Registrations[0].ExpiresAt = now
			case "disabled":
				cfg.Registrations[0].Enabled = false
			case "missing":
				cfg.Registrations = nil
			case "revoked":
				r.State = onboarding.Revoked
			case "blocked":
				r.State = onboarding.Blocked
			case "reason":
				r.Reason = "source_access_lost"
			case "stale":
				r.VerifiedAt = now.Add(-4 * time.Minute)
			case "future":
				r.VerifiedAt = now.Add(time.Minute)
			case "fingerprint":
				r.Fingerprint = "changed"
			case "bot":
				r.BotID = 3
			case "changed-approval":
				cfg.Registrations[0].ApprovedBy = "other"
			case "bad-sha":
				req.ExpectedSHA = "main"
			case "bad-pr":
				req.PR = 0
			}
			if _, err := Resolve(context.Background(), cfg, testPolicy(), records, f, req, now); err == nil {
				t.Fatal("expected rejection")
			}
			if f.calls != 0 {
				t.Fatal("inactive inputs contacted GitHub")
			}
		})
	}
}

func TestResolveFailsClosedOnGitHubScopeAndHeadChanges(t *testing.T) {
	for _, name := range []string{"source-bot", "upstream", "fork-id", "fork-public", "advisory", "published", "removed-collaborator", "closed-pr", "foreign-head", "moved-head", "bad-tree"} {
		t.Run(name, func(t *testing.T) {
			cfg, records, f, req, now := fixture()
			switch name {
			case "source-bot":
				f.user.ID = 3
			case "upstream":
				f.upstream.ID = 11
			case "fork-id":
				f.fork.ID = 21
			case "fork-public":
				f.fork.Private = false
			case "advisory":
				f.advisory.GHSA = "GHSA-xxxx-yyyy-zzzz"
			case "published":
				f.advisory.State = "published"
			case "removed-collaborator":
				f.advisory.Users = nil
			case "closed-pr":
				f.pull.State = "closed"
			case "foreign-head":
				f.pull.Head.Repo = &onboarding.Repository{ID: 99}
			case "moved-head":
				f.pull.Head.SHA = strings.Repeat("d", 40)
			case "bad-tree":
				f.commit.Tree.SHA = "invalid"
			}
			if _, err := Resolve(context.Background(), cfg, testPolicy(), records, f, req, now); err == nil {
				t.Fatal("expected rejection")
			}
		})
	}
}

func TestResolveRequiresDistinctConfiguredGSARegistry(t *testing.T) {
	for _, policy := range []Policy{
		{},
		{ScenarioRegistries: map[string]string{"dev": "us-docker.pkg.dev/project/dev"}},
		{ScenarioRegistries: map[string]string{"gsa": "https://us-docker.pkg.dev/project/security"}},
		{ScenarioRegistries: map[string]string{"gsa": "us-docker.pkg.dev/project/security/nested"}},
		{ScenarioRegistries: map[string]string{"gsa": "us-docker.pkg.dev/project/hotfix", "hotfix": "us-docker.pkg.dev/project/hotfix"}},
	} {
		cfg, records, source, req, now := fixture()
		if _, err := Resolve(t.Context(), cfg, policy, records, source, req, now); err == nil {
			t.Fatal("invalid or missing GSA policy must not use a default destination")
		}
		if source.calls != 0 {
			t.Fatal("invalid policy contacted GitHub")
		}
	}
}

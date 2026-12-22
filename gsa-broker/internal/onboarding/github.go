package onboarding

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/google/go-github/v93/github"
)

type User struct {
	ID    int64  `json:"id"`
	Login string `json:"login"`
}
type Repository struct {
	ID       int64  `json:"id"`
	FullName string `json:"full_name"`
	Private  bool   `json:"private"`
}
type advisoryTeam = struct {
	ID int64 `json:"id"`
}

type Advisory struct {
	GHSA  string         `json:"ghsa_id"`
	State string         `json:"state"`
	Fork  *Repository    `json:"private_fork"`
	Users []User         `json:"collaborating_users"`
	Teams []advisoryTeam `json:"collaborating_teams"`
}
type Invitation struct {
	ID          int64      `json:"id"`
	Repository  Repository `json:"repository"`
	Invitee     User       `json:"invitee"`
	Inviter     User       `json:"inviter"`
	Permissions string     `json:"permissions"`
	CreatedAt   time.Time  `json:"created_at"`
	Expired     bool       `json:"expired"`
}
type Receipt struct {
	Status    int
	RequestID string
}

type pullRef struct {
	SHA  string      `json:"sha"`
	Ref  string      `json:"ref"`
	Repo *Repository `json:"repo"`
}

type Pull struct {
	UpdatedAt time.Time `json:"updated_at"`
	Number    int       `json:"number"`
	State     string    `json:"state"`
	Head      pullRef   `json:"head"`
	Base      pullRef   `json:"base"`
}

type Commit struct {
	SHA  string `json:"sha"`
	Tree struct {
		SHA string `json:"sha"`
	} `json:"tree"`
}

func (c *Client) Pull(ctx context.Context, fork string, number int) (Pull, error) {
	owner, repo, _ := strings.Cut(fork, "/")
	pull, resp, err := c.github.PullRequests.Get(ctx, owner, repo, number)
	return projectPull(pull), githubError(resp, err)
}

func (c *Client) Commit(ctx context.Context, fork, sha string) (Commit, error) {
	owner, repo, _ := strings.Cut(fork, "/")
	result, resp, err := c.github.Git.GetCommit(ctx, owner, repo, sha)
	commit := Commit{SHA: result.GetSHA()}
	commit.Tree.SHA = result.GetTree().GetSHA()
	return commit, githubError(resp, err)
}

type APIError struct {
	Status  int
	RetryAt time.Time
}

func (e *APIError) Error() string { return fmt.Sprintf("github_http_%d", e.Status) }

type Client struct {
	github *github.Client
}

// A reconciliation snapshots its credentials. Rotation is picked up by the
// next controller instance, so identity checks and mutations use the same token.
func NewClient(token string) *Client {
	client, err := newClient(token, nil)
	if err != nil {
		panic("invalid_github_client_configuration")
	}
	return client
}

func newClient(token string, baseURL *string) (*Client, error) {
	transport := &http.Client{
		Timeout:       20 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return errors.New("redirect_rejected") },
		Transport:     githubTransport{http.DefaultTransport},
	}
	options := []github.ClientOptionsFunc{
		github.WithHTTPClient(transport),
		github.WithURLs(baseURL, nil),
		// The controller owns retry scheduling and uses actual HTTP receipts
		// to distinguish an explicitly rejected write from an unknown outcome.
		github.WithDisableRateLimitCheck(),
	}
	if token != "" {
		options = append(options, github.WithAuthToken(token))
	}
	client, err := github.NewClient(options...)
	if err != nil {
		return nil, errors.New("invalid_github_client_configuration")
	}
	return &Client{github: client}, nil
}

func ReadToken(path string) (string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return "", errors.New("credential_unavailable")
	}
	token := strings.TrimSpace(string(data))
	if token == "" || strings.ContainsAny(token, " \r\n\t") {
		return "", errors.New("invalid_credential")
	}
	return token, nil
}

const maxGitHubResponseSize = 4 * 1024 * 1024

var (
	errIncompleteGitHubResponse = errors.New("github_response_incomplete")
	errGitHubTransport          = errors.New("github_transport_error")
)

type githubTransport struct{ http.RoundTripper }

func (t githubTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	req = req.Clone(req.Context())
	req.Header.Set("X-GitHub-Api-Version", "2026-03-10")
	resp, err := t.RoundTripper.RoundTrip(req)
	if err == nil && resp.StatusCode >= 200 && resp.StatusCode < 300 {
		resp.Body = &githubResponseBody{
			Reader: &io.LimitedReader{R: resp.Body, N: maxGitHubResponseSize + 1},
			Closer: resp.Body,
		}
	}
	return resp, err
}

type githubResponseBody struct {
	io.Closer
	Reader      *io.LimitedReader
	hasJSONData bool
}

func (b *githubResponseBody) Read(p []byte) (int, error) {
	n, err := b.Reader.Read(p)
	if b.Reader.N == 0 || err != nil && err != io.EOF {
		return n, errIncompleteGitHubResponse
	}
	b.hasJSONData = b.hasJSONData || len(bytes.Trim(p[:n], " \r\n\t")) > 0
	if err == io.EOF && !b.hasJSONData {
		return n, errors.New("github_response_invalid")
	}
	return n, err
}

func githubError(resp *github.Response, err error) error {
	var transportErr *url.Error
	if resp == nil || errors.As(err, &transportErr) || errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return errGitHubTransport
	}
	if err == nil {
		return nil
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return &APIError{Status: resp.StatusCode, RetryAt: retryAt(resp)}
	}
	if errors.Is(err, errIncompleteGitHubResponse) {
		return errIncompleteGitHubResponse
	}
	return errors.New("github_response_invalid")
}

func retryAt(resp *github.Response) time.Time {
	header := resp.Header.Get("Retry-After")
	if seconds, err := strconv.Atoi(header); err == nil && seconds >= 0 {
		return time.Now().Add(time.Duration(seconds) * time.Second)
	}
	if date, err := http.ParseTime(header); err == nil {
		return date
	}
	if resp.Header.Get(github.HeaderRateRemaining) == "0" {
		return resp.Rate.Reset.Time
	}
	return time.Time{}
}

func (c *Client) Identity(ctx context.Context) (User, error) {
	u, resp, err := c.github.Users.Get(ctx, "")
	return projectUser(u), githubError(resp, err)
}

func (c *Client) Repo(ctx context.Context, name string) (Repository, error) {
	owner, repo, _ := strings.Cut(name, "/")
	r, resp, err := c.github.Repositories.Get(ctx, owner, repo)
	return projectRepository(r), githubError(resp, err)
}

func (c *Client) Advisory(ctx context.Context, r Registration) (Advisory, error) {
	var advisory github.SecurityAdvisory
	resp, err := c.advisoryRequest(ctx, http.MethodGet, r, nil, &advisory)
	return projectAdvisory(&advisory), githubError(resp, err)
}

// go-github v93 provides advisory listing but no single repository advisory
// GET or PATCH method. Its request builder and typed decoder cover both calls.
func (c *Client) advisoryRequest(ctx context.Context, method string, r Registration, input, output any) (*github.Response, error) {
	path := "repos/" + r.Upstream + "/security-advisories/" + r.GHSA
	req, err := c.github.NewRequest(ctx, method, path, input)
	if err != nil {
		return nil, err
	}
	return c.github.Do(req, output)
}

func (c *Client) SetUsers(ctx context.Context, r Registration, users []string) (Receipt, error) {
	// Removing the last collaborator requires an explicit empty array.
	if users == nil {
		users = []string{}
	}
	input := struct {
		Users []string `json:"collaborating_users"`
	}{Users: users}
	resp, err := c.advisoryRequest(ctx, http.MethodPatch, r, input, nil)
	return mutationReceipt(resp, err, http.StatusOK, "unexpected_grant_status")
}

func (c *Client) Invitations(ctx context.Context) ([]Invitation, error) {
	var all []Invitation
	for page := 1; page <= 100; page++ {
		batch, resp, err := c.github.Users.ListInvitations(ctx, &github.ListOptions{PerPage: 100, Page: page})
		if err := githubError(resp, err); err != nil {
			return nil, err
		}
		if batch == nil {
			return nil, errors.New("invalid_invitation_list")
		}
		for _, invitation := range batch {
			all = append(all, projectInvitation(invitation))
		}
		if len(batch) < 100 {
			return all, nil
		}
	}
	return nil, errors.New("github_pagination_incomplete")
}
func (c *Client) Accept(ctx context.Context, id int64) (Receipt, error) {
	resp, err := c.github.Users.AcceptInvitation(ctx, id)
	return mutationReceipt(resp, err, http.StatusNoContent, "unexpected_acceptance_status")
}

func mutationReceipt(resp *github.Response, err error, expected int, unexpected string) (Receipt, error) {
	resultErr := githubError(resp, err)
	if errors.Is(resultErr, errGitHubTransport) {
		return Receipt{}, resultErr
	}
	receipt := Receipt{Status: resp.StatusCode, RequestID: resp.Header.Get("X-GitHub-Request-Id")}
	if receipt.Status >= 200 && receipt.Status < 300 && receipt.Status != expected {
		return receipt, errors.New(unexpected)
	}
	return receipt, resultErr
}

func (c *Client) ProbeRefs(ctx context.Context, fork string) error {
	owner, repo, _ := strings.Cut(fork, "/")
	pulls, resp, err := c.github.PullRequests.List(ctx, owner, repo, &github.PullRequestListOptions{
		State:       "open",
		ListOptions: github.ListOptions{PerPage: 1},
	})
	if err := githubError(resp, err); err != nil {
		return err
	}
	if pulls == nil {
		return errors.New("invalid_ref_list")
	}
	branches, resp, err := c.github.Repositories.ListBranches(ctx, owner, repo, &github.BranchListOptions{
		ListOptions: github.ListOptions{PerPage: 1},
	})
	if err := githubError(resp, err); err != nil {
		return err
	}
	if branches == nil {
		return errors.New("invalid_ref_list")
	}
	return nil
}

func projectUser(u *github.User) User {
	return User{ID: u.GetID(), Login: u.GetLogin()}
}

func projectRepository(r *github.Repository) Repository {
	return Repository{ID: r.GetID(), FullName: r.GetFullName(), Private: r.GetPrivate()}
}

func projectOptionalRepo(r *github.Repository) *Repository {
	if r == nil {
		return nil
	}
	repo := projectRepository(r)
	return &repo
}

func projectAdvisory(a *github.SecurityAdvisory) Advisory {
	if a == nil {
		return Advisory{}
	}
	return Advisory{
		GHSA: a.GetGHSAID(), State: a.GetState(), Fork: projectOptionalRepo(a.GetPrivateFork()),
		Users: projectList(a.CollaboratingUsers, projectUser),
		Teams: projectList(a.CollaboratingTeams, func(team *github.Team) advisoryTeam {
			return advisoryTeam{ID: team.GetID()}
		}),
	}
}

func projectInvitation(invitation *github.RepositoryInvitation) Invitation {
	return Invitation{
		ID: invitation.GetID(), Repository: projectRepository(invitation.GetRepo()),
		Invitee: projectUser(invitation.GetInvitee()), Inviter: projectUser(invitation.GetInviter()),
		Permissions: invitation.GetPermissions(), CreatedAt: invitation.GetCreatedAt().Time, Expired: invitation.GetExpired(),
	}
}

func projectPull(pull *github.PullRequest) Pull {
	return Pull{
		UpdatedAt: pull.GetUpdatedAt().Time, Number: pull.GetNumber(), State: pull.GetState(),
		Head: projectPullRef(pull.GetHead()), Base: projectPullRef(pull.GetBase()),
	}
}

func projectPullRef(ref *github.PullRequestBranch) pullRef {
	return pullRef{SHA: ref.GetSHA(), Ref: ref.GetRef(), Repo: projectOptionalRepo(ref.GetRepo())}
}

func projectList[T, U any](items []T, project func(T) U) []U {
	if items == nil {
		return nil
	}
	result := make([]U, len(items))
	for i, item := range items {
		result[i] = project(item)
	}
	return result
}

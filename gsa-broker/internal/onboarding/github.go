package onboarding

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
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
type Advisory struct {
	GHSA  string      `json:"ghsa_id"`
	State string      `json:"state"`
	Fork  *Repository `json:"private_fork"`
	Users []User      `json:"collaborating_users"`
	Teams []struct {
		ID int64 `json:"id"`
	} `json:"collaborating_teams"`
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
	Link      string
	Status    int
	RequestID string
}

type Pull struct {
	UpdatedAt time.Time `json:"updated_at"`
	Number    int       `json:"number"`
	State     string    `json:"state"`
	Head      struct {
		SHA  string      `json:"sha"`
		Ref  string      `json:"ref"`
		Repo *Repository `json:"repo"`
	} `json:"head"`
	Base struct {
		SHA  string      `json:"sha"`
		Ref  string      `json:"ref"`
		Repo *Repository `json:"repo"`
	} `json:"base"`
}

type Commit struct {
	SHA  string `json:"sha"`
	Tree struct {
		SHA string `json:"sha"`
	} `json:"tree"`
}

func (c *Client) Pull(ctx context.Context, fork string, number int) (Pull, error) {
	var p Pull
	_, err := c.call(ctx, "GET", fmt.Sprintf("/repos/%s/pulls/%d", fork, number), nil, &p)
	return p, err
}

func (c *Client) Commit(ctx context.Context, fork, sha string) (Commit, error) {
	var commit Commit
	_, err := c.call(ctx, "GET", "/repos/"+fork+"/git/commits/"+sha, nil, &commit)
	return commit, err
}

type APIError struct {
	Status  int
	RetryAt time.Time
}

func (e *APIError) Error() string { return fmt.Sprintf("github_http_%d", e.Status) }

type Client struct {
	base  string
	token string
	http  *http.Client
}

// A reconciliation snapshots its credentials. Rotation is picked up by the
// next controller instance, so identity checks and mutations use the same token.
func NewClient(token string) *Client {
	return &Client{base: "https://api.github.com", token: token, http: &http.Client{
		Timeout:       20 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return errors.New("redirect_rejected") },
	}}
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

func (c *Client) call(ctx context.Context, method, path string, input, output any) (Receipt, error) {
	var body io.Reader
	if input != nil {
		data, err := json.Marshal(input)
		if err != nil {
			return Receipt{}, err
		}
		body = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.base+path, body)
	if err != nil {
		return Receipt{}, errors.New("invalid_github_request")
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("X-GitHub-Api-Version", "2026-03-10")
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return Receipt{}, errors.New("github_transport_error")
	}
	defer resp.Body.Close()
	receipt := Receipt{Link: resp.Header.Get("Link"), Status: resp.StatusCode, RequestID: resp.Header.Get("X-GitHub-Request-Id")}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		retry := time.Time{}
		if seconds, err := strconv.Atoi(resp.Header.Get("Retry-After")); err == nil && seconds >= 0 {
			retry = time.Now().Add(time.Duration(seconds) * time.Second)
		} else if date, err := http.ParseTime(resp.Header.Get("Retry-After")); err == nil {
			retry = date
		} else if resp.Header.Get("X-RateLimit-Remaining") == "0" {
			if epoch, err := strconv.ParseInt(resp.Header.Get("X-RateLimit-Reset"), 10, 64); err == nil {
				retry = time.Unix(epoch, 0)
			}
		}
		return receipt, &APIError{Status: resp.StatusCode, RetryAt: retry}
	}
	if output != nil {
		data, err := io.ReadAll(io.LimitReader(resp.Body, 4*1024*1024+1))
		if err != nil || len(data) > 4*1024*1024 {
			return receipt, errors.New("github_response_incomplete")
		}
		if err := json.Unmarshal(data, output); err != nil {
			return receipt, errors.New("github_response_invalid")
		}
	}
	return receipt, nil
}

func (c *Client) Identity(ctx context.Context) (User, error) {
	var u User
	_, err := c.call(ctx, "GET", "/user", nil, &u)
	return u, err
}
func (c *Client) Repo(ctx context.Context, name string) (Repository, error) {
	var r Repository
	_, err := c.call(ctx, "GET", "/repos/"+name, nil, &r)
	return r, err
}
func (c *Client) Advisory(ctx context.Context, r Registration) (Advisory, error) {
	var a Advisory
	_, err := c.call(ctx, "GET", "/repos/"+r.Upstream+"/security-advisories/"+r.GHSA, nil, &a)
	return a, err
}
func (c *Client) SetUsers(ctx context.Context, r Registration, users []string) (Receipt, error) {
	// An empty list is intentionally [] rather than null when removing the last user.
	if users == nil {
		users = []string{}
	}
	receipt, err := c.call(ctx, "PATCH", "/repos/"+r.Upstream+"/security-advisories/"+r.GHSA, map[string]any{"collaborating_users": users}, nil)
	if err == nil && receipt.Status != 200 {
		err = errors.New("unexpected_grant_status")
	}
	return receipt, err
}
func (c *Client) Invitations(ctx context.Context) ([]Invitation, error) {
	var all []Invitation
	for page := 1; page <= 100; page++ {
		var batch []Invitation
		_, err := c.call(ctx, "GET", fmt.Sprintf("/user/repository_invitations?per_page=100&page=%d", page), nil, &batch)
		if err != nil {
			return nil, err
		}
		if batch == nil {
			return nil, errors.New("invalid_invitation_list")
		}
		all = append(all, batch...)
		if len(batch) < 100 {
			return all, nil
		}
	}
	return nil, errors.New("github_pagination_incomplete")
}
func (c *Client) Accept(ctx context.Context, id int64) (Receipt, error) {
	receipt, err := c.call(ctx, "PATCH", fmt.Sprintf("/user/repository_invitations/%d", id), nil, nil)
	if err == nil && receipt.Status != 204 {
		err = errors.New("unexpected_acceptance_status")
	}
	return receipt, err
}
func (c *Client) ProbeRefs(ctx context.Context, fork string) error {
	for _, kind := range []string{"pulls?state=open&per_page=1", "branches?per_page=1"} {
		var response []json.RawMessage
		if _, err := c.call(ctx, "GET", "/repos/"+fork+"/"+kind, nil, &response); err != nil {
			return err
		}
		if response == nil {
			return errors.New("invalid_ref_list")
		}
	}
	return nil
}

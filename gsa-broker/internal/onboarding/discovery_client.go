package onboarding

import (
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/google/go-github/v93/github"
)

// Use the SDK's parsed page values to reconstruct each request against the
// original repository. A missing, ambiguous, or repeated next value fails closed.
func listDiscoveryPages[T any, Cursor comparable](
	fetch func(Cursor) ([]T, *github.Response, error),
	nextValue func(*github.Response) Cursor,
) ([]T, error) {
	var all []T
	var cursor, zero Cursor
	seen := make(map[Cursor]bool)
	for len(seen) < 100 && !seen[cursor] {
		seen[cursor] = true
		page, resp, err := fetch(cursor)
		if err := githubError(resp, err); err != nil {
			return nil, err
		}
		if resp.StatusCode != http.StatusOK || page == nil {
			return nil, errors.New("invalid_discovery_list")
		}
		all = append(all, page...)
		cursor = nextValue(resp)
		switch strings.Count(resp.Header.Get("Link"), `rel="next"`) {
		case 0:
			return all, nil
		case 1:
			if cursor == zero {
				return nil, errors.New("invalid_discovery_cursor")
			}
		default:
			return nil, errors.New("invalid_discovery_link")
		}
	}
	return nil, errors.New("github_pagination_incomplete")
}

func (c *Client) Drafts(ctx context.Context, upstream string) ([]Advisory, error) {
	owner, repo, _ := strings.Cut(upstream, "/")
	advisories, err := listDiscoveryPages(
		func(after string) ([]*github.SecurityAdvisory, *github.Response, error) {
			return c.github.SecurityAdvisories.ListRepositorySecurityAdvisories(ctx, owner, repo, &github.ListRepositorySecurityAdvisoriesOptions{
				State:             "draft",
				ListCursorOptions: github.ListCursorOptions{PerPage: 30, After: after},
			})
		},
		func(resp *github.Response) string { return resp.After },
	)
	return projectList(advisories, projectAdvisory), err
}

func (c *Client) Pulls(ctx context.Context, fork string) ([]Pull, error) {
	owner, repo, _ := strings.Cut(fork, "/")
	pulls, err := listDiscoveryPages(
		func(page int) ([]*github.PullRequest, *github.Response, error) {
			return c.github.PullRequests.List(ctx, owner, repo, &github.PullRequestListOptions{
				State:       "all",
				ListOptions: github.ListOptions{PerPage: 30, Page: page},
			})
		},
		func(resp *github.Response) int { return resp.NextPage },
	)
	return projectList(pulls, projectPull), err
}

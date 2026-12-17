package onboarding

import (
	"context"
	"errors"
	"net/url"
	"strings"
)

// Both lists use Link pagination. Advisory cursors are opaque. Rebuild every
// request against the original repository path, never a server-provided host.
func listPages[T any](ctx context.Context, c *Client, path string, query url.Values) ([]T, error) {
	var all []T
	seen := map[string]bool{}
	for len(seen) < 100 {
		request := path + "?" + query.Encode()
		if seen[request] {
			break
		}
		seen[request] = true
		var page []T
		receipt, err := c.call(ctx, "GET", request, nil, &page)
		if err != nil {
			return nil, err
		}
		if receipt.Status != 200 || page == nil {
			return nil, errors.New("invalid_discovery_list")
		}
		all = append(all, page...)
		next := false
		for _, link := range strings.Split(receipt.Link, ",") {
			raw, attrs, ok := strings.Cut(strings.TrimSpace(link), ";")
			if !ok || !strings.Contains(attrs, `rel="next"`) {
				continue
			}
			u, err := url.Parse(strings.Trim(raw, "<>"))
			if err != nil || next {
				return nil, errors.New("invalid_discovery_link")
			}
			field := "after"
			if strings.HasSuffix(path, "/pulls") {
				field = "page"
			}
			cursor := u.Query().Get(field)
			if cursor == "" {
				return nil, errors.New("invalid_discovery_cursor")
			}
			query.Set(field, cursor)
			next = true
		}
		if !next {
			return all, nil
		}
	}
	return nil, errors.New("github_pagination_incomplete")
}

func (c *Client) Drafts(ctx context.Context, upstream string) ([]Advisory, error) {
	return listPages[Advisory](ctx, c, "/repos/"+upstream+"/security-advisories", url.Values{"state": {"draft"}, "per_page": {"30"}})
}
func (c *Client) Pulls(ctx context.Context, fork string) ([]Pull, error) {
	return listPages[Pull](ctx, c, "/repos/"+fork+"/pulls", url.Values{"state": {"all"}, "per_page": {"30"}})
}

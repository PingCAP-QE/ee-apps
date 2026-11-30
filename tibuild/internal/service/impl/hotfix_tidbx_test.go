package impl

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/google/go-github/v93/github"
	"github.com/migueleliasweb/go-github-mock/src/mock"
	"github.com/rs/zerolog"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/hotfix"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

func newServiceWithClient(client *github.Client) *hotfixsrvc {
	logger := zerolog.New(io.Discard)
	// Hot-fix tag creation fails closed on an unset allowlist, so the fixture
	// opts in to the repositories its cases use.
	allowlist, err := config.NewRepoAllowlist([]string{"owner/*"})
	if err != nil {
		panic(err)
	}
	srvc := &hotfixsrvc{
		logger:   &logger,
		ghClient: client,
	}
	srvc.repoAllowlist.Store(&allowlist)
	return srvc
}

func TestComputeNewTagNameForTidbx(t *testing.T) {
	type testCase struct {
		name            string
		pages           [][]string
		branch          *string
		expected        string
		firstRelease    bool
		taggedCommitTag string
		compareStatus   string
		expectErr       bool
		errCode         int
	}

	testCommitSHA := "a9814602ed087838d71095efd35bd221ab0bf5a9"
	legacyBranch202410 := "release-nextgen-20241015"
	legacyBranch202510 := "release-nextgen-20251015"
	legacyBranch202601 := "release-nextgen-20260115"
	bootstrapBranch := "release-nextgen-202604"
	bootstrapBranchWithDate := "release-nextgen-20260415"
	invalidBootstrapBranch := "release-nextgen-202512"
	nextgenBranch202609 := "release-nextgen-202609"
	cases := []testCase{
		{
			name: "LastMonthIncrement",
			pages: [][]string{
				{
					"v8.5.4-nextgen.202510.1",
					"v8.5.4-nextgen.202510.3",
					"v8.5.4-nextgen.202510.2",
					"v8.5.4-nextgen.202510.foo",
					"random-tag",
				},
			},
			branch:        &legacyBranch202510,
			compareStatus: "ahead",
			expected:      "v8.5.4-nextgen.202510.4",
		},
		{
			name: "Have tags with two months",
			pages: [][]string{
				{
					"v7.1.0-nextgen.202410.10",
					"v7.1.0-nextgen.202410.9",
					"v7.1.0-nextgen.202409.3",
				},
			},
			branch:        &legacyBranch202410,
			compareStatus: "ahead",
			expected:      "v7.1.0-nextgen.202410.11",
		},
		{
			name: "NoMatchingTags",
			pages: [][]string{
				{
					"v8.5.4",
					"v8.5.4-nextgen.202512",
					"some-other-tag",
					"vX.Y.Z-nextgen.202512.abc",
					"release-20251201",
				},
			},
			branch:    &invalidBootstrapBranch,
			expectErr: true,
			errCode:   http.StatusBadRequest,
		},
		{
			name: "Pagination",
			pages: [][]string{
				{
					"v9.0.0-nextgen.202401.2",
					"v9.0.0-nextgen.202401.1",
					"v9.0.0-nextgen.202312.7",
				},
				{
					"v9.0.0-nextgen.202511.3",
					"v9.0.0-nextgen.202511.5",
					"v9.0.0-nextgen.202601.0",
				},
			},
			branch:        &legacyBranch202601,
			compareStatus: "ahead",
			expected:      "v9.0.0-nextgen.202601.1",
		},
		{
			name: "CommitAlreadyTagged",
			pages: [][]string{
				{
					"v8.5.4-nextgen.202510.1",
					"v8.5.4-nextgen.202510.2",
				},
			},
			taggedCommitTag: "v8.5.4-nextgen.202510.1",
			expectErr:       true,
			errCode:         http.StatusBadRequest,
		},
		{
			name: "CommitBehindExistingTag",
			pages: [][]string{
				{
					"v8.5.4-nextgen.202510.1",
					"v8.5.4-nextgen.202510.2",
				},
			},
			branch:        &legacyBranch202510,
			compareStatus: "behind",
			expectErr:     true,
			errCode:       http.StatusBadRequest,
		},
		{
			name: "NewStyleBump",
			pages: [][]string{
				{
					"v25.12.9",
					"v26.4.1",
					"v26.4.2",
				},
			},
			branch:        &bootstrapBranch,
			compareStatus: "ahead",
			expected:      "v26.4.3",
		},
		{
			name: "AlphaPromoteToGA",
			pages: [][]string{
				{
					"v26.4.0-alpha",
				},
			},
			branch:        &bootstrapBranch,
			compareStatus: "ahead",
			expected:      "v26.4.0",
			firstRelease:  true,
		},
		{
			name: "AlphaPromoteToGACommitBehind",
			pages: [][]string{
				{
					"v26.4.2",
				},
			},
			branch:        &bootstrapBranch,
			compareStatus: "behind",
			expectErr:     true,
			errCode:       http.StatusBadRequest,
		},
		{
			name:         "BootstrapFromReleaseNextgenYYYYMM",
			pages:        [][]string{{}},
			branch:       &bootstrapBranch,
			expected:     "v26.4.0",
			firstRelease: true,
		},
		{
			name:         "BootstrapFromReleaseNextgenYYYYMMDD",
			pages:        [][]string{{}},
			branch:       &bootstrapBranchWithDate,
			expected:     "v26.4.0",
			firstRelease: true,
		},
		{
			name:      "BootstrapRejectOldYear",
			pages:     [][]string{{}},
			branch:    &invalidBootstrapBranch,
			expectErr: true,
			errCode:   http.StatusBadRequest,
		},
		{
			name: "BootstrapNewSeriesWithOtherSeriesGATags",
			pages: [][]string{
				{
					"v26.3.0",
					"v26.3.27",
				},
			},
			branch:       &nextgenBranch202609,
			expected:     "v26.9.0",
			firstRelease: true,
		},
		{
			name: "NewSeriesBumpIgnoresOtherSeriesGATags",
			pages: [][]string{
				{
					"v26.3.27",
					"v26.9.0",
					"v26.9.1",
				},
			},
			branch:        &nextgenBranch202609,
			compareStatus: "ahead",
			expected:      "v26.9.2",
		},
		{
			name: "NewSeriesPromotesOwnAlphaIgnoringOtherSeries",
			pages: [][]string{
				{
					"v26.3.0-alpha",
					"v26.9.0-alpha",
				},
			},
			branch:        &nextgenBranch202609,
			compareStatus: "ahead",
			expected:      "v26.9.0",
			firstRelease:  true,
		},
		{
			name: "OtherSeriesTagOnSameCommitStillRejected",
			pages: [][]string{
				{
					"v26.3.27",
				},
			},
			taggedCommitTag: "v26.3.27",
			branch:          &nextgenBranch202609,
			expectErr:       true,
			errCode:         http.StatusBadRequest,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			// Build mocked pages for ListTags
			var tagPages []any

			for _, names := range tc.pages {
				tags := make([]*github.RepositoryTag, len(names))
				for j, name := range names {
					tags[j] = &github.RepositoryTag{Name: new(name)}
					// For CommitAlreadyTagged, attach commit SHA to specific tag.
					if tc.taggedCommitTag == name {
						tags[j].Commit = &github.Commit{SHA: new(testCommitSHA)}
					}
				}
				tagPages = append(tagPages, tags)
			}
			resp := mock.WithRequestMatchPages(mock.GetReposTagsByOwnerByRepo, tagPages...)

			compareStatus := tc.compareStatus
			if compareStatus == "" {
				compareStatus = "identical"
			}
			compareMock := mock.WithRequestMatch(
				mock.GetReposCompareByOwnerByRepoByBasehead,
				&github.CommitsComparison{
					Status: new(compareStatus),
				},
			)

			ghClient := newTestGithubClient(mock.NewMockedHTTPClient(resp, compareMock))
			svc := newServiceWithClient(ghClient)

			tag, firstRelease, err := svc.computeNewTagNameForTidbx(context.Background(), "owner", "repo", testCommitSHA, tc.branch)
			if tc.expectErr {
				if err == nil {
					t.Fatalf("expected error, got nil")
				}
				httpErr, ok := err.(*hotfix.HTTPError)
				if !ok {
					t.Fatalf("expected *hotfix.HTTPError, got %T", err)
				}
				if httpErr.Code != tc.errCode {
					t.Fatalf("expected status %d, got %d", tc.errCode, httpErr.Code)
				}
				return
			}

			if err != nil {
				t.Fatalf("unexpected error: %#v", err)
			}
			if tag != tc.expected {
				t.Fatalf("expected %s, got %s", tc.expected, tag)
			}
			if firstRelease != tc.firstRelease {
				t.Fatalf("expected firstRelease=%v, got %v", tc.firstRelease, firstRelease)
			}
		})
	}
}

func TestBumpTagForTidbx_PaginationFlow(t *testing.T) {
	fullRepo := "owner/repo"

	// Tags response for pagination flow
	respTags := mock.WithRequestMatchPages(
		mock.GetReposTagsByOwnerByRepo,
		[]*github.RepositoryTag{
			{Name: new("v9.0.0-nextgen.202401.2")},
			{Name: new("v9.0.0-nextgen.202401.1")},
			{Name: new("v9.0.0-nextgen.202312.7")},
		},
		[]*github.RepositoryTag{
			{Name: new("v9.0.0-nextgen.202511.3")},
			{Name: new("v9.0.0-nextgen.202511.5")},
			{Name: new("v9.0.0-nextgen.202601.0")},
		},
	)

	branch := "release-nextgen-20260115"
	commit := "abc123"
	expectedTag := "v9.0.0-nextgen.202601.1"

	type args struct {
		fullRepo string
		branch   string
		commit   string
	}
	tests := []struct {
		name          string
		args          args
		existTagPages [][]*github.RepositoryTag
		expectTag     string
	}{
		{
			name:      "PaginationFlow with branch",
			args:      args{fullRepo: fullRepo, branch: branch},
			expectTag: expectedTag,
		},
		{
			name:      "PaginationFlow with commit",
			args:      args{fullRepo: fullRepo, commit: commit},
			expectTag: expectedTag,
		},
		{
			name:      "PaginationFlow with branch and commit",
			args:      args{fullRepo: fullRepo, branch: branch, commit: commit},
			expectTag: expectedTag,
		},
	}

	for _, test := range tests {
		t.Run(test.name, func(tt *testing.T) {
			var mockOpts []mock.MockBackendOption
			mockOpts = append(mockOpts, respTags)

			// Determine what CompareCommits responses are needed:
			// - "branch + commit": verifyAndGetCommit calls CompareCommits(base=branch, head=commit) first.
			// - "branch only" or "commit only": verifyAndGetCommit does NOT call CompareCommits.
			// All cases: computeNextTagByCompareCommits calls CompareCommits(base=tag, head=commitSHA),
			// which needs "ahead" to succeed.
			if test.args.branch != "" && test.args.commit != "" {
				// verifyAndGetCommit consumes "identical", then computeNextTagByCompareCommits needs "ahead".
				mockOpts = append(mockOpts,
					mock.WithRequestMatch(
						mock.GetReposCompareByOwnerByRepoByBasehead,
						&github.CommitsComparison{Status: new("identical")},
						&github.CommitsComparison{Status: new("ahead")},
					),
				)
			} else if test.args.commit != "" {
				// getLatestNextgenReleaseBranchForCommit and
				// computeNextTagByCompareCommits each call CompareCommits.
				mockOpts = append(mockOpts,
					mock.WithRequestMatch(
						mock.GetReposCompareByOwnerByRepoByBasehead,
						&github.CommitsComparison{Status: new("ahead")},
						&github.CommitsComparison{Status: new("ahead")},
					),
				)
			} else {
				// Only computeNextTagByCompareCommits calls CompareCommits.
				mockOpts = append(mockOpts,
					mock.WithRequestMatch(
						mock.GetReposCompareByOwnerByRepoByBasehead,
						&github.CommitsComparison{Status: new("ahead")},
					),
				)
			}

			// If only commit is provided (no branch), computeNewTagNameForTidbx
			// enumerates release-nextgen branches and checks whether each contains
			// the commit via the compare API.
			if test.args.commit != "" && test.args.branch == "" {
				mockOpts = append(mockOpts,
					mock.WithRequestMatchHandler(
						mock.EndpointPattern{
							Pattern: "/repos/{owner}/{repo}/git/matching-refs/{ref:.+}",
							Method:  "GET",
						},
						http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
							_, _ = w.Write(mock.MustMarshal([]*github.Reference{
								{Ref: new("refs/heads/" + branch)},
							}))
						}),
					),
				)
			}

			// Common mocks for all subtests.
			mockOpts = append(mockOpts,
				mock.WithRequestMatch(
					mock.GetReposCommitsByOwnerByRepoByRef,
					&github.RepositoryCommit{
						SHA: new(commit),
					},
				),
				mock.WithRequestMatch(
					mock.GetReposBranchesByOwnerByRepoByBranch,
					&github.Branch{
						Name: new(branch),
						Commit: &github.RepositoryCommit{
							SHA: new(commit),
						},
					},
				),
				mock.WithRequestMatch(
					mock.PostReposGitTagsByOwnerByRepo,
					&github.Tag{
						Tag: new("v9.0.0-nextgen.202601.1"),
						Message: new(func() string {
							b, _ := json.Marshal(map[string]any{
								"author": "tester",
								"meta": map[string]any{
									"ops_req": map[string]any{
										"applicant":  "tester",
										"release_id": "rw-12345",
										"change_id":  "ch-67890",
									},
								},
							})
							return string(b)
						}()),
						Object: &github.GitObject{
							Type: new("commit"),
							SHA:  new(commit),
						},
						SHA: new(commit),
					},
				),
				mock.WithRequestMatch(
					mock.PostReposGitRefsByOwnerByRepo,
					&github.Reference{
						Ref: new("refs/tags/v9.0.0-nextgen.202601.1"),
						Object: &github.GitObject{
							SHA: new(commit),
						},
					},
				),
			)

			httpClient := mock.NewMockedHTTPClient(mockOpts...)
			svc := newServiceWithClient(newTestGithubClient(httpClient))

			// prepare api payload
			apiCallPayload := &hotfix.BumpTagForTidbxPayload{
				Repo:   fullRepo,
				Author: "tester",
			}
			if test.args.commit != "" {
				apiCallPayload.Commit = &test.args.commit
			}
			if test.args.branch != "" {
				apiCallPayload.Branch = &test.args.branch
			}

			// call the api
			result, err := svc.BumpTagForTidbx(tt.Context(), apiCallPayload)
			if err != nil {
				tt.Fatalf("unexpected error: %#v", err)
			}

			if result.Repo != test.args.fullRepo {
				tt.Fatalf("expected repo %s, got %s", test.args.fullRepo, result.Repo)
			}
			if result.Commit != commit {
				tt.Fatalf("expected commit %s, got %s", commit, result.Commit)
			}
			if result.Tag != test.expectTag {
				tt.Fatalf("expected tag %s, got %s", test.expectTag, result.Tag)
			}
		})
	}
}

func TestBumpTagForTidbx_BootstrapFromReleaseBranch(t *testing.T) {
	fullRepo := "owner/repo"
	branch := "release-nextgen-202604"
	commit := "abc123"
	expectedTag := "v26.4.0"

	httpClient := mock.NewMockedHTTPClient(
		mock.WithRequestMatchPages(
			mock.GetReposTagsByOwnerByRepo,
			[]*github.RepositoryTag{},
		),
		mock.WithRequestMatch(
			mock.GetReposBranchesByOwnerByRepoByBranch,
			&github.Branch{
				Name: new(branch),
				Commit: &github.RepositoryCommit{
					SHA: new(commit),
				},
			},
		),
		mock.WithRequestMatch(
			mock.PostReposGitTagsByOwnerByRepo,
			&github.Tag{
				Tag: new(expectedTag),
				Object: &github.GitObject{
					Type: new("commit"),
					SHA:  new(commit),
				},
				SHA: new(commit),
			},
		),
		mock.WithRequestMatch(
			mock.PostReposGitRefsByOwnerByRepo,
			&github.Reference{
				Ref: new("refs/tags/" + expectedTag),
				Object: &github.GitObject{
					SHA: new(commit),
				},
			},
		),
	)
	svc := newServiceWithClient(newTestGithubClient(httpClient))

	unifiedRelease := true
	res, err := svc.BumpTagForTidbx(context.Background(), &hotfix.BumpTagForTidbxPayload{
		Repo:   fullRepo,
		Author: "tester",
		Branch: &branch,
		Meta:   &hotfix.TiDBxBumpTagMeta{UnifiedRelease: &unifiedRelease},
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if res.Repo != fullRepo {
		t.Fatalf("expected repo %s, got %s", fullRepo, res.Repo)
	}
	if res.Commit != commit {
		t.Fatalf("expected commit %s, got %s", commit, res.Commit)
	}
	if res.Tag != expectedTag {
		t.Fatalf("expected tag %s, got %s", expectedTag, res.Tag)
	}
}

func TestBumpTagForTidbx_BootstrapNewSeriesWithExistingTags(t *testing.T) {
	fullRepo := "owner/repo"
	branch := "release-nextgen-202609"
	commit := "abc123"
	expectedTag := "v26.9.0"

	// The repository already released another month's series (v26.3.x). The
	// first release of the September series must ignore them and bootstrap
	// v26.9.0 instead of bumping v26.3.27.
	httpClient := mock.NewMockedHTTPClient(
		mock.WithRequestMatchPages(
			mock.GetReposTagsByOwnerByRepo,
			[]*github.RepositoryTag{
				{Name: new("v26.3.0")},
				{Name: new("v26.3.27")},
			},
		),
		mock.WithRequestMatch(
			mock.GetReposBranchesByOwnerByRepoByBranch,
			&github.Branch{
				Name: new(branch),
				Commit: &github.RepositoryCommit{
					SHA: new(commit),
				},
			},
		),
		mock.WithRequestMatch(
			mock.PostReposGitTagsByOwnerByRepo,
			&github.Tag{
				Tag: new(expectedTag),
				Object: &github.GitObject{
					Type: new("commit"),
					SHA:  new(commit),
				},
				SHA: new(commit),
			},
		),
		mock.WithRequestMatch(
			mock.PostReposGitRefsByOwnerByRepo,
			&github.Reference{
				Ref: new("refs/tags/" + expectedTag),
				Object: &github.GitObject{
					SHA: new(commit),
				},
			},
		),
	)
	svc := newServiceWithClient(newTestGithubClient(httpClient))

	unifiedRelease := true
	res, err := svc.BumpTagForTidbx(context.Background(), &hotfix.BumpTagForTidbxPayload{
		Repo:   fullRepo,
		Author: "tester",
		Branch: &branch,
		Meta:   &hotfix.TiDBxBumpTagMeta{UnifiedRelease: &unifiedRelease},
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	if res.Repo != fullRepo {
		t.Fatalf("expected repo %s, got %s", fullRepo, res.Repo)
	}
	if res.Commit != commit {
		t.Fatalf("expected commit %s, got %s", commit, res.Commit)
	}
	if res.Tag != expectedTag {
		t.Fatalf("expected tag %s, got %s", expectedTag, res.Tag)
	}
}

func TestBumpTagForTidbx_FirstReleaseRequiresUnifiedRelease(t *testing.T) {
	const (
		fullRepo = "owner/repo"
		branch   = "release-nextgen-202609"
		commit   = "abc123"
	)

	t.Run("first release without the marker is rejected", func(t *testing.T) {
		httpClient := mock.NewMockedHTTPClient(
			mock.WithRequestMatchPages(
				mock.GetReposTagsByOwnerByRepo,
				[]*github.RepositoryTag{},
			),
			mock.WithRequestMatch(
				mock.GetReposBranchesByOwnerByRepoByBranch,
				&github.Branch{
					Name:   new(branch),
					Commit: &github.RepositoryCommit{SHA: new(commit)},
				},
			),
		)
		svc := newServiceWithClient(newTestGithubClient(httpClient))

		_, err := svc.BumpTagForTidbx(context.Background(), &hotfix.BumpTagForTidbxPayload{
			Repo:   fullRepo,
			Author: "tester",
			Branch: new(branch),
		})

		forbidden, ok := err.(*hotfix.HTTPErrorForbidden)
		if !ok {
			t.Fatalf("expected *hotfix.HTTPErrorForbidden, got %#v", err)
		}
		if forbidden.Code != http.StatusForbidden {
			t.Fatalf("expected status %d, got %d", http.StatusForbidden, forbidden.Code)
		}
		if !strings.Contains(forbidden.Message, "meta.unified_release=true") {
			t.Fatalf("expected the message to name the marker, got %q", forbidden.Message)
		}
	})

	t.Run("patch release does not need the marker", func(t *testing.T) {
		httpClient := mock.NewMockedHTTPClient(
			mock.WithRequestMatchPages(
				mock.GetReposTagsByOwnerByRepo,
				[]*github.RepositoryTag{
					{Name: new("v26.3.27")},
					{Name: new("v26.9.0")},
				},
			),
			mock.WithRequestMatch(
				mock.GetReposBranchesByOwnerByRepoByBranch,
				&github.Branch{
					Name:   new(branch),
					Commit: &github.RepositoryCommit{SHA: new(commit)},
				},
			),
			mock.WithRequestMatch(
				mock.GetReposCompareByOwnerByRepoByBasehead,
				&github.CommitsComparison{Status: new("ahead")},
			),
			mock.WithRequestMatch(
				mock.PostReposGitTagsByOwnerByRepo,
				&github.Tag{
					Tag:    new("v26.9.1"),
					Object: &github.GitObject{Type: new("commit"), SHA: new(commit)},
					SHA:    new(commit),
				},
			),
			mock.WithRequestMatch(
				mock.PostReposGitRefsByOwnerByRepo,
				&github.Reference{
					Ref:    new("refs/tags/v26.9.1"),
					Object: &github.GitObject{SHA: new(commit)},
				},
			),
		)
		svc := newServiceWithClient(newTestGithubClient(httpClient))

		res, err := svc.BumpTagForTidbx(context.Background(), &hotfix.BumpTagForTidbxPayload{
			Repo:   fullRepo,
			Author: "tester",
			Branch: new(branch),
		})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if res.Tag != "v26.9.1" {
			t.Fatalf("expected tag v26.9.1, got %s", res.Tag)
		}
	})
}

func TestBumpTagForTidbx_FailWhenCommitAlreadyTagged(t *testing.T) {
	fullRepo := "owner/repo"
	branch := "main"
	commit := "abc123"

	// Tags response includes a tidbx-style tag that points to the same commit
	respTags := mock.WithRequestMatchPages(
		mock.GetReposTagsByOwnerByRepo,
		[]*github.RepositoryTag{
			{Name: new("v8.5.4-nextgen.202510.1"), Commit: &github.Commit{SHA: new(commit)}},
			{Name: new("v8.5.4-nextgen.202510.2")},
		},
	)

	httpClient := mock.NewMockedHTTPClient(
		respTags,
		mock.WithRequestMatch(
			mock.GetReposCommitsByOwnerByRepoByRef,
			&github.RepositoryCommit{
				SHA: new(commit),
			},
		),
		mock.WithRequestMatch(
			mock.GetReposBranchesByOwnerByRepoByBranch,
			&github.Branch{
				Name: new(branch),
				Commit: &github.RepositoryCommit{
					SHA: new(commit),
				},
			},
		),
	)
	svc := newServiceWithClient(newTestGithubClient(httpClient))

	apiCallPayload := &hotfix.BumpTagForTidbxPayload{
		Repo:   fullRepo,
		Author: "tester",
		Branch: &branch,
		Commit: &commit,
	}

	_, err := svc.BumpTagForTidbx(context.Background(), apiCallPayload)
	if err == nil {
		t.Fatalf("expected error due to existing tidbx-style tag on commit, got nil")
	}
	httpErr, ok := err.(*hotfix.HTTPError)
	if !ok {
		t.Fatalf("expected *hotfix.HTTPError, got %T", err)
	}
	if httpErr.Code != http.StatusBadRequest {
		t.Fatalf("expected status %d, got %d", http.StatusBadRequest, httpErr.Code)
	}
}

func TestQueryTagOfTidbx_ParseJSONMetadata(t *testing.T) {
	fullRepo := "owner/repo"
	tag := "v8.5.4-nextgen.202510.1"

	wantAuthor := "tester@example.com"
	wantReleaseID := "rw-12345"
	wantChangeID := "ch-67890"

	metaBytes, err := json.Marshal(map[string]any{
		"author": wantAuthor,
		"meta": map[string]any{
			"ops_req": map[string]any{
				"applicant":  wantAuthor,
				"release_id": wantReleaseID,
				"change_id":  wantChangeID,
			},
		},
	})
	if err != nil {
		t.Fatalf("failed to marshal metadata json: %v", err)
	}

	httpClient := mock.NewMockedHTTPClient(
		// `QueryTagOfTidbx` now calls `s.getTag(...)` which does:
		// 1) Git.GetRef("tags/<tag>")
		// 2) Git.GetTag(<sha from ref>)
		mock.WithRequestMatch(
			mock.GetReposGitRefByOwnerByRepoByRef,
			&github.Reference{
				Ref: new("refs/tags/" + tag),
				Object: &github.GitObject{
					SHA: new("deadbeef"),
				},
			},
		),
		mock.WithRequestMatch(
			mock.GetReposGitTagsByOwnerByRepoByTagSha,
			&github.Tag{
				Tag:     new(tag),
				Message: new(string(metaBytes)),
				SHA:     new("deadbeef"),
				Object: &github.GitObject{
					Type: new("commit"),
					SHA:  new("abc123"),
				},
			},
		),
	)

	svc := newServiceWithClient(newTestGithubClient(httpClient))

	res, qerr := svc.QueryTagOfTidbx(context.Background(), &hotfix.QueryTagOfTidbxPayload{
		Repo: fullRepo,
		Tag:  tag,
	})
	if qerr != nil {
		t.Fatalf("unexpected error: %v", qerr)
	}

	if res.Repo != fullRepo {
		t.Fatalf("expected repo %s, got %s", fullRepo, res.Repo)
	}
	if res.Tag != tag {
		t.Fatalf("expected tag %s, got %s", tag, res.Tag)
	}
	// Query uses the tag object SHA as Commit (per current implementation).
	if res.Commit != "deadbeef" {
		t.Fatalf("expected commit %s, got %s", "deadbeef", res.Commit)
	}
	if res.Author == nil || *res.Author != wantAuthor {
		t.Fatalf("expected author %q, got %+v", wantAuthor, res.Author)
	}

	if res.Meta == nil || res.Meta.OpsReq == nil || res.Meta.OpsReq.ReleaseID == nil || *res.Meta.OpsReq.ReleaseID != wantReleaseID {
		t.Fatalf("expected release_id %q, got %+v", wantReleaseID, res.Meta.OpsReq)
	}
	if res.Meta == nil || res.Meta.OpsReq == nil || res.Meta.OpsReq.ChangeID == nil || *res.Meta.OpsReq.ChangeID != wantChangeID {
		t.Fatalf("expected change_id %q, got %+v", wantChangeID, res.Meta)
	}
}

func TestQueryTagOfTidbx_InvalidMetadataDoesNotFail(t *testing.T) {
	fullRepo := "owner/repo"
	tag := "v8.5.4-nextgen.202510.1"

	httpClient := mock.NewMockedHTTPClient(
		// `QueryTagOfTidbx` now calls `s.getTag(...)` which does:
		// 1) Git.GetRef("tags/<tag>")
		// 2) Git.GetTag(<sha from ref>)
		mock.WithRequestMatch(
			mock.GetReposGitRefByOwnerByRepoByRef,
			&github.Reference{
				Ref: new("refs/tags/" + tag),
				Object: &github.GitObject{
					SHA: new("deadbeef"),
				},
			},
		),
		mock.WithRequestMatch(
			mock.GetReposGitTagsByOwnerByRepoByTagSha,
			&github.Tag{
				Tag:     new(tag),
				Message: new("{not-json"),
				SHA:     new("deadbeef"),
				Object: &github.GitObject{
					Type: new("commit"),
					SHA:  new("abc123"),
				},
			},
		),
	)

	svc := newServiceWithClient(newTestGithubClient(httpClient))

	res, qerr := svc.QueryTagOfTidbx(context.Background(), &hotfix.QueryTagOfTidbxPayload{
		Repo: fullRepo,
		Tag:  tag,
	})
	if qerr != nil {
		t.Fatalf("unexpected error: %v", qerr)
	}
	if res.Author != nil || res.Meta != nil {
		t.Fatalf("expected nil metadata fields on invalid json, got author=%+v meta=%+v", res.Author, res.Meta)
	}
}

func TestQueryTagOfTidbx_ResolvesCalendarImageTag(t *testing.T) {
	fullRepo := "owner/repo"
	tag := "v26.0.0-nextgen"
	gitTag := "v26.0.0"

	httpClient := mock.NewMockedHTTPClient(
		mock.WithRequestMatch(
			mock.GetReposGitRefByOwnerByRepoByRef,
			&github.Reference{
				Ref: new("refs/tags/" + gitTag),
				Object: &github.GitObject{
					SHA: new("deadbeef"),
				},
			},
		),
		mock.WithRequestMatch(
			mock.GetReposGitTagsByOwnerByRepoByTagSha,
			&github.Tag{
				Tag: new(gitTag),
				SHA: new("deadbeef"),
				Object: &github.GitObject{
					Type: new("commit"),
					SHA:  new("abc123"),
				},
			},
		),
	)

	svc := newServiceWithClient(newTestGithubClient(httpClient))

	res, err := svc.QueryTagOfTidbx(context.Background(), &hotfix.QueryTagOfTidbxPayload{
		Repo: fullRepo,
		Tag:  tag,
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if res.Tag != gitTag {
		t.Fatalf("expected resolved tag %s, got %s", gitTag, res.Tag)
	}
}

func TestGetLatestNextgenReleaseBranchForCommit(t *testing.T) {
	const (
		owner  = "owner"
		repo   = "repo"
		commit = "abc123"
	)
	httpClient := mock.NewMockedHTTPClient(
		mock.WithRequestMatchHandler(
			mock.EndpointPattern{
				Pattern: "/repos/{owner}/{repo}/git/matching-refs/{ref:.+}",
				Method:  "GET",
			},
			http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				_, _ = w.Write(mock.MustMarshal([]*github.Reference{
					{Ref: new("refs/heads/release-nextgen-202601")},
					{Ref: new("refs/heads/release-nextgen-202602")},
					{Ref: new("refs/heads/release-nextgen-202603")},
					{Ref: new("refs/heads/main")},
				}))
			}),
		),
		mock.WithRequestMatchHandler(
			mock.GetReposCompareByOwnerByRepoByBasehead,
			http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				status := "diverged"
				switch {
				case strings.Contains(r.URL.Path, "release-nextgen-202601"):
					status = "identical"
				case strings.Contains(r.URL.Path, "release-nextgen-202602"):
					status = "ahead"
				}
				_, _ = w.Write(mock.MustMarshal(&github.CommitsComparison{Status: new(status)}))
			}),
		),
	)
	svc := newServiceWithClient(newTestGithubClient(httpClient))

	branch, err := svc.getLatestNextgenReleaseBranchForCommit(context.Background(), owner, repo, commit)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if branch != "release-nextgen-202602" {
		t.Fatalf("branch = %q, want release-nextgen-202602", branch)
	}
}

// TestBumpTagForTidbx_RejectsMalformedOpsIDs pins the write-side contract: the
// ops ids are optional and independent, but a value that is present must be a
// canonical UUID, because it would otherwise be frozen into the tag annotation
// and forwarded to the ops build callback as-is.
func TestBumpTagForTidbx_RejectsMalformedOpsIDs(t *testing.T) {
	cases := []struct {
		name    string
		meta    string
		wantErr string
	}{
		{
			name:    "step key is not a uuid",
			meta:    `{"ops_req":{"release_id":"30082","change_id":"62440","step_key":"e38e599a","execution_id":"5b022051-d3ab-4644-ba9f-b0001bbce33c"}}`,
			wantErr: `step_key "e38e599a" is not a UUID`,
		},
		{
			name:    "execution id is not a uuid",
			meta:    `{"ops_req":{"release_id":"30082","change_id":"62440","step_key":"e38e599a-de0c-4f48-be90-80f9327cb40e","execution_id":"5b022051"}}`,
			wantErr: `execution_id "5b022051" is not a UUID`,
		},
	}

	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			svc := newServiceWithClient(newTestGithubClient(&http.Client{
				Transport: failTransport{t: t},
			}))

			meta := &hotfix.TiDBxBumpTagMeta{}
			if err := json.Unmarshal([]byte(c.meta), meta); err != nil {
				t.Fatalf("failed to build meta: %v", err)
			}
			branch := "release-nextgen-202604"

			_, err := svc.BumpTagForTidbx(context.Background(), &hotfix.BumpTagForTidbxPayload{
				Repo:   "owner/repo",
				Author: "developer@example.com",
				Branch: &branch,
				Meta:   meta,
			})

			httpErr, ok := err.(*hotfix.HTTPError)
			if !ok {
				t.Fatalf("expected a 400 HTTPError, got %#v", err)
			}
			if httpErr.Code != http.StatusBadRequest {
				t.Fatalf("expected status %d, got %d", http.StatusBadRequest, httpErr.Code)
			}
			if !strings.Contains(httpErr.Message, c.wantErr) {
				t.Fatalf("expected message to contain %q, got %q", c.wantErr, httpErr.Message)
			}
		})
	}
}

// TestBumpTagForTidbx_WritesOpsIDsIntoTagAnnotation closes the loop: the ids
// DevOps sends must land in the tag annotation verbatim, because that is the
// only place the build callback can read them from later. Ids that carry no
// value must not land there at all.
func TestBumpTagForTidbx_WritesOpsIDsIntoTagAnnotation(t *testing.T) {
	cases := []struct {
		name string
		meta string
		want map[string]any
	}{
		{
			name: "all ids",
			meta: `{"ops_req":{
				"applicant": "developer@example.com",
				"release_id": "30082",
				"change_id": "62440",
				"step_key": "e38e599a-de0c-4f48-be90-80f9327cb40e",
				"execution_id": "5b022051-d3ab-4644-ba9f-b0001bbce33c"
			}}`,
			want: map[string]any{
				"applicant":    "developer@example.com",
				"release_id":   "30082",
				"change_id":    "62440",
				"step_key":     "e38e599a-de0c-4f48-be90-80f9327cb40e",
				"execution_id": "5b022051-d3ab-4644-ba9f-b0001bbce33c",
			},
		},
		{
			// An explicit empty string is a non-nil pointer, so omitempty alone
			// would write `"step_key":""` into the annotation.
			name: "explicit empty ids are dropped",
			meta: `{"ops_req":{
				"applicant": "",
				"release_id": "30082",
				"change_id": "  ",
				"step_key": "",
				"execution_id": ""
			}}`,
			want: map[string]any{
				"release_id": "30082",
			},
		},
		{
			name: "no ids at all",
			meta: `{}`,
			want: map[string]any{},
		},
	}

	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			annotation := bumpTagAndCaptureAnnotation(t, c.meta)

			got, ok := annotation["meta"].(map[string]any)
			if !ok {
				if len(c.want) == 0 {
					return
				}
				t.Fatalf("expected meta in annotation, got %v", annotation)
			}
			if got["unified_release"] != true {
				t.Errorf("expected unified_release=true in annotation, got %v", got["unified_release"])
			}
			opsReq, ok := got["ops_req"].(map[string]any)
			if !ok {
				opsReq = map[string]any{}
			}

			for _, key := range []string{
				"applicant", "release_id", "change_id", "step_key", "execution_id",
			} {
				want, ok := c.want[key]
				if !ok {
					if _, present := opsReq[key]; present {
						t.Errorf("expected %q to be absent, got %v", key, opsReq[key])
					}
					continue
				}
				if opsReq[key] != want {
					t.Errorf("expected %q=%v, got %v", key, want, opsReq[key])
				}
			}
		})
	}
}

// bumpTagAndCaptureAnnotation runs the bootstrap path against a mocked GitHub
// and returns the annotation the service asked to store on the new tag.
func bumpTagAndCaptureAnnotation(t *testing.T, metaJSON string) map[string]any {
	t.Helper()

	const (
		fullRepo    = "owner/repo"
		branch      = "release-nextgen-202604"
		commit      = "abc123"
		expectedTag = "v26.4.0"
	)

	var tagMessage string
	httpClient := mock.NewMockedHTTPClient(
		mock.WithRequestMatchPages(
			mock.GetReposTagsByOwnerByRepo,
			[]*github.RepositoryTag{},
		),
		mock.WithRequestMatch(
			mock.GetReposBranchesByOwnerByRepoByBranch,
			&github.Branch{
				Name:   new(branch),
				Commit: &github.RepositoryCommit{SHA: new(commit)},
			},
		),
		mock.WithRequestMatchHandler(
			mock.EndpointPattern{
				Pattern: "/repos/{owner}/{repo}/git/tags",
				Method:  "POST",
			},
			http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body struct {
					Message string `json:"message"`
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Errorf("failed to decode create-tag body: %v", err)
				}
				tagMessage = body.Message
				_, _ = w.Write(mock.MustMarshal(&github.Tag{
					Tag:     new(expectedTag),
					Message: new(body.Message),
					Object:  &github.GitObject{Type: new("commit"), SHA: new(commit)},
					SHA:     new(commit),
				}))
			}),
		),
		mock.WithRequestMatch(
			mock.PostReposGitRefsByOwnerByRepo,
			&github.Reference{
				Ref:    new("refs/tags/" + expectedTag),
				Object: &github.GitObject{SHA: new(commit)},
			},
		),
	)
	svc := newServiceWithClient(newTestGithubClient(httpClient))

	meta := &hotfix.TiDBxBumpTagMeta{}
	if err := json.Unmarshal([]byte(metaJSON), meta); err != nil {
		t.Fatalf("failed to build meta: %v", err)
	}
	// This helper exercises the bootstrap path, which is the first GA of a
	// series and therefore requires the unified-release marker.
	unifiedRelease := true
	meta.UnifiedRelease = &unifiedRelease
	branchName := branch

	res, err := svc.BumpTagForTidbx(context.Background(), &hotfix.BumpTagForTidbxPayload{
		Repo:   fullRepo,
		Author: "developer@example.com",
		Branch: &branchName,
		Meta:   meta,
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if res.Tag != expectedTag {
		t.Fatalf("expected tag %s, got %s", expectedTag, res.Tag)
	}
	if tagMessage == "" {
		t.Fatal("the tag annotation was not written")
	}

	var annotation map[string]any
	if err := json.Unmarshal([]byte(tagMessage), &annotation); err != nil {
		t.Fatalf("tag annotation is not JSON: %v (%s)", err, tagMessage)
	}
	if annotation["author"] != "developer@example.com" {
		t.Errorf("expected author in annotation, got %v", annotation["author"])
	}
	return annotation
}

// failTransport fails the test when the service reaches GitHub.
type failTransport struct {
	t *testing.T
}

func (f failTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	f.t.Errorf("unexpected GitHub request: %s %s", req.Method, req.URL.Path)
	return nil, io.ErrUnexpectedEOF
}

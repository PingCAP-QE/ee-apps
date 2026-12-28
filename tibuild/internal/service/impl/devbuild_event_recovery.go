package impl

import (
	"context"
	"encoding/json"
	"slices"
	"strings"
	"time"

	tknv1 "github.com/tektoncd/pipeline/pkg/apis/pipeline/v1"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
)

const (
	eventIDLabel  = "triggers.tekton.dev/triggers-eventid"
	listenerLabel = "triggers.tekton.dev/eventlistener"
)

func needsEventRecovery(b *ent.DevBuild) bool {
	// Let the request finish dispatching all platforms and retrying its write.
	return b.Status == "PENDING" && b.PipelineEngine == tektonEngine && isHex(b.GitHash) &&
		len(b.TektonStatus.TriggersEventIds) == 0 && len(b.TektonStatus.Pipelines) == 0 &&
		time.Since(b.CreatedAt) >= 30*time.Second
}

// The listener records the original CloudEvent context on the PipelineRun.
// One scoped list per cycle can recover lost receipts even after an API restart.
func (s *devbuildsrvc) discoverBuildRuns(ctx context.Context, candidates map[string]*ent.DevBuild) (map[int][]tknv1.PipelineRun, error) {
	if len(candidates) == 0 {
		return nil, nil
	}
	runs, err := s.listPipelineRuns(ctx, listenerLabel+"=tibuild")
	if err != nil {
		return nil, err
	}

	byPlatform := make(map[int]map[string]*tknv1.PipelineRun)
	for i := range runs {
		run := &runs[i]
		b := matchBuildRun(run, candidates)
		if b == nil {
			continue
		}
		if byPlatform[b.ID] == nil {
			byPlatform[b.ID] = make(map[string]*tknv1.PipelineRun)
		}
		platform := parsePlatformFromParams(run.Spec.Params)
		if _, exists := byPlatform[b.ID][platform]; exists {
			// Never guess which of two runs for one platform to adopt.
			byPlatform[b.ID][platform] = nil
			continue
		}
		byPlatform[b.ID][platform] = run
	}

	// A sibling can appear slightly later. Saving a subset would make the
	// reconciler permanently follow just the first platform. Refresh builds
	// retain their existing deadline for reporting missing platforms.
	found := make(map[int][]tknv1.PipelineRun)
	for _, b := range candidates {
		for _, platform := range expectedBuildPlatforms(b.Platform) {
			if run := byPlatform[b.ID][platform]; run != nil {
				found[b.ID] = append(found[b.ID], *run)
			} else if !refreshDiscoveryExpired(b) {
				delete(found, b.ID)
				break
			}
		}
	}
	return found, nil
}

func matchBuildRun(run *tknv1.PipelineRun, candidates map[string]*ent.DevBuild) *ent.DevBuild {
	if run.Namespace != "ee-cd" || run.Labels[listenerLabel] != "tibuild" || run.Labels[eventIDLabel] == "" {
		return nil
	}
	var ce struct{ Source, Subject, Type string }
	if json.Unmarshal([]byte(run.Annotations["tekton.dev/ce-context"]), &ce) != nil || ce.Source != devBuildEventSource+ce.Subject {
		return nil
	}
	b := candidates[ce.Subject]
	if b == nil {
		return nil
	}
	wantType := ceTypeFakeGHPushDevBuild
	switch {
	case strings.HasPrefix(b.GitRef, "pull/"):
		wantType = ceTypeFakeGHPrDevBuild
	case strings.HasPrefix(b.GitRef, "tag/"):
		wantType = ceTypeFakeGHCreateDevBuild
	}
	if ce.Type != wantType || !slices.ContainsFunc(run.Spec.Params, func(p tknv1.Param) bool {
		return p.Name == "git-revision" && p.Value.StringVal == b.GitHash
	}) {
		return nil
	}
	return b
}

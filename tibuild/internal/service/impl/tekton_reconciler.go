package impl

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"time"

	tknv1 "github.com/tektoncd/pipeline/pkg/apis/pipeline/v1"
	yaml "gopkg.in/yaml.v3"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	knative "knative.dev/pkg/apis"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/schema"
)

type (
	// buildReconcileData holds the data needed to reconcile a single build.
	buildReconcileData struct {
		Build        *ent.DevBuild
		PipelineRuns []tknv1.PipelineRun
	}

	// YAML format types for parsing PipelineRun result values.
	binariesResultYAML struct {
		Oci   *ociRefYAML `yaml:"oci"`
		Files []string    `yaml:"files"`
	}
	ociRefYAML struct {
		Repo string   `yaml:"repo"`
		Tag  string   `yaml:"tag"`
		Tags []string `yaml:"tags"`
	}
	imagesResultYAML struct {
		Images []imageEntryYAML `yaml:"images"`
	}
	imageEntryYAML struct {
		Repo          string   `yaml:"repo"`
		Tag           string   `yaml:"tag"`
		MultiArchTags []string `yaml:"multi_arch_tags"`
	}
)

const (
	// Allow dispatch and its bounded write retries to finish before discovery.
	eventRecoveryDelay = 30 * time.Second
	// A listener can acknowledge a filtered event without creating a PipelineRun.
	// Bound discovery, not execution time: large builds can run for hours.
	refreshDiscoveryTimeout = 10 * time.Minute
)

// Count dispatched events here. One "all" event can start four runs.
func needsEventRecovery(b *ent.DevBuild) bool {
	return b.PipelineEngine == tektonEngine && b.GithubRepo != "" && isHex(b.GitHash) &&
		time.Since(b.CreatedAt) >= eventRecoveryDelay &&
		len(b.TektonStatus.TriggersEventIds) < len(parsePlatforms(b.Platform))
}

func refreshDiscoveryExpired(build *ent.DevBuild) bool {
	return build.Scenario != nil && *build.Scenario == entdevbuild.ScenarioRefresh && time.Since(build.CreatedAt) >= refreshDiscoveryTimeout
}

// Reconcile syncs active builds and failed builds with unfinished PipelineRuns.
// It separates Tekton HTTP calls (slow) from DB updates (fast) to minimize lock contention.
func (s *devbuildsrvc) Reconcile(ctx context.Context) {
	s.logger.Debug().Msg("running reconciliation cycle")

	// Keep failures eligible until all of their runs have been observed to finish.
	builds, err := s.dbClient.DevBuild.Query().
		Where(
			entdevbuild.StatusNotIn("SUCCESS", "ERROR", "ABORTED"),
			entdevbuild.CreatedAtGTE(time.Now().Add(-s.reconcilerSince)),
		).
		All(ctx)
	if err != nil {
		s.logger.Err(err).Msg("failed to query builds for reconciliation")
		return
	}

	builds = slices.DeleteFunc(builds, func(b *ent.DevBuild) bool {
		return b.Status == "FAILURE" && allPipelineRunsFinished(b, b.TektonStatus.Pipelines)
	})
	if len(builds) == 0 {
		return
	}

	candidates := make(map[string]*ent.DevBuild)
	for _, b := range builds {
		if needsEventRecovery(b) {
			candidates[strconv.Itoa(b.ID)] = b
		}
	}
	index, discoveryErr := s.discoverEventIDs(ctx, candidates)
	if discoveryErr != nil {
		s.logger.Err(discoveryErr).Msg("failed to discover missing Tekton event IDs")
	}

	// Phase 1: Fetch PipelineRuns without holding DB locks.
	var pending []buildReconcileData
	for _, build := range builds {
		var allRuns []tknv1.PipelineRun
		queryFailed := discoveryErr != nil && candidates[strconv.Itoa(build.ID)] != nil
		for _, eventID := range index.forBuild(build) {
			runs, err := s.queryPipelineRuns(ctx, eventID)
			if err != nil {
				queryFailed = true
				s.logger.Err(err).Int("build_id", build.ID).Str("event_id", eventID).Msg("failed to query pipeline runs")
				continue
			}
			allRuns = append(allRuns, runs...)
		}

		// A failed Dashboard read is not evidence of a missing PipelineRun.
		if queryFailed && refreshDiscoveryExpired(build) {
			continue
		}
		if len(allRuns) > 0 || refreshDiscoveryExpired(build) {
			pending = append(pending, buildReconcileData{Build: build, PipelineRuns: allRuns})
		}
	}

	// Phase 2: Update DB for builds that have PipelineRun data (fast, minimal lock time).
	for _, data := range pending {
		if err := s.updateBuildFromPipelineRuns(ctx, data.Build, data.PipelineRuns); err != nil {
			s.logger.Err(err).Int("build_id", data.Build.ID).Msg("failed to reconcile build")
		}
	}
}

const (
	eventIDLabel  = "triggers.tekton.dev/triggers-eventid"
	listenerLabel = "triggers.tekton.dev/eventlistener"
)

type runKey struct {
	buildID  int
	platform string
}

type eventIDIndex map[runKey]string

func (index eventIDIndex) forBuild(b *ent.DevBuild) []string {
	stored := b.TektonStatus.TriggersEventIds
	if len(index) == 0 {
		return stored
	}
	ids := slices.Clip(stored) // Appending must not modify the stored slice.
	for _, platform := range expectedBuildPlatforms(b.Platform) {
		if id := index[runKey{b.ID, platform}]; id != "" && !slices.Contains(ids, id) {
			ids = append(ids, id)
		}
	}
	if len(ids) > len(parsePlatforms(b.Platform)) {
		return stored // More receipts than dispatched events would be ambiguous.
	}
	return ids
}

// Fetch just metadata once per cycle, only when receipts are missing.
func (s *devbuildsrvc) discoverEventIDs(ctx context.Context, candidates map[string]*ent.DevBuild) (eventIDIndex, error) {
	if len(candidates) == 0 {
		return nil, nil
	}
	var metadata metav1.PartialObjectMetadataList
	if err := s.listPipelineRuns(ctx, "namespaces/ee-cd/", listenerLabel+"=tibuild", &metadata); err != nil {
		return nil, err
	}
	byPlatform := make(eventIDIndex)
	for i := range metadata.Items {
		m := &metadata.Items[i].ObjectMeta
		id := m.Labels[eventIDLabel]
		b := matchBuildContext(m, candidates)
		if id == "" || b == nil {
			continue
		}
		key := runKey{b.ID, m.Annotations["tibuild.pingcap.net/platform"]}
		if previous, ok := byPlatform[key]; ok && previous != id {
			id = "" // Ambiguous. Never choose between conflicting receipts.
		}
		byPlatform[key] = id
	}
	return byPlatform, nil
}

// CloudEvent headers are outside the body signature. Check the repository
// and revision recorded by the trigger before following a receipt.
func matchBuildContext(m *metav1.ObjectMeta, candidates map[string]*ent.DevBuild) *ent.DevBuild {
	var ce struct{ Source, Subject string }
	if m.Namespace != "ee-cd" || m.Labels[listenerLabel] != "tibuild" ||
		json.Unmarshal([]byte(m.Annotations["tekton.dev/ce-context"]), &ce) != nil {
		return nil
	}
	b := candidates[ce.Subject]
	if b == nil || m.Annotations["tibuild.pingcap.net/git-repo"] != "https://github.com/"+b.GithubRepo+".git" {
		return nil
	}
	if ce.Source != buildEventSource(recordBuildScenario(b), b.ID) {
		return nil
	}
	revision := b.GitHash
	if tag, ok := strings.CutPrefix(b.GitRef, "tag/"); ok {
		revision = tag // Tag triggers bind body.ref as git-revision.
	}
	if m.Annotations["tibuild.pingcap.net/git-revision"] != revision {
		return nil
	}
	return b
}

func (s *devbuildsrvc) queryPipelineRuns(ctx context.Context, eventID string) ([]tknv1.PipelineRun, error) {
	var list tknv1.PipelineRunList
	err := s.listPipelineRuns(ctx, "", eventIDLabel+"="+eventID, &list)
	return list.Items, err
}

func (s *devbuildsrvc) listPipelineRuns(ctx context.Context, scope, labelSelector string, list any) error {
	if s.dashboardAPIURL == "" {
		return fmt.Errorf("tekton api url is not configured")
	}
	apiURL := fmt.Sprintf("%s/apis/tekton.dev/v1/%spipelineruns/?labelSelector=%s",
		s.dashboardAPIURL, scope, url.QueryEscape(labelSelector))

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, apiURL, nil)
	if err != nil {
		return fmt.Errorf("failed to create request: %w", err)
	}

	if _, metadataOnly := list.(*metav1.PartialObjectMetadataList); metadataOnly {
		req.Header.Set("Accept", "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1")
	}
	resp, err := s.httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("failed to execute request: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		return fmt.Errorf("unexpected status code: %d, body: %s", resp.StatusCode, string(body))
	}

	if err := json.NewDecoder(resp.Body).Decode(list); err != nil {
		return fmt.Errorf("failed to decode response: %w", err)
	}

	return nil
}

// updateBuildFromPipelineRuns updates a build's status based on PipelineRun status.
func (s *devbuildsrvc) updateBuildFromPipelineRuns(ctx context.Context, build *ent.DevBuild, pipelineRuns []tknv1.PipelineRun) error {
	tektonStatus := buildTektonStatus(pipelineRuns, build.TektonStatus, s.dashboardViewURL)
	var missing []string
	if refreshDiscoveryExpired(build) {
		for _, platform := range expectedBuildPlatforms(build.Platform) {
			if !slices.ContainsFunc(tektonStatus.Pipelines, func(p schema.TektonPipeline) bool { return p.Platform == platform }) {
				missing = append(missing, platform)
			}
		}
	}
	if len(pipelineRuns) == 0 && len(missing) == 0 {
		return nil
	}
	newStatus := determineBuildStatus(build, pipelineRuns)
	if build.Status == "FAILURE" {
		newStatus = build.Status
	}
	if len(missing) > 0 {
		newStatus = "ERROR"
		// Keep tracking any running sibling to completion before closing the record.
		for _, p := range tektonStatus.Pipelines {
			if !pipelineFinished(p) {
				newStatus = "FAILURE"
				break
			}
		}
	}
	// Keep the previous artifact report when a partial read omits a known run.
	var buildReport *schema.BuildReport
	if len(pipelineRuns) > 0 && len(pipelineRuns) == len(tektonStatus.Pipelines) {
		buildReport = buildBuildReport(pipelineRuns)
	}
	if newStatus == "" || (newStatus == build.Status && reflect.DeepEqual(tektonStatus, build.TektonStatus) && (buildReport == nil || reflect.DeepEqual(*buildReport, build.BuildReport))) {
		return nil
	}

	logger := s.logger.With().
		Int("build_id", build.ID).
		Str("old_status", build.Status).
		Str("new_status", newStatus).
		Logger()

	logger.Info().Msg("updating build status from pipeline run")

	// Another reconciler replica may have refreshed this build while we queried Tekton.
	updater := s.dbClient.DevBuild.UpdateOneID(build.ID).
		Where(entdevbuild.UpdatedAtEQ(build.UpdatedAt)).
		SetStatus(newStatus).
		SetUpdatedAt(time.Now())

	// A concurrent dispatch can store its receipts within the same updated_at second.
	if build.Status == "PENDING" && len(build.TektonStatus.TriggersEventIds) == 0 && len(build.TektonStatus.Pipelines) == 0 {
		updater.Where(entdevbuild.StatusEQ("PENDING"), entdevbuild.TektonStatusIsNil())
	}

	// Update tekton status with pipeline info
	updater.SetTektonStatus(tektonStatus)
	if len(missing) > 0 {
		updater.SetErrMsg("No PipelineRun observed for " + strings.Join(missing, ", ") + ". Check branch eligibility and Tekton trigger health.")
		if newStatus == "ERROR" {
			updater.SetPipelineEndAt(time.Now())
		}
	}

	// Build report from pipeline runs
	if buildReport != nil {
		updater.SetBuildReport(*buildReport)
	}

	// Set pipeline times
	if startTime := getEarliestStartTime(pipelineRuns); startTime != nil &&
		(build.PipelineStartAt.IsZero() || startTime.Time.Before(build.PipelineStartAt)) {
		updater.SetPipelineStartAt(startTime.Time)
	}
	if isTerminalStatus(newStatus) && allPipelineRunsFinished(build, tektonStatus.Pipelines) {
		if endTime := getLatestCompletionTime(tektonStatus.Pipelines); endTime != nil {
			updater.SetPipelineEndAt(*endTime)
		}
	}

	if err := updater.Exec(ctx); err != nil {
		if ent.IsNotFound(err) {
			return nil
		}
		return fmt.Errorf("failed to update build: %w", err)
	}
	if len(tektonStatus.TriggersEventIds) > len(build.TektonStatus.TriggersEventIds) {
		logger.Info().Strs("event_ids", tektonStatus.TriggersEventIds).Msg("recovered Tekton event IDs")
	}

	return nil
}

// determineStatus determines the overall build status from PipelineRuns.
func determineStatus(pipelineRuns []tknv1.PipelineRun) string {
	hasFailure := false
	hasRunning := false
	hasSuccess := false

	for _, pr := range pipelineRuns {
		condition := getSucceededCondition(pr)
		if condition == nil {
			hasRunning = true
			continue
		}

		switch condition.Status {
		case "True":
			hasSuccess = true
		case "False":
			hasFailure = true
		default:
			hasRunning = true
		}
	}

	if hasFailure {
		return "FAILURE"
	}
	if hasRunning {
		return "PROCESSING"
	}
	if hasSuccess {
		return "SUCCESS"
	}

	return ""
}

// getSucceededCondition gets the Succeeded condition from a PipelineRun.
func getSucceededCondition(pr tknv1.PipelineRun) *knative.Condition {
	for _, cond := range pr.Status.Conditions {
		if cond.Type == knative.ConditionSucceeded {
			return &cond
		}
	}
	return nil
}

// buildTektonStatus builds the tekton_status from PipelineRuns.
func buildTektonStatus(pipelineRuns []tknv1.PipelineRun, existing schema.TektonStatus, viewURL string) schema.TektonStatus {
	// A partial read can omit an already observed run, for example after it was pruned.
	pipelines := slices.Clone(existing.Pipelines)
	existing.TriggersEventIds = slices.Clone(existing.TriggersEventIds)
	for _, pr := range pipelineRuns {
		if id := pr.Labels[eventIDLabel]; id != "" && !slices.Contains(existing.TriggersEventIds, id) {
			existing.TriggersEventIds = append(existing.TriggersEventIds, id)
		}
		pipeline := schema.TektonPipeline{
			Name:      pr.GetName(),
			Namespace: pr.GetNamespace(),
		}

		condition := getSucceededCondition(pr)
		if condition != nil {
			// Use the more informative Reason if available (e.g., "Succeeded",
			// "Failed", "Cancelled", "TimedOut", "Skipped", "ExceededNodeResources").
			// Fall back to Status (True/False/Unknown) when Reason is empty.
			if condition.Reason != "" {
				pipeline.Status = condition.Reason
			} else {
				pipeline.Status = string(condition.Status)
			}
		}

		if pr.Status.StartTime != nil {
			pipeline.StartAt = &pr.Status.StartTime.Time
		}
		if pr.Status.CompletionTime != nil {
			pipeline.EndAt = &pr.Status.CompletionTime.Time
		}

		// Extract platform from params (os + arch)
		pipeline.Platform = parsePlatformFromParams(pr.Spec.Params)

		// Build dashboard view URL
		if viewURL != "" {
			pipeline.URL = fmt.Sprintf("%s/#/namespaces/%s/pipelineruns/%s",
				viewURL, pr.GetNamespace(), pr.GetName())
		}

		// Extract results (OCI artifacts + images)
		ociArtifacts, images := extractArtifactsFromResults(pr.Status.Results, pr.Spec.Params)
		if len(ociArtifacts) > 0 {
			pipeline.OciArtifacts = ociArtifacts
		}
		if len(images) > 0 {
			pipeline.Images = images
		}

		index := slices.IndexFunc(pipelines, func(previous schema.TektonPipeline) bool {
			return previous.Namespace == pipeline.Namespace && previous.Name == pipeline.Name
		})
		if index < 0 {
			pipelines = append(pipelines, pipeline)
		} else {
			pipelines[index] = pipeline
		}
	}

	existing.Pipelines = pipelines
	return existing
}

// parsePlatformFromParams extracts the platform string (os/arch) from PipelineRun params.
func parsePlatformFromParams(params tknv1.Params) string {
	osVal, archVal := "", ""
	for _, p := range params {
		switch p.Name {
		case "os":
			osVal = p.Value.StringVal
		case "arch":
			archVal = p.Value.StringVal
		}
	}
	if osVal != "" && archVal != "" {
		return osVal + "/" + archVal
	}
	return ""
}

// extractArtifactsFromResults extracts OCI artifacts and images from PipelineRun results.
// The result values are YAML-formatted strings, not JSON.
func extractArtifactsFromResults(results []tknv1.PipelineRunResult, params tknv1.Params) (ociArtifacts []schema.OciArtifact, images []schema.ImageArtifact) {
	platform := parsePlatformFromParams(params)
	for _, result := range results {
		switch result.Name {
		case "pushed-binaries":
			var bin binariesResultYAML
			if err := yaml.Unmarshal([]byte(result.Value.StringVal), &bin); err == nil && bin.Oci != nil {
				// The publisher also includes the primary tag in tags. Older
				// results may have only tag, or list only the aliases in tags.
				seen := make(map[string]bool)
				for _, tag := range append([]string{bin.Oci.Tag}, bin.Oci.Tags...) {
					if tag == "" || seen[tag] {
						continue
					}
					seen[tag] = true
					ociArtifacts = append(ociArtifacts, schema.OciArtifact{
						Repo: bin.Oci.Repo, Tag: tag, Files: bin.Files, Platform: platform,
					})
				}
			}
		case "pushed-images":
			var imgs imagesResultYAML
			if err := yaml.Unmarshal([]byte(result.Value.StringVal), &imgs); err == nil {
				for _, img := range imgs.Images {
					images = append(images, schema.ImageArtifact{
						Platform: platform,
						URL:      img.Repo + ":" + img.Tag,
					})
					// If the image has multi-arch tags, append the multi-arch images
					// for every tag (manifest list, no platform suffix).
					for _, tag := range img.MultiArchTags {
						images = append(images, schema.ImageArtifact{
							Platform: MultiArch,
							URL:      img.Repo + ":" + tag,
						})
					}
				}
			}
		}
	}
	return
}

// buildBuildReport builds a BuildReport from PipelineRun params and results.
func buildBuildReport(pipelineRuns []tknv1.PipelineRun) *schema.BuildReport {
	report := &schema.BuildReport{}
	hasMetadata := false

	for _, pr := range pipelineRuns {
		// Extract git-revision param
		for _, p := range pr.Spec.Params {
			if p.Name == "git-revision" && len(p.Value.StringVal) == 40 {
				if report.GitHash == "" {
					report.GitHash = p.Value.StringVal
					hasMetadata = true
				}
			}
		}

		binaries, images := extractArtifactsFromResults(pr.Status.Results, pr.Spec.Params)
		report.Binaries = append(report.Binaries, binaries...)
		for _, image := range images {
			report.Images = appendUniqueImage(report.Images, image)
		}

		for _, r := range pr.Status.Results {
			switch r.Name {
			case "printed-version":
				if report.PrintedVersion == "" {
					report.PrintedVersion = r.Value.StringVal
					hasMetadata = true
				}
			case "plugin-git-sha":
				if report.PluginGitHash == "" {
					report.PluginGitHash = r.Value.StringVal
					hasMetadata = true
				}
			}
		}
	}

	if !hasMetadata && len(report.Binaries) == 0 && len(report.Images) == 0 {
		return nil
	}
	sortReportArtifacts(report.Binaries, report.Images)
	return report
}

// appendUniqueImage appends img to images unless an entry with the same
// platform and URL already exists (e.g. both pipelines reporting the same
// multi-arch tags).
func appendUniqueImage(images []schema.ImageArtifact, img schema.ImageArtifact) []schema.ImageArtifact {
	for _, existing := range images {
		if existing.Platform == img.Platform && existing.URL == img.URL {
			return images
		}
	}
	return append(images, img)
}

// getEarliestStartTime gets the earliest start time from PipelineRuns.
func getEarliestStartTime(pipelineRuns []tknv1.PipelineRun) *metav1.Time {
	var earliest *metav1.Time
	for _, pr := range pipelineRuns {
		if pr.Status.StartTime != nil {
			t := pr.Status.StartTime
			if earliest == nil || t.Before(earliest) {
				earliest = t
			}
		}
	}
	return earliest
}

// getLatestCompletionTime includes runs that have been removed from Tekton.
func getLatestCompletionTime(pipelines []schema.TektonPipeline) *time.Time {
	var latest *time.Time
	for _, pipeline := range pipelines {
		if pipeline.EndAt != nil && (latest == nil || pipeline.EndAt.After(*latest)) {
			latest = pipeline.EndAt
		}
	}
	return latest
}

func pipelineFinished(pipeline schema.TektonPipeline) bool {
	// Older records may have a terminal reason without a completion timestamp.
	switch pipeline.Status {
	case "Succeeded", "Failed", "Cancelled", "TimedOut", "Skipped", "True", "False":
		return true
	}
	return pipeline.EndAt != nil
}

func allPipelineRunsFinished(build *ent.DevBuild, pipelines []schema.TektonPipeline) bool {
	if len(pipelines) < len(build.TektonStatus.TriggersEventIds) {
		return false
	}
	finished := make(map[string]bool, len(pipelines))
	for _, pipeline := range pipelines {
		if !pipelineFinished(pipeline) {
			return false
		}
		finished[pipeline.Platform] = true
	}
	for _, platform := range expectedBuildPlatforms(build.Platform) {
		if !finished[platform] {
			return false
		}
	}
	return true
}

func expectedBuildPlatforms(platform string) []string {
	if platform == "all" {
		return []string{LinuxAmd64, LinuxArm64, DarwinAmd64, DarwinArm64}
	}
	return parsePlatforms(platform)
}

// Requests finish only after every requested platform has a successful run.
func determineBuildStatus(build *ent.DevBuild, runs []tknv1.PipelineRun) string {
	status := determineStatus(runs)
	if status != "SUCCESS" {
		return status
	}
	seen := map[string]bool{}
	for _, run := range runs {
		seen[parsePlatformFromParams(run.Spec.Params)] = true
	}
	for _, platform := range expectedBuildPlatforms(build.Platform) {
		if !seen[platform] {
			return "PROCESSING"
		}
	}
	return status
}

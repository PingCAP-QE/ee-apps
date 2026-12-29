package impl

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strconv"
	"strings"
	"time"

	"entgo.io/ent/dialect/sql"
	"entgo.io/ent/dialect/sql/sqljson"
	cloudevents "github.com/cloudevents/sdk-go/v2"
	"github.com/cloudevents/sdk-go/v2/protocol"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/schema"
	devbuildsvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/server"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

const (
	ceTypeFakeGHPushDevBuild   = "net.pingcap.tibuild.devbuild.push"
	ceTypeFakeGHPrDevBuild     = "net.pingcap.tibuild.devbuild.pull_request"
	ceTypeFakeGHCreateDevBuild = "net.pingcap.tibuild.devbuild.create"

	// Platforms
	MultiArch   = "multi-arch"
	LinuxAmd64  = "linux/amd64"
	LinuxArm64  = "linux/arm64"
	DarwinAmd64 = "darwin/amd64"
	DarwinArm64 = "darwin/arm64"
)

func buildEventSource(scenario string, id int) string {
	return "tibuild.pingcap.net" + devbuildsvr.GetByScenarioDevbuildPath(scenario, id)
}

func (s *devbuildsrvc) triggerTknBuild(ctx context.Context, record *ent.DevBuild, refInfo gitRefInfo) (*ent.DevBuild, error) {
	// 1. Compose a cloud event from the record.
	events, err := s.newDevBuildCloudEvents(record, refInfo)
	if err != nil {
		s.logger.Err(err).Msg("failed to create cloud events")
		return nil, err
	}

	// 2. Send the cloud events to tekton listener that serves for tibuild.
	eventsCount := len(events)
	var eventIDs []string
	var dispatchErr error
	for i, event := range events {
		respEvent, result := s.tektonCloudEventClient.Request(ctx, *event)
		// Request may wrap a non-CloudEvent HTTP error in an ACK receipt.
		// Check the wrapped rejection before accepting the outer receipt.
		if protocol.IsNACK(result) || !protocol.IsACK(result) {
			s.logger.Err(result).Msgf("failed to send cloud event(index %d/%d", i, eventsCount)
			dispatchErr = fmt.Errorf("failed to send cloud event: %w", result)
			break
		}

		// Capture the eventID from the response
		if respEvent != nil {
			eventID := respEvent.Context.GetID()
			if eventID != "" {
				eventIDs = append(eventIDs, eventID)
				s.logger.Debug().Str("eventID", eventID).Msgf("event(index %d/%d) sent ok with eventID", i, eventsCount)
			} else {
				s.logger.Debug().Stringer("response_event", respEvent).Msgf("event(index %d/%d) sent ok with response but no eventID", i, eventsCount)
			}
		}
	}

	// Preserve accepted event IDs even when another platform fails to dispatch.
	failedRefresh := dispatchErr != nil && recordBuildScenario(record) == config.ScenarioRefresh
	if len(eventIDs) > 0 || failedRefresh {
		saved, err := s.saveEventIDs(ctx, record, eventIDs, failedRefresh)
		if err != nil {
			// The listener already accepted these events. Preserve the receipt for
			// the caller and for operators even if Tekton later prunes the runs.
			s.logger.Err(err).Int("build_id", record.ID).Strs("event_ids", eventIDs).Msg("failed to store event IDs")
			record.TektonStatus.TriggersEventIds = eventIDs
		} else {
			record = saved
		}
	}
	if dispatchErr != nil {
		return nil, dispatchErr
	}
	return record, nil
}

// Dispatch and reconciliation can race within the same updated_at second.
// Compare the revision in the existing JSON column, including pre-revision rows.
func (s *devbuildsrvc) tektonUpdate(build *ent.DevBuild, next schema.TektonStatus) *ent.DevBuildUpdateOne {
	prev := build.TektonStatus
	next.Revision = prev.Revision + 1
	update := s.dbClient.DevBuild.UpdateOneID(build.ID).
		Where(entdevbuild.StatusEQ(build.Status)).
		SetTektonStatus(next)
	if build.Status == "PENDING" && prev.Revision == 0 && len(prev.TriggersEventIds) == 0 && len(prev.Pipelines) == 0 {
		return update.Where(entdevbuild.TektonStatusIsNil())
	}
	return update.Where(func(sel *sql.Selector) {
		column := sel.C(entdevbuild.FieldTektonStatus)
		path := sqljson.Path("revision")
		if prev.Revision == 0 {
			sel.Where(sql.Not(sqljson.HasKey(column, path)))
		} else {
			sel.Where(sqljson.ValueEQ(column, prev.Revision, path))
		}
	})
}

func mergeEventIDs(build *ent.DevBuild, incoming []string) []string {
	stored := build.TektonStatus.TriggersEventIds
	ids := slices.Clip(stored)
	for _, id := range incoming {
		if id != "" && !slices.Contains(ids, id) {
			ids = append(ids, id)
		}
	}
	if len(ids) > len(parsePlatforms(build.Platform)) {
		return stored // More receipts than dispatched events would be ambiguous.
	}
	return ids
}

// Only retry persistence. Retrying the CloudEvent would start a second build.
func (s *devbuildsrvc) saveEventIDs(ctx context.Context, build *ent.DevBuild, ids []string, failedRefresh bool) (*ent.DevBuild, error) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), storeOperationTimeout)
	defer cancel()
	retryable := func(err error) bool { return ent.IsNotFound(err) || isStoreConnectionError(err) }
	reload := false
	return retryStoreOperation(ctx, storeRetryAttempts, retryable, func(ctx context.Context) (*ent.DevBuild, error) {
		attempt, stop := context.WithTimeout(ctx, 5*time.Second)
		defer stop()
		// Recovery or a previous write with a lost response may have made progress.
		if reload {
			current, err := s.dbClient.DevBuild.Get(attempt, build.ID)
			if err != nil {
				return nil, err
			}
			build = current
		}
		reload = true
		next := build.TektonStatus
		next.TriggersEventIds = mergeEventIDs(build, ids)
		markFailed := failedRefresh && !isTerminalStatus(build.Status)
		if !markFailed && len(next.TriggersEventIds) == len(build.TektonStatus.TriggersEventIds) {
			return build, nil
		}
		update := s.tektonUpdate(build, next)
		if markFailed {
			update.SetStatus("FAILURE").SetErrMsg("Tekton did not accept all requested refresh events. Check individual platform runs before retrying.")
		}
		return update.Save(attempt)
	})
}

func (s *devbuildsrvc) newDevBuildCloudEvents(record *ent.DevBuild, refInfo gitRefInfo) ([]*cloudevents.Event, error) {
	events := []*cloudevents.Event{}
	for _, platform := range parsePlatforms(record.Platform) {
		event, err := s.newDevBuildCloudEvent(record, platform, refInfo)
		if err != nil {
			return nil, err
		}
		events = append(events, event)
	}

	return events, nil
}

func (s *devbuildsrvc) newDevBuildCloudEvent(record *ent.DevBuild, platform string, refInfo gitRefInfo) (*cloudevents.Event, error) {
	scenario := recordBuildScenario(record)
	if scenario == "gsa" && (!strings.HasPrefix(record.GitRef, "pull/") || !validGitRef(record.GitRef)) {
		return nil, fmt.Errorf("GSA builds require a pull request")
	}
	if !config.ValidScenario(scenario) {
		return nil, fmt.Errorf("invalid stored build scenario")
	}
	event := cloudevents.NewEvent()
	var eventData any
	switch {
	case scenario == config.ScenarioRefresh:
		if !strings.HasPrefix(record.GitRef, "branch/") || !validBrowserGitRef(record.GitRef) || !isHex(refInfo.SHA) || refInfo.Ref != gitRefInfoFromRecord(record).Ref || refInfo.SHA != record.GitHash {
			return nil, fmt.Errorf("refresh requires the recorded branch and commit")
		}
		event.SetType(ceTypeFakeGHPushDevBuild)
		push := newFakeGitHubPushEventPayload(record.GithubRepo, refInfo.Ref, refInfo.SHA)
		push.Deleted = new(false)
		eventData = push
	case strings.HasPrefix(record.GitRef, "branch/"):
		event.SetType(ceTypeFakeGHPushDevBuild)

		eventData = newFakeGitHubPushEventPayload(record.GithubRepo, refInfo.Ref, refInfo.SHA)
	case strings.HasPrefix(record.GitRef, "tag/"):
		event.SetType(ceTypeFakeGHCreateDevBuild)

		eventData = newFakeGitHubTagCreateEventPayload(record.GithubRepo, refInfo.Ref)
	case strings.HasPrefix(record.GitRef, "pull/"):
		event.SetType(ceTypeFakeGHPrDevBuild)
		prNumberStr := strings.TrimPrefix(record.GitRef, "pull/")
		prNumber, err := strconv.Atoi(prNumberStr)
		if err != nil {
			return nil, fmt.Errorf("invalid PR number: %s", prNumberStr)
		}

		eventData = newFakeGitHubPullRequestPayload(record.GithubRepo, refInfo.BaseRef, refInfo.SHA, prNumber)
	case strings.HasPrefix(record.GitRef, "commit/"):
		event.SetType(ceTypeFakeGHPushDevBuild)
		eventData = newFakeGitHubPushEventPayload(record.GithubRepo, refInfo.Ref, refInfo.SHA)
	default:
		return nil, fmt.Errorf("unknown git ref format")
	}

	// The existing HMAC authenticates the JSON body, not CloudEvent headers.
	// Create and rerun validate the override before dispatch. Omit it when
	// the component configuration selects the builder.
	metadata := map[string]string{"scenario": scenario}
	if scenario == config.ScenarioRefresh {
		metadata["product"] = record.Product
		metadata["edition"] = normalizeEdition(record.Edition)
		metadata["platform"] = platform
	} else if record.BuilderImg != "" {
		metadata["builderImage"] = record.BuilderImg
	}
	data, err := json.Marshal(eventData)
	if err != nil {
		return nil, err
	}
	var payload map[string]json.RawMessage
	if err := json.Unmarshal(data, &payload); err != nil {
		return nil, err
	}
	payload["tibuild"], err = json.Marshal(metadata)
	if err != nil {
		return nil, err
	}
	if err := event.SetData(cloudevents.ApplicationJSON, payload); err != nil {
		return nil, err
	}
	event.SetSubject(fmt.Sprint(record.ID))
	event.SetSource(buildEventSource(scenario, record.ID))
	event.SetExtension("user", record.CreatedBy)
	event.SetExtension("paramProduct", record.Product)
	if isHex(refInfo.SHA) {
		event.SetExtension("paramGitRevision", refInfo.SHA)
	}
	// Compatibility metadata only: the build version is always derived from Git.
	if record.Version != "" {
		event.SetExtension("paramVersion", record.Version)
	}
	event.SetExtension("paramProfile", normalizeEdition(string(record.Edition)))
	event.SetExtension("paramScenario", scenario)
	event.SetExtension("paramIsHotfix", scenario == "hotfix") // Derived legacy metadata only.
	event.SetExtension("paramIsPushGcr", record.IsPushGCR)
	if record.GithubRepo != "" {
		event.SetExtension("paramGithubRepo", record.GithubRepo)
	}
	if record.BuilderImg != "" {
		// Keep the legacy header until all Tekton triggers read the signed body.
		event.SetExtension("paramBuilderImage", record.BuilderImg)
	}
	if platform != "" {
		event.SetExtension("paramPlatform", platform)
	}
	if record.PluginGitRef != "" {
		event.SetExtension("paramPluginGitRef", record.PluginGitRef)
	}

	return &event, nil
}

func parsePlatforms(platformExp string) []string {
	switch platformExp {
	case LinuxAmd64, LinuxArm64, DarwinAmd64, DarwinArm64:
		return []string{platformExp}
	case "linux", "linux/all", "":
		return []string{LinuxAmd64, LinuxArm64}
	case "darwin", "darwin/all":
		return []string{DarwinAmd64, DarwinArm64}
	case "all":
		return []string{""}
	default:
		return strings.Split(platformExp, ",")
	}
}

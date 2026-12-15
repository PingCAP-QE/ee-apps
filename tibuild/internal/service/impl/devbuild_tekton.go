package impl

import (
	"context"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"

	cloudevents "github.com/cloudevents/sdk-go/v2"
	"github.com/cloudevents/sdk-go/v2/protocol"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
)

const (
	ceTypeFakeGHPushDevBuild      = "net.pingcap.tibuild.devbuild.push"
	ceTypeFakeGHPrDevBuild        = "net.pingcap.tibuild.devbuild.pull_request"
	ceTypeFakeGHCreateDevBuild    = "net.pingcap.tibuild.devbuild.create"
	ceTypeFakeGHPushHotfixBuild   = "net.pingcap.tibuild.hotfix.push"
	ceTypeFakeGHPrHotfixBuild     = "net.pingcap.tibuild.hotfix.pull_request"
	ceTypeFakeGHCreateHotfixBuild = "net.pingcap.tibuild.hotfix.create"

	// Platforms
	MultiArch   = "multi-arch"
	LinuxAmd64  = "linux/amd64"
	LinuxArm64  = "linux/arm64"
	DarwinAmd64 = "darwin/amd64"
	DarwinArm64 = "darwin/arm64"
)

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
	for i, event := range events {
		respEvent, result := s.tektonCloudEventClient.Request(ctx, *event)
		if !protocol.IsACK(result) {
			s.logger.Err(result).Msgf("failed to send cloud event(index %d/%d", i, eventsCount)
			return nil, fmt.Errorf("failed to send cloud event: %w", result)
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

	// 3. Store the eventIDs in TektonStatus
	if len(eventIDs) > 0 {
		tektonStatus := record.TektonStatus
		tektonStatus.TriggersEventIds = eventIDs
		record, err = s.dbClient.DevBuild.UpdateOneID(record.ID).
			SetTektonStatus(tektonStatus).
			Save(ctx)
		if err != nil {
			s.logger.Err(err).Msg("failed to store eventIDs in tekton_status")
			// Non-fatal: the build was triggered successfully, just the eventID storage failed
		}
	}

	return record, nil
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
	prefix := map[string]string{"dev": "devbuild", "hotfix": "hotfix", "gsa": "gsa"}[scenario]
	if prefix == "" {
		return nil, fmt.Errorf("invalid stored build scenario")
	}
	event := cloudevents.NewEvent()
	var eventData any
	switch {
	case strings.HasPrefix(record.GitRef, "branch/"):
		event.SetType("net.pingcap.tibuild." + prefix + ".push")

		eventData = newFakeGitHubPushEventPayload(record.GithubRepo, refInfo.Ref, refInfo.SHA)
	case strings.HasPrefix(record.GitRef, "tag/"):
		event.SetType("net.pingcap.tibuild." + prefix + ".create")

		eventData = newFakeGitHubTagCreateEventPayload(record.GithubRepo, refInfo.Ref)
	case strings.HasPrefix(record.GitRef, "pull/"):
		event.SetType("net.pingcap.tibuild." + prefix + ".pull_request")
		prNumberStr := strings.TrimPrefix(record.GitRef, "pull/")
		prNumber, err := strconv.Atoi(prNumberStr)
		if err != nil {
			return nil, fmt.Errorf("invalid PR number: %s", prNumberStr)
		}

		eventData = newFakeGitHubPullRequestPayload(record.GithubRepo, refInfo.BaseRef, refInfo.SHA, prNumber)
	case strings.HasPrefix(record.GitRef, "commit/"):
		event.SetType("net.pingcap.tibuild." + prefix + ".push")
		eventData = newFakeGitHubPushEventPayload(record.GithubRepo, refInfo.Ref, refInfo.SHA)
	default:
		return nil, fmt.Errorf("unknown git ref format")
	}

	// The existing HMAC authenticates the JSON body, not CloudEvent headers.
	// Carry only the normalized scene; CI owns its registry configuration.
	data, err := json.Marshal(eventData)
	if err != nil {
		return nil, err
	}
	var payload map[string]json.RawMessage
	if err := json.Unmarshal(data, &payload); err != nil {
		return nil, err
	}
	// Unlike a real tag-create webhook, this simulated event already resolved
	// its commit. Keep that SHA in the signed body for the GSA receiver.
	if scenario == "gsa" && strings.HasPrefix(record.GitRef, "tag/") {
		payload["after"], err = json.Marshal(refInfo.SHA)
		if err != nil {
			return nil, err
		}
	}
	payload["tibuild"], err = json.Marshal(map[string]string{"scenario": scenario})
	if err != nil {
		return nil, err
	}
	if err := event.SetData(cloudevents.ApplicationJSON, payload); err != nil {
		return nil, err
	}
	event.SetSubject(fmt.Sprint(record.ID))
	event.SetSource("tibuild.pingcap.net/api/v2/devbuilds/" + fmt.Sprint(record.ID))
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

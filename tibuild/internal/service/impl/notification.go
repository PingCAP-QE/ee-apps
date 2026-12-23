package impl

import (
	"time"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
)

// ImageInfo contains information about a Docker image artifact for notification.
type ImageInfo struct {
	Platform string
	URL      string
}

// BinaryInfo contains information about a binary artifact for notification.
type BinaryInfo struct {
	OciReference    string
	Platform        string
	FileName        string
	URL             string
	Sha256URL       string
	Sha256Reference string
}

// NotificationInfo contains information for building a notification card.
type NotificationInfo struct {
	ImageSyncURL string // Configured image sync form URL; empty disables shortcuts.
	BuildID      int
	Product      string
	Edition      string
	Version      string
	Scenario     string
	IsHotfix     bool
	Status       string
	CreatedBy    string
	CreatedAt    string // RFC3339 formatted build creation time
	CompletedAt  string // RFC3339 formatted build completion time, empty if still running
	GitRef       string // e.g. "branch/master", "tag/v9.0.0", "pull/1234", or commit SHA
	GithubRepo   string
	Platform     string
	ErrMsg       string
	PipelineRuns []PipelineRunInfo
	// Build report fields (populated on success)
	GitSha   string
	Images   []ImageInfo
	Binaries []BinaryInfo
}

// PipelineRunInfo contains information about a single pipeline run.
type PipelineRunInfo struct {
	Name   string
	Status string
	URL    string
}

// buildNotificationInfo builds a NotificationInfo from a build record.
func buildNotificationInfo(build *ent.DevBuild) *NotificationInfo {
	completedAt := ""
	if !build.PipelineEndAt.IsZero() {
		completedAt = build.PipelineEndAt.UTC().Format(time.RFC3339)
	}
	info := &NotificationInfo{
		BuildID:     build.ID,
		Product:     build.Product,
		Edition:     build.Edition,
		Version:     build.Version,
		Scenario:    recordBuildScenario(build),
		IsHotfix:    recordBuildScenario(build) == "hotfix",
		Status:      build.Status,
		CreatedBy:   build.CreatedBy,
		CreatedAt:   build.CreatedAt.UTC().Format(time.RFC3339),
		CompletedAt: completedAt,
		GitRef:      build.GitRef,
		GithubRepo:  build.GithubRepo,
		Platform:    build.Platform,
		ErrMsg:      build.ErrMsg,
	}

	// Extract pipeline run info from TektonStatus
	if len(build.TektonStatus.Pipelines) > 0 {
		info.PipelineRuns = make([]PipelineRunInfo, len(build.TektonStatus.Pipelines))
		for i, p := range build.TektonStatus.Pipelines {
			info.PipelineRuns[i] = PipelineRunInfo{
				Name:   p.Name,
				Status: p.Status,
				URL:    p.URL,
			}
		}
	}

	// Extract build report data on success
	if build.Status == "SUCCESS" {
		if build.BuildReport.GitHash != "" {
			info.GitSha = build.BuildReport.GitHash
		}

		if len(build.BuildReport.Images) > 0 {
			images := make([]ImageInfo, 0, len(build.BuildReport.Images))
			for _, img := range build.BuildReport.Images {
				images = append(images, ImageInfo{
					Platform: img.Platform,
					URL:      img.URL,
				})
			}
			info.Images = images
		}

		// Cards show filenames only. Keep the first (highest-priority)
		// link for each file when the publisher reports multiple aliases.
		type binaryKey struct{ platform, repo, file string }
		seen := make(map[binaryKey]bool)
		for _, oci := range build.BuildReport.Binaries {
			for _, bin := range ociArtifactToBinArtifacts(oci.Repo, oci.Tag, oci.Files, oci.Platform) {
				f := bin.OciFile.File
				key := binaryKey{oci.Platform, oci.Repo, f}
				if seen[key] {
					continue
				}
				seen[key] = true
				checksum := ""
				if bin.Sha256OCIFile != nil {
					checksum = oci.Repo + ":" + oci.Tag + "/" + bin.Sha256OCIFile.File
				}
				info.Binaries = append(info.Binaries, BinaryInfo{
					OciReference:    oci.Repo + ":" + oci.Tag + "/" + f,
					Platform:        oci.Platform,
					FileName:        f,
					Sha256Reference: checksum,
				})
			}
		}
	}

	return info
}

// isTerminalStatus checks if the build status is terminal.
func isTerminalStatus(status string) bool {
	switch status {
	case "SUCCESS", "FAILURE", "ERROR", "ABORTED":
		return true
	default:
		return false
	}
}

// StatusColor returns the Lark card header template color for a status.
func StatusColor(status string) string {
	switch status {
	case "SUCCESS":
		return "green"
	case "FAILURE", "ERROR":
		return "red"
	case "ABORTED":
		return "orange"
	case "PROCESSING", "RUNNING":
		return "blue"
	default:
		return "grey"
	}
}

// PipelineStatusEmoji returns an emoji for a PipelineRun status.
// Uses Tekton's own condition Reason/Status values so users can distinguish
// between Failed, Cancelled, TimedOut, Skipped, etc. at a glance.
func PipelineStatusEmoji(status string) string {
	emojiMap := map[string]string{
		"Started":               "🚀",
		"Running":               "🔄",
		"Succeeded":             "✅",
		"Failed":                "❌",
		"Cancelled":             "🚫",
		"Skipped":               "⏭️",
		"TimedOut":              "⏰",
		"ExceededNodeResources": "💥",
	}
	if emoji, ok := emojiMap[status]; ok {
		return emoji
	}
	return "❓"
}

// StatusEmoji returns an emoji for the build status.
func StatusEmoji(status string) string {
	switch status {
	case "SUCCESS":
		return "✅"
	case "FAILURE", "ERROR":
		return "❌"
	case "ABORTED":
		return "🚫"
	case "PROCESSING", "RUNNING":
		return "🔄"
	default:
		return "⏳"
	}
}

// Ensure type implements Notifier at compile time.
var _ Notifier = (*LarkNotifier)(nil)

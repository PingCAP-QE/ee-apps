package schema

import (
	"time"

	"knative.dev/pkg/apis"
)

// BuildReport represents the build report stored in the buildReport JSON column.
// This mirrors the Goa-generated devbuild.BuildReport struct.
type BuildReport struct {
	GitHash        string          `json:"gitHash,omitempty"`
	PluginGitHash  string          `json:"pluginGitHash,omitempty"`
	PrintedVersion string          `json:"printedVersion,omitempty"`
	Images         []ImageArtifact `json:"images,omitempty"`
	Binaries       []OciArtifact   `json:"binaries,omitempty"`
}

// TektonStatus represents the status of Tekton pipelines for a devbuild.
// Revision and DryRun are internal to reconciliation.
type TektonStatus struct {
	Revision         int                 `json:"revision,omitempty"`
	DryRun           bool                `json:"dryRun,omitempty"`
	Pipelines        []TektonPipelineRun `json:"pipelines,omitempty"`
	TriggersEventIds []string            `json:"triggersEventIDs,omitempty"`
}

// TektonPipelineRun is the persisted summary of one Tekton PipelineRun.
type TektonPipelineRun struct {
	Condition    *apis.Condition `json:"condition,omitempty"`
	Name         string          `json:"name"`
	Namespace    string          `json:"namespace"`
	Status       string          `json:"status"` // Display value retained for older readers.
	StartAt      *time.Time      `json:"startAt,omitzero"`
	EndAt        *time.Time      `json:"endAt,omitzero"`
	Images       []ImageArtifact `json:"images,omitzero"`
	OciArtifacts []OciArtifact   `json:"ociArtifacts,omitzero"`
	Platform     string          `json:"platform,omitzero"`
	URL          string          `json:"url,omitzero"`
}

// ImageArtifact represents a container image artifact.
type ImageArtifact struct {
	Platform string `json:"platform,omitzero"`
	URL      string `json:"url,omitzero"`
}

// OciArtifact represents an OCI artifact.
type OciArtifact struct {
	Files    []string `json:"files,omitzero"`
	Platform string   `json:"platform,omitzero"`
	Repo     string   `json:"repo,omitzero"`
	Tag      string   `json:"tag,omitzero"`
}

// NotificationState holds the delivery state for all notification channels.
// Each entry's ChatID distinguishes the target:
//   - "" empty     → DM to build creator (implicit receiver = createdBy)
//   - "oc_xxxxxx"  → Lark group chat
type NotificationState struct {
	Lark []LarkMessageState `json:"lark,omitempty"`
}

// LarkMessageState tracks a single notification card delivery for update purposes.
type LarkMessageState struct {
	ChatID    string `json:"chat_id,omitempty"`
	MessageID string `json:"message_id,omitempty"`
}

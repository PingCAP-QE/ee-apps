package impl

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
	"time"

	ocispec "github.com/opencontainers/image-spec/specs-go/v1"
	"oras.land/oras-go/v2"
	"oras.land/oras-go/v2/content"
	"oras.land/oras-go/v2/registry/remote"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/publish"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/delivery"
)

// DeliveryByRules publishes an artifact to every mirror the rules select.
func (s *publishsrvc) DeliveryByRules(ctx context.Context, p *publish.DeliveryByRulesPayload) ([]string, error) {
	if p == nil || strings.TrimSpace(p.ArtifactURL) == "" {
		return nil, badRequest("artifact_url is required")
	}
	src := strings.TrimSpace(p.ArtifactURL)

	rules, err := s.planner.rules.config()
	if err != nil {
		return nil, publishFault(err)
	}

	// Match first: an artifact that no rule selects must not trigger a registry
	// call (the legacy service returned an empty list).
	if targets, err := rules.MatchTiUP(src); err != nil {
		return nil, badRequest(err.Error())
	} else if len(targets) == 0 {
		s.logger.Info().Str("artifact", src).Msg("no tiup delivery rule matched")
		return []string{}, nil
	}

	artifact, err := s.fetchConfig(ctx, src)
	if err != nil {
		return nil, publishFault(fmt.Errorf("read artifact config: %w", err))
	}
	artifactConfig, digest, createdAt := artifact.Config, artifact.Digest, artifact.CreatedAt

	plans, err := rules.PlanTiUP(src, artifactConfig)
	if err != nil {
		if errors.Is(err, delivery.ErrNoTiUPArtifact) {
			s.logger.Info().Str("artifact", src).Msg("artifact has no tiup packages")
			return []string{}, nil
		}
		return nil, badRequest(err.Error())
	}
	if len(plans) == 0 {
		return []string{}, nil
	}

	// Nightly targets that converge accept the push without publishing it: the
	// newest row is upserted and the window-aligned tick publishes it later.
	// Targets that are not enabled keep the immediate path, which is what makes
	// the staging-first rollout possible.
	publishTargets := s.publishConfig().PublicationTargets(s.workerConfig().Targets)
	immediate := make([]delivery.TiUPPlan, 0, len(plans))
	deferred := make([]delivery.TiUPPlan, 0, len(plans))
	for _, plan := range plans {
		if plan.Nightly && s.publishConfig().Nightly.WantsTarget(plan.Target, publishTargets) {
			deferred = append(deferred, plan)
			continue
		}
		immediate = append(immediate, plan)
	}

	if len(deferred) > 0 {
		if err := s.enqueueNightlyPlans(ctx, src, digest, artifact.FileSHA256, deferred); err != nil {
			return nil, publishFault(err)
		}
		s.logger.Info().
			Str("artifact", src).
			Int("targets", len(deferred)).
			Msg("nightly desired state upserted")
	}

	if len(immediate) == 0 {
		return []string{}, nil
	}

	_, steps, reused, err := s.supersedeTiUPUnit(ctx, src, "delivery-by-rules", digest, "", createdAt, immediate)
	if err != nil {
		return nil, tiupPublishError(err)
	}

	ids := make([]string, 0, len(steps))
	for _, step := range steps {
		ids = append(ids, step.ID)
	}
	if reused {
		s.logger.Info().
			Str("artifact", src).
			Int("steps", len(steps)).
			Msg("tiup publication unit reused")
		return ids, nil
	}
	s.logger.Info().
		Str("artifact", src).
		Int("steps", len(steps)).
		Msg("tiup publication unit queued")
	return ids, nil
}

// RequestToPublish publishes an artifact to one explicit mirror.
func (s *publishsrvc) RequestToPublish(ctx context.Context, p *publish.RequestToPublishPayload) ([]string, error) {
	if p == nil || strings.TrimSpace(p.ArtifactURL) == "" {
		return nil, badRequest("artifact_url is required")
	}
	src := strings.TrimSpace(p.ArtifactURL)
	if err := validateTiUPOCIPublishSource(s.publishConfig().OCISourceAllowedHosts, src); err != nil {
		return nil, badRequest(err.Error())
	}

	mirror := p.TiupMirror
	if mirror == "" {
		mirror = delivery.TiUPMirrorStaging
	}
	target, err := tiupTargetForMirror(mirror)
	if err != nil {
		return nil, badRequest(err.Error())
	}

	artifact, err := s.fetchConfig(ctx, src)
	if err != nil {
		return nil, publishFault(fmt.Errorf("read artifact config: %w", err))
	}
	artifactConfig, digest, createdAt := artifact.Config, artifact.Digest, artifact.CreatedAt

	packages, err := delivery.TiUPPackages(artifactConfig, tagOf(src))
	if err != nil {
		if errors.Is(err, delivery.ErrNoTiUPArtifact) {
			return []string{}, nil
		}
		return nil, badRequest(err.Error())
	}

	version := ""
	if p.Version != nil {
		version = strings.TrimSpace(*p.Version)
	}
	if version == "" {
		version = packages[0].Version
	}
	for i := range packages {
		packages[i].Version = version
	}

	plans := []delivery.TiUPPlan{{
		Target:   target,
		Mirror:   mirror,
		Version:  version,
		Nightly:  delivery.IsNightlyTiUP(version),
		Packages: packages,
	}}

	_, steps, _, err := s.supersedeTiUPUnit(ctx, src, "request-to-publish", digest, "oci", createdAt, plans)
	if err != nil {
		return nil, tiupPublishError(err)
	}

	ids := make([]string, 0, len(steps))
	for _, step := range steps {
		ids = append(ids, step.ID)
	}
	user, _ := identity.FromContext(ctx)
	s.logger.Info().Str("principal", user.Email).Str("artifact", src).Str("digest", digest).
		Str("mirror", mirror).Str("version", version).Strs("step_ids", ids).Msg("explicit tiup publication accepted")
	return ids, nil
}

// RequestToPublishSingle publishes one package from a tarball URL.
func (s *publishsrvc) RequestToPublishSingle(ctx context.Context, p *publish.TiUPPublishRequest) (string, error) {
	if p == nil || p.From == nil || p.Publish == nil {
		return "", badRequest("from and publish are required")
	}
	if p.Publish.Name == "" || p.Publish.Version == "" || p.Publish.EntryPoint == "" {
		return "", badRequest("publish.name, publish.version and publish.entry_point are required")
	}

	mirror := p.TiupMirror
	if mirror == "" {
		mirror = delivery.TiUPMirrorStaging
	}
	if _, err := tiupTargetForMirror(mirror); err != nil {
		return "", badRequest(err.Error())
	}

	pkg := delivery.TiUPPackage{
		Name:       p.Publish.Name,
		Version:    p.Publish.Version,
		OS:         p.Publish.Os,
		Arch:       p.Publish.Arch,
		EntryPoint: p.Publish.EntryPoint,
	}
	if p.Publish.Description != nil {
		pkg.Description = *p.Publish.Description
	}
	pkg.File = fmt.Sprintf("%s-%s-%s-%s.tar.gz", pkg.Name, pkg.Version, pkg.OS, pkg.Arch)

	payload := TiUPStepPayload{
		Mirror:   mirror,
		Packages: []delivery.TiUPPackage{pkg},
	}
	switch p.From.Type {
	case "http":
		if p.From.HTTP == nil || p.From.HTTP.URL == nil || *p.From.HTTP.URL == "" {
			return "", badRequest("from.http.url is required for a http source")
		}
		// The worker downloads this URL and feeds the bytes to
		// `tiup mirror publish`, so a caller-chosen host is both an SSRF
		// primitive and a supply-chain write. Reject it here, where the request
		// enters the system, and again when the step executes.
		if err := validateTiUPHTTPPublishSource(s.publishConfig().HTTPSourceAllowedHosts, *p.From.HTTP.URL); err != nil {
			return "", badRequest(err.Error())
		}
		payload.SourceType = "http"
		payload.SourceURL = *p.From.HTTP.URL
	case "oci":
		if p.From.Oci == nil || p.From.Oci.Repo == nil || p.From.Oci.Tag == nil || p.From.Oci.File == nil {
			return "", badRequest("from.oci.repo, tag and file are required for an oci source")
		}
		// Same policy as the sibling route (RequestToPublish): the worker pulls
		// this reference with its own credentials and hands the bytes to
		// `tiup mirror publish` with the signing key mounted, so the caller may
		// not pick an arbitrary registry. Marking the step `oci` also makes the
		// worker re-check the policy when it executes.
		payload.ArtifactURL = *p.From.Oci.Repo + ":" + *p.From.Oci.Tag
		if err := validateTiUPOCIPublishSource(s.publishConfig().OCISourceAllowedHosts, payload.ArtifactURL); err != nil {
			return "", badRequest(err.Error())
		}
		payload.SourceType = "oci"
		payload.Digest = *p.From.Oci.Tag
		pkg.File = *p.From.Oci.File
		payload.Packages = []delivery.TiUPPackage{pkg}
	default:
		return "", badRequest(fmt.Sprintf("unsupported from.type %q", p.From.Type))
	}

	payloads, err := s.mirrorURLs()
	if err != nil {
		return "", publishFault(err)
	}
	payload.MirrorURL = payloads[mirror]

	unit, step, err := s.createSingleStepUnit(ctx, payload.ArtifactURL, payload.SourceURL, "request-to-publish-single", payload)
	if err != nil {
		return "", publishFault(err)
	}
	user, _ := identity.FromContext(ctx)
	s.logger.Info().Str("principal", user.Email).Str("artifact", payload.ArtifactURL).Str("version", pkg.Version).
		Str("unit_id", unit.ID).
		Str("step_id", step.ID).
		Str("mirror", mirror).
		Msg("tiup publication unit queued")
	return step.ID, nil
}

// QueryPublishingStatus maps a unit or step id onto the legacy five states.
func (s *publishsrvc) QueryPublishingStatus(ctx context.Context, p *publish.QueryPublishingStatusPayload) (publish.TiUPRequestState, error) {
	if p == nil || p.RequestID == "" {
		return "", publishFault(errors.New("request ID not found"))
	}

	unit, err := s.db.PublishUnit.Get(ctx, p.RequestID)
	if err == nil {
		return mapUnitPublishState(unit.State), nil
	}
	if !ent.IsNotFound(err) {
		return "", publishFault(err)
	}

	step, err := s.db.PublishStep.Get(ctx, p.RequestID)
	if err == nil {
		return mapStepPublishState(step.State), nil
	}
	if !ent.IsNotFound(err) {
		return "", publishFault(err)
	}

	return "", publishFault(errors.New("request ID not found"))
}

// GetPublishUnit returns a unit with its steps.

// ResumePublishUnit re-queues the failed steps of a unit.

// createTiUPUnit persists a unit and its per-target steps, seeding the
// configured dependency edges (prod before staging by default).
func (s *publishsrvc) createTiUPUnit(ctx context.Context, unitID, artifactURL, requestedBy, digest, sourceType string, artifactCreatedAt time.Time, plans []delivery.TiUPPlan) (*ent.PublishUnit, []*ent.PublishStep, error) {
	mirrors, err := s.mirrorURLs()
	if err != nil {
		return nil, nil, err
	}

	plans = orderTiUPPlans(plans, s.publishConfig().TiUPStageDependencies())

	now := s.now()
	tx, err := s.db.Tx(ctx)
	if err != nil {
		return nil, nil, err
	}
	rollback := func(err error) error {
		if rbErr := tx.Rollback(); rbErr != nil {
			return errors.Join(err, rbErr)
		}
		return err
	}

	source, priority := publishSourceAndPriority(requestedBy)
	unit, err := tx.PublishUnit.Create().
		SetID(unitID).
		SetKind(PublishKindTiUP).
		SetArtifactURL(artifactURL).
		SetDigest(digest).
		SetState(PublishStateQueued).
		SetRequestedBy(requestedBy).
		SetSource(source).
		SetPriority(priority).
		SetCreatedAt(now).
		Save(ctx)
	if err != nil {
		return nil, nil, rollback(err)
	}

	stepIDByTarget := make(map[string]string, len(plans))
	steps := make([]*ent.PublishStep, 0, len(plans))
	for i, plan := range plans {
		payload := TiUPStepPayload{
			Mirror:            plan.Mirror,
			MirrorURL:         mirrors[plan.Mirror],
			ArtifactURL:       artifactURL,
			SourceType:        sourceType,
			Digest:            digest,
			ArtifactCreatedAt: artifactCreatedAt,
			Nightly:           plan.Nightly,
			Packages:          plan.Packages,
		}
		raw, err := payloadMap(payload)
		if err != nil {
			return nil, nil, rollback(err)
		}

		create := tx.PublishStep.Create().
			SetID(s.id()).
			SetUnitID(unit.ID).
			SetTarget(plan.Target).
			SetPriority(priority).
			SetPayload(raw).
			SetCreatedAt(now)
		if i == 0 {
			create.SetState(PublishStepStatePending)
		} else {
			create.SetState(PublishStepStateBlocked)
			if dep := s.stepDependency(plan.Target, stepIDByTarget); dep != "" {
				create.SetDependsOn(dep)
			} else {
				create.SetState(PublishStepStatePending)
			}
		}
		step, err := create.Save(ctx)
		if err != nil {
			return nil, nil, rollback(err)
		}
		stepIDByTarget[plan.Target] = step.ID
		steps = append(steps, step)
	}

	if err := tx.Commit(); err != nil {
		return nil, nil, err
	}
	return unit, steps, nil
}

// createSingleStepUnit persists a one-step unit for the single-package path.
func (s *publishsrvc) createSingleStepUnit(ctx context.Context, artifactURL, sourceURL, requestedBy string, payload TiUPStepPayload) (*ent.PublishUnit, *ent.PublishStep, error) {
	return s.createSingleStepUnitWithID(ctx, s.id(), artifactURL, sourceURL, requestedBy, payload)
}

// createSingleStepUnitWithID is createSingleStepUnit with a caller-chosen unit
// id. The nightly reconciler reserves the id on publish_desired before the unit
// exists, so the completion callback can find the row by that id.
func (s *publishsrvc) createSingleStepUnitWithID(ctx context.Context, unitID, artifactURL, sourceURL, requestedBy string, payload TiUPStepPayload) (*ent.PublishUnit, *ent.PublishStep, error) {
	raw, err := payloadMap(payload)
	if err != nil {
		return nil, nil, err
	}
	now := s.now()

	tx, err := s.db.Tx(ctx)
	if err != nil {
		return nil, nil, err
	}
	source, priority := publishSourceAndPriority(requestedBy)
	unit, err := tx.PublishUnit.Create().
		SetID(unitID).
		SetKind(PublishKindTiUP).
		SetArtifactURL(artifactURL).
		SetState(PublishStateQueued).
		SetRequestedBy(requestedBy).
		SetSource(source).
		SetPriority(priority).
		SetCreatedAt(now).
		Save(ctx)
	if err != nil {
		_ = tx.Rollback()
		return nil, nil, err
	}
	step, err := tx.PublishStep.Create().
		SetID(s.id()).
		SetUnitID(unit.ID).
		SetTarget(tiupTargetForMirrorName(payload.Mirror)).
		SetState(PublishStepStatePending).
		SetPriority(priority).
		SetPayload(raw).
		SetCreatedAt(now).
		Save(ctx)
	if err != nil {
		_ = tx.Rollback()
		return nil, nil, err
	}
	if err := tx.Commit(); err != nil {
		return nil, nil, err
	}
	return unit, step, nil
}

// stepDependency resolves the depends_on target for a plan from the configured
// dependency map.
func (s *publishsrvc) stepDependency(target string, stepIDByTarget map[string]string) string {
	for dependency, dependent := range s.publishConfig().TiUPStageDependencies() {
		if dependent != target {
			continue
		}
		if id, ok := stepIDByTarget[dependency]; ok {
			return id
		}
	}
	return ""
}

// mirrorURLs resolves the configured mirror base URLs, using the defaults the
// legacy deployments used when the configuration omits them.
func (s *publishsrvc) mirrorURLs() (map[string]string, error) {
	out := map[string]string{
		delivery.TiUPMirrorStaging: "http://tiup.pingcap.net:8988",
		delivery.TiUPMirrorProd:    "http://tiup.pingcap.net:8987",
	}
	for mirror, url := range s.publishConfig().TiUPMirrors {
		if url != "" {
			out[mirror] = strings.TrimSuffix(url, "/")
		}
	}
	return out, nil
}

// orderTiUPPlans sorts the plans so a dependency is always created before the
// step that depends on it.
func orderTiUPPlans(plans []delivery.TiUPPlan, dependencies map[string]string) []delivery.TiUPPlan {
	ordered := make([]delivery.TiUPPlan, 0, len(plans))
	placed := make(map[string]struct{}, len(plans))
	byTarget := make(map[string]delivery.TiUPPlan, len(plans))
	for _, plan := range plans {
		byTarget[plan.Target] = plan
	}

	var place func(plan delivery.TiUPPlan)
	place = func(plan delivery.TiUPPlan) {
		if _, ok := placed[plan.Target]; ok {
			return
		}
		for dependency, dependent := range dependencies {
			if dependent == plan.Target {
				if dep, ok := byTarget[dependency]; ok {
					place(dep)
				}
			}
		}
		placed[plan.Target] = struct{}{}
		ordered = append(ordered, plan)
	}

	targets := make([]string, 0, len(byTarget))
	for target := range byTarget {
		targets = append(targets, target)
	}
	sort.Strings(targets)
	for _, target := range targets {
		place(byTarget[target])
	}
	return ordered
}

// fetchTiUPArtifactConfig reads the OCI artifact config and the manifest digest.
func fetchTiUPArtifactConfig(ctx context.Context, artifactURL string) (tiupArtifact, error) {
	ref, err := delivery.ParseImageRef(artifactURL)
	if err != nil {
		return tiupArtifact{}, err
	}
	repo, err := remote.NewRepository(ref.Repository)
	if err != nil {
		return tiupArtifact{}, err
	}
	repo.Client = registryAuthClient(ref.Repository)

	desc, manifestBytes, err := oras.FetchBytes(ctx, repo, ref.Tag, oras.DefaultFetchBytesOptions)
	if err != nil {
		return tiupArtifact{}, fmt.Errorf("fetch manifest %s: %w", artifactURL, err)
	}
	var manifest ocispec.Manifest
	if err := json.Unmarshal(manifestBytes, &manifest); err != nil {
		return tiupArtifact{}, fmt.Errorf("decode manifest: %w", err)
	}

	configBytes, err := content.FetchAll(ctx, repo, manifest.Config)
	if err != nil {
		return tiupArtifact{}, fmt.Errorf("fetch config: %w", err)
	}
	var artifactConfig map[string]any
	if err := json.Unmarshal(configBytes, &artifactConfig); err != nil {
		return tiupArtifact{}, fmt.Errorf("decode config: %w", err)
	}

	// The build time is a manifest annotation, not part of the config blob.
	// It orders queued units of the same channel; a missing or malformed value
	// falls back to the unit creation time at the caller.
	created, _ := time.Parse(time.RFC3339, manifest.Annotations[ocispec.AnnotationCreated])
	return tiupArtifact{
		Config:     artifactConfig,
		Digest:     desc.Digest.String(),
		CreatedAt:  created,
		FileSHA256: layerSHA256(manifest),
	}, nil
}

// tiupArtifact is what the planner needs from one OCI artifact.
type tiupArtifact struct {
	// Config is the artifact config document, the input of the delivery rules.
	Config map[string]any
	// Digest pins the manifest, so a moved tag cannot change what is published.
	Digest string
	// CreatedAt is the build time from the org.opencontainers.image.created
	// annotation; zero for sources that carry none.
	CreatedAt time.Time
	// FileSHA256 maps an OCI layer title (file name inside the artifact) to the
	// sha256 of that file. The mirror records exactly this value for the
	// published tarball, which is why it identifies a nightly build while the
	// version string does not.
	FileSHA256 map[string]string
}

// layerSHA256 indexes the artifact's files by their OCI layer title. A layer
// without a title cannot be matched to a package file and is skipped.
func layerSHA256(manifest ocispec.Manifest) map[string]string {
	if len(manifest.Layers) == 0 {
		return nil
	}
	out := make(map[string]string, len(manifest.Layers))
	for _, layer := range manifest.Layers {
		title := layer.Annotations[ocispec.AnnotationTitle]
		if title == "" {
			continue
		}
		out[title] = layer.Digest.Encoded()
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

// toTiUPUnit converts stored rows into the API type.

// mapUnitPublishState maps a unit state onto the legacy five states. A PARTIAL
// unit is reported as failed: callers must not read it as success.
func mapUnitPublishState(state string) publish.TiUPRequestState {
	switch state {
	case PublishStateQueued:
		return publish.TiUPRequestState("queued")
	case PublishStateRunning:
		return publish.TiUPRequestState("processing")
	case PublishStateSucceeded:
		return publish.TiUPRequestState("success")
	case PublishStateCanceled:
		return publish.TiUPRequestState("canceled")
	default: // partial, failed
		return publish.TiUPRequestState("failed")
	}
}

func mapStepPublishState(state string) publish.TiUPRequestState {
	switch state {
	case PublishStepStateBlocked, PublishStepStatePending:
		return publish.TiUPRequestState("queued")
	case PublishStepStateClaimed:
		return publish.TiUPRequestState("processing")
	case PublishStepStateSucceeded:
		return publish.TiUPRequestState("success")
	case PublishStepStateSkipped:
		return publish.TiUPRequestState("canceled")
	default:
		return publish.TiUPRequestState("failed")
	}
}

func tiupTargetForMirror(mirror string) (string, error) {
	switch mirror {
	case delivery.TiUPMirrorStaging:
		return delivery.TiUPTargetStaging, nil
	case delivery.TiUPMirrorProd:
		return delivery.TiUPTargetProd, nil
	default:
		return "", fmt.Errorf("unknown tiup mirror %q", mirror)
	}
}

func tiupTargetForMirrorName(mirror string) string {
	target, err := tiupTargetForMirror(mirror)
	if err != nil {
		return mirror
	}
	return target
}

func tagOf(artifactURL string) string {
	ref, err := delivery.ParseImageRef(artifactURL)
	if err != nil {
		return ""
	}
	return ref.Tag
}

func publishFault(err error) error {
	return &publish.TiUPFaultError{Name: "fault", Message: err.Error(), Fault: true}
}

// PublishKindTiUP publishes TiUP packages to the staging and prod mirrors.
const PublishKindTiUP = "tiup"

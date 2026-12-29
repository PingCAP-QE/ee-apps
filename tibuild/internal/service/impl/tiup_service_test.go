package impl

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/stretchr/testify/require"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entpublishstep "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/publishstep"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/publish"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/delivery"
)

func newTiUPServiceForTest(t *testing.T, cfg config.Publish) *publishsrvc {
	t.Helper()
	svc, _ := newFlowTestService(t)
	// The OCI publish source fails closed; cases here are about the planner, so
	// the fixture allows the registries its golden artifacts live in.
	if len(cfg.OCISourceAllowedHosts) == 0 {
		cfg.OCISourceAllowedHosts = []string{"us-docker.pkg.dev/pingcap-testing-account/hub", "docker.io"}
	}
	svc.publishCfg = cfg
	cases := loadGoldenCases(t)
	svc.fetchConfig = func(ctx context.Context, artifactURL string) (tiupArtifact, error) {
		c, ok := cases[artifactURL]
		if !ok {
			return tiupArtifact{}, errors.New("unexpected artifact " + artifactURL)
		}
		return tiupArtifact{
			Config:    c.ArtifactConfig,
			Digest:    "sha256:1111111111111111111111111111111111111111111111111111111111111111",
			CreatedAt: time.Time{},
		}, nil
	}
	return svc
}

const nightlyArtifact = "us-docker.pkg.dev/pingcap-testing-account/hub/pingcap/tidb/package:master_linux_amd64"

// The nightly artifact is published to both mirrors, prod first: the staging
// step starts blocked and depends on the prod step.
func TestDeliveryByRulesQueuesProdThenStaging(t *testing.T) {
	svc := newTiUPServiceForTest(t, config.Publish{})
	svc.planner = &publishPlanner{rules: goldenRulesLoader(t)}

	ids, err := svc.DeliveryByRules(context.Background(), &publish.DeliveryByRulesPayload{ArtifactURL: nightlyArtifact})
	require.NoError(t, err)
	require.Len(t, ids, 2)

	steps, err := svc.db.PublishStep.Query().
		Where(entpublishstep.IDIn(ids...)).
		Order(ent.Asc(entpublishstep.FieldCreatedAt)).
		All(context.Background())
	require.NoError(t, err)
	require.Len(t, steps, 2)

	byTarget := map[string]*ent.PublishStep{}
	for _, step := range steps {
		byTarget[step.Target] = step
	}
	prod, staging := byTarget[delivery.TiUPTargetProd], byTarget[delivery.TiUPTargetStaging]
	require.NotNil(t, prod)
	require.NotNil(t, staging)
	require.Equal(t, PublishStepStatePending, prod.State)
	require.Empty(t, prod.DependsOn)
	require.Equal(t, PublishStepStateBlocked, staging.State)
	require.Equal(t, prod.ID, staging.DependsOn)

	payload, err := decodeTiUPStepPayload(staging.Payload)
	require.NoError(t, err)
	require.Equal(t, "http://tiup.pingcap.net:8988", payload.MirrorURL)
	require.Len(t, payload.Packages, 4, "the nightly tidb artifact carries four packages")
	require.True(t, payload.Packages[0].Version == "v9.0.0-beta.2.pre-nightly")
}

// Mirrors can be configured to run in parallel by emptying the dependency map.
func TestDeliveryByRulesCanRunMirrorsInParallel(t *testing.T) {
	svc := newTiUPServiceForTest(t, config.Publish{TiUPDependencies: map[string]string{}})
	svc.planner = &publishPlanner{rules: goldenRulesLoader(t)}

	_, err := svc.DeliveryByRules(context.Background(), &publish.DeliveryByRulesPayload{ArtifactURL: nightlyArtifact})
	require.NoError(t, err)

	steps, err := svc.db.PublishStep.Query().All(context.Background())
	require.NoError(t, err)
	require.Len(t, steps, 2)
	for _, step := range steps {
		require.Equal(t, PublishStepStatePending, step.State)
		require.Empty(t, step.DependsOn)
	}
}

// An artifact that no rule matches is a successful no-op, without a registry
// call.
func TestDeliveryByRulesNoMatchIsEmpty(t *testing.T) {
	svc := newTiUPServiceForTest(t, config.Publish{})
	svc.planner = &publishPlanner{rules: goldenRulesLoader(t)}

	ids, err := svc.DeliveryByRules(context.Background(), &publish.DeliveryByRulesPayload{
		ArtifactURL: "us-docker.pkg.dev/pingcap-testing-account/hub/pingcap/tidb/package:v8.5.6_windows_amd64",
	})
	require.NoError(t, err)
	require.Empty(t, ids)

	count, err := svc.db.PublishUnit.Query().Count(context.Background())
	require.NoError(t, err)
	require.Zero(t, count)
}

// The explicit-mirror path honours the version override.
func TestRequestToPublishSingleMirrorWithVersionOverride(t *testing.T) {
	svc := newTiUPServiceForTest(t, config.Publish{})
	svc.planner = &publishPlanner{rules: goldenRulesLoader(t)}

	version := "v0.0.1-forced"
	ids, err := svc.RequestToPublish(context.Background(), &publish.RequestToPublishPayload{
		ArtifactURL: "us-docker.pkg.dev/pingcap-testing-account/hub/pingcap/tidb/package:v8.5.6_linux_amd64",
		TiupMirror:  delivery.TiUPMirrorProd,
		Version:     &version,
	})
	require.NoError(t, err)
	require.Len(t, ids, 1)

	step, err := svc.db.PublishStep.Get(context.Background(), ids[0])
	require.NoError(t, err)
	require.Equal(t, delivery.TiUPTargetProd, step.Target)

	payload, err := decodeTiUPStepPayload(step.Payload)
	require.NoError(t, err)
	require.Equal(t, "http://tiup.pingcap.net:8987", payload.MirrorURL)
	require.Equal(t, "oci", payload.SourceType, "the worker re-checks a caller-named OCI source")
	for _, pkg := range payload.Packages {
		require.Equal(t, version, pkg.Version)
	}
}

// The single-package route shares the sibling route's source policy: the worker
// pulls the reference with its own credentials and publishes the bytes under
// the mirror signing key, so the caller must not pick an arbitrary registry.
func TestRequestToPublishSingleRefusesUnlistedOCIRegistry(t *testing.T) {
	svc := newTiUPServiceForTest(t, config.Publish{OCISourceAllowedHosts: []string{"registry.example.com"}})

	repo, tag, file := "evil.example.com/pingcap/tidb", "v8.5.6", "tidb-v8.5.6-linux-amd64.tar.gz"
	_, err := svc.RequestToPublishSingle(context.Background(), &publish.TiUPPublishRequest{
		From: &publish.TiUPFrom{
			Type: "oci",
			Oci:  &publish.TiUPFromOCI{Repo: &repo, Tag: &tag, File: &file},
		},
		Publish: &publish.TiUPPublishInfo{
			Name:       "tidb",
			Version:    "v8.5.6",
			Os:         "linux",
			Arch:       "amd64",
			EntryPoint: "tidb-server",
		},
	})
	// badRequest returns a Goa body type whose Error() is empty; the text the
	// client sees is in Message.
	var badReq *publish.PublishBadRequestError
	require.ErrorAs(t, err, &badReq)
	require.Contains(t, badReq.Message, "is not in publish.oci_source_allowed_hosts")

	// Nothing is queued: a refused source must not leave a step for a worker to
	// pick up after the policy was tightened.
	units, err := svc.db.PublishUnit.Query().Count(context.Background())
	require.NoError(t, err)
	require.Zero(t, units)
	steps, err := svc.db.PublishStep.Query().Count(context.Background())
	require.NoError(t, err)
	require.Zero(t, steps)
}

func TestRequestToPublishSingleAcceptsListedOCIRegistry(t *testing.T) {
	svc := newTiUPServiceForTest(t, config.Publish{OCISourceAllowedHosts: []string{"registry.example.com"}})

	repo, tag, file := "registry.example.com/pingcap/tidb", "v8.5.6", "tidb-v8.5.6-linux-amd64.tar.gz"
	stepID, err := svc.RequestToPublishSingle(context.Background(), &publish.TiUPPublishRequest{
		From: &publish.TiUPFrom{
			Type: "oci",
			Oci:  &publish.TiUPFromOCI{Repo: &repo, Tag: &tag, File: &file},
		},
		Publish: &publish.TiUPPublishInfo{
			Name:       "tidb",
			Version:    "v8.5.6",
			Os:         "linux",
			Arch:       "amd64",
			EntryPoint: "tidb-server",
		},
	})
	require.NoError(t, err)

	step, err := svc.db.PublishStep.Get(context.Background(), stepID)
	require.NoError(t, err)
	payload, err := decodeTiUPStepPayload(step.Payload)
	require.NoError(t, err)
	require.Equal(t, "oci", payload.SourceType)
	require.Equal(t, "registry.example.com/pingcap/tidb:v8.5.6", payload.ArtifactURL)
	require.Len(t, payload.Packages, 1)
	require.Equal(t, file, payload.Packages[0].File)
}

// The legacy status endpoint accepts both unit and step ids, and keeps the
// legacy five-state vocabulary.
func TestQueryPublishingStatusAcceptsUnitAndStepIDs(t *testing.T) {
	svc := newTiUPServiceForTest(t, config.Publish{})
	svc.planner = &publishPlanner{rules: goldenRulesLoader(t)}

	ids, err := svc.DeliveryByRules(context.Background(), &publish.DeliveryByRulesPayload{ArtifactURL: nightlyArtifact})
	require.NoError(t, err)
	require.Len(t, ids, 2)

	state, err := svc.QueryPublishingStatus(context.Background(), &publish.QueryPublishingStatusPayload{RequestID: ids[0]})
	require.NoError(t, err)
	require.Equal(t, publish.TiUPRequestState("queued"), state)

	state, err = svc.QueryPublishingStatus(context.Background(), &publish.QueryPublishingStatusPayload{RequestID: ids[1]})
	require.NoError(t, err)
	require.Equal(t, publish.TiUPRequestState("queued"), state)

	_, err = svc.QueryPublishingStatus(context.Background(), &publish.QueryPublishingStatusPayload{RequestID: "00000000-0000-4000-8000-000000000000"})
	var fault *publish.TiUPFaultError
	require.ErrorAs(t, err, &fault)
	require.Equal(t, "fault", fault.Name)
	require.True(t, fault.Fault)
	require.Contains(t, fault.Message, "request ID not found")
}

package impl

import (
	"context"
	"encoding/json"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	cloudevents "github.com/cloudevents/sdk-go/v2"
	"github.com/google/go-github/v93/github"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/rs/zerolog"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/predicate"
	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
	tibuildidentity "github.com/PingCAP-QE/ee-apps/tibuild/pkg/identity"
)

// devbuild service example implementation.
// The example methods log the requests and return zero values.
type devbuildsrvc struct {
	logger                 *zerolog.Logger
	dbClient               *ent.Client
	products               atomic.Pointer[devbuildProducts]
	builderImageAllowlist  []string
	repoMetrics            *devbuildRepoMetrics
	ghClient               *github.Client
	gsaSourceClient        func(string) (*github.Client, error)
	tektonCloudEventClient cloudevents.Client
	dashboardAPIURL        string
	dashboardViewURL       string
	ociFileDownloadURL     string
	reconcilerSince        time.Duration
	// authorizationMode holds config.Authorization.Mode so a build mutation
	// without a principal is refused only once enforcement is on. Reload
	// replaces it, so flipping the mode takes effect without a restart — the
	// same contract authz.LiveMiddleware gives the HTTP layer.
	authorizationMode atomic.Pointer[string]
	artifactLinks     atomic.Pointer[devbuildArtifactLinks]
	httpClient        *http.Client
	larkNotifier      *LarkNotifier
}

func NewDevbuild(logger *zerolog.Logger, cfg *config.Service, registerer prometheus.Registerer) devbuild.Service {
	dbClient, err := newStoreClient(cfg.Store)
	if err != nil {
		logger.Err(err).Msg("failed to create store client")
		return nil
	}

	client, err := newTektonCloudEventClient(cfg.Tekton.CloudeventEndpoint, cfg.Tekton.CloudeventHmacSecret, logger)
	if err != nil {
		logger.Err(err).Msg("failed to create cloud event client")
		return nil
	}

	reconcilerSince := 24 * time.Hour
	if cfg.Tekton.ReconcilerSince != "" {
		if d, err := time.ParseDuration(cfg.Tekton.ReconcilerSince); err == nil {
			reconcilerSince = d
		} else {
			logger.Warn().Str("reconciler_since", cfg.Tekton.ReconcilerSince).Msg("invalid reconciler_since, using default 24h")
		}
	}

	srvc := devbuildsrvc{
		logger:                 logger,
		dbClient:               dbClient,
		builderImageAllowlist:  cfg.DevBuild.BuilderImageAllowedRepositories,
		ghClient:               NewGitHubClientWithConfig(cfg.Github),
		gsaSourceClient:        newGSASourceClientFactory(cfg.Github),
		tektonCloudEventClient: client,
		dashboardAPIURL:        cfg.Tekton.APIBaseURL(),
		dashboardViewURL:       cfg.Tekton.ViewBaseURL(),
		ociFileDownloadURL:     strings.TrimRight(cfg.Tekton.OciFileDownloadURL, "/"),
		reconcilerSince:        reconcilerSince,
		httpClient:             &http.Client{Timeout: 30 * time.Second},
		repoMetrics:            newDevbuildRepoMetrics(registerer),
	}
	if err := srvc.configureProducts(cfg); err != nil {
		logger.Err(err).Msg("invalid devbuild repository configuration")
		return nil
	}
	srvc.setAuthorizationMode(cfg.Authorization.Mode)
	srvc.configureArtifactLinks(cfg)

	// Register Lark notification hook if enabled
	if cfg.Lark.Enabled && cfg.Lark.AppID != "" && cfg.Lark.AppSecret != "" {
		srvc.larkNotifier = NewLarkNotifier(cfg.Lark.AppID, cfg.Lark.AppSecret, cfg.Lark.Channels, logger)
		srvc.larkNotifier.configureArtifacts(cfg)
		registerNotificationHook(dbClient, srvc.larkNotifier, logger)
		logger.Info().Msg("lark notification hook registered")
	}

	logTektonURLs(logger, cfg)

	return &srvc
}

// logTektonURLs records the effective Tekton Dashboard URLs and warns about
// fallback or disabled configurations.
func logTektonURLs(logger *zerolog.Logger, cfg *config.Service) {
	apiURL := cfg.Tekton.APIBaseURL()
	viewURL := cfg.Tekton.ViewBaseURL()
	logger.Info().Str("api_url", apiURL).Str("view_url", viewURL).Msg("tekton dashboard URLs configured")
	if apiURL == "" {
		logger.Warn().Msg("tekton api url is empty; the reconciler is disabled")
	}
	if cfg.Tekton.APIURL == "" && cfg.Tekton.ViewURL != "" {
		logger.Warn().Msg("tekton.api_url is empty; falling back to view_url for server-side API calls")
	}
	if cfg.Tekton.ViewURL == "" && cfg.Tekton.APIURL != "" {
		logger.Warn().Msg("tekton.view_url is empty; falling back to api_url for pipeline view links")
	}
}

// List devbuild with pagination support
func (s *devbuildsrvc) List(ctx context.Context, p *devbuild.ListPayload) ([]*devbuild.DevBuild, error) {
	s.logger.Info().Msgf("devbuild.list")
	scenario, err := normalizeBuildScenario(p.Scenario, nil)
	if p.Scenario != nil && p.Hotfix && *p.Scenario != "hotfix" {
		return nil, devbuildFieldError("scenario", "scenario conflicts with deprecated hotfix filter.")
	}
	if p.Scenario == nil && p.Hotfix {
		scenario = "hotfix"
	}
	if err != nil {
		return nil, err
	}
	if err := requireScenarioAccess(ctx, scenario); err != nil {
		return nil, err
	}
	query := s.dbClient.DevBuild.Query().
		Where(scenarioPredicate(scenario)).
		Offset(p.PageSize * (p.Page - 1)).
		Limit(p.PageSize)
	if p.CreatedBy != nil {
		query.Where(entdevbuild.CreatedBy(*p.CreatedBy))
	}
	if p.Scope == "mine" {
		user, ok := identity.FromContext(ctx)
		if !ok || user.Email == "" {
			return nil, &devbuild.DevBuildUnauthorizedError{Code: http.StatusUnauthorized, Message: "authenticated identity required for mine scope"}
		}
		query.Where(entdevbuild.CreatedByEqualFold(user.Email))
	}
	if p.Status != nil {
		query.Where(entdevbuild.Status(string(*p.Status)))
	}
	if p.Product != nil && *p.Product != "" {
		query.Where(entdevbuild.Product(*p.Product))
	}
	if p.Q != nil && strings.TrimSpace(*p.Q) != "" {
		term := strings.TrimSpace(*p.Q)
		predicates := []predicate.DevBuild{
			entdevbuild.GitRefContainsFold(term),
			entdevbuild.CreatedByContainsFold(term),
		}
		if id, err := strconv.Atoi(term); err == nil {
			predicates = append(predicates, entdevbuild.ID(id))
		}
		query.Where(entdevbuild.Or(predicates...))
	}
	// Map camelCase sort values to Ent column names
	sortColumnMap := map[string]string{
		"createdAt": "created_at",
		"updatedAt": "updated_at",
	}
	if col, ok := sortColumnMap[p.Sort]; ok {
		if p.Direction == "desc" {
			query.Order(ent.Desc(col))
		} else {
			query.Order(ent.Asc(col))
		}
	}

	builds, err := query.All(ctx)
	if err != nil {
		if ent.IsNotFound(err) {
			s.logger.Debug().Msg("no builds found.")
			return nil, nil
		}
		s.logger.Err(err).Msg("internal error happened!")
		return nil, &devbuild.DevBuildInternalServerError{Code: http.StatusInternalServerError, Message: "unable to list builds"}
	}

	var res []*devbuild.DevBuild
	for _, build := range builds {
		item := transformDevBuild(build)
		s.applyPermissions(ctx, item)
		res = append(res, item)
	}

	return res, nil
}

func (s *devbuildsrvc) ListByScenario(ctx context.Context, p *devbuild.ListByScenarioPayload) ([]*devbuild.DevBuild, error) {
	return s.List(ctx, &devbuild.ListPayload{
		Scenario:  &p.Scenario,
		Page:      p.Page,
		PageSize:  p.PageSize,
		Sort:      p.Sort,
		Direction: p.Direction,
		CreatedBy: p.CreatedBy,
		Scope:     p.Scope,
		Status:    p.Status,
		Product:   p.Product,
		Q:         p.Q,
	})
}

// Capabilities lists the configured products and options for the build form.
func (s *devbuildsrvc) Capabilities(_ context.Context) (*devbuild.DevBuildCapabilities, error) {
	cfg := s.currentProducts()
	products := make([]string, 0, len(cfg.policy.Products))
	for product := range cfg.policy.Products {
		products = append(products, product)
	}
	sort.Strings(products)
	result := &devbuild.DevBuildCapabilities{
		PipelineEngines:       []string{tektonEngine},
		DefaultPipelineEngine: tektonEngine,
	}
	for _, product := range products {
		if capability := cfg.capability(product); capability != nil {
			result.Products = append(result.Products, capability)
		}
	}
	return result, nil
}

// supportedPlatforms lists the build platforms advertised to clients. macOS
// (darwin) devbuilds run through the Tekton pipeline backed by a MacBuild
// CustomRun; platforms are advertised uniformly across products.
var supportedPlatforms = config.DevBuildPlatforms()

// Create and trigger devbuild
func (s *devbuildsrvc) Create(ctx context.Context, p *devbuild.CreatePayload) (*devbuild.DevBuild, error) {
	if derefString(p.Request.Scenario) == config.ScenarioRefresh {
		return nil, devbuildFieldError("scenario", "Use the dedicated refresh build endpoint.")
	}
	return s.createBuild(ctx, p)
}

func (s *devbuildsrvc) createBuild(ctx context.Context, p *devbuild.CreatePayload) (*devbuild.DevBuild, error) {
	s.logger.Info().Msgf("devbuild.create")
	products := s.currentProducts()
	user, authenticated := identity.FromContext(ctx)
	if authenticated && user.Browser {
		product := p.Request.Product
		legacyRepos := products.policy.Products[product].Repositories == nil
		if err := validateBrowserCreate(p, products.capability(product), legacyRepos, tibuildidentity.FromGatewayBuildListener(ctx)); err != nil {
			return nil, err
		}
	}
	// A principal that represents a person is authoritative: a caller may not
	// record a colleague as the creator. Automation carries no person, so it
	// keeps the createdBy the caller supplied (the human the CI request was for);
	// that value is display and paging data — the ownership rules read the
	// authenticated principal, never the payload.
	if authenticated && !user.Service && user.Email != "" {
		if p.CreatedBy != nil && !strings.EqualFold(*p.CreatedBy, user.Email) {
			s.logger.Warn().
				Str("claimed_created_by", *p.CreatedBy).
				Str("principal", user.Email).
				Msg("ignoring a createdBy that differs from the authenticated principal")
		}
		p.CreatedBy = &user.Email
	}
	if p.CreatedBy == nil || strings.TrimSpace(*p.CreatedBy) == "" {
		return nil, &devbuild.DevBuildUnauthorizedError{Code: http.StatusUnauthorized, Message: "createdBy or authenticated identity is required"}
	}

	// 1. insert a new record into the database
	record, refInfo, err := s.newBuildEntity(ctx, p, products)
	if err != nil {
		// API errors from ref resolution are already specific (400 vs 500) and
		// must reach the client unchanged.
		switch err.(type) {
		case *devbuild.DevBuildBadRequestError, *devbuild.DevBuildForbiddenError, *devbuild.DevBuildInternalServerError:
			return nil, err
		}
		s.logger.Err(err).Msg("failed to create build")
		return nil, &devbuild.DevBuildInternalServerError{Code: http.StatusInternalServerError, Message: "unable to create build"}
	}
	s.logger.Debug().Any("record", record).Msg("record saved")
	// 1.1 fast return when it is a dry run.
	if p.Dryrun {
		return transformDevBuild(record), nil
	}

	// 2. trigger the actual build process according to the record.
	recordID := record.ID
	record, err = s.triggerBuild(ctx, record, refInfo)
	if err != nil {
		s.logger.Err(err).Int("build_id", recordID).Msg("failed to trigger build")
		return nil, &devbuild.DevBuildInternalServerError{Code: http.StatusInternalServerError, Message: "unable to trigger build"}
	}

	s.logger.Debug().Any("record", record).Msg("record saved")

	// 3. fast feedback without waiting for the build to complete.
	return transformDevBuild(record), nil
}

func (s *devbuildsrvc) CreateByScenario(ctx context.Context, p *devbuild.CreateByScenarioPayload) (*devbuild.DevBuild, error) {
	spec := *p.Request
	if spec.Scenario != nil && *spec.Scenario != p.Scenario {
		return nil, devbuildFieldError("scenario", "scenario conflicts with the request path.")
	}
	spec.Scenario = &p.Scenario
	payload := &devbuild.CreatePayload{CreatedBy: p.CreatedBy, Request: &spec, Dryrun: p.Dryrun}
	if p.Scenario == config.ScenarioRefresh {
		if err := requireScenarioAccess(ctx, p.Scenario); err != nil {
			return nil, err
		}
		if !strings.HasPrefix(spec.GitRef, "branch/") || !validBrowserGitRef(spec.GitRef) {
			return nil, devbuildFieldError("gitRef", "Refresh builds require a branch.")
		}
		if derefString(spec.Version) != "" || derefString(spec.PluginGitRef) != "" {
			return nil, devbuildFieldError("request", "Refresh builds use official branch build settings.")
		}
	}
	return s.createBuild(ctx, payload)
}

// Get devbuild
func (s *devbuildsrvc) Get(ctx context.Context, p *devbuild.GetPayload) (*devbuild.DevBuild, error) {
	return s.getBuild(ctx, p.ID, "")
}

func (s *devbuildsrvc) GetByScenario(ctx context.Context, p *devbuild.GetByScenarioPayload) (*devbuild.DevBuild, error) {
	if err := requireScenarioAccess(ctx, p.Scenario); err != nil {
		return nil, err
	}
	return s.getBuild(ctx, p.ID, p.Scenario)
}

func (s *devbuildsrvc) getBuild(ctx context.Context, id int, scenario string) (*devbuild.DevBuild, error) {
	s.logger.Info().Msgf("devbuild.get")

	build, err := s.dbClient.DevBuild.Get(ctx, id)
	if err != nil {
		if ent.IsNotFound(err) {
			return nil, &devbuild.DevBuildNotFoundError{Code: http.StatusNotFound, Message: "build not found"}
		}
		s.logger.Err(err).Int("build_id", id).Msg("failed to get build")
		return nil, &devbuild.DevBuildInternalServerError{Code: http.StatusInternalServerError, Message: "unable to get build"}
	}

	actual := recordBuildScenario(build)
	if scenario != "" && actual != scenario {
		return nil, &devbuild.DevBuildNotFoundError{Code: http.StatusNotFound, Message: "build not found"}
	}
	if scenario == "" {
		if err := requireScenarioAccess(ctx, actual); err != nil {
			return nil, err
		}
	}
	res := transformDevBuild(build)
	s.applyPermissions(ctx, res)
	if res.Status.BuildReport == nil {
		return res, nil
	}
	s.addArtifactURLs(res)
	s.addArtifactLinks(res.Status.BuildReport)

	// Append the internal image URL to the image list
	mirrors := s.currentProducts().policy.ImageMirrorURLMap
	for i, img := range res.Status.BuildReport.Images {
		if img.InternalURL == nil {
			res.Status.BuildReport.Images[i].InternalURL = getInternalImageURL(img.URL, mirrors)
		}
	}

	return res, nil
}

// Rerun replays a stored build only through its own authorized scenario.
func (s *devbuildsrvc) Rerun(ctx context.Context, p *devbuild.RerunPayload) (*devbuild.DevBuild, error) {
	if !config.ValidScenario(p.Scenario) {
		return nil, devbuildFieldError("scenario", "Unknown build scenario.")
	}
	if p.Scenario == config.ScenarioRefresh {
		if err := requireScenarioAccess(ctx, p.Scenario); err != nil {
			return nil, err
		}
	}
	if user, ok := identity.FromContext(ctx); ok && user.Browser && p.Scenario != config.ScenarioDev && !tibuildidentity.FromGatewayBuildListener(ctx) {
		return nil, &devbuild.DevBuildForbiddenError{Code: http.StatusForbidden, Message: "Use the authorized builds endpoint."}
	}
	id := p.ID
	// First get the existing build
	existingBuild, err := s.dbClient.DevBuild.Get(ctx, id)
	if err != nil {
		if ent.IsNotFound(err) {
			return nil, &devbuild.DevBuildNotFoundError{Code: http.StatusNotFound, Message: "build not found"}
		}
		s.logger.Err(err).Int("build_id", id).Msg("failed to get build for rerun")
		return nil, &devbuild.DevBuildInternalServerError{Code: http.StatusInternalServerError, Message: "unable to rerun build"}
	}
	if recordBuildScenario(existingBuild) != p.Scenario {
		return nil, &devbuild.DevBuildNotFoundError{Code: http.StatusNotFound, Message: "build not found"}
	}
	// Only the creator (or automation) may re-enter the pipeline with this
	// build's stored spec; the rule lives in authorizeBuildMutation so a missing
	// identity can never skip it.
	if err := s.authorizeBuildMutation(ctx, existingBuild, "rerun"); err != nil {
		return nil, err
	}
	scenario := p.Scenario
	if !isTerminalStatus(existingBuild.Status) || (scenario == config.ScenarioRefresh && existingBuild.Status == "FAILURE" && existingBuild.PipelineEndAt.IsZero()) {
		return nil, &devbuild.DevBuildBadRequestError{Code: http.StatusBadRequest, Message: "only terminal builds can be rerun"}
	}

	// Keep the recorded repository for the stored ref and SHA. Legacy rows
	// without a repository resolve through the current edition default.
	storedEdition := existingBuild.Edition
	if storedEdition == "" {
		storedEdition = "community"
	}
	githubRepo, edition, err := s.currentProducts().resolveBuildTarget(&devbuild.DevBuildSpec{
		Product: existingBuild.Product, Edition: storedEdition, GithubRepo: &existingBuild.GithubRepo,
		Scenario: &scenario, GitRef: existingBuild.GitRef, BuilderImg: &existingBuild.BuilderImg,
		Platform: existingBuild.Platform, PluginGitRef: &existingBuild.PluginGitRef,
	})
	if err != nil {
		if isRepoDenied(err) {
			s.recordRepoDenied("rerun", existingBuild.GithubRepo, existingBuild.Product, existingBuild.CreatedBy)
		}
		return nil, err
	}

	// The stored builder image goes back to the build step as well. Re-check it
	// against the current allowlist: legacy rows predate the check, and an
	// override that is no longer allowed must not run again.
	if existingBuild.BuilderImg != "" {
		if err := validateBuilderImage(s.builderImageAllowlist, existingBuild.BuilderImg); err != nil {
			return nil, err
		}
	}

	// Reuse the stored SHA when possible; legacy rows with an empty gitHash are
	// resolved once here so a rerun never triggers an empty revision.
	refInfo := gitRefInfoFromRecord(existingBuild)
	if scenario == config.ScenarioRefresh && (!isHex(refInfo.SHA) || !strings.HasPrefix(existingBuild.GitRef, "branch/") || !validBrowserGitRef(existingBuild.GitRef)) {
		return nil, devbuildFieldError("gitRef", "Refresh reruns require the original branch and commit SHA.")
	}
	if refInfo.SHA == "" || scenario == "gsa" {
		client, clientErr := s.buildSourceClient(scenario, githubRepo)
		if clientErr != nil {
			return nil, clientErr
		}
		ref := existingBuild.GitRef
		if scenario == "gsa" && refInfo.SHA != "" {
			ref = "commit/" + refInfo.SHA
		}
		resolved, resolveErr := getGitRefInfo(ctx, client, githubRepo, ref)
		err = resolveErr
		if err != nil {
			return nil, s.refResolutionError(err, githubRepo, ref)
		}
		if scenario == "gsa" && (!isHex(resolved.SHA) || (refInfo.SHA != "" && resolved.SHA != refInfo.SHA)) {
			return nil, devbuildFieldError("gitRef", "GSA rerun must retain the recorded commit SHA.")
		}
		if refInfo.SHA == "" {
			refInfo = resolved
		}
	}

	// Create a new build with the same parameters
	newBuild, err := s.dbClient.DevBuild.Create().
		SetCreatedBy(existingBuild.CreatedBy).
		SetProduct(existingBuild.Product).
		SetEdition(edition).
		SetVersion(existingBuild.Version).
		SetGithubRepo(githubRepo).
		SetGitRef(existingBuild.GitRef).
		SetGitHash(refInfo.SHA).
		SetPluginGitRef(existingBuild.PluginGitRef).
		SetScenario(entdevbuild.Scenario(scenario)).
		SetIsHotfix(scenario == "hotfix").
		SetIsPushGCR(existingBuild.IsPushGCR).
		SetBuilderImg(existingBuild.BuilderImg).
		SetPlatform(existingBuild.Platform).
		SetStatus("PENDING").
		SetCreatedAt(time.Now()).
		Save(ctx)
	if err != nil {
		s.logger.Err(err).Int("build_id", id).Msg("failed to create rerun build")
		return nil, &devbuild.DevBuildInternalServerError{Code: http.StatusInternalServerError, Message: "unable to rerun build"}
	}

	if _, err := s.triggerTknBuild(ctx, newBuild, refInfo); err != nil {
		s.logger.Err(err).Int("build_id", newBuild.ID).Msg("failed to trigger rerun build")
		return nil, &devbuild.DevBuildInternalServerError{Code: http.StatusInternalServerError, Message: "unable to trigger rerun build"}
	}

	res := transformDevBuild(newBuild)
	s.applyPermissions(ctx, res)
	return res, nil
}

func (s *devbuildsrvc) applyPermissions(ctx context.Context, build *devbuild.DevBuild) {
	canRerun := false
	if user, ok := identity.FromContext(ctx); ok {
		// Mirrors authorizeBuildMutation: automation may act on any build, a
		// person only on their own. The affordance must not disagree with what
		// the API would actually allow.
		owner := user.Service || strings.EqualFold(user.Email, build.Meta.CreatedBy)
		canRerun = owner && isTerminalStatus(string(build.Status.Status))
		// A failed refresh may still have a sibling architecture publishing.
		if build.Spec != nil && derefString(build.Spec.Scenario) == config.ScenarioRefresh && build.Status.Status == "FAILURE" && build.Status.PipelineEndAt == nil {
			canRerun = false
		}
	}
	build.Permissions = &devbuild.DevBuildPermissions{CanRerun: canRerun}
}

// setAuthorizationMode records the current authorization.mode. It is called at
// construction and on every configuration reload, so a mode change (or its
// rollback) applies to the next request instead of the next restart.
func (s *devbuildsrvc) setAuthorizationMode(mode string) {
	s.authorizationMode.Store(&mode)
}

// mutationEnforced reports whether a build mutation without a principal must be
// refused. Only an explicit "observe" or "off" relaxes it: an unset or
// unrecognised mode is read as enforce, so a configuration mistake cannot turn
// the ownership check back into a no-op.
func (s *devbuildsrvc) mutationEnforced() bool {
	mode := s.authorizationMode.Load()
	if mode == nil {
		// Nothing loaded yet: the safe answer, not the convenient one.
		return true
	}
	parsed, _ := authz.ParseMode(*mode)
	return parsed == authz.ModeEnforce
}

// authorizeBuildMutation decides whether the caller may change this build.
//
// The Gateway authenticates the request; this decides whether the caller may
// act on this particular build. Two rules, in order:
//
//   - a principal that represents automation may act on any build, because that
//     is how CI reruns one;
//   - a person may act only on a build recorded under their own address.
//
// Without a principal the answer depends on authorization.mode: "enforce"
// refuses; an explicit "observe" or "off" records the decision and allows the
// request. An unset or unreadable mode is enforce, so the rollout cannot end in
// a state where a typo turns this check off.
// The check never reads a caller-supplied creator, which is what made the old
// `ok && !EqualFold(...)` condition fail open.
func (s *devbuildsrvc) authorizeBuildMutation(ctx context.Context, build *ent.DevBuild, op string) error {
	principal, ok := identity.FromContext(ctx)
	logger := s.logger.With().
		Str("op", op).
		Int("build_id", build.ID).
		Str("created_by", build.CreatedBy).
		Bool("enforced", s.mutationEnforced()).
		Logger()

	if !ok || (principal.Email == "" && principal.ID == "") {
		if s.mutationEnforced() {
			logger.Warn().Msg("build mutation without a principal")
			return &devbuild.DevBuildUnauthorizedError{
				Code:    http.StatusUnauthorized,
				Message: "authenticated identity required to modify a build",
			}
		}
		logger.Info().Msg("build mutation without a principal is allowed while authorization is not enforced")
		return nil
	}

	if principal.Service {
		logger.Info().Str("principal", principal.Email).Msg("automation mutating a build")
		return nil
	}

	if !strings.EqualFold(principal.Email, build.CreatedBy) {
		logger.Warn().Str("principal", principal.Email).Msg("build mutation by a non-owner")
		return &devbuild.DevBuildForbiddenError{
			Code:    http.StatusForbidden,
			Message: "only the build creator can " + op + " this build",
		}
	}
	return nil
}

func productLabel(product string) string {
	if capability, ok := productBuildCapabilities[product]; ok {
		return capability.Label
	}
	labels := map[string]string{
		"tidb": "TiDB", "tikv": "TiKV", "tiflash": "TiFlash", "pd": "PD", "ticdc": "TiCDC",
		"dm": "DM", "br": "BR", "tiproxy": "TiProxy", "tidb-operator": "TiDB Operator",
	}
	if label := labels[product]; label != "" {
		return label
	}
	return product
}

func (s *devbuildsrvc) addArtifactURLs(build *devbuild.DevBuild) {
	if s.ociFileDownloadURL == "" || build.Status.BuildReport == nil {
		return
	}
	for _, artifact := range build.Status.BuildReport.Binaries {
		if artifact.OciFile != nil {
			downloadURL := buildArtifactURL(s.ociFileDownloadURL, artifact.OciFile)
			artifact.URL = &downloadURL
		}
		if artifact.Sha256OCIFile != nil {
			shaURL := buildArtifactURL(s.ociFileDownloadURL, artifact.Sha256OCIFile)
			artifact.Sha256URL = &shaURL
		}
	}
}

func buildArtifactURL(base string, file *devbuild.OciFile) string {
	u, err := url.Parse(base + "/" + strings.TrimLeft(file.Repo, "/"))
	if err != nil {
		return ""
	}
	query := u.Query()
	query.Set("tag", file.Tag)
	query.Set("file", file.File)
	u.RawQuery = query.Encode()
	return u.String()
}

func (s *devbuildsrvc) extractDevBuildID(data any, source string) (int, error) {
	// First try to extract from PipelineRun annotations (Tekton callback)
	if data != nil {
		if dataMap, ok := data.(map[string]any); ok {
			if pipelineRun, ok := dataMap["pipelineRun"].(map[string]any); ok {
				if metadata, ok := pipelineRun["metadata"].(map[string]any); ok {
					if annotations, ok := metadata["annotations"].(map[string]any); ok {
						if ceContext, ok := annotations["tekton.dev/ce-context"].(string); ok {
							var context struct {
								Source  string `json:"source"`
								Subject string `json:"subject"`
							}
							if err := json.Unmarshal([]byte(ceContext), &context); err == nil {
								if strings.Contains(context.Source, "tibuild.pingcap.net/api/devbuild") {
									return strconv.Atoi(context.Subject)
								}
							}
						}
					}
				}
			}
		}
	}

	// Fallback: try to extract from event source
	if strings.Contains(source, "tibuild.pingcap.net/api/devbuilds/") {
		parts := strings.Split(source, "/")
		if len(parts) > 0 {
			return strconv.Atoi(parts[len(parts)-1])
		}
	}

	return 0, nil
}

func getInternalImageURL(img string, mirrors map[string]string) *string {
	for srcPrefix, dstPrefix := range mirrors {
		if strings.HasPrefix(img, srcPrefix) {
			ret := strings.Replace(img, srcPrefix, dstPrefix, 1)
			return &ret
		}
	}

	return nil
}

// derefString safely dereferences a string pointer, returning empty string if nil.
func derefString(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

// registerNotificationHook registers an Ent hook that sends Lark notifications
// on every DevBuild status change. The first notification creates a new card;
// subsequent updates refresh the same card in place.
func registerNotificationHook(dbClient *ent.Client, notifier Notifier, logger *zerolog.Logger) {
	dbClient.Use(func(next ent.Mutator) ent.Mutator {
		return ent.MutateFunc(func(ctx context.Context, m ent.Mutation) (ent.Value, error) {
			v, err := next.Mutate(ctx, m)
			if err != nil {
				return v, err
			}

			// Check if this is a DevBuild update with status change
			mut, ok := m.(*ent.DevBuildMutation)
			if !ok {
				return v, nil
			}

			// Trigger on Create (initial PENDING) and Update (status changes)
			if !m.Op().Is(ent.OpCreate | ent.OpUpdate | ent.OpUpdateOne) {
				return v, nil
			}

			// For updates, skip unless Status or TektonStatus was changed.
			// This catches: overall status change, and individual pipeline run progress.
			if m.Op().Is(ent.OpUpdate | ent.OpUpdateOne) {
				_, hasStatus := mut.Status()
				_, hasTektonStatus := mut.TektonStatus()
				if !hasStatus && !hasTektonStatus {
					return v, nil
				}
			}

			// Get the build ID and send notification asynchronously
			buildID, _ := mut.ID()
			go func() {
				build, err := dbClient.DevBuild.Get(context.Background(), buildID)
				if err != nil {
					logger.Err(err).Int("build_id", buildID).Msg("failed to get build for notification")
					return
				}

				newState, notifyErr := notifier.Notify(context.Background(), build)
				if notifyErr != nil {
					logger.Err(notifyErr).Int("build_id", buildID).Msg("failed to send notification")
					return
				}

				// Persist the updated notification state (message IDs for each channel).
				if newState != nil {
					if _, err := dbClient.DevBuild.UpdateOneID(build.ID).
						SetNotificationState(*newState).
						Save(context.Background()); err != nil {
						logger.Err(err).Int("build_id", buildID).Msg("failed to store notification state")
					}
				}
			}()

			return v, nil
		})
	})
}

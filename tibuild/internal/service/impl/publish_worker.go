package impl

import (
	"context"
	"fmt"
	"math/rand/v2"
	"regexp"
	"sync"
	"time"

	"github.com/rs/zerolog"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entpublishstep "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/publishstep"
	entpublishunit "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/publishunit"
	workerpkg "github.com/PingCAP-QE/ee-apps/tibuild/internal/worker"
)

const (
	publishClaimRetries   = 5
	publishClaimBatchSize = 5
	publishBackoffBase    = 10 * time.Second
	publishBackoffMax     = 5 * time.Minute

	// publishClaimCandidates bounds the per-poll scan used by priority aging.
	// The queue is a few hundred rows; a larger bound keeps old nightly steps
	// visible without turning the claim into a full-table scan.
	publishClaimCandidates = 500
	// publishFairnessStep is how much wait time buys one priority point.
	publishFairnessStep = time.Minute
	// publishFairnessCap keeps an aged nightly step below release priority:
	// 10 + 19 = 29 < 30.
	publishFairnessCap = 19

	// publishStrandedUnitGrace is the youngest age at which a unit whose steps
	// all finished is considered stranded. A step may legitimately spend a hard
	// timeout running, so the unit aggregate is only reconciled well after that.
	publishStrandedUnitGrace = 15 * time.Minute
	// publishStrandedUnitBatch bounds one reconciliation pass. Stranded units
	// accumulate one per killed worker at most, so a small batch is enough.
	publishStrandedUnitBatch = 100
	// terminalBookkeepingTimeout bounds the writes that follow a terminal step
	// state: the aggregate, the lane release and the nightly settle.
	terminalBookkeepingTimeout = 10 * time.Second
)

// detachedContext returns a context for the bookkeeping that has to outlive the
// worker's shutdown. The step's terminal state is already recorded at that
// point, so dropping the aggregate would leave the unit (and any nightly row
// pointing at it) in running forever.
func detachedContext(ctx context.Context) (context.Context, context.CancelFunc) {
	return context.WithTimeout(context.WithoutCancel(ctx), terminalBookkeepingTimeout)
}

// imageCopyResult is the outcome recorded on a succeeded step.
type imageCopyResult struct {
	Digest  string   `json:"digest"`
	Dest    string   `json:"dest"`
	Copied  []string `json:"copied"`
	Skipped []string `json:"skipped"`
}

// Start launches the publish step executor. It returns when ctx is cancelled
// and every in-flight step has finished.
//
// Steps are claimed per target: a worker only takes work for the registries it
// declares (worker.targets), so the destinations of one unit are executed in
// parallel by the regional workers that can reach them. There is no lane: image
// targets have no ordering between each other.
func (s *publishsrvc) Start(ctx context.Context) {
	cfg := s.workerConfig()
	// One claim loop serves every kind: executeStep dispatches on the unit kind.
	// The target shard keeps the kinds apart (image workers claim registry
	// hosts, TiUP workers claim tiup-staging/tiup-prod). A TiUP-only worker
	// must also run the nightly reconciler, which shares the same lifecycle.
	runSteps := containsString(cfg.Kinds, PublishKindImageCopy) ||
		containsString(cfg.Kinds, PublishKindTiUP)
	runNightly := s.nightlyEnabled()

	if !runSteps && !runNightly {
		s.logger.Info().Strs("kinds", cfg.Kinds).Msg("publish worker disabled for the configured kinds")
		return
	}

	var wg sync.WaitGroup

	if runSteps {
		wg.Add(1)
		go func() {
			defer wg.Done()
			s.runPublishReaper(ctx)
		}()

		for i := 0; i < cfg.Concurrency; i++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				runner := &workerpkg.Runner{
					Logger:       s.logger,
					PollInterval: cfg.PollEvery(),
					Consume:      s.consumePublishSteps,
				}
				runner.RunSlot(ctx, i, cfg.Concurrency)
			}()
		}
	}

	// The reconciler always runs once the worker is active: publish.nightly is a
	// hot field, so switching convergence on must not need a restart. It is a
	// no-op while convergence is disabled.
	wg.Add(1)
	go func() {
		defer wg.Done()
		s.runNightlyReconciler(ctx)
	}()

	wg.Wait()
}

// Stop waits for in-flight step executions to finish.
func (s *publishsrvc) Stop() {
	s.inflight.Wait()
}

// consumePublishSteps drains a small batch of claimable steps per poll.
func (s *publishsrvc) consumePublishSteps(ctx context.Context) {
	for i := 0; i < publishClaimBatchSize; i++ {
		if ctx.Err() != nil {
			return
		}
		step, err := s.claimStep(ctx)
		if err != nil {
			s.logger.Err(err).Msg("failed to claim a publish step")
			return
		}
		if step == nil {
			return
		}
		s.executeStep(ctx, step)
	}
}

// claimStep atomically claims the step with the highest effective priority
// this worker serves.
//
// Effective priority ages a waiting step by one point per minute, capped so a
// nightly step never overtakes a release step. The candidate is selected first
// and then updated with a state guard: two workers may select the same row, but
// only one UPDATE observes state=pending and increments attempts; the loser
// moves on to the next candidate.
func (s *publishsrvc) claimStep(ctx context.Context) (*ent.PublishStep, error) {
	cfg := s.workerConfig()

	for i := 0; i < publishClaimRetries; i++ {
		now := s.now()
		query := s.db.PublishStep.Query().
			Where(entpublishstep.State(PublishStepStatePending)).
			Where(entpublishstep.Or(
				entpublishstep.AvailableAtIsNil(),
				entpublishstep.AvailableAtLTE(now),
			)).
			Order(entpublishstep.ByCreatedAt(), entpublishstep.ByID()).
			Limit(publishClaimCandidates)
		if !hasWildcardTarget(cfg.Targets) {
			query = query.Where(entpublishstep.TargetIn(cfg.Targets...))
		}

		candidates, err := retryWorkerRead(ctx, func(ctx context.Context) ([]*ent.PublishStep, error) {
			steps, err := query.Clone().All(ctx)
			if err != nil || len(steps) == 0 {
				return steps, err
			}
			return s.claimableCandidates(ctx, steps)
		})
		if err != nil {
			return nil, err
		}
		if len(candidates) == 0 {
			return nil, nil
		}
		candidate := s.pickClaimCandidate(candidates, now)

		token := s.claimToken()
		update := s.db.PublishStep.Update().
			Where(
				entpublishstep.ID(candidate.ID),
				entpublishstep.State(PublishStepStatePending),
				entpublishstep.Or(
					entpublishstep.AvailableAtIsNil(),
					entpublishstep.AvailableAtLTE(now),
				),
			).
			SetState(PublishStepStateClaimed).
			SetClaimedBy(token).
			SetLeaseUntil(now.Add(cfg.LeaseDuration())).
			AddAttempts(1)
		if candidate.StartedAt == nil {
			update = update.SetStartedAt(now)
		}
		updated, err := update.Save(ctx)
		if err == nil && updated == 0 {
			continue
		}
		readClaim := func(ctx context.Context) (*ent.PublishStep, error) {
			return s.db.PublishStep.Query().
				Where(entpublishstep.ID(candidate.ID), entpublishstep.ClaimedBy(token),
					entpublishstep.State(PublishStepStateClaimed), entpublishstep.LeaseUntilGT(s.now())).
				Only(ctx)
		}
		if err != nil {
			if !isStoreConnectionError(err) {
				return nil, err
			}
			if _, err := confirmStoreWrite(ctx, err, readClaim); err != nil {
				return nil, err
			}
		}
		// The unit leaves the queue as soon as one of its steps runs.
		if err := s.markUnitRunning(ctx, candidate.UnitID); err != nil {
			s.logger.Err(err).Str("unit_id", candidate.UnitID).Msg("failed to mark the publish unit as running")
		}
		return retryWorkerRead(ctx, readClaim)
	}
	return nil, nil
}

// claimableCandidates drops the steps whose unit no longer accepts work. A
// canceled unit is a terminal audit record (see supersedeTiUPUnit): even if one
// of its steps is found pending, running it would republish the older artifact
// the cancellation was meant to keep out, so the claim loop asks the owning
// unit's state as well.
func (s *publishsrvc) claimableCandidates(ctx context.Context, candidates []*ent.PublishStep) ([]*ent.PublishStep, error) {
	ids := make([]string, 0, len(candidates))
	for _, candidate := range candidates {
		ids = append(ids, candidate.UnitID)
	}

	liveIDs, err := s.db.PublishUnit.Query().
		Where(
			entpublishunit.IDIn(ids...),
			entpublishunit.StateNEQ(PublishStateCanceled),
		).
		Select(entpublishunit.FieldID).
		Strings(ctx)
	if err != nil {
		return nil, err
	}
	if len(liveIDs) == len(candidates) {
		return candidates, nil
	}

	live := make(map[string]struct{}, len(liveIDs))
	for _, id := range liveIDs {
		live[id] = struct{}{}
	}
	claimable := make([]*ent.PublishStep, 0, len(candidates))
	for _, candidate := range candidates {
		if _, ok := live[candidate.UnitID]; ok {
			claimable = append(claimable, candidate)
		}
	}
	return claimable, nil
}

// pickClaimCandidate returns the highest effective priority, oldest first.
func (s *publishsrvc) pickClaimCandidate(candidates []*ent.PublishStep, now time.Time) *ent.PublishStep {
	best := candidates[0]
	bestScore := effectivePriority(best, now)
	for _, candidate := range candidates[1:] {
		score := effectivePriority(candidate, now)
		if score > bestScore ||
			(score == bestScore && (candidate.CreatedAt.Before(best.CreatedAt) ||
				(candidate.CreatedAt.Equal(best.CreatedAt) && candidate.ID < best.ID))) {
			best = candidate
			bestScore = score
		}
	}
	return best
}

// effectivePriority ages a step by its queue wait, capped below release.
func effectivePriority(step *ent.PublishStep, now time.Time) int {
	waited := now.Sub(step.CreatedAt)
	if waited < 0 {
		waited = 0
	}
	bonus := int(waited / publishFairnessStep)
	if bonus > publishFairnessCap {
		bonus = publishFairnessCap
	}
	return step.Priority + bonus
}

func (s *publishsrvc) claimToken() string {
	return fmt.Sprintf("%s-%s", s.workerConfig().ID, newUUID())
}

func (s *publishsrvc) markUnitRunning(ctx context.Context, unitID string) error {
	err := s.db.PublishUnit.UpdateOneID(unitID).
		Where(entpublishunit.State(PublishStateQueued)).
		SetState(PublishStateRunning).
		Exec(ctx)
	if ent.IsNotFound(err) {
		// Already running (or finished); nothing to do.
		return nil
	}
	return err
}

// executeStep runs the claimed step and records its outcome. Result writes are
// fenced by claimed_by, so a worker that lost its lease cannot overwrite the
// work of the worker that took over.
func (s *publishsrvc) executeStep(ctx context.Context, step *ent.PublishStep) {
	// The kind decides how the step is executed; a TiUP step owns a lane and
	// may publish several packages at once, so it has its own runner.
	if unit, err := s.db.PublishUnit.Get(ctx, step.UnitID); err == nil && unit.Kind == PublishKindTiUP {
		s.runTiUPStep(ctx, step)
		return
	}

	s.inflight.Add(1)
	defer s.inflight.Done()

	log := s.logger.With().
		Str("step_id", step.ID).
		Str("unit_id", step.UnitID).
		Str("target", step.Target).
		Str("dest", step.Dest).
		Logger()

	runCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	if hardTimeout := s.workerConfig().HardTimeoutDuration(); hardTimeout > 0 {
		timeoutCtx, timeoutCancel := context.WithTimeout(runCtx, hardTimeout)
		defer timeoutCancel()
		runCtx = timeoutCtx
	}

	// Keep the lease alive for the whole copy. A failed renewal cancels the
	// copy early; the result is then discarded instead of overwriting the next
	// owner's work.
	go s.heartbeatStep(runCtx, cancel, step.ID, step.ClaimedBy)

	payload, err := decodeImageCopyPayload(step.Payload)
	if err != nil {
		s.recordStepFailure(ctx, step, fmt.Errorf("invalid step payload: %w", err), &log)
		return
	}

	log.Info().Str("source", payload.Source).Strs("tags", payload.Tags).Msg("copying the image")

	result, err := s.copyImage(runCtx, payload)
	if ctx.Err() != nil {
		log.Info().Msg("worker stopping, discarding the step result")
		return
	}
	if runCtx.Err() != nil && err != nil {
		log.Warn().Msg("step lease lost, discarding the step result")
		return
	}
	if err != nil {
		s.recordStepFailure(ctx, step, err, &log)
		return
	}

	stored, err := payloadMap(result)
	if err != nil {
		log.Err(err).Msg("failed to encode the step result")
		return
	}
	ok, err := s.markStepSucceeded(ctx, step, stored)
	if err != nil {
		log.Err(err).Msg("failed to record the step result")
		return
	}
	if !ok {
		log.Warn().Msg("step lease lost, success not recorded")
		return
	}
	settleCtx, cancel := detachedContext(ctx)
	defer cancel()
	s.refreshUnit(settleCtx, step.UnitID)
	log.Info().
		Int("copied", len(result.Copied)).
		Int("skipped", len(result.Skipped)).
		Msg("image copied")
}

// formalImageTagPattern matches a released version tag, the one class of image
// tag that must not be silently replaced.
var formalImageTagPattern = regexp.MustCompile(`^v\d+\.\d+\.\d+$`)

func isFormalImageTag(tag string) bool {
	return formalImageTagPattern.MatchString(tag)
}

// copyImage writes every tag of the payload on the destination repository.
//
// Tags are processed in order: a step carries at most a couple of them (the
// source tag, a constant tag such as `nightly` and the tag derived by
// tag_regex_replace), so per-tag parallelism would not pay for itself.
func (s *publishsrvc) copyImage(ctx context.Context, payload ImageCopyPayload) (imageCopyResult, error) {
	result := imageCopyResult{
		Digest:  payload.Digest,
		Dest:    payload.Dest,
		Copied:  make([]string, 0, len(payload.Tags)),
		Skipped: make([]string, 0, len(payload.Tags)),
	}

	for _, tag := range payload.Tags {
		if err := ctx.Err(); err != nil {
			return imageCopyResult{}, err
		}
		dst := payload.Dest + ":" + tag

		// Look the destination up once: it decides both cases below.
		//
		//   - it already holds the planned digest -> nothing to send;
		//   - it holds a different digest on a released version tag -> refuse.
		//     Nightly, nextgen, pre/beta/rc and branch tags are overwritten by
		//     design (that is what re-running a non-formal publication means),
		//     but a released `vX.Y.Z` is what users already pull, and the TiUP
		//     path has refused the same overwrite since #862.
		current, lookupErr := s.images.Digest(ctx, dst)
		if lookupErr == nil {
			if current == payload.Digest {
				result.Skipped = append(result.Skipped, dst)
				continue
			}
			if isFormalImageTag(tag) {
				return imageCopyResult{}, fmt.Errorf(
					"refusing to overwrite published release tag %s: it serves %s, the plan is %s",
					dst, current, payload.Digest)
			}
		}

		if err := s.images.Copy(ctx, payload.Source, dst); err != nil {
			return imageCopyResult{}, fmt.Errorf("copy %s to %s: %w", payload.Source, dst, err)
		}

		// Verify that the destination really serves the planned digest: pinning
		// it is only worth something if the targets agree at the end.
		if current, err := s.images.Digest(ctx, dst); err == nil && current != payload.Digest {
			return imageCopyResult{}, fmt.Errorf("copy %s to %s: destination serves %s, want %s", payload.Source, dst, current, payload.Digest)
		}
		result.Copied = append(result.Copied, dst)
	}

	return result, nil
}

// heartbeatStep renews the lease until the execution finishes. A failed
// renewal means the lease was lost: cancel the copy so it stops early.
func (s *publishsrvc) heartbeatStep(ctx context.Context, cancel context.CancelFunc, id, token string) {
	interval := s.workerConfig().HeartbeatDuration()
	ticker := time.NewTicker(interval)
	defer ticker.Stop()

	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			ok, err := s.renewStepLease(ctx, id, token)
			if err != nil {
				s.logger.Warn().Err(err).Str("step_id", id).Msg("failed to renew the step lease")
				continue
			}
			if !ok {
				s.logger.Warn().Str("step_id", id).Msg("step lease lost, aborting")
				cancel()
				return
			}
		}
	}
}

func (s *publishsrvc) renewStepLease(ctx context.Context, id, token string) (bool, error) {
	updated, err := s.db.PublishStep.Update().
		Where(
			entpublishstep.ID(id),
			entpublishstep.ClaimedBy(token),
			entpublishstep.State(PublishStepStateClaimed),
		).
		SetLeaseUntil(s.now().Add(s.workerConfig().LeaseDuration())).
		Save(ctx)
	return updated == 1, err
}

// markStepSucceeded writes the result only while the caller still holds the
// lease.
func (s *publishsrvc) markStepSucceeded(ctx context.Context, step *ent.PublishStep, result map[string]any) (bool, error) {
	if step == nil || step.ClaimedBy == "" {
		return false, nil
	}
	updated, err := s.db.PublishStep.Update().
		Where(
			entpublishstep.ID(step.ID),
			entpublishstep.ClaimedBy(step.ClaimedBy),
			entpublishstep.State(PublishStepStateClaimed),
		).
		SetState(PublishStepStateSucceeded).
		SetResult(result).
		ClearLastError().
		ClearClaimedBy().
		ClearLeaseUntil().
		SetFinishedAt(s.now()).
		Save(ctx)
	if updated == 1 {
		if err := s.promoteDependents(ctx, step.ID); err != nil {
			return false, err
		}
	}
	return updated == 1, err
}

// handleStepFailure either schedules a backoff retry or marks the step failed.
// Both paths are fenced by claimed_by.
func (s *publishsrvc) handleStepFailure(ctx context.Context, step *ent.PublishStep, cause error) (bool, error) {
	if step == nil || step.ClaimedBy == "" {
		return false, nil
	}
	now := s.now()
	update := s.db.PublishStep.Update().
		Where(
			entpublishstep.ID(step.ID),
			entpublishstep.ClaimedBy(step.ClaimedBy),
			entpublishstep.State(PublishStepStateClaimed),
		).
		SetLastError(truncateErrorMessage(cause.Error()))

	if step.Attempts >= s.workerConfig().MaxAttempts {
		update = update.
			SetState(PublishStepStateFailed).
			SetFinishedAt(now).
			ClearClaimedBy().
			ClearLeaseUntil()
	} else {
		update = update.
			SetState(PublishStepStatePending).
			SetAvailableAt(now.Add(s.publishBackoff(step.Attempts))).
			ClearClaimedBy().
			ClearLeaseUntil()
	}

	updated, err := update.Save(ctx)
	if err == nil && updated == 1 && step.Attempts >= s.workerConfig().MaxAttempts {
		if skipErr := s.skipDependents(ctx, step.ID); skipErr != nil {
			return false, skipErr
		}
	}
	return updated == 1, err
}

func (s *publishsrvc) recordStepFailure(ctx context.Context, step *ent.PublishStep, cause error, log *zerolog.Logger) {
	ok, err := s.handleStepFailure(ctx, step, cause)
	if err != nil {
		log.Err(err).Msg("failed to record the step failure")
		return
	}
	if !ok {
		log.Warn().Msg("step lease lost, failure not recorded")
		return
	}
	if step.Attempts >= s.workerConfig().MaxAttempts {
		log.Err(cause).Msg("step failed, giving up")
	} else {
		log.Warn().Err(cause).Int("attempt", step.Attempts).Msg("step failed, re-queued with backoff")
	}
	s.refreshUnit(ctx, step.UnitID)
}

// laneBusyBackoff is deliberately longer than the execution backoff: a unit
// waiting behind a large mirror publish should not hammer the queue every few
// seconds. The fixed base plus jitter also avoids a thundering herd when the
// lane frees.
func (s *publishsrvc) laneBusyBackoff(_ int) time.Duration {
	d := 30 * time.Second
	jitter := d / 5
	return d - jitter + time.Duration(rand.Int64N(int64(2*jitter)+1))
}

// laneWait reports how long the step has been waiting for the lane. The clock
// starts at the first claim: the time before that was spent queued behind other
// work, not behind the lane. A step that has never been claimed falls back to
// its creation time.
func (s *publishsrvc) laneWait(step *ent.PublishStep) time.Duration {
	if step == nil {
		return 0
	}
	since := step.CreatedAt
	if step.StartedAt != nil {
		since = *step.StartedAt
	}
	waited := s.now().Sub(since)
	if waited < 0 {
		return 0
	}
	return waited
}

// publishBackoff grows exponentially and is capped, with +/-20% jitter.
func (s *publishsrvc) publishBackoff(attempts int) time.Duration {
	if attempts < 1 {
		attempts = 1
	}
	d := publishBackoffBase
	for i := 1; i < attempts && d < publishBackoffMax; i++ {
		d *= 2
	}
	if d <= 0 || d > publishBackoffMax {
		d = publishBackoffMax
	}
	jitter := d / 5
	if jitter <= 0 {
		return d
	}
	return d - jitter + time.Duration(rand.Int64N(int64(2*jitter)+1))
}

// refreshUnit recomputes the unit state from its steps.
//
// The steps are the source of truth: a concurrent update may briefly write a
// slightly stale aggregate, and the next step that finishes corrects it.
func (s *publishsrvc) refreshUnit(ctx context.Context, unitID string) {
	steps, err := s.loadSteps(ctx, unitID)
	if err != nil {
		s.logger.Err(err).Str("unit_id", unitID).Msg("failed to aggregate the publish unit")
		return
	}

	state := aggregateStepStates(steps)
	update := s.db.PublishUnit.UpdateOneID(unitID).SetState(state)
	if isTerminalUnitState(state) {
		update = update.SetFinishedAt(s.now())
	} else {
		update = update.ClearFinishedAt()
	}
	if err := update.Exec(ctx); err != nil && !ent.IsNotFound(err) {
		s.logger.Err(err).Str("unit_id", unitID).Str("state", state).Msg("failed to update the publish unit state")
	}
	if isTerminalUnitState(state) {
		if err := s.lane.Release(ctx, unitID); err != nil {
			s.logger.Err(err).Str("unit_id", unitID).Msg("failed to release the publish lane")
		}
		s.settleNightlyUnit(ctx, unitID)
	}
}

// aggregateStepStates folds the step states into a unit state.
func aggregateStepStates(steps []*ent.PublishStep) string {
	var succeeded, failed, active, claimed int
	for _, step := range steps {
		switch step.State {
		case PublishStepStateSucceeded:
			succeeded++
		case PublishStepStateFailed, PublishStepStateSkipped:
			failed++
		case PublishStepStateClaimed:
			claimed++
			active++
		default:
			active++
		}
	}

	switch {
	case active > 0:
		if claimed > 0 {
			return PublishStateRunning
		}
		return PublishStateQueued
	case succeeded == 0:
		return PublishStateFailed
	case failed == 0:
		return PublishStateSucceeded
	default:
		return PublishStatePartial
	}
}

func isTerminalUnitState(state string) bool {
	switch state {
	case PublishStateSucceeded, PublishStatePartial, PublishStateFailed, PublishStateCanceled:
		return true
	default:
		return false
	}
}

// runPublishReaper returns expired claims to pending. A worker that dies
// mid-copy must not strand its step.
func (s *publishsrvc) runPublishReaper(ctx context.Context) {
	timer := time.NewTimer(s.workerConfig().ReapEvery())
	defer timer.Stop()

	for {
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
			n, err := s.reapExpiredSteps(ctx)
			if err != nil {
				s.logger.Err(err).Msg("failed to reap expired publish step leases")
			} else if n > 0 {
				s.logger.Warn().Int("count", n).Msg("reclaimed expired publish step leases")
			}
			repaired, err := s.reapStrandedUnits(ctx)
			if err != nil {
				s.logger.Err(err).Msg("failed to reconcile stranded publish units")
			} else if repaired > 0 {
				s.logger.Warn().Int("count", repaired).Msg("reconciled stranded publish units")
			}
		}
		// A reload may change the reaper interval; the next tick follows it.
		timer.Reset(s.workerConfig().ReapEvery())
	}
}

func (s *publishsrvc) reapExpiredSteps(ctx context.Context) (int, error) {
	now := s.now()
	expired, err := s.db.PublishStep.Query().
		Where(
			entpublishstep.State(PublishStepStateClaimed),
			entpublishstep.LeaseUntilNotNil(),
			entpublishstep.LeaseUntilLT(now),
		).
		All(ctx)
	if err != nil || len(expired) == 0 {
		return 0, err
	}

	var updated int
	units := map[string]struct{}{}
	for _, step := range expired {
		units[step.UnitID] = struct{}{}

		update := s.db.PublishStep.Update().
			Where(
				entpublishstep.ID(step.ID),
				entpublishstep.State(PublishStepStateClaimed),
				entpublishstep.LeaseUntilLT(now),
			)
		if step.Attempts >= s.workerConfig().MaxAttempts {
			update = update.
				SetState(PublishStepStateFailed).
				SetLastError("lease expired after repeated attempts").
				SetFinishedAt(now).
				ClearClaimedBy().
				ClearLeaseUntil()
		} else {
			update = update.
				SetState(PublishStepStatePending).
				SetAvailableAt(now.Add(s.publishBackoff(step.Attempts))).
				ClearClaimedBy().
				ClearLeaseUntil()
		}
		n, err := update.Save(ctx)
		if err != nil {
			return updated, err
		}
		updated += n
		if n == 1 && step.Attempts >= s.workerConfig().MaxAttempts {
			if err := s.skipDependents(ctx, step.ID); err != nil {
				return updated, err
			}
		}
	}
	for unitID := range units {
		s.refreshUnit(ctx, unitID)
	}
	return updated, nil
}

// reapStrandedUnits folds the steps of units that a dead worker left behind.
//
// The step write and the unit aggregate are separate statements. A worker that
// is killed between them (SIGKILL, OOM, node drain, or a shutdown that lands
// after the step write) leaves the unit in running even though every step
// reached a terminal state. A nightly desired row holds that unit id, and
// ClaimDue only takes rows with running_unit_id cleared, so the row is never
// scheduled again and its lag grows without bound.
//
// Only units whose steps are all terminal are touched: anything still in flight
// keeps its state, and refreshUnit is a no-op for it. Reconcile order is oldest
// first, so a batch limit cannot hide a unit forever.
func (s *publishsrvc) reapStrandedUnits(ctx context.Context) (int, error) {
	grace := s.workerConfig().HardTimeoutDuration()
	if grace < publishStrandedUnitGrace {
		grace = publishStrandedUnitGrace
	}
	units, err := s.db.PublishUnit.Query().
		Where(
			entpublishunit.StateIn(PublishStateQueued, PublishStateRunning),
			entpublishunit.CreatedAtLT(s.now().Add(-grace)),
		).
		Order(ent.Asc(entpublishunit.FieldCreatedAt), ent.Asc(entpublishunit.FieldID)).
		Limit(publishStrandedUnitBatch).
		All(ctx)
	if err != nil {
		return 0, err
	}

	repaired := 0
	for _, unit := range units {
		steps, err := s.loadSteps(ctx, unit.ID)
		if err != nil {
			s.logger.Err(err).Str("unit_id", unit.ID).Msg("failed to load the steps of a publish unit")
			continue
		}
		if len(steps) == 0 || !isTerminalUnitState(aggregateStepStates(steps)) {
			continue
		}
		s.logger.Warn().
			Str("unit_id", unit.ID).
			Str("from", unit.State).
			Msg("publish unit outlived its steps, folding the aggregate")
		s.refreshUnit(ctx, unit.ID)
		repaired++
	}
	return repaired, nil
}

func containsString(values []string, want string) bool {
	for _, value := range values {
		if value == want {
			return true
		}
	}
	return false
}

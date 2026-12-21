// Package testcaserun implement handlers for test case run report events.
package testcaserun

import (
	"context"
	"database/sql/driver"
	"errors"
	"time"

	"github.com/PingCAP-QE/ee-apps/cloudevents-server/ent"
	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/config"
	cloudevents "github.com/cloudevents/sdk-go/v2"
	"github.com/cloudevents/sdk-go/v2/types"
	"github.com/go-sql-driver/mysql"
	"github.com/rs/zerolog/log"
)

type Handler struct {
	Storage *ent.ProblemCaseRunClient
}

func NewHandler(cfg config.Store) (*Handler, error) {
	dbClient, err := newStoreClient(cfg)
	if err != nil {
		return nil, err
	}

	return &Handler{Storage: dbClient.ProblemCaseRun}, nil
}

func (h *Handler) SupportEventTypes() []string {
	return []string{EventTypeTestCaseRunReport}
}

// Handle for test case run events
func (h *Handler) Handle(event cloudevents.Event) cloudevents.Result {
	return h.HandleContext(context.Background(), event)
}

// HandleContext bounds all writes and retry waits and honors consumer shutdown.
func (h *Handler) HandleContext(ctx context.Context, event cloudevents.Event) cloudevents.Result {
	ctx, cancel := context.WithTimeout(ctx, 50*time.Second)
	defer cancel()

	caseData := make(map[string]ProblemCasesFromBazel)
	if err := event.DataAs(&caseData); err != nil {
		// SDK decoding errors include the event payload; do not expose them.
		log.Error().Str("ce-id", event.ID()).Str("ce-type", event.Type()).Msg("invalid test case report data")
		return cloudevents.NewReceipt(false, "invalid test case report data")
	}

	buildURL, _ := types.ToString(event.Extensions()["buildurl"])
	repo, _ := types.ToString(event.Extensions()["repo"])
	branch, _ := types.ToString(event.Extensions()["branch"])

	delays := [...]time.Duration{time.Second, 3 * time.Second, 5 * time.Second}
	for attempt := 0; ; attempt++ {
		if ctx.Err() != nil {
			log.Error().Str("ce-id", event.ID()).Str("ce-type", event.Type()).Int("attempts", attempt).Msg("test case report canceled before database write")
			return cloudevents.NewReceipt(false, "test case report canceled before database write")
		}
		writeCtx, writeCancel := context.WithTimeout(ctx, 10*time.Second)
		err := h.addRecords(writeCtx, caseData, repo, branch, buildURL)
		writeExpired := writeCtx.Err() != nil
		writeCancel()
		if err == nil {
			return cloudevents.ResultACK
		}
		if attempt == len(delays) || writeExpired || !knownUnwritten(err) || ctx.Err() != nil {
			// SQL errors may contain connection details or record values.
			log.Error().Str("ce-id", event.ID()).Str("ce-type", event.Type()).Int("attempts", attempt+1).Msg("insert database records failed")
			return cloudevents.NewReceipt(false, "insert database records failed")
		}
		log.Warn().Str("ce-id", event.ID()).Str("ce-type", event.Type()).Int("attempts", attempt+1).Dur("retry-delay", delays[attempt]).Msg("retrying explicitly unwritten test case report")
		timer := time.NewTimer(delays[attempt])
		select {
		case <-ctx.Done():
			timer.Stop()
			log.Error().Str("ce-id", event.ID()).Str("ce-type", event.Type()).Int("attempts", attempt+1).Msg("test case report canceled during database retry wait")
			return cloudevents.NewReceipt(false, "test case report canceled during database retry wait")
		case <-timer.C:
		}
	}
}

// This handler issues one INSERT. Deadlock 1213 rolls it back; ErrBadConn is
// the SQL driver's guarantee that execution did not occur. EOF, timeouts and
// other connection errors do not establish that and must never be retried here.
func knownUnwritten(err error) bool {
	var mysqlErr *mysql.MySQLError
	return errors.Is(err, driver.ErrBadConn) || errors.As(err, &mysqlErr) && mysqlErr.Number == 1213
}

func (h *Handler) addRecords(ctx context.Context, caseData map[string]ProblemCasesFromBazel, repo, branch, buildURL string) error {
	reportTime := time.Now()

	var recordBuilders []*ent.ProblemCaseRunCreate
	for target, caseResults := range caseData {
		for _, tc := range caseResults.NewFlaky {
			recordBuilders = append(recordBuilders,
				h.Storage.Create().
					SetRepo(repo).
					SetBranch(branch).
					SetSuiteName(target).
					SetCaseName(tc.Name).
					SetBuildURL(buildURL).
					SetTimecostMs(0).
					SetReportTime(reportTime).
					SetFlaky(true).
					SetReason(tc.Reason),
			)
		}

		for tc, timecost := range caseResults.LongTime {
			entry := h.Storage.Create().
				SetRepo(repo).
				SetBranch(branch).
				SetSuiteName(target).
				SetCaseName(tc).
				SetBuildURL(buildURL).
				SetTimecostMs(int(timecost * 1000)).
				SetReportTime(reportTime).
				SetReason(reasonNA).
				SetFlaky(false)
			if timecost < 0 {
				entry.SetReason(reasonNotFinished)
			}

			recordBuilders = append(recordBuilders, entry)
		}
	}

	return h.Storage.CreateBulk(recordBuilders...).Exec(ctx)
}

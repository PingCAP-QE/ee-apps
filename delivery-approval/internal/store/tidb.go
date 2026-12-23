package store

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"database/sql/driver"
	"errors"
	"io"
	"time"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	dbent "github.com/PingCAP-QE/ee-apps/delivery-approval/internal/database/ent"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/database/ent/approvalcard"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/database/ent/migrate"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/database/ent/request"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/database/ent/requestfile"
	"github.com/go-sql-driver/mysql"
	"github.com/google/uuid"
)

// TiDB stores approval requests in the shared TiDB cluster using the MySQL
// protocol. All state-changing queries are conditional updates; there is no
// read-modify-write on the approval status.
type TiDB struct {
	db     *sql.DB
	client *dbent.Client
}

func Open(ctx context.Context, dsn string) (*TiDB, error) {
	cfg, err := mysql.ParseDSN(dsn)
	if err != nil || cfg.DBName == "" {
		return nil, errors.New("invalid approval database configuration")
	}
	cfg.ParseTime = true
	cfg.Loc = time.UTC
	cfg.MultiStatements = false
	cfg.InterpolateParams = false
	connector, err := mysql.NewConnector(cfg)
	if err != nil {
		return nil, errors.New("invalid approval database configuration")
	}
	db := sql.OpenDB(connector)
	db.SetMaxOpenConns(16)
	db.SetMaxIdleConns(4)
	// Retire idle connections before the next minute's expiry sweep.
	db.SetConnMaxIdleTime(30 * time.Second)
	db.SetConnMaxLifetime(3 * time.Minute)
	if err := db.PingContext(ctx); err != nil {
		db.Close()
		return nil, errors.New("approval database unavailable")
	}
	driver := entsql.OpenDB(dialect.MySQL, db)
	return &TiDB{db: db, client: dbent.NewClient(dbent.Driver(driver))}, nil
}

func (s *TiDB) Close() error { return s.client.Close() }

// Migrate reconciles the schema. TiDB DDL is not transactional, so only the
// one-shot migration command calls this; runtime startup never does.
func (s *TiDB) Migrate(ctx context.Context) error {
	return s.client.Schema.Create(ctx, migrate.WithDropColumn(false), migrate.WithDropIndex(false))
}

func (s *TiDB) Ready(ctx context.Context) error {
	_, err := s.client.Request.Query().Limit(1).Exist(ctx)
	return err
}

func (s *TiDB) CreateRequest(ctx context.Context, req *Request) error {
	if req.ID == "" {
		req.ID = uuid.NewString()
	}
	if req.CreatedAt.IsZero() {
		req.CreatedAt = time.Now().UTC()
	}
	if req.ExpiresAt.IsZero() {
		req.ExpiresAt = req.CreatedAt.Add(time.Duration(req.TTLSeconds) * time.Second)
	}
	if req.Status == "" {
		req.Status = StatusPending
	}

	tx, err := s.client.Tx(ctx)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()

	if _, err = tx.Request.Create().
		SetID(req.ID).
		SetRequesterEmail(req.RequesterEmail).
		SetRequesterSub(req.RequesterSub).
		SetPurpose(req.Purpose).
		SetNote(req.Note).
		SetStatus(request.Status(req.Status)).
		SetTTLSeconds(req.TTLSeconds).
		SetCreatedAt(req.CreatedAt).
		SetExpiresAt(req.ExpiresAt).
		SetDeliveryStatus(request.DeliveryStatusPending).
		Save(ctx); err != nil {
		return err
	}

	req.Files = append([]File(nil), req.Files...)
	for i := range req.Files {
		f := &req.Files[i]
		if f.ID == "" {
			f.ID = uuid.NewString()
		}
		f.RequestID = req.ID
		if f.CreatedAt.IsZero() {
			f.CreatedAt = req.CreatedAt
		}
		dedupe := sha256.Sum256([]byte(f.Repository + "\x00" + f.Tag + "\x00" + f.Filename))
		if _, err = tx.RequestFile.Create().
			SetID(f.ID).
			SetRequestID(req.ID).
			SetRepository(f.Repository).
			SetTag(f.Tag).
			SetFilename(f.Filename).
			SetDedupeHash(dedupe[:]).
			SetCreatedAt(f.CreatedAt).
			Save(ctx); err != nil {
			return err
		}
	}

	if _, err = tx.RequestEvent.Create().
		SetRequestID(req.ID).
		SetAction("created").
		SetOutcome("ok").
		SetCreatedAt(req.CreatedAt).
		Save(ctx); err != nil {
		return err
	}
	return tx.Commit()
}

func (s *TiDB) GetRequest(ctx context.Context, id string) (*Request, error) {
	row, err := s.client.Request.Query().
		Where(request.IDEQ(id)).
		WithFiles(withOrderedFiles()).
		Only(ctx)
	if dbent.IsNotFound(err) {
		return nil, ErrNotFound
	}
	if err != nil {
		return nil, err
	}
	req := requestFromEnt(row)
	if req.Status == StatusRevoked || req.DeliveryStatus == DeliveryFailed {
		files, err := s.PendingRevocations(ctx, id, 1)
		if err != nil {
			return nil, err
		}
		req.CleanupPending = len(files) > 0
	}
	return req, nil
}

func (s *TiDB) ListRequests(ctx context.Context, list RequestList) ([]*Request, error) {
	query := s.client.Request.Query().WithFiles(withOrderedFiles()).Limit(clampLimit(list.Limit))
	if list.PendingAt.IsZero() {
		query.Where(request.RequesterEmailEQ(list.Email)).Order(dbent.Desc(request.FieldCreatedAt, request.FieldID))
		if after := list.After; after != nil {
			query.Where(request.Or(request.CreatedAtLT(after.CreatedAt),
				request.And(request.CreatedAtEQ(after.CreatedAt), request.IDLT(after.ID))))
		}
	} else {
		query.Where(request.StatusEQ(request.StatusPending), request.ExpiresAtGT(list.PendingAt),
			request.RequesterEmailNEQ(list.Email)).Order(dbent.Asc(request.FieldCreatedAt, request.FieldID))
		if list.Subject != "" {
			query.Where(request.RequesterSubNEQ(list.Subject))
		}
		if after := list.After; after != nil {
			query.Where(request.Or(request.CreatedAtGT(after.CreatedAt),
				request.And(request.CreatedAtEQ(after.CreatedAt), request.IDGT(after.ID))))
		}
	}
	rows, err := query.All(ctx)
	if err != nil {
		return nil, err
	}
	return requestsFromEnt(rows), nil
}

func (s *TiDB) CountPendingByRequester(ctx context.Context, email string) (int, error) {
	return s.client.Request.Query().
		Where(request.RequesterEmailEQ(email), request.StatusEQ(request.StatusPending)).
		Count(ctx)
}

func (s *TiDB) CountRequestsSince(ctx context.Context, email string, since time.Time) (int, error) {
	return s.client.Request.Query().
		Where(request.RequesterEmailEQ(email), request.CreatedAtGTE(since)).
		Count(ctx)
}

// IsDisconnect identifies reads interrupted by a lost database connection.
// The MySQL driver logs unexpected EOF and returns ErrInvalidConn.
func IsDisconnect(err error) bool {
	return errors.Is(err, mysql.ErrInvalidConn) || errors.Is(err, driver.ErrBadConn) ||
		errors.Is(err, io.ErrUnexpectedEOF) || errors.Is(err, io.EOF)
}

func (s *TiDB) ListExpired(ctx context.Context, before time.Time, limit int) ([]*Request, error) {
	rows, err := s.client.Request.Query().
		Where(
			request.StatusIn(request.StatusPending, request.StatusApproved),
			request.ExpiresAtLT(before),
		).
		WithFiles(withOrderedFiles()).
		Order(dbent.Asc(request.FieldExpiresAt)).
		Limit(clampLimit(limit)).
		All(ctx)
	if err != nil {
		return nil, err
	}
	return requestsFromEnt(rows), nil
}

func (s *TiDB) Transition(ctx context.Context, id string, from, to Status, actor, note string, decidedAt time.Time) (bool, error) {
	if !canTransition(from, to) {
		return false, errors.New("invalid approval transition")
	}
	if decidedAt.IsZero() {
		decidedAt = time.Now().UTC()
	}
	tx, err := s.client.Tx(ctx)
	if err != nil {
		return false, err
	}
	defer func() { _ = tx.Rollback() }()

	update := tx.Request.Update().
		Where(
			request.IDEQ(id),
			request.StatusEQ(request.Status(from)),
		).
		SetStatus(request.Status(to))
	switch to {
	case StatusApproved, StatusRejected:
		update.Where(request.ExpiresAtGT(decidedAt))
		update.SetDecidedAt(decidedAt).SetApproverEmail(actor).SetDecisionNote(note)
	case StatusRevoked, StatusExpired:
		update.SetDecidedAt(decidedAt)
	}
	n, err := update.Save(ctx)
	if err != nil {
		return false, err
	}
	if n == 0 {
		return false, nil
	}
	if _, err = tx.RequestEvent.Create().
		SetRequestID(id).
		SetActorEmail(actor).
		SetAction(transitionAction(to)).
		SetOutcome("ok").
		SetCreatedAt(decidedAt).
		Save(ctx); err != nil {
		return false, err
	}
	if err = tx.Commit(); err != nil {
		return false, err
	}
	return true, nil
}

func transitionAction(to Status) string {
	switch to {
	case StatusApproved:
		return "approved"
	case StatusRejected:
		return "rejected"
	case StatusRevoked:
		return "revoked"
	case StatusExpired:
		return "expired"
	default:
		return "unknown"
	}
}

func (s *TiDB) SetDelivery(ctx context.Context, id string, status DeliveryStatus, attempts int, errorClass string) error {
	_, err := s.client.Request.UpdateOneID(id).
		SetDeliveryStatus(request.DeliveryStatus(status)).
		SetDeliveryAttempts(attempts).
		SetLastErrorClass(errorClass).
		Save(ctx)
	return err
}

func (s *TiDB) AppendEvent(ctx context.Context, event *Event) error {
	if event.CreatedAt.IsZero() {
		event.CreatedAt = time.Now().UTC()
	}
	builder := s.client.RequestEvent.Create().
		SetRequestID(event.RequestID).
		SetAction(event.Action).
		SetOutcome(event.Outcome).
		SetCreatedAt(event.CreatedAt)
	if event.FileID != "" {
		builder.SetFileID(event.FileID)
	}
	if event.ActorEmail != "" {
		builder.SetActorEmail(event.ActorEmail)
	}
	if event.ErrorClass != "" {
		builder.SetErrorClass(event.ErrorClass)
	}
	_, err := builder.Save(ctx)
	return err
}

func (s *TiDB) SetFileShare(ctx context.Context, fileID string, pin SharePin) error {
	_, err := s.client.RequestFile.UpdateOneID(fileID).
		SetShareID(pin.ShareID).
		SetDownloadURLCiphertext(pin.DownloadURLCiphertext).
		SetBlobDigest(pin.BlobDigest).
		SetBlobSize(pin.BlobSize).
		Save(ctx)
	return err
}

func (s *TiDB) SaveFileCiphertext(ctx context.Context, fileID string, ciphertext []byte) error {
	_, err := s.client.RequestFile.UpdateOneID(fileID).
		SetDownloadURLCiphertext(ciphertext).
		Save(ctx)
	return err
}

func (s *TiDB) ClearFileCiphertext(ctx context.Context, fileID string) error {
	_, err := s.client.RequestFile.UpdateOneID(fileID).
		ClearDownloadURLCiphertext().
		Save(ctx)
	return err
}

// MarkFileDelivered drops the sealed URL and stamps the delivery time in one
// update, so a file is never left delivered without an audit timestamp.
func (s *TiDB) MarkFileDelivered(ctx context.Context, fileID string, at time.Time) error {
	_, err := s.client.RequestFile.UpdateOneID(fileID).
		ClearDownloadURLCiphertext().
		SetDeliveredAt(at).
		Save(ctx)
	return err
}

func requestFromEnt(row *dbent.Request) *Request {
	out := &Request{
		ID:               row.ID,
		RequesterEmail:   row.RequesterEmail,
		RequesterSub:     row.RequesterSub,
		Purpose:          row.Purpose,
		Note:             row.Note,
		Status:           Status(row.Status),
		TTLSeconds:       row.TTLSeconds,
		CreatedAt:        row.CreatedAt,
		ExpiresAt:        row.ExpiresAt,
		DecidedAt:        row.DecidedAt,
		ApproverEmail:    row.ApproverEmail,
		DecisionNote:     row.DecisionNote,
		DeliveryStatus:   DeliveryStatus(row.DeliveryStatus),
		DeliveryAttempts: row.DeliveryAttempts,
		LastErrorClass:   row.LastErrorClass,
	}
	for _, f := range row.Edges.Files {
		out.Files = append(out.Files, File{
			ID:                    f.ID,
			RequestID:             f.RequestID,
			Repository:            f.Repository,
			Tag:                   f.Tag,
			Filename:              f.Filename,
			ShareID:               f.ShareID,
			DownloadURLCiphertext: f.DownloadURLCiphertext,
			BlobDigest:            f.BlobDigest,
			BlobSize:              f.BlobSize,
			DeliveredAt:           f.DeliveredAt,
			CreatedAt:             f.CreatedAt,
		})
	}
	return out
}

func requestsFromEnt(rows []*dbent.Request) []*Request {
	out := make([]*Request, 0, len(rows))
	for _, row := range rows {
		out = append(out, requestFromEnt(row))
	}
	return out
}

func withOrderedFiles() func(*dbent.RequestFileQuery) {
	return func(q *dbent.RequestFileQuery) {
		q.Order(dbent.Asc(requestfile.FieldFilename))
	}
}

func canTransition(from, to Status) bool {
	switch from {
	case StatusPending:
		return to == StatusApproved || to == StatusRejected || to == StatusRevoked || to == StatusExpired
	case StatusApproved:
		return to == StatusRevoked || to == StatusExpired
	default:
		return false
	}
}

func clampLimit(limit int) int {
	if limit < 1 {
		return 50
	}
	if limit > 200 {
		return 200
	}
	return limit
}

// SaveApprovalCards records the cards that announced a request so they can be
// patched later. Duplicate message ids are ignored: a retried notification must
// not fail the request.
func (s *TiDB) SaveApprovalCards(ctx context.Context, requestID string, cards []ApprovalCard) error {
	builders := make([]*dbent.ApprovalCardCreate, 0, len(cards))
	for _, card := range cards {
		if card.MessageID == "" {
			continue
		}
		builders = append(builders, s.client.ApprovalCard.Create().
			SetID(uuid.NewString()).
			SetRequestID(requestID).
			SetApproverEmail(card.ApproverEmail).
			SetMessageID(card.MessageID))
	}
	if len(builders) == 0 {
		return nil
	}
	if err := s.client.ApprovalCard.CreateBulk(builders...).Exec(ctx); err != nil {
		if dbent.IsConstraintError(err) {
			return nil
		}
		return err
	}
	return nil
}

// ListApprovalCards returns the cards recorded for a request, oldest first.
func (s *TiDB) ListApprovalCards(ctx context.Context, requestID string) ([]ApprovalCard, error) {
	rows, err := s.client.ApprovalCard.Query().
		Where(approvalcard.RequestIDEQ(requestID)).
		Order(dbent.Asc(approvalcard.FieldCreatedAt)).
		All(ctx)
	if err != nil {
		return nil, err
	}
	out := make([]ApprovalCard, 0, len(rows))
	for _, row := range rows {
		out = append(out, ApprovalCard{ApproverEmail: row.ApproverEmail, MessageID: row.MessageID})
	}
	return out, nil
}

// A persisted share on a withdrawn or failed request remains work until an
// idempotent DELETE is acknowledged. A crash at any point leaves this query
// able to recover it. Do not depend on the failed worker writing an event.
func (s *TiDB) PendingRevocations(ctx context.Context, id string, limit int) ([]File, error) {
	query := `SELECT f.request_id, f.id, f.share_id
 FROM requests r JOIN request_files f ON f.request_id=r.id
 WHERE (r.status='revoked' OR r.delivery_status='failed')
 AND r.expires_at > ? AND f.share_id <> ''
 AND NOT EXISTS (SELECT 1 FROM request_events e WHERE e.request_id=f.request_id
 AND e.file_id=f.id AND e.action='revoke_share' AND e.outcome='ok')`
	args := []any{time.Now().UTC()}
	if id != "" {
		query += " AND r.id=?"
		args = append(args, id)
	}
	query += " ORDER BY r.expires_at DESC, f.id LIMIT ?"
	rows, err := s.db.QueryContext(ctx, query, append(args, clampLimit(limit))...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var files []File
	for rows.Next() {
		var f File
		if err := rows.Scan(&f.RequestID, &f.ID, &f.ShareID); err != nil {
			return nil, err
		}
		files = append(files, f)
	}
	return files, rows.Err()
}

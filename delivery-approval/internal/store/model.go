package store

import (
	"context"
	"errors"
	"time"
)

var ErrNotFound = errors.New("approval request not found")

type Status string

const (
	StatusPending  Status = "pending"
	StatusApproved Status = "approved"
	StatusRejected Status = "rejected"
	StatusRevoked  Status = "revoked"
	StatusExpired  Status = "expired"
)

func (s Status) Valid() bool {
	switch s {
	case StatusPending, StatusApproved, StatusRejected, StatusRevoked, StatusExpired:
		return true
	}
	return false
}

type DeliveryStatus string

const (
	DeliveryPending    DeliveryStatus = "pending"
	DeliveryDelivering DeliveryStatus = "delivering"
	DeliveryDelivered  DeliveryStatus = "delivered"
	DeliveryFailed     DeliveryStatus = "failed"
)

type Request struct {
	ID               string
	RequesterEmail   string
	RequesterSub     string
	Purpose          string
	Note             string
	Status           Status
	TTLSeconds       int64
	CreatedAt        time.Time
	ExpiresAt        time.Time
	DecidedAt        *time.Time
	ApproverEmail    string
	DecisionNote     string
	DeliveryStatus   DeliveryStatus
	DeliveryAttempts int
	LastErrorClass   string
	CleanupPending   bool

	Files []File
}

func (r *Request) IsPending() bool { return r != nil && r.Status == StatusPending }

type File struct {
	ID                    string
	RequestID             string
	Repository            string
	Tag                   string
	Filename              string
	ShareID               string
	DownloadURLCiphertext []byte
	// BlobDigest is dl's pinned layer digest ("sha256:<hex>"); "" means the
	// share was issued before the checksum was recorded.
	BlobDigest  string
	BlobSize    int64
	DeliveredAt *time.Time
	CreatedAt   time.Time
}

// SharePin is what a dl grant contributes to a request file: the share id, the
// sealed one-time URL and the pinned blob's digest and size. They are written in
// one update so a file is never left with a share but no checksum.
type SharePin struct {
	ShareID               string
	DownloadURLCiphertext []byte
	BlobDigest            string
	BlobSize              int64
}

type Event struct {
	RequestID  string
	FileID     string
	ActorEmail string
	Action     string
	Outcome    string
	ErrorClass string
	CreatedAt  time.Time
}

// ApprovalCard is one Lark card that announced a request. ApproverEmail is
// empty when the card was sent to the shared approval group. Only the message
// id is kept: patching needs nothing else, and no card body or token is stored.
type ApprovalCard struct {
	ApproverEmail string
	MessageID     string
}

// RequestCursor identifies the last item seen, even if its status changes.
type RequestCursor struct {
	CreatedAt time.Time
	ID        string
}

// RequestList selects either the requester's history or the requests this
// approver can decide at PendingAt. Both lists are ordered by creation and ID.
type RequestList struct {
	Email     string
	Subject   string
	PendingAt time.Time
	Limit     int
	After     *RequestCursor
}

// Store is the durable approval state. Transition is conditional on the
// current status so concurrent approvers cannot both win.
type Store interface {
	Ready(ctx context.Context) error
	CreateRequest(ctx context.Context, req *Request) error
	GetRequest(ctx context.Context, id string) (*Request, error)
	ListRequests(ctx context.Context, list RequestList) ([]*Request, error)
	CountPendingByRequester(ctx context.Context, email string) (int, error)
	CountRequestsSince(ctx context.Context, email string, since time.Time) (int, error)
	ListExpired(ctx context.Context, before time.Time, limit int) ([]*Request, error)
	Transition(ctx context.Context, id string, from, to Status, actor, note string, decidedAt time.Time) (bool, error)
	SetDelivery(ctx context.Context, id string, status DeliveryStatus, attempts int, errorClass string) error
	AppendEvent(ctx context.Context, event *Event) error
	SaveApprovalCards(ctx context.Context, requestID string, cards []ApprovalCard) error
	ListApprovalCards(ctx context.Context, requestID string) ([]ApprovalCard, error)
	SetFileShare(ctx context.Context, fileID string, pin SharePin) error
	SaveFileCiphertext(ctx context.Context, fileID string, ciphertext []byte) error
	ClearFileCiphertext(ctx context.Context, fileID string) error
	MarkFileDelivered(ctx context.Context, fileID string, at time.Time) error
	Close() error
}

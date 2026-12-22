package web

import (
	"context"
	"errors"
	"net/http"
	"time"
	"unicode/utf8"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/approval"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/auth"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
)

type result struct {
	id     string
	status int
}

func (h *handler) submit(ctx context.Context, identity *auth.Identity, note string, ttl int64, targets []store.File, id string) result {
	req := &store.Request{
		ID:             id,
		RequesterEmail: identity.Email,
		RequesterSub:   identity.Subject,
		Purpose:        "customer-delivery",
		Note:           note,
		Status:         store.StatusPending,
		TTLSeconds:     ttl,
		Files:          targets,
	}
	if existing, ok := h.existing(ctx, req); ok {
		return existing
	}
	cfg := h.config.Current()
	pending, err := h.store.CountPendingByRequester(ctx, identity.Email)
	if err != nil {
		return result{status: http.StatusServiceUnavailable}
	}
	if pending >= cfg.MaxPendingPerRequester {
		if existing, ok := h.existing(ctx, req); ok {
			return existing
		}
		h.deny()
		return result{status: http.StatusTooManyRequests}
	}
	recent, err := h.store.CountRequestsSince(ctx, identity.Email, now().Add(-24*time.Hour))
	if err != nil {
		return result{status: http.StatusServiceUnavailable}
	}
	if recent >= cfg.MaxRequestsPerDay {
		if existing, ok := h.existing(ctx, req); ok {
			return existing
		}
		h.deny()
		return result{status: http.StatusTooManyRequests}
	}

	if err := h.store.CreateRequest(ctx, req); err != nil {
		// Another replica may have won this primary key concurrently.
		if existing, ok := h.existing(ctx, req); ok {
			return existing
		}
		return result{status: http.StatusServiceUnavailable}
	}
	if h.metrics != nil {
		h.metrics.Created.Add(1)
	}
	if h.approvalNotifier != nil {
		go func(req *store.Request) {
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
			defer cancel()
			cards, err := h.approvalNotifier.NotifyApproval(ctx, req)
			if err != nil {
				h.logger.Printf("approval notification failed request=%s", req.ID)
			}
			if len(cards) == 0 {
				return
			}
			if err := h.store.SaveApprovalCards(ctx, req.ID, cards); err != nil {
				h.logger.Printf("approval card persist failed request=%s", req.ID)
			}
		}(req)
	}
	return result{id: req.ID, status: http.StatusCreated}
}

func (h *handler) applyDecision(ctx context.Context, identity *auth.Identity, id string, to store.Status, note string) result {
	if !h.config.IsApprover(identity.Email) {
		h.deny()
		return result{status: http.StatusForbidden}
	}
	req, err := h.store.GetRequest(ctx, id)
	if errors.Is(err, store.ErrNotFound) {
		return result{status: http.StatusNotFound}
	}
	if err != nil {
		return result{status: http.StatusServiceUnavailable}
	}
	if owns(req, identity) {
		h.deny()
		return result{status: http.StatusForbidden}
	}
	if req.Status != store.StatusPending || expired(req) {
		h.deny()
		return result{id: req.ID, status: http.StatusConflict}
	}
	if utf8.RuneCountInString(note) > maxNote {
		return result{status: http.StatusBadRequest}
	}
	decidedAt := now()
	ok, err := h.store.Transition(ctx, req.ID, store.StatusPending, to, identity.Email, note, decidedAt)
	if err != nil {
		return result{status: http.StatusServiceUnavailable}
	}
	if !ok {
		h.deny()
		return result{status: http.StatusConflict}
	}
	req.Status = to
	req.DecidedAt = &decidedAt
	req.ApproverEmail = identity.Email
	req.DecisionNote = note
	h.updateCards(req, string(to), identity.Email, note)
	if h.metrics != nil {
		if to == store.StatusApproved {
			h.metrics.Approved.Add(1)
		} else {
			h.metrics.Rejected.Add(1)
		}
	}
	if to == store.StatusRejected && h.decisionNotifier != nil {
		go func(req *store.Request) {
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
			defer cancel()
			if err := h.decisionNotifier.NotifyDecision(ctx, req, "rejected", note); err != nil {
				h.logger.Printf("rejection notification failed request=%s", req.ID)
			}
		}(req)
	}
	if to == store.StatusApproved && h.delivery != nil {
		go func(id string) {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
			defer cancel()
			if err := h.delivery.Deliver(ctx, id); err != nil {
				h.logger.Printf("delivery failed request=%s", id)
			}
		}(req.ID)
	}
	return result{id: req.ID, status: http.StatusOK}
}

func (h *handler) withdraw(ctx context.Context, identity *auth.Identity, id string, expected store.Status) result {
	req, err := h.store.GetRequest(ctx, id)
	if errors.Is(err, store.ErrNotFound) {
		return result{status: http.StatusNotFound}
	}
	if err != nil {
		return result{status: http.StatusServiceUnavailable}
	}
	approver := h.config.IsApprover(identity.Email)
	if req.RequesterEmail != identity.Email && !approver {
		return result{status: http.StatusNotFound}
	}
	if expected != req.Status {
		return result{status: 409}
	}
	if req.Status != store.StatusPending && req.Status != store.StatusApproved {
		h.deny()
		return result{id: req.ID, status: http.StatusConflict}
	}
	wasApproved := req.Status == store.StatusApproved
	decidedAt := now()
	ok, err := h.store.Transition(ctx, req.ID, req.Status, store.StatusRevoked, identity.Email, "", decidedAt)
	if err != nil {
		return result{status: http.StatusServiceUnavailable}
	}
	if !ok {
		h.deny()
		return result{status: http.StatusConflict}
	}
	req.Status = store.StatusRevoked
	req.DecidedAt = &decidedAt
	req.ApproverEmail = identity.Email
	h.updateCards(req, string(store.StatusRevoked), identity.Email, "")
	incomplete := false
	if wasApproved {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 12*time.Second)
		defer cancel()
		latest, readErr := h.store.GetRequest(cleanup, id)
		if readErr != nil {
			incomplete = true
		} else {
			for _, file := range latest.Files {
				if file.ShareID == "" {
					continue
				}
				file.RequestID = id
				if !approval.RevokeFile(cleanup, h.store, h.revoker, file, identity.Email) {
					incomplete = true
					h.logger.Printf("approval share revoke pending request=%s", id)
				}
			}
		}
	}
	if incomplete {
		return result{id: id, status: http.StatusServiceUnavailable}
	}
	if h.decisionNotifier != nil {
		go func(req *store.Request) {
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
			defer cancel()
			if err := h.decisionNotifier.NotifyDecision(ctx, req, "revoked", ""); err != nil {
				h.logger.Printf("revoke notification failed request=%s", req.ID)
			}
		}(req)
	}
	return result{id: req.ID, status: http.StatusOK}
}

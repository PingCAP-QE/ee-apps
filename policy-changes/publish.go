package changes

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"strings"
	"time"

	bolt "go.etcd.io/bbolt"
)

// Publish persists the claim before any external I/O. A crash during the
// write deliberately holds the resource lock for manual reconciliation.
func (q *Queue) Publish(ctx context.Context, w Writer, domain, id string) error {
	var c Change
	err := q.db.Update(func(tx *bolt.Tx) error {
		var e error
		c, e = read(tx, domain, id)
		if e != nil {
			return e
		}
		locks := tx.Bucket([]byte("locks"))
		if locks.Get([]byte(domain)) != nil || c.Status != "approved" || c.Reviewer == nil || !c.Reviewer.valid() || c.Reviewer.same(c.Author) || c.Reviewed == nil || time.Since(*c.Reviewed) > time.Hour || time.Since(*c.Reviewed) < 0 {
			return ErrConflict
		}
		if e = locks.Put([]byte(domain), []byte(id)); e != nil {
			return e
		}
		c.Status = "publishing"
		return record(tx, c, "publisher")
	})
	if err != nil {
		return err
	}
	body, err := c.plan(ctx, w)
	status := "failed"
	var version string
	if err == nil && hash(body) != c.Target {
		err = ErrConflict
	}
	if err == nil {
		version, err = w.Commit(ctx, domain, c.Proposal.BaseVersion, c.ID, body)
		status = "uncertain"
		if err == nil {
			if !versionID.MatchString(version) || version == c.Proposal.BaseVersion {
				err = ErrUnavailable
			} else {
				status = "published"
			}
		}
	}
	if errors.Is(err, ErrConflict) {
		status = "conflict"
	}
	if e := q.db.Update(func(tx *bolt.Tx) error {
		cur, e := read(tx, domain, id)
		if e != nil {
			return e
		}
		locks := tx.Bucket([]byte("locks"))
		if cur.Status != "publishing" || cur.Digest != c.Digest || string(locks.Get([]byte(domain))) != id {
			return ErrConflict
		}
		if status != "uncertain" {
			if e = locks.Delete([]byte(domain)); e != nil {
				return e
			}
		}
		if status == "published" {
			now := time.Now().UTC()
			cur.PublishedAt = &now
			cur.Version = version
		}
		cur.Status = status
		return record(tx, cur, "publisher")
	}); e != nil {
		return e
	}
	return err
}
func eventKey(seq uint64) []byte { return binary.BigEndian.AppendUint64(nil, seq) }
func (q *Queue) Events(domain, id string) ([]Event, error) {
	if !domainOK(domain) || (id != "" && !safeKey.MatchString(id)) {
		return nil, ErrInvalid
	}
	events := []Event{}
	err := q.db.View(func(tx *bolt.Tx) error {
		cur := tx.Bucket([]byte("events")).Cursor()
		for k, v := cur.Last(); k != nil && len(events) < 100; k, v = cur.Prev() {
			var ev Event
			if json.Unmarshal(v, &ev) != nil {
				return ErrUnavailable
			}
			if ev.Domain == domain && (id == "" || id == ev.ID) {
				events = append(events, ev)
			}
		}
		return nil
	})
	return events, err
}

type Report struct {
	Instance, Version, Digest string
	At                        time.Time
	Failed                    bool
}

// Coverage is transient. Discard stale reports and never infer inventory
// from the reporting population. Shared policy changes require both clouds.
func Coverage(c Change, expected []string, rows []Report, now time.Time) string {
	if c.Status != "published" {
		return c.Status
	}
	if len(rows) == 0 {
		return "published"
	}
	if len(expected) != len(rows) || c.Version == "" || c.Target == "" {
		return "partial"
	}
	want := map[string]bool{}
	cloud := map[string]bool{}
	for _, id := range expected {
		cluster, pod, _ := strings.Cut(id, "/")
		if pod == "" || want[id] || !(cluster == "gcp" || cluster == "tencent" && c.Domain == "github") {
			return "partial"
		}
		want[id] = true
		cloud[cluster] = true
	}
	if !cloud["gcp"] || c.Domain == "github" && !cloud["tencent"] {
		return "partial"
	}
	failed := 0
	for _, r := range rows {
		if !want[r.Instance] || now.Sub(r.At) > time.Minute || r.At.After(now) || c.PublishedAt != nil && r.At.Before(*c.PublishedAt) {
			return "partial"
		}
		delete(want, r.Instance)
		if r.Failed {
			failed++
			continue
		}
		if r.Version != c.Version || r.Digest != c.Target {
			return "partial"
		}
	}
	if failed == len(rows) {
		return "failed"
	}
	if failed > 0 {
		return "partial"
	}
	return "applied"
}

// Observe records transitions based on independently collected inventory.
// Expiry starts at the oldest report, not the time this method was called.
func (q *Queue) Observe(domain, id string, sequence uint64, expected []string, rows []Report) error {
	return q.db.Update(func(tx *bolt.Tx) error {
		c, e := read(tx, domain, id)
		if e != nil {
			return e
		}
		if sequence <= c.Sequence || c.Status != "published" {
			return ErrConflict
		}
		now := time.Now().UTC()
		// Assigned at collection time, before reports can be reordered in transit.
		c.Sequence = sequence
		state := Coverage(c, expected, rows, now)
		previous := c.Coverage
		at := now
		if state == "applied" || state == "failed" {
			for _, r := range rows {
				if r.At.Before(at) {
					at = r.At
				}
			}
		}
		c.ObservedAt = &at
		c.Coverage = state
		b, e := json.Marshal(c)
		if e != nil {
			return e
		}
		if e = tx.Bucket([]byte(domain)).Put([]byte(id), b); e != nil {
			return e
		}
		if previous != state && !(previous == "" && state == "published") {
			return appendEvent(tx, c, "observer", state)
		}
		return nil
	})
}

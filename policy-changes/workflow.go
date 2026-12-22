// Package changes implements the private review queue. The browser handler has
// only a Reader. A separate worker must supply a conditional Writer.
package changes

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"regexp"
	"strings"
	"time"
	"unicode"

	gh "github.com/PingCAP-QE/ee-apps/github-token-broker/policychange"
	gsa "github.com/PingCAP-QE/ee-apps/gsa-broker/policychange"
	bolt "go.etcd.io/bbolt"
)

var (
	ErrDenied      = errors.New("not authorized")
	ErrConflict    = errors.New("change conflict")
	ErrInvalid     = errors.New("invalid proposal")
	ErrUnavailable = errors.New("source unavailable")
	safeKey        = regexp.MustCompile(`^[A-Za-z0-9_-]{16,96}$`)
	credential     = regexp.MustCompile(`(?i)(gh[pousr]_|github_pat_|bearer\s|private key|://|/secrets/)`)
	versionID      = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)
)

type Actor struct {
	Subject string `json:"subject"`
	Email   string `json:"email"`
}

func (a Actor) valid() bool {
	return a.Subject != "" && a.Email != "" && strings.TrimSpace(a.Email) == a.Email
}
func (a Actor) same(b Actor) bool {
	return a.Subject == b.Subject || strings.EqualFold(a.Email, b.Email)
}

type Proposal struct {
	BaseVersion string    `json:"baseVersion"`
	Reason      string    `json:"reason"`
	GSA         *gsa.Edit `json:"gsa,omitempty"`
	GitHub      *gh.Edit  `json:"github,omitempty"`
}
type Change struct {
	Sequence    uint64     `json:"sequence,omitempty"`
	Coverage    string     `json:"coverage,omitempty"`
	ObservedAt  *time.Time `json:"observedAt,omitempty"`
	PublishedAt *time.Time `json:"publishedAt,omitempty"`
	ID          string     `json:"id"`
	Domain      string     `json:"domain"`
	Author      Actor      `json:"author"`
	Reviewer    *Actor     `json:"reviewer,omitempty"`
	Proposal    Proposal   `json:"proposal"`
	Digest      string     `json:"digest"`
	Target      string     `json:"target"`
	Version     string     `json:"version,omitempty"`
	Status      string     `json:"status"`
	Created     time.Time  `json:"created"`
	Reviewed    *time.Time `json:"reviewed,omitempty"`
}
type Event struct {
	ID     string    `json:"id"`
	Domain string    `json:"domain"`
	Status string    `json:"status"`
	Digest string    `json:"digest"`
	Actor  string    `json:"actor"`
	At     time.Time `json:"at"`
}
type Base struct {
	Version     string
	Raw         []byte
	Observation gsa.Observation
	Ordinary    func(string, string) bool
}
type Reader interface {
	Read(ctx context.Context, domain string) (Base, error)
}
type Writer interface {
	Reader
	// Commit must serialize *all* writers (including emergency changes), compare
	// the current version and deduplicate on ID. A read followed by an
	// unconditional Secret Manager append does not satisfy this contract.
	Commit(ctx context.Context, domain, version, id string, body []byte) (string, error)
}
type Queue struct{ db *bolt.DB }

func Open(file string) (*Queue, error) {
	if info, err := os.Lstat(file); err == nil && (!info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0) {
		return nil, ErrDenied
	}
	db, err := bolt.Open(file, 0600, &bolt.Options{Timeout: time.Second})
	if err != nil {
		return nil, err
	}
	err = db.Update(func(tx *bolt.Tx) error {
		for _, bucket := range []string{"github", "gsa", "keys", "events", "locks"} {
			if _, err := tx.CreateBucketIfNotExists([]byte(bucket)); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		db.Close()
		return nil, err
	}
	return &Queue{db}, nil
}
func (q *Queue) Close() error { return q.db.Close() }
func hash(data []byte) string { h := sha256.Sum256(data); return hex.EncodeToString(h[:]) }
func fingerprint(v any) (string, error) {
	b, e := json.Marshal(v)
	if e != nil {
		return "", ErrInvalid
	}
	return hash(b), nil
}
func (c Change) digest() (string, error) {
	return fingerprint([]any{"broker-change-v1", c.ID, c.Domain, c.Author, c.Proposal, c.Target, c.Created})
}
func (c Change) plan(ctx context.Context, r Reader) ([]byte, error) {
	p := c.Proposal
	if !versionID.MatchString(p.BaseVersion) || credential.MatchString(p.Reason) || len(p.Reason) > 512 || len(strings.TrimSpace(p.Reason)) < 4 || strings.IndexFunc(p.Reason, unicode.IsControl) >= 0 {
		return nil, ErrInvalid
	}
	if (c.Domain == "github") != (p.GitHub != nil) || (c.Domain == "gsa") != (p.GSA != nil) || !domainOK(c.Domain) {
		return nil, ErrInvalid
	}
	base, err := r.Read(ctx, c.Domain)
	if err != nil {
		return nil, ErrUnavailable
	}
	if base.Version != p.BaseVersion {
		return nil, ErrConflict
	}
	var body []byte
	if c.Domain == "github" {
		body, err = gh.Apply(base.Raw, *p.GitHub, base.Ordinary)
	} else {
		if p.GSA.Action == "resume" && base.Observation.Version != base.Version {
			return nil, ErrConflict
		}
		body, err = gsa.Apply(base.Raw, *p.GSA, base.Observation, time.Now().UTC())
	}
	if err != nil {
		return nil, ErrInvalid
	}
	return body, nil
}
func domainOK(d string) bool { return d == "github" || d == "gsa" }
func read(tx *bolt.Tx, domain, id string) (Change, error) {
	var c Change
	if !domainOK(domain) || !safeKey.MatchString(id) {
		return c, ErrDenied
	}
	if err := json.Unmarshal(tx.Bucket([]byte(domain)).Get([]byte(id)), &c); err != nil {
		return Change{}, ErrDenied
	}
	dig, err := c.digest()
	if err != nil || c.Domain != domain || c.ID != id || c.Digest != dig {
		return Change{}, ErrConflict
	}
	if c.ObservedAt != nil && (time.Since(*c.ObservedAt) > time.Minute || time.Since(*c.ObservedAt) < 0) {
		c.Coverage = "stale"
	}
	return c, nil
}
func (q *Queue) Get(domain, id string) (c Change, err error) {
	err = q.db.View(func(tx *bolt.Tx) error { var e error; c, e = read(tx, domain, id); return e })
	return
}
func record(tx *bolt.Tx, c Change, who string) error {
	data, err := json.Marshal(c)
	if err != nil {
		return err
	}
	if err = tx.Bucket([]byte(c.Domain)).Put([]byte(c.ID), data); err != nil {
		return err
	}
	return appendEvent(tx, c, who, c.Status)
}
func appendEvent(tx *bolt.Tx, c Change, who, state string) error {
	log := tx.Bucket([]byte("events"))
	seq, err := log.NextSequence()
	if err != nil {
		return err
	}
	body, err := json.Marshal(Event{c.ID, c.Domain, state, c.Digest, who, time.Now().UTC()})
	if err != nil {
		return err
	}
	return log.Put(eventKey(seq), body)
}
func (q *Queue) Propose(ctx context.Context, r Reader, domain string, a Actor, key string, p Proposal) (Change, error) {
	if !a.valid() || !domainOK(domain) {
		return Change{}, ErrDenied
	}
	if !safeKey.MatchString(key) {
		return Change{}, ErrInvalid
	}
	token, err := fingerprint([]string{domain, a.Subject, key})
	if err != nil {
		return Change{}, err
	}
	payload, err := fingerprint(p)
	if err != nil {
		return Change{}, err
	}
	var c Change
	existing := func(tx *bolt.Tx) error {
		id := tx.Bucket([]byte("keys")).Get([]byte(token))
		if id == nil {
			return nil
		}
		old, e := read(tx, domain, string(id))
		if e != nil {
			return e
		}
		prev, e := fingerprint(old.Proposal)
		if e != nil || prev != payload {
			return ErrConflict
		}
		c = old
		return nil
	}
	if err = q.db.View(existing); err != nil || c.ID != "" {
		return c, err
	}
	next := Change{ID: rand.Text(), Domain: domain, Author: a, Proposal: p, Created: time.Now().UTC(), Status: "proposed"}
	body, err := next.plan(ctx, r)
	if err != nil {
		return Change{}, err
	}
	next.Target = hash(body)
	if next.Digest, err = next.digest(); err != nil {
		return Change{}, err
	}
	err = q.db.Update(func(tx *bolt.Tx) error {
		if e := existing(tx); e != nil || c.ID != "" {
			return e
		}
		if e := tx.Bucket([]byte("keys")).Put([]byte(token), []byte(next.ID)); e != nil {
			return e
		}
		c = next
		return record(tx, c, a.Subject)
	})
	return c, err
}
func (q *Queue) Review(domain string, a Actor, id, digest string, approve bool) (Change, error) {
	var c Change
	err := q.db.Update(func(tx *bolt.Tx) error {
		var e error
		c, e = read(tx, domain, id)
		if e != nil {
			return e
		}
		if !a.valid() || c.Author.same(a) {
			return ErrDenied
		}
		if c.Status != "proposed" || digest != c.Digest {
			return ErrConflict
		}
		now := time.Now().UTC()
		c.Reviewer = &a
		c.Reviewed = &now
		c.Status = "rejected"
		if approve {
			c.Status = "approved"
		}
		return record(tx, c, a.Subject)
	})
	if err != nil {
		return Change{}, err
	}
	return c, nil
}

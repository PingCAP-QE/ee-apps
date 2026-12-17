package onboarding

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"syscall"
	"time"
)

// Store is a single-writer ledger for one controller replica on a POSIX PVC.
// The process lock lasts for the Store lifetime. Every external mutation is
// preceded by a durable state save, so uncertain writes can be reconciled.
type Store struct {
	dir         string
	lock        *os.File
	publication sync.RWMutex
	Ledger
}

var ErrLedgerPersistence = errors.New("ledger_persistence_failed")

func OpenStore(dir string) (*Store, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	info, err := os.Stat(dir)
	if err != nil {
		return nil, err
	}
	if info.Mode().Perm()&0077 != 0 {
		return nil, errors.New("ledger_directory_must_be_private")
	}
	lock, err := os.OpenFile(filepath.Join(dir, "writer.lock"), os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		lock.Close()
		return nil, errors.New("ledger_already_locked")
	}
	s := &Store{dir: dir, lock: lock, Ledger: Ledger{Records: map[string]*Record{}}}
	data, err := os.ReadFile(filepath.Join(dir, "ledger.json"))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		s.Close()
		return nil, err
	}
	if len(data) > 0 {
		s.Ledger, err = DecodeLedger(data)
		if err != nil {
			s.Close()
			return nil, err
		}
	} else if err == nil {
		s.Close()
		return nil, errors.New("empty_ledger")
	}
	return s, nil
}

// SnapshotGuard serializes only the final credential check and response with
// publishing a new ledger. Neither reader nor writer holds it during GitHub I/O.
func (s *Store) SnapshotGuard() sync.Locker { return s.publication.RLocker() }

func (s *Store) Save() (err error) {
	defer func() {
		if err != nil {
			err = errors.Join(ErrLedgerPersistence, err)
		}
	}()
	file, err := os.CreateTemp(s.dir, ".ledger-*")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	var snapshot any = s.Records
	if s.Catalog != nil {
		snapshot = s.Ledger
	}
	if err := json.NewEncoder(file).Encode(snapshot); err != nil {
		file.Close()
		return err
	}
	if err := file.Sync(); err != nil {
		file.Close()
		return err
	}
	if err := file.Close(); err != nil {
		return err
	}
	s.publication.Lock()
	defer s.publication.Unlock()
	if err := os.Rename(file.Name(), filepath.Join(s.dir, "ledger.json")); err != nil {
		return err
	}
	dir, err := os.Open(s.dir)
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func (s *Store) Close() error {
	if s.lock == nil {
		return nil
	}
	syscall.Flock(int(s.lock.Fd()), syscall.LOCK_UN)
	err := s.lock.Close()
	s.lock = nil
	return err
}

// Enabling discovery upgrades the snapshot in the same atomic write as the
// first observation. Legacy-only installations still write the original map.
type Ledger struct {
	Version int                     `json:"version"`
	Records map[string]*Record      `json:"records"`
	Catalog map[string]*Observation `json:"catalog"`
	RetryAt time.Time               `json:"discovery_retry_at,omitempty"`
}

func DecodeLedger(data []byte) (Ledger, error) {
	var l Ledger
	invalid := errors.New("invalid_ledger")
	if uniqueJSONKeys(data) != nil {
		return Ledger{}, invalid
	}
	// A legacy operation can itself be named "version".
	var probe struct {
		Version json.RawMessage `json:"version"`
	}
	if json.Unmarshal(data, &probe) != nil {
		return Ledger{}, invalid
	}
	if len(probe.Version) > 0 && probe.Version[0] != '{' {
		if json.Unmarshal(data, &l) != nil || l.Version != 2 || l.Catalog == nil {
			return Ledger{}, invalid
		}
	} else if json.Unmarshal(data, &l.Records) != nil {
		return Ledger{}, invalid
	}
	if l.Records == nil {
		return Ledger{}, invalid
	}
	for id, record := range l.Records {
		if record == nil || record.BotID <= 0 || record.Registration.validate() != nil || record.Registration.OperationID != id || record.Fingerprint != record.Registration.Fingerprint() {
			return Ledger{}, invalid
		}
		switch record.State {
		case Registered, Granting, AwaitingAcceptance, AccessReady, Revoked, Blocked:
		default:
			return Ledger{}, invalid
		}
		if record.Lease != nil {
			obs := l.Catalog[record.Registration.Scope()]
			if obs == nil || record.Lease.ExpiresAt.IsZero() || record.Lease.AdminID <= 0 || record.Lease.PolicyHash == "" || (obs.OperationID != id && (record.ManagedGrant || record.State != Revoked)) {
				return Ledger{}, invalid
			}
		}
	}
	for scope, obs := range l.Catalog {
		if obs == nil || obs.UpstreamID <= 0 || !ghsa.MatchString(obs.GHSA) || scope != obs.scope() {
			return Ledger{}, invalid
		}
		if obs.OperationID != "" {
			r := l.Records[obs.OperationID]
			if r == nil || r.Lease == nil || r.Registration.Scope() != scope {
				return Ledger{}, invalid
			}
		}
	}
	return l, nil
}

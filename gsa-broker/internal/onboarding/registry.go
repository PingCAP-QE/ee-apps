package onboarding

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"sync/atomic"
	"time"
)

var (
	ErrRegistryUnavailable  = errors.New("registry_unavailable")
	ErrRegistrationConflict = errors.New("registration_conflict")
	ErrRegistrationNotFound = errors.New("registration_not_found")
)

// Registry owns desired registrations, not reconciliation/ownership history.
// The process must hold the existing Store lifetime lock in the same directory.
// Atomic readers never access the controller's mutable Records map.
type Registry struct {
	path   string
	mu     sync.RWMutex
	failed atomic.Bool
	write  func([]byte) error
}

type RegistryEntry struct {
	Registration   Registration `json:"registration"`
	RequestKeyHash string       `json:"request_key_hash,omitempty"`
	RequestHash    string       `json:"request_hash,omitempty"`
	RevokedBy      string       `json:"revoked_by,omitempty"`
	RevokedAt      *time.Time   `json:"revoked_at,omitempty"`
}

type registryDocument struct {
	Version int             `json:"version"`
	BotID   int64           `json:"bot_user_id"`
	AdminID int64           `json:"admin_user_id"`
	Entries []RegistryEntry `json:"entries"`
}

func RegistryPath(ledger, path string) (string, error) {
	dir, err := filepath.Abs(ledger)
	if err != nil {
		return "", ErrRegistryUnavailable
	}
	path, err = filepath.Abs(path)
	if err != nil {
		return "", ErrRegistryUnavailable
	}
	if filepath.Dir(path) != dir || filepath.Base(path) == "ledger.json" || filepath.Base(path) == "writer.lock" {
		return "", ErrRegistryUnavailable
	}
	return path, nil
}

func OpenRegistry(ledger, path string) (*Registry, error) {
	path, err := RegistryPath(ledger, path)
	if err != nil {
		return nil, err
	}
	r := &Registry{path: path}
	r.write = func(data []byte) error { return writeRegistryFile(path, data, true) }
	if _, err = r.read(); err != nil {
		return nil, err
	}
	return r, nil
}

// ImportRegistry is offline and create-only. Keep the original ledger, bot IDs
// and approval fingerprints. Never treat a missing file as an empty registry.
func ImportRegistry(cfg Config, store *Store, path string) error {
	if err := cfg.Validate(); err != nil {
		return err
	}
	path, err := RegistryPath(store.dir, path)
	if err != nil {
		return err
	}
	d := registryDocument{Version: 1, BotID: cfg.BotID, AdminID: cfg.AdminID, Entries: []RegistryEntry{}}
	for _, reg := range cfg.Registrations {
		if record := store.Records[reg.OperationID]; record != nil && (record.BotID != cfg.BotID || record.Fingerprint != reg.Fingerprint()) {
			return ErrRegistrationConflict
		}
		d.Entries = append(d.Entries, RegistryEntry{Registration: reg})
	}
	data, err := json.Marshal(d)
	if err != nil {
		return err
	}
	// A hard link publishes the complete fsynced file without replacing a registry.
	return writeRegistryFile(path, data, false)
}

func (r *Registry) read() (registryDocument, error) {
	var d registryDocument
	if r.failed.Load() {
		return d, ErrRegistryUnavailable
	}
	info, err := os.Lstat(r.path)
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > 16*1024*1024 {
		return d, ErrRegistryUnavailable
	}
	data, err := os.ReadFile(r.path)
	if err != nil || len(data) > 16*1024*1024 || uniqueJSONKeys(data) != nil {
		return d, ErrRegistryUnavailable
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if dec.Decode(&d) != nil || dec.Decode(new(any)) != io.EOF || d.Version != 1 || d.BotID <= 0 || d.AdminID <= 0 || d.BotID == d.AdminID || d.Entries == nil || len(d.Entries) > 10000 {
		return d, ErrRegistryUnavailable
	}
	ids, keys := map[string]bool{}, map[string]bool{}
	for _, e := range d.Entries {
		if e.Registration.validate() != nil || ids[e.Registration.OperationID] {
			return d, ErrRegistryUnavailable
		}
		ids[e.Registration.OperationID] = true
		if (e.RequestKeyHash == "") != (e.RequestHash == "") {
			return d, ErrRegistryUnavailable
		}
		if e.RequestKeyHash != "" {
			if !hexDigest(e.RequestKeyHash) || !hexDigest(e.RequestHash) || keys[e.RequestKeyHash] {
				return d, ErrRegistryUnavailable
			}
			keys[e.RequestKeyHash] = true
		}
		if (e.RevokedAt == nil && e.RevokedBy != "") || (e.RevokedAt != nil && (e.RevokedBy == "" || e.Registration.Enabled || e.RevokedAt.Before(e.Registration.ApprovedAt))) {
			return d, ErrRegistryUnavailable
		}
	}
	return d, nil
}

func hexDigest(s string) bool {
	if len(s) != 64 {
		return false
	}
	for _, c := range s {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return false
		}
	}
	return true
}

// LoadConfig is used by both reconciliation and credential issuance. In file
// mode the Secret may hold only identities/paths, never another desired list.
func (r *Registry) LoadConfig(path string) (Config, error) {
	cfg, err := LoadConfig(path)
	if err != nil {
		return cfg, err
	}
	if len(cfg.Registrations) != 0 {
		return cfg, errors.New("multiple_registration_sources")
	}
	d, err := r.read()
	if err != nil || d.BotID != cfg.BotID || d.AdminID != cfg.AdminID {
		return cfg, ErrRegistryUnavailable
	}
	// New approval operations supersede disabled/expired operations for this scope.
	// Old ledger records remain, and ReconcileAll withdraws them before any grant.
	latest := map[string]Registration{}
	for _, e := range d.Entries {
		latest[e.Registration.Scope()] = e.Registration
	}
	for _, reg := range latest {
		cfg.Registrations = append(cfg.Registrations, reg)
	}
	sort.Slice(cfg.Registrations, func(i, j int) bool { return cfg.Registrations[i].OperationID < cfg.Registrations[j].OperationID })
	return cfg, cfg.Validate()
}

// Lease serializes management writes with complete credential authorization and
// response emission. Snapshot reads themselves use atomic files, not nested locks.
func (r *Registry) Lease() func() { r.mu.RLock(); return r.mu.RUnlock }

func (r *Registry) Get(id string) (RegistryEntry, error) {
	d, err := r.read()
	if err != nil {
		return RegistryEntry{}, err
	}
	for _, e := range d.Entries {
		if e.Registration.OperationID == id {
			return e, nil
		}
	}
	return RegistryEntry{}, ErrRegistrationNotFound
}

func (r *Registry) Replay(key, request string) (RegistryEntry, bool, error) {
	d, err := r.read()
	if err != nil {
		return RegistryEntry{}, false, err
	}
	for _, e := range d.Entries {
		if e.RequestKeyHash == key {
			if e.RequestHash != request {
				return e, false, ErrRegistrationConflict
			}
			return e, true, nil
		}
	}
	return RegistryEntry{}, false, nil
}

func (r *Registry) Create(reg Registration, key, request string, now time.Time) (RegistryEntry, bool, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	d, err := r.read()
	if err != nil {
		return RegistryEntry{}, false, err
	}
	for _, e := range d.Entries {
		if e.RequestKeyHash == key {
			if e.RequestHash != request {
				return e, false, ErrRegistrationConflict
			}
			return e, true, nil
		}
		if e.Registration.OperationID == reg.OperationID {
			return RegistryEntry{}, false, ErrRegistrationConflict
		}
		if e.Registration.Enabled && now.Before(e.Registration.ExpiresAt) && (e.Registration.Scope() == reg.Scope() || e.Registration.ForkID == reg.ForkID) {
			return RegistryEntry{}, false, ErrRegistrationConflict
		}
	}
	if reg.validate() != nil || !hexDigest(key) || !hexDigest(request) || len(d.Entries) >= 10000 {
		return RegistryEntry{}, false, ErrRegistrationConflict
	}
	entry := RegistryEntry{Registration: reg, RequestKeyHash: key, RequestHash: request}
	d.Entries = append(d.Entries, entry)
	if err := r.save(d); err != nil {
		return RegistryEntry{}, false, err
	}
	return entry, false, nil
}

func (r *Registry) Revoke(id, actor string, now time.Time) (RegistryEntry, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	d, err := r.read()
	if err != nil {
		return RegistryEntry{}, err
	}
	for i := range d.Entries {
		e := &d.Entries[i]
		if e.Registration.OperationID != id {
			continue
		}
		if !e.Registration.Enabled {
			return *e, nil
		}
		if actor == "" || now.Before(e.Registration.ApprovedAt) {
			return RegistryEntry{}, ErrRegistrationConflict
		}
		e.Registration.Enabled = false
		e.RevokedBy = actor
		t := now.UTC()
		e.RevokedAt = &t
		if err := r.save(d); err != nil {
			return RegistryEntry{}, err
		}
		return *e, nil
	}
	return RegistryEntry{}, ErrRegistrationNotFound
}

func (r *Registry) save(d registryDocument) error {
	data, err := json.Marshal(d)
	if err == nil {
		err = r.write(data)
	}
	if err != nil {
		r.failed.Store(true)
		return errors.Join(ErrLedgerPersistence, ErrRegistryUnavailable)
	}
	return nil
}

func writeRegistryFile(path string, data []byte, replace bool) error {
	info, err := os.Stat(filepath.Dir(path))
	if err != nil || !info.IsDir() || info.Mode().Perm()&0077 != 0 {
		return ErrRegistryUnavailable
	}
	f, err := os.CreateTemp(filepath.Dir(path), ".registry-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err != nil {
		f.Close()
		return err
	}
	if err = f.Sync(); err != nil {
		f.Close()
		return err
	}
	if err = f.Close(); err != nil {
		return err
	}
	if replace {
		err = os.Rename(f.Name(), path)
	} else {
		err = os.Link(f.Name(), path)
	}
	if err != nil {
		return err
	}
	dir, err := os.Open(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

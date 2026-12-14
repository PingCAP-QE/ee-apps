package onboarding

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"syscall"
)

// Store is a single-writer ledger for one controller replica on a POSIX PVC.
// The process lock lasts for the Store lifetime. Every external mutation is
// preceded by a durable state save, so uncertain writes can be reconciled.
type Store struct {
	dir     string
	lock    *os.File
	Records map[string]*Record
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
	s := &Store{dir: dir, lock: lock, Records: map[string]*Record{}}
	data, err := os.ReadFile(filepath.Join(dir, "ledger.json"))
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		s.Close()
		return nil, err
	}
	if len(data) > 0 {
		if err := uniqueJSONKeys(data); err != nil {
			s.Close()
			return nil, errors.New("invalid_ledger")
		}
		if err := json.Unmarshal(data, &s.Records); err != nil || s.Records == nil {
			s.Close()
			return nil, errors.New("invalid_ledger")
		}
		for id, record := range s.Records {
			if record == nil || record.BotID <= 0 || record.Registration.validate() != nil || record.Registration.OperationID != id || record.Fingerprint != record.Registration.Fingerprint() {
				s.Close()
				return nil, errors.New("invalid_ledger_record")
			}
			switch record.State {
			case Registered, Granting, AwaitingAcceptance, AccessReady, Revoked, Blocked:
			default:
				s.Close()
				return nil, errors.New("invalid_ledger_state")
			}
		}
	} else if err == nil {
		s.Close()
		return nil, errors.New("empty_ledger")
	}
	return s, nil
}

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
	if err := json.NewEncoder(file).Encode(s.Records); err != nil {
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

// gsa-build-plan is an operator CLI, not a network-accessible registration or
// build API. It creates a private review document and never submits a CI job.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/buildplan"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

func run() error {
	config := flag.String("config", "config.json", "approved registration configuration")
	policyPath := flag.String("build-policy", "", "trusted scenario GAR mapping JSON; no default GSA destination")
	ledger := flag.String("ledger-file", "/var/lib/gsa-broker/ledger/ledger.json", "read-only snapshot of the controller ledger")
	operation := flag.String("operation", "", "approved operation ID")
	pr := flag.Int("pr", 0, "open private PR number")
	sha := flag.String("sha", "", "expected full PR head SHA")
	by := flag.String("requested-by", "", "operator attribution; Kubernetes submission audit is authoritative")
	output := flag.String("out", "", "new private plan JSON file (must not exist)")
	flag.Parse()
	if flag.NArg() != 0 || *output == "" {
		return errors.New("invalid_arguments")
	}
	cfg, err := onboarding.LoadConfig(*config)
	if err != nil {
		return err
	}
	policy, err := buildplan.LoadPolicy(*policyPath)
	if err != nil {
		return err
	}
	info, err := os.Lstat(*ledger)
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		return errors.New("private_ledger_required")
	}
	data, err := os.ReadFile(*ledger)
	if err != nil {
		return errors.New("ledger_unavailable")
	}
	var records map[string]*onboarding.Record
	if err := json.Unmarshal(data, &records); err != nil {
		return errors.New("invalid_ledger")
	}
	token, err := onboarding.ReadToken(cfg.SourceTokenFile)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	plan, err := buildplan.Resolve(ctx, cfg, policy, records, onboarding.NewClient(token), buildplan.Request{OperationID: *operation, PR: *pr, ExpectedSHA: *sha, RequestedBy: *by}, time.Now())
	if err != nil {
		return err
	}
	data, err = plan.MarshalDocument()
	if err != nil {
		return errors.New("plan_encoding_failed")
	}
	file, err := os.OpenFile(*output, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return errors.New("plan_output_unavailable")
	}
	defer file.Close()
	if _, err = file.Write(append(data, '\n')); err != nil {
		return errors.New("plan_write_failed")
	}
	if err = file.Sync(); err != nil {
		return errors.New("plan_sync_failed")
	}
	dir, err := os.Open(filepath.Dir(*output))
	if err != nil {
		return errors.New("plan_directory_unavailable")
	}
	defer dir.Close()
	if err = dir.Sync(); err != nil {
		return errors.New("plan_sync_failed")
	}
	fmt.Println("plan_ready " + plan.ID + "; no build submitted")
	return nil
}

func main() {
	if err := run(); err != nil {
		// All upstream client errors are fixed codes, never response bodies or
		// URLs. Private plan/source parameters are not echoed to process logs.
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

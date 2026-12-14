package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

func main() {
	configPath := flag.String("config", "config.json", "operator-approved registration configuration")
	ledgerPath := flag.String("ledger", "/var/lib/gsa-broker/ledger", "private single-writer persistent ledger directory")
	interval := flag.Duration("interval", time.Minute, "reconciliation interval (at least 10s)")
	once := flag.Bool("once", false, "reconcile once and exit")
	flag.Parse()
	if *interval < 10*time.Second {
		fmt.Fprintln(os.Stderr, "interval_too_short")
		os.Exit(1)
	}
	store, err := onboarding.OpenStore(*ledgerPath)
	if err != nil {
		fmt.Fprintln(os.Stderr, "ledger_unavailable")
		os.Exit(1)
	}
	defer store.Close()
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer cancel()
	exitCode := 0
	for {
		cfg, err := onboarding.LoadConfig(*configPath)
		if err == nil {
			var controller *onboarding.Controller
			controller, err = onboarding.NewController(cfg, store)
			if err == nil {
				err = controller.ReconcileAll(ctx)
			}
		}
		if err != nil {
			// No advisory identifiers, credential paths, response bodies or tokens
			// are written to the potentially shared process log.
			fmt.Fprintln(os.Stderr, "reconciliation_incomplete; inspect restricted ledger")
			exitCode = 1
		}
		if *once || errors.Is(err, onboarding.ErrLedgerPersistence) {
			break
		}
		timer := time.NewTimer(*interval)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
	if exitCode != 0 {
		store.Close()
		os.Exit(exitCode)
	}
}

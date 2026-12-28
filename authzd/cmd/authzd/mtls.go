package main

import (
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"os"
	"slices"
	"time"

	"github.com/PingCAP-QE/ee-apps/authzd/internal/config"
)

// Validate the mounts before binding any port. Reload on each new connection
// so projected Secret and ConfigMap updates do not require a pod restart.
func serverTLS(cfg config.GRPCMTLS) (*tls.Config, error) {
	load := func(*tls.ClientHelloInfo) (*tls.Config, error) {
		pair, err := tls.LoadX509KeyPair(cfg.CertFile, cfg.KeyFile)
		if err != nil {
			return nil, fmt.Errorf("load server key pair: %w", err)
		}
		leaf := pair.Leaf
		now := time.Now()
		if leaf == nil || leaf.IsCA || now.Before(leaf.NotBefore) || now.After(leaf.NotAfter) ||
			!slices.Contains(leaf.ExtKeyUsage, x509.ExtKeyUsageServerAuth) {
			return nil, errors.New("expected a current server authentication certificate")
		}
		bundle, err := os.ReadFile(cfg.ClientCAFile)
		if err != nil {
			return nil, fmt.Errorf("read client CA: %w", err)
		}
		roots := x509.NewCertPool()
		if !roots.AppendCertsFromPEM(bundle) {
			return nil, errors.New("no client CA certificates found")
		}
		return &tls.Config{
			MinVersion:             tls.VersionTLS12,
			Certificates:           []tls.Certificate{pair},
			ClientCAs:              roots,
			ClientAuth:             tls.RequireAndVerifyClientCert,
			SessionTicketsDisabled: true,
			VerifyConnection: func(state tls.ConnectionState) error {
				// RequireAndVerifyClientCert already verified the chain. A
				// shared root also issues leaves with no explicit EKU.
				client := state.PeerCertificates[0]
				if client.IsCA || !slices.Equal(client.ExtKeyUsage, []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}) ||
					len(client.UnknownExtKeyUsage) != 0 {
					return errors.New("expected a dedicated client authentication certificate")
				}
				if !slices.Equal(client.DNSNames, []string{cfg.ClientDNS}) ||
					len(client.IPAddresses)+len(client.EmailAddresses)+len(client.URIs) != 0 {
					return errors.New("unexpected Envoy client SAN")
				}
				return nil
			},
		}, nil
	}
	initial, err := load(nil)
	if err != nil {
		return nil, err
	}
	initial.GetConfigForClient = load
	return initial, nil
}

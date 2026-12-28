package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/authzd/internal/config"
	authv3 "github.com/envoyproxy/go-control-plane/envoy/service/auth/v3"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
)

const envoyDNS = "eg-internal-authzd-client.infra.svc"
const serverDNS = "authzd-mtls.ee-authz.svc"

type testIdentity struct {
	cert *x509.Certificate
	key  *ecdsa.PrivateKey
}

func issue(t *testing.T, ca *testIdentity, names []string, usages ...x509.ExtKeyUsage) *testIdentity {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{SerialNumber: big.NewInt(1), NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour),
		BasicConstraintsValid: true, DNSNames: names, ExtKeyUsage: usages, KeyUsage: x509.KeyUsageDigitalSignature}
	if ca == nil {
		tmpl.IsCA = true
		tmpl.Subject = pkix.Name{CommonName: "test root"}
		tmpl.KeyUsage = x509.KeyUsageCertSign
		ca = &testIdentity{tmpl, key}
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, ca.cert, &key.PublicKey, ca.key)
	if err != nil {
		t.Fatal(err)
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	return &testIdentity{cert, key}
}

func writePEM(t *testing.T, path, kind string, der []byte) {
	t.Helper()
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: kind, Bytes: der}), 0600); err != nil {
		t.Fatal(err)
	}
}

func checkRPC(t *testing.T, addr string, cfg *tls.Config, reachable bool) {
	t.Helper()
	if addr == "" {
		t.Fatal("missing listener address")
	}
	var creds credentials.TransportCredentials = insecure.NewCredentials()
	if cfg != nil {
		creds = credentials.NewTLS(cfg)
	}
	conn, err := grpc.NewClient("passthrough:///"+addr, grpc.WithTransportCredentials(creds))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	// An empty Check reaches the handler and gets an application-level denial.
	resp, err := authv3.NewAuthorizationClient(conn).Check(ctx, &authv3.CheckRequest{})
	if !reachable {
		if status.Code(err) != codes.Unavailable {
			t.Fatalf("want transport rejection, got %v, %v", resp, err)
		}
		return
	}
	if err != nil || codes.Code(resp.GetStatus().GetCode()) != codes.PermissionDenied {
		t.Fatalf("want ext_authz denial, got %v, %v", resp, err)
	}
}

func TestGRPCMTLS(t *testing.T) {
	dir := t.TempDir()
	caFile, certFile, keyFile := filepath.Join(dir, "ca.crt"), filepath.Join(dir, "tls.crt"), filepath.Join(dir, "tls.key")
	ca := issue(t, nil, nil)
	other := issue(t, nil, nil)
	writeServer := func(server *testIdentity) {
		t.Helper()
		key, err := x509.MarshalPKCS8PrivateKey(server.key)
		if err != nil {
			t.Fatal(err)
		}
		writePEM(t, keyFile, "PRIVATE KEY", key)
		writePEM(t, certFile, "CERTIFICATE", server.cert.Raw)
	}
	files := config.GRPCMTLS{CertFile: certFile, KeyFile: keyFile, ClientCAFile: caFile, ClientDNS: envoyDNS}
	writeServer(issue(t, ca, []string{serverDNS}, x509.ExtKeyUsageServerAuth))
	if _, err := serverTLS(files); err == nil {
		t.Fatal("accepted missing client CA at startup")
	}
	writePEM(t, caFile, "INVALID", []byte("invalid"))
	if _, err := serverTLS(files); err == nil {
		t.Fatal("accepted invalid client CA at startup")
	}
	writePEM(t, caFile, "CERTIFICATE", ca.cert.Raw)
	plain, secure := startAuthzd(t, map[string]string{
		"AUTHZD_GRPC_MTLS_ADDR":           "127.0.0.1:0",
		"AUTHZD_GRPC_MTLS_CERT_FILE":      certFile,
		"AUTHZD_GRPC_MTLS_KEY_FILE":       keyFile,
		"AUTHZD_GRPC_MTLS_CLIENT_CA_FILE": caFile,
		"AUTHZD_GRPC_MTLS_CLIENT_DNS":     envoyDNS,
	})
	roots := x509.NewCertPool()
	roots.AddCert(ca.cert)
	client := func(id *testIdentity) *tls.Config {
		cfg := &tls.Config{RootCAs: roots, ServerName: serverDNS, MinVersion: tls.VersionTLS12}
		if id != nil {
			cfg.Certificates = []tls.Certificate{{Certificate: [][]byte{id.cert.Raw}, PrivateKey: id.key}}
		}
		return cfg
	}
	valid := client(issue(t, ca, []string{envoyDNS}, x509.ExtKeyUsageClientAuth))
	checkRPC(t, plain, nil, true)
	checkRPC(t, secure, valid, true)
	checkRPC(t, secure, nil, false)
	for name, id := range map[string]*testIdentity{
		"anonymous":    nil,
		"wrong CA":     issue(t, other, []string{envoyDNS}, x509.ExtKeyUsageClientAuth),
		"wrong SAN":    issue(t, ca, []string{"other.infra.svc"}, x509.ExtKeyUsageClientAuth),
		"wildcard":     issue(t, ca, []string{"*.infra.svc"}, x509.ExtKeyUsageClientAuth),
		"extra SAN":    issue(t, ca, []string{envoyDNS, "other.infra.svc"}, x509.ExtKeyUsageClientAuth),
		"missing EKU":  issue(t, ca, []string{envoyDNS}),
		"server only":  issue(t, ca, []string{envoyDNS}, x509.ExtKeyUsageServerAuth),
		"dual purpose": issue(t, ca, []string{envoyDNS}, x509.ExtKeyUsageClientAuth, x509.ExtKeyUsageServerAuth),
	} {
		t.Run(name, func(t *testing.T) { checkRPC(t, secure, client(id), false) })
	}

	writePEM(t, caFile, "CERTIFICATE", other.cert.Raw)
	checkRPC(t, secure, valid, false)
	rotated := client(issue(t, other, []string{envoyDNS}, x509.ExtKeyUsageClientAuth))
	checkRPC(t, secure, rotated, true)
	writeServer(issue(t, other, []string{serverDNS}, x509.ExtKeyUsageServerAuth))
	checkRPC(t, secure, rotated, false)
	rotated.RootCAs = x509.NewCertPool()
	rotated.RootCAs.AddCert(other.cert)
	checkRPC(t, secure, rotated, true)
	if err := os.Remove(keyFile); err != nil {
		t.Fatal(err)
	}
	if _, err := serverTLS(files); err == nil {
		t.Fatal("accepted missing server key at startup")
	}
	checkRPC(t, secure, rotated, false)
	checkRPC(t, plain, nil, true)
}

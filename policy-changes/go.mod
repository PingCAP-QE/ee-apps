module github.com/PingCAP-QE/ee-apps/policy-changes

go 1.27.2

require (
	github.com/PingCAP-QE/ee-apps/github-token-broker v0.0.0
	github.com/PingCAP-QE/ee-apps/gsa-broker v0.0.0
	go.etcd.io/bbolt v1.4.3
)

require (
	github.com/google/go-github/v93 v93.0.0 // indirect
	github.com/google/go-querystring v1.2.0 // indirect
	golang.org/x/sys v0.48.0 // indirect
	gopkg.in/yaml.v3 v3.0.1 // indirect
)

replace github.com/PingCAP-QE/ee-apps/gsa-broker => ../gsa-broker

replace github.com/PingCAP-QE/ee-apps/github-token-broker => ../github-token-broker

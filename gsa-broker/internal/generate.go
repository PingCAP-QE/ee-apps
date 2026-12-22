package internal

//go:generate go tool goa gen github.com/PingCAP-QE/ee-apps/gsa-broker/internal/service/design -o ./service

// Match the repository's end-of-file hook on Goa's JSON output.
//go:generate sh -c "for file in service/gen/goa.json service/gen/http/openapi.json service/gen/http/openapi3.json; do printf '\\n' >> \"${DOLLAR}file\" || exit 1; done"

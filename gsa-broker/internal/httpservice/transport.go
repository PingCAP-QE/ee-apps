package httpservice

import (
	"net/http"
	"strings"
)

// Mux mounts Goa handlers on the standard router to retain its path matching.
type Mux struct{ *http.ServeMux }

func (m Mux) Handle(method, path string, handler http.HandlerFunc) {
	m.HandleFunc(method+" "+path, handler)
}

func (m Mux) Vars(r *http.Request) map[string]string {
	vars := make(map[string]string)
	for segment := range strings.SplitSeq(r.Pattern, "/") {
		if name, ok := strings.CutPrefix(segment, "{"); ok {
			name = strings.TrimSuffix(name, "}")
			vars[name] = r.PathValue(name)
		}
	}
	return vars
}

// ResponseWriter keeps generated transport metadata off the existing wire API.
type ResponseWriter struct {
	http.ResponseWriter
	JSONOnSuccess bool
}

func (w ResponseWriter) WriteHeader(status int) {
	headers := w.Header()
	headers.Del("Goa-Error")
	for key := range headers {
		if strings.HasPrefix(key, "Goa-Attribute-") {
			headers.Del(key)
		}
	}
	if w.JSONOnSuccess && status == http.StatusOK {
		headers.Set("Content-Type", "application/json")
	}
	w.ResponseWriter.WriteHeader(status)
}

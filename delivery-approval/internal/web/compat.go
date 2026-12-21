package web

import (
	"net/http"
	"net/url"
	"regexp"
)

var legacyDetail = regexp.MustCompile(`^/requests/[a-zA-Z0-9-]{1,64}$`)

// redirectLegacy runs after authentication on page reads only. Never resolve
// an arbitrary return URI or forward action parameters from a card.
func redirectLegacy(w http.ResponseWriter, r *http.Request) {
	path := r.URL.Path
	if r.URL.EscapedPath() != path {
		http.NotFound(w, r)
		return
	}
	var target string
	switch {
	case path == "/":
		original, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil {
			http.Error(w, "Invalid delivery link", http.StatusBadRequest)
			return
		}
		values := url.Values{}
		for _, key := range []string{"repository", "tag", "file", "files", "note"} {
			if v, ok := original[key]; ok {
				values[key] = v
			}
		}
		// Do not silently turn a mixed build selector into a manual draft.
		if original.Has("buildId") && len(values) > 0 {
			http.Error(w, "Invalid delivery link", http.StatusBadRequest)
			return
		}
		target = "/new"
		if len(values) > 0 {
			target += "?" + values.Encode()
		}
	case path == "/pending", path == "/requests", legacyDetail.MatchString(path):
		target = path
	default:
		http.NotFound(w, r)
		return
	}
	// Avoid http.Redirect's generated HTML body containing the query string.
	w.Header().Set("Location", "/web/delivery"+target)
	w.WriteHeader(http.StatusFound)
}

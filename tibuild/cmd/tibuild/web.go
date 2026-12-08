package main

import (
	"bytes"
	"io/fs"
	"net/http"
	"strconv"
	"strings"
	"time"
)

const webDevBuildPath = "/web/api/v2/devbuilds"

// serveWeb accepts the public /tibuild/ prefix locally and the stripped paths
// forwarded by the Gateway. Browser API calls use the existing Goa transport.
func serveWeb(api http.Handler, files fs.FS) http.Handler {
	var index []byte
	if files != nil {
		index, _ = fs.ReadFile(files, "index.html")
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		if path == "/tibuild" {
			path = "/"
		} else if strings.HasPrefix(path, "/tibuild/") {
			path = strings.TrimPrefix(path, "/tibuild")
		}

		switch {
		case strings.HasPrefix(path, "/web/api/"):
			id, detail := strings.CutPrefix(path, webDevBuildPath+"/")
			if path != webDevBuildPath && path != webDevBuildPath+"/capabilities" && !(detail && buildIDPath(id)) {
				http.NotFound(w, r)
				return
			}
			if r.Method != http.MethodGet {
				methodNotAllowed(w, "GET")
				return
			}
			request := r.Clone(r.Context())
			request.URL.Path = strings.TrimPrefix(path, "/web")
			request.URL.RawPath = ""
			w.Header().Set("Cache-Control", "no-store")
			api.ServeHTTP(w, request)

		case len(index) > 0 && strings.HasPrefix(path, "/assets/"):
			if !isStaticRead(r) {
				methodNotAllowed(w, "GET, HEAD")
				return
			}
			name := strings.TrimPrefix(path, "/")
			info, err := fs.Stat(files, name)
			if err != nil || !info.Mode().IsRegular() {
				http.NotFound(w, r)
				return
			}
			w.Header().Set("Cache-Control", "public, max-age=31536000, immutable")
			http.ServeFileFS(w, r, files, name)

		case len(index) > 0 && isWebPage(path):
			if !isStaticRead(r) {
				methodNotAllowed(w, "GET, HEAD")
				return
			}
			w.Header().Set("Cache-Control", "no-cache")
			http.ServeContent(w, r, "index.html", time.Time{}, bytes.NewReader(index))

		default:
			api.ServeHTTP(w, r)
		}
	})
}

func isWebPage(path string) bool {
	switch path {
	case "/", "/builds", "/builds/":
		return true
	}
	id, detail := strings.CutPrefix(path, "/builds/")
	return detail && buildIDPath(strings.TrimSuffix(id, "/"))
}

func buildIDPath(value string) bool {
	if value == "" || strings.Trim(value, "0123456789") != "" {
		return false
	}
	id, err := strconv.Atoi(value)
	return err == nil && id > 0
}

func isStaticRead(r *http.Request) bool {
	return r.Method == http.MethodGet || r.Method == http.MethodHead
}

func methodNotAllowed(w http.ResponseWriter, allow string) {
	w.Header().Set("Allow", allow)
	http.Error(w, http.StatusText(http.StatusMethodNotAllowed), http.StatusMethodNotAllowed)
}

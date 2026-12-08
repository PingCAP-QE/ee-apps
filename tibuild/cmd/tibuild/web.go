package main

import (
	"bytes"
	"html"
	"io/fs"
	"net/http"
	"net/url"
	"path"
	"strconv"
	"strings"
	"time"
)

// serveWeb handles pages and static assets and passes other requests through.
func serveWeb(next http.Handler, files fs.FS, basePath string) http.Handler {
	if files == nil {
		return next
	}
	index, err := fs.ReadFile(files, "index.html")
	if err != nil || len(index) == 0 {
		return next
	}
	if basePath == "" {
		basePath = "/tibuild/"
	}
	mount := strings.TrimSuffix(path.Clean("/"+basePath), "/")
	baseURL := &url.URL{Path: mount + "/"}
	baseElement := `<base href="` + html.EscapeString(baseURL.EscapedPath()) + `"`
	index = bytes.Replace(index, []byte(`<base href="./"`), []byte(baseElement), 1)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		if path == mount {
			path = "/"
		} else if strings.HasPrefix(path, mount+"/") {
			path = strings.TrimPrefix(path, mount)
		}

		switch {
		case strings.HasPrefix(path, "/assets/"):
			if !isReadRequest(r) {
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

		case isWebPage(path):
			if !isReadRequest(r) {
				methodNotAllowed(w, "GET, HEAD")
				return
			}
			w.Header().Set("Cache-Control", "no-cache")
			http.ServeContent(w, r, "index.html", time.Time{}, bytes.NewReader(index))

		default:
			next.ServeHTTP(w, r)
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

func isReadRequest(r *http.Request) bool {
	return r.Method == http.MethodGet || r.Method == http.MethodHead
}

func methodNotAllowed(w http.ResponseWriter, allow string) {
	w.Header().Set("Allow", allow)
	http.Error(w, http.StatusText(http.StatusMethodNotAllowed), http.StatusMethodNotAllowed)
}

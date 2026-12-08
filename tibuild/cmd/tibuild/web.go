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

// serveWeb hosts the same bundle behind a Gateway that strips the mount path
// and on a local server that receives it intact.
func serveWeb(api http.Handler, files fs.FS, basePath string) http.Handler {
	if basePath == "" {
		basePath = "/tibuild/"
	}
	mount := strings.TrimSuffix(path.Clean("/"+basePath), "/")
	mountedAPI := http.StripPrefix(mount, api)
	var index []byte
	if files != nil {
		index, _ = fs.ReadFile(files, "index.html")
		baseURL := &url.URL{Path: mount + "/"}
		baseElement := `<base href="` + html.EscapeString(baseURL.EscapedPath()) + `"`
		index = bytes.Replace(index, []byte(`<base href="./"`), []byte(baseElement), 1)
	}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := r.URL.Path
		if path == mount {
			path = "/"
		} else if strings.HasPrefix(path, mount+"/") {
			path = strings.TrimPrefix(path, mount)
		}

		switch {
		case len(index) > 0 && path != r.URL.Path && strings.HasPrefix(path, "/api/v2/") && isReadRequest(r):
			// Local preview receives the full path. In production the Gateway
			// removes the prefix before forwarding to the same API handlers.
			mountedAPI.ServeHTTP(w, r)

		case len(index) > 0 && strings.HasPrefix(path, "/assets/"):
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

		case len(index) > 0 && isWebPage(path):
			if !isReadRequest(r) {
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

func isReadRequest(r *http.Request) bool {
	return r.Method == http.MethodGet || r.Method == http.MethodHead
}

func methodNotAllowed(w http.ResponseWriter, allow string) {
	w.Header().Set("Allow", allow)
	http.Error(w, http.StatusText(http.StatusMethodNotAllowed), http.StatusMethodNotAllowed)
}

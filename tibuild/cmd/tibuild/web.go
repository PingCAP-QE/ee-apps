package main

import (
	"io/fs"
	"net/http"

	websvr "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/web/server"
	goahttp "goa.design/goa/v3/http"
)

// mountWeb serves the Vite bundle packaged with the server image.
func mountWeb(mux goahttp.Muxer, files fs.FS) {
	if files == nil {
		return
	}
	index, err := fs.Stat(files, "index.html")
	if err != nil || !index.Mode().IsRegular() || index.Size() == 0 {
		return
	}

	fileSystem := http.FS(files)
	server := websvr.New(nil, mux, goahttp.RequestDecoder, goahttp.ResponseEncoder, nil, nil, fileSystem, fileSystem)

	indexHandler := server.IndexHTML
	server.IndexHTML = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-cache")
		indexHandler.ServeHTTP(w, r)
	})
	assetHandler := server.Assets
	server.Assets = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Goa removes /assets before invoking this handler.
		info, err := fs.Stat(files, "assets"+r.URL.Path)
		if err != nil || !info.Mode().IsRegular() {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Cache-Control", "public, max-age=31536000, immutable")
		assetHandler.ServeHTTP(w, r)
	})

	server.Mount(mux)
	mux.Handle(http.MethodHead, "/web", server.IndexHTML.ServeHTTP)
	mux.Handle(http.MethodHead, "/assets/{*path}", http.StripPrefix("/assets", server.Assets).ServeHTTP)
}

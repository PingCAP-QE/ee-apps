package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"

	"goa.design/clue/health"
	goahttp "goa.design/goa/v3/http"
	httpmdlwr "goa.design/goa/v3/http/middleware"
	"goa.design/goa/v3/middleware"

	gcs "github.com/PingCAP-QE/ee-apps/dl/gen/gcs"
	gcssvr "github.com/PingCAP-QE/ee-apps/dl/gen/http/gcs/server"
	ocisvr "github.com/PingCAP-QE/ee-apps/dl/gen/http/oci/server"
	oci "github.com/PingCAP-QE/ee-apps/dl/gen/oci"
	ocisvc "github.com/PingCAP-QE/ee-apps/dl/internal/service/oci"
	"github.com/PingCAP-QE/ee-apps/dl/pkg/attachment"
	pkgoci "github.com/PingCAP-QE/ee-apps/dl/pkg/oci"
	"oras.land/oras-go/v2/registry/remote"
)

// ociRepoProvider is implemented by OCI service types that can create authenticated repository clients.
type ociRepoProvider interface {
	GetTargetRepo(repo string) (*remote.Repository, error)
}

// Goa emits request and response records separately. GKE treats plain
// stderr as ERROR, so only server failure responses belong there.
type accessLog struct {
	info, failures middleware.Logger
}

func accessLogger(info, failures *log.Logger) middleware.Logger {
	return accessLog{middleware.NewLogger(info), middleware.NewLogger(failures)}
}

func (l accessLog) Log(fields ...any) error {
	for i := 0; i+1 < len(fields); i += 2 {
		if fields[i] == "status" {
			if code, ok := fields[i+1].(int); ok && code >= http.StatusInternalServerError {
				return l.failures.Log(fields...)
			}
		}
	}
	return l.info.Log(fields...)
}

// handleHTTPServer starts configures and starts a HTTP server on the given
// URL. It shuts down the server if any error is received in the error channel.
func handleHTTPServer(ctx context.Context, u *url.URL, ociEndpoints *oci.Endpoints, gcsEndpoints *gcs.Endpoints, wg *sync.WaitGroup, errc chan error, logger *log.Logger, debug bool, ociSvc oci.Service) {

	// Provide the transport specific request decoder and response encoder.
	// The goa http package has built-in support for JSON, XML and gob.
	// Other encodings can be used by providing the corresponding functions,
	// see goa.design/implement/encoding.
	var (
		dec = goahttp.RequestDecoder
		enc = goahttp.ResponseEncoder
	)

	// Build the service HTTP request multiplexer and configure it to serve
	// HTTP requests to the service endpoints.
	var mux goahttp.Muxer
	{
		mux = goahttp.NewMuxer()
	}

	// Wrap the endpoints with the transport specific layers. The generated
	// server packages contains code generated from the design which maps
	// the service input and output data structures to HTTP requests and
	// responses.
	var (
		ociServer *ocisvr.Server
		gcsServer *gcssvr.Server
	)
	{
		eh := errorHandler(logger)
		ociServer = ocisvr.New(ociEndpoints, mux, dec, enc, eh, nil)
		gcsServer = gcssvr.New(gcsEndpoints, mux, dec, enc, eh, nil)
		if debug {
			servers := goahttp.Servers{
				ociServer,
				gcsServer,
			}
			servers.Use(httpmdlwr.Debug(mux, os.Stdout))
		}
	}
	// Configure the mux.
	ocisvr.Mount(mux, ociServer)
	gcssvr.Mount(mux, gcsServer)

	// ** Mount health check handler **
	check := health.Handler(health.NewChecker())
	mux.Handle("GET", "/healthz", check)
	mux.Handle("GET", "/livez", check)

	// Wrap the multiplexer with additional middlewares. Middlewares mounted
	// here apply to all the service endpoints.
	var handler http.Handler = mux
	{
		if provider, ok := ociSvc.(ociRepoProvider); ok {
			handler = headOCIMiddleware(provider, logger)(handler)
		}
		access := log.New(os.Stdout, logger.Prefix(), logger.Flags())
		handler = httpmdlwr.Log(accessLogger(access, logger))(handler)
		handler = httpmdlwr.RequestID()(handler)
	}

	// Start HTTP server using default configuration, change the code to
	// configure the server as required by your service.
	srv := &http.Server{Addr: u.Host, Handler: handler, ReadHeaderTimeout: time.Second * 60}
	for _, m := range ociServer.Mounts {
		logger.Printf("HTTP %q mounted on %s %s", m.Method, m.Verb, m.Pattern)
	}
	for _, m := range gcsServer.Mounts {
		logger.Printf("HTTP %q mounted on %s %s", m.Method, m.Verb, m.Pattern)
	}

	(*wg).Add(1)
	go func() {
		defer (*wg).Done()

		// Start HTTP server in a separate goroutine.
		go func() {
			logger.Printf("HTTP server listening on %q", u.Host)
			errc <- srv.ListenAndServe()
		}()

		<-ctx.Done()
		logger.Printf("shutting down HTTP server at %q", u.Host)

		// Shutdown gracefully with a 30s timeout.
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()

		err := srv.Shutdown(ctx)
		if err != nil {
			logger.Printf("failed to shutdown: %v", err)
		}
	}()
}

// errorHandler returns a function that writes and logs the given error.
// The function also writes and logs the error unique ID so that it's possible
// to correlate.
func errorHandler(logger *log.Logger) func(context.Context, http.ResponseWriter, error) {
	return func(ctx context.Context, w http.ResponseWriter, err error) {
		id := ctx.Value(middleware.RequestIDKey).(string)
		_, _ = w.Write([]byte("[" + id + "] encoding: " + err.Error()))
		logger.Printf("[%s] ERROR: %s", id, err.Error())
	}
}

// headOCIMiddleware intercepts HEAD requests to /oci-file/{*repository} and
// checks file existence without downloading the blob, enabling wget --spider.
func headOCIMiddleware(provider ociRepoProvider, logger *log.Logger) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodHead {
				next.ServeHTTP(w, r)
				return
			}

			if !strings.HasPrefix(r.URL.Path, "/oci-file/") {
				next.ServeHTTP(w, r)
				return
			}

			repository := strings.TrimPrefix(r.URL.Path, "/oci-file/")
			if repository == "" {
				http.Error(w, "missing repository", http.StatusBadRequest)
				return
			}

			qp := r.URL.Query()
			tag := qp.Get("tag")
			if tag == "" {
				http.Error(w, "missing tag query parameter", http.StatusBadRequest)
				return
			}

			file := qp.Get("file")
			fileRegex := qp.Get("file_regex")

			repo, err := provider.GetTargetRepo(repository)
			if err != nil {
				logger.Printf("HEAD oci-file: getTargetRepo: %v", err)
				if errors.Is(err, ocisvc.ErrTargetNotAllowed) || errors.Is(err, ocisvc.ErrInvalidRepository) {
					http.Error(w, "repository is not allowed", http.StatusForbidden)
					return
				}
				http.Error(w, "failed to resolve repository", http.StatusInternalServerError)
				return
			}

			ctx := r.Context()
			var targetFile string

			if file != "" {
				targetFile = file
			} else if fileRegex != "" {
				pattern, err := regexp.Compile(fileRegex)
				if err != nil {
					http.Error(w, "invalid file_regex", http.StatusBadRequest)
					return
				}

				files, err := pkgoci.ListFiles(ctx, repo, tag)
				if err != nil {
					logger.Printf("HEAD oci-file: ListFiles: %v", err)
					http.Error(w, "failed to list files", http.StatusInternalServerError)
					return
				}

				for _, f := range files {
					if pattern.MatchString(f) {
						targetFile = f
						break
					}
				}

				if targetFile == "" {
					http.Error(w, "file not found", http.StatusNotFound)
					return
				}
			} else {
				http.Error(w, "missing file or file_regex parameter", http.StatusBadRequest)
				return
			}

			descriptor, err := pkgoci.FetchFileDescriptor(ctx, repo, tag, targetFile)
			if err != nil {
				logger.Printf("HEAD oci-file: FetchFileDescriptor: %v", err)
				http.Error(w, "file not found", http.StatusNotFound)
				return
			}

			w.Header().Set("Content-Disposition", attachment.ContentDisposition(targetFile))
			w.Header().Set("Content-Length", fmt.Sprintf("%d", descriptor.Size))
			w.Header().Set("Content-Type", "application/octet-stream")
			w.WriteHeader(http.StatusOK)
		})
	}
}

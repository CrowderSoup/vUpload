// Command vupload is the vUpload service and its admin commands.
//
//	vupload serve                 migrate, then serve on $LISTEN_ADDR (default :8080)
//	vupload migrate
//	vupload sweep                 remove pending uploads older than 24h now
//	vupload healthcheck           exit 0 if the local server is healthy (Docker HEALTHCHECK)
//	vupload apps list
//	vupload apps create NAME --max-file 25MiB --max-owner 1GiB --types a,b | --preset vtodo
//	vupload apps update NAME [--max-file …] [--max-owner …] [--types …|--preset …]
//	vupload apps rotate-key NAME
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"text/tabwriter"
	"time"

	"git.crowdersoup.com/CrowderSoup/vupload/internal/api"
	"git.crowdersoup.com/CrowderSoup/vupload/internal/blob"
	"git.crowdersoup.com/CrowderSoup/vupload/internal/db"
	"git.crowdersoup.com/CrowderSoup/vupload/internal/filetype"
	"git.crowdersoup.com/CrowderSoup/vupload/internal/telemetry"
)

// Presets are the agreed allowlists, so registering an app doesn't mean
// typing a dozen MIME types correctly.
var presets = map[string][]string{
	// vTodo attachments: images, PDF, text, Office/OpenDocument. No zip, no macros.
	"vtodo": filetype.Known,
}

func main() {
	if len(os.Args) < 2 {
		usage()
	}
	log := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	var err error
	switch os.Args[1] {
	case "serve":
		err = serve(ctx, log)
	case "migrate":
		err = withDB(ctx, func(d *db.DB) error { return d.Migrate(ctx) })
	case "sweep":
		err = withDB(ctx, func(d *db.DB) error {
			n, err := (&api.Server{DB: d, Blob: storeFromEnv(), Log: log}).Sweep(ctx)
			fmt.Printf("removed %d abandoned uploads\n", n)
			return err
		})
	case "healthcheck":
		err = healthcheck()
	case "apps":
		err = apps(ctx, os.Args[2:])
	default:
		usage()
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "vupload:", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: vupload serve|migrate|sweep|healthcheck|apps …")
	os.Exit(2)
}

func env(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func mustEnv(k string) string {
	v := os.Getenv(k)
	if v == "" {
		fmt.Fprintf(os.Stderr, "vupload: %s is not set\n", k)
		os.Exit(1)
	}
	return v
}

func withDB(ctx context.Context, fn func(*db.DB) error) error {
	opts := db.Options{}
	if p := os.Getenv("DATABASE_PORT"); p != "" {
		port, err := strconv.ParseUint(p, 10, 16)
		if err != nil {
			return fmt.Errorf("DATABASE_PORT: %w", err)
		}
		opts.Port = uint16(port)
	}
	if v := os.Getenv("PGBOUNCER"); v != "" {
		on, err := strconv.ParseBool(v)
		if err != nil {
			return fmt.Errorf("PGBOUNCER: %w", err)
		}
		opts.PgBouncer = &on
	}
	d, err := db.Open(ctx, mustEnv("DATABASE_URL"), opts)
	if err != nil {
		return err
	}
	defer d.Close()
	return fn(d)
}

func storeFromEnv() blob.Store {
	return blob.NewS3(
		env("SPACES_ENDPOINT", "https://sfo3.digitaloceanspaces.com"),
		env("SPACES_REGION", "sfo3"),
		mustEnv("SPACES_ACCESS_KEY_ID"),
		mustEnv("SPACES_SECRET_ACCESS_KEY"),
		env("SPACES_BUCKET", "crowdersoup-vupload"),
	)
}

func serve(ctx context.Context, log *slog.Logger) error {
	return withDB(ctx, func(d *db.DB) error {
		if err := d.Migrate(ctx); err != nil {
			return fmt.Errorf("migrate: %w", err)
		}
		telemetry.Start(log)
		defer telemetry.Flush()
		s := &api.Server{
			DB:             d,
			Blob:           telemetry.Store(storeFromEnv()),
			Log:            log,
			SweepHeartbeat: os.Getenv("HEARTBEAT_SWEEP_URL"),
		}
		go s.RunSweeper(ctx, 15*time.Minute)

		addr := env("LISTEN_ADDR", ":8080")
		srv := &http.Server{
			Addr:              addr,
			Handler:           s.Handler(),
			ReadHeaderTimeout: 5 * time.Second,
			ReadTimeout:       15 * time.Second,
			WriteTimeout:      60 * time.Second,
			IdleTimeout:       90 * time.Second,
		}
		errc := make(chan error, 1)
		go func() { errc <- srv.ListenAndServe() }()
		log.Info("vupload listening", "addr", addr)
		select {
		case err := <-errc:
			return err
		case <-ctx.Done():
		}
		shutdown, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		return srv.Shutdown(shutdown)
	})
}

func healthcheck() error {
	port := strings.TrimPrefix(env("LISTEN_ADDR", ":8080"), ":")
	client := &http.Client{Timeout: 3 * time.Second}
	resp, err := client.Get("http://127.0.0.1:" + port + "/healthz")
	if err != nil {
		return err
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("healthz returned %d", resp.StatusCode)
	}
	return nil
}

// --- apps --------------------------------------------------------------------

type appFlags struct {
	fs                *flag.FlagSet
	maxFile, maxOwner string
	types, preset     string
}

func newAppFlags(name string) *appFlags {
	f := &appFlags{fs: flag.NewFlagSet(name, flag.ContinueOnError)}
	f.fs.StringVar(&f.maxFile, "max-file", "", "per-file limit, e.g. 25MiB")
	f.fs.StringVar(&f.maxOwner, "max-owner", "", "per-owner total, e.g. 1GiB")
	f.fs.StringVar(&f.types, "types", "", "comma-separated content types")
	f.fs.StringVar(&f.preset, "preset", "", "a named type list: vtodo")
	return f
}

// parse accepts NAME before or after the flags.
func (f *appFlags) parse(args []string) (string, error) {
	var name string
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		name, args = args[0], args[1:]
	}
	if err := f.fs.Parse(args); err != nil {
		return "", err
	}
	if name == "" && f.fs.NArg() > 0 {
		name = f.fs.Arg(0)
	}
	if name == "" {
		return "", errors.New("app name is required")
	}
	return name, nil
}

func (f *appFlags) typeList() ([]string, error) {
	if f.preset != "" && f.types != "" {
		return nil, errors.New("use --types or --preset, not both")
	}
	if f.preset != "" {
		t, ok := presets[f.preset]
		if !ok {
			return nil, fmt.Errorf("unknown preset %q", f.preset)
		}
		return t, nil
	}
	if f.types == "" {
		return nil, nil
	}
	var out []string
	for _, t := range strings.Split(f.types, ",") {
		t = filetype.Normalize(t)
		if !filetype.IsKnown(t) {
			return nil, fmt.Errorf("vUpload can't verify %q; known types: %s", t, strings.Join(filetype.Known, ", "))
		}
		out = append(out, t)
	}
	return out, nil
}

func apps(ctx context.Context, args []string) error {
	if len(args) == 0 {
		return errors.New("usage: vupload apps list|create|update|rotate-key")
	}
	return withDB(ctx, func(d *db.DB) error {
		if err := d.Migrate(ctx); err != nil {
			return err
		}
		switch args[0] {
		case "list":
			list, err := d.ListApps(ctx)
			if err != nil {
				return err
			}
			tw := tabwriter.NewWriter(os.Stdout, 0, 4, 2, ' ', 0)
			fmt.Fprintln(tw, "NAME\tMAX FILE\tMAX OWNER\tTYPES\tKEY ROTATED")
			for _, a := range list {
				fmt.Fprintf(tw, "%s\t%s\t%s\t%d\t%s\n", a.Name, formatBytes(a.MaxFileBytes), formatBytes(a.MaxOwnerBytes),
					len(a.AllowedTypes), a.KeyRotatedAt.Format(time.RFC3339))
			}
			return tw.Flush()

		case "create":
			f := newAppFlags("create")
			name, err := f.parse(args[1:])
			if err != nil {
				return err
			}
			types, err := f.typeList()
			if err != nil {
				return err
			}
			if len(types) == 0 || f.maxFile == "" || f.maxOwner == "" {
				return errors.New("create needs --max-file, --max-owner, and --types or --preset")
			}
			maxFile, err := parseBytes(f.maxFile)
			if err != nil {
				return err
			}
			maxOwner, err := parseBytes(f.maxOwner)
			if err != nil {
				return err
			}
			_, key, err := d.CreateApp(ctx, db.App{Name: name, MaxFileBytes: maxFile, MaxOwnerBytes: maxOwner, AllowedTypes: types})
			if err != nil {
				return err
			}
			fmt.Fprintf(os.Stderr, "Created app %q. Its key is shown once; store it in the app's secrets now:\n", name)
			fmt.Println(key)
			return nil

		case "update":
			f := newAppFlags("update")
			name, err := f.parse(args[1:])
			if err != nil {
				return err
			}
			a, err := d.AppByName(ctx, name)
			if err != nil {
				return err
			}
			if f.maxFile != "" {
				if a.MaxFileBytes, err = parseBytes(f.maxFile); err != nil {
					return err
				}
			}
			if f.maxOwner != "" {
				if a.MaxOwnerBytes, err = parseBytes(f.maxOwner); err != nil {
					return err
				}
			}
			types, err := f.typeList()
			if err != nil {
				return err
			}
			if types != nil {
				a.AllowedTypes = types
			}
			if err := d.UpdateApp(ctx, a); err != nil {
				return err
			}
			fmt.Printf("updated %s: max file %s, max owner %s, %d types\n", a.Name, formatBytes(a.MaxFileBytes), formatBytes(a.MaxOwnerBytes), len(a.AllowedTypes))
			return nil

		case "rotate-key":
			if len(args) != 2 {
				return errors.New("usage: vupload apps rotate-key NAME")
			}
			key, err := d.RotateKey(ctx, args[1])
			if err != nil {
				return err
			}
			fmt.Fprintf(os.Stderr, "Rotated %q's key. The old key no longer works; update the app's secrets and redeploy it:\n", args[1])
			fmt.Println(key)
			return nil
		}
		return fmt.Errorf("unknown apps command %q", args[0])
	})
}

var units = []struct {
	suffix string
	n      int64
}{{"GiB", 1 << 30}, {"MiB", 1 << 20}, {"KiB", 1 << 10}, {"GB", 1 << 30}, {"MB", 1 << 20}, {"KB", 1 << 10}, {"B", 1}}

// parseBytes reads "25MiB", "1GiB", "512KB" (K/M/G are always binary) or a plain number.
func parseBytes(s string) (int64, error) {
	s = strings.TrimSpace(s)
	for _, u := range units {
		if num, ok := strings.CutSuffix(s, u.suffix); ok {
			n, err := strconv.ParseInt(strings.TrimSpace(num), 10, 64)
			if err != nil || n <= 0 {
				return 0, fmt.Errorf("invalid size %q", s)
			}
			return n * u.n, nil
		}
	}
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil || n <= 0 {
		return 0, fmt.Errorf("invalid size %q", s)
	}
	return n, nil
}

func formatBytes(n int64) string {
	for _, u := range units[:3] {
		if n >= u.n && n%u.n == 0 {
			return fmt.Sprintf("%d%s", n/u.n, u.suffix)
		}
	}
	return fmt.Sprintf("%dB", n)
}

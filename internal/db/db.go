// Package db holds vUpload's records: apps and files.
package db

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"embed"
	"encoding/base64"
	"errors"
	"fmt"
	"io/fs"
	"sort"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"git.crowdersoup.com/CrowderSoup/vupload/internal/telemetry"
)

var (
	ErrNotFound      = errors.New("not found")
	ErrQuotaExceeded = errors.New("owner storage limit exceeded")
	ErrExists        = errors.New("already exists")
)

//go:embed migrations/*.sql
var migrations embed.FS

// DB wraps the pool.
type DB struct {
	Pool *pgxpool.Pool
	// direct is the same server and login without the PgBouncer pool, for
	// what needs a session of its own (Migrate's advisory lock).
	direct *pgx.ConnConfig
}

// Options moves the connection onto DigitalOcean's PgBouncer pool.
type Options struct {
	// Port replaces the URL's port: 25061 is the pool, named after its
	// database, with the same login (crowder-cloud's docs/database-users.md).
	Port uint16
	// PgBouncer turns off what transaction mode can't carry between
	// transactions: named prepared statements. Defaults to Port == 25061.
	PgBouncer *bool
}

// Open connects and checks the connection.
func Open(ctx context.Context, url string, opts Options) (*DB, error) {
	cfg, err := pgxpool.ParseConfig(url)
	if err != nil {
		return nil, err
	}
	direct := cfg.ConnConfig.Copy()
	if opts.Port != 0 {
		cfg.ConnConfig.Port = opts.Port
	}
	pgbouncer := cfg.ConnConfig.Port == 25061
	if opts.PgBouncer != nil {
		pgbouncer = *opts.PgBouncer
	}
	if pgbouncer {
		// Exec sends each query unnamed, describe and execute in one round
		// trip, so PgBouncer can't split them across server connections.
		cfg.ConnConfig.DefaultQueryExecMode = pgx.QueryExecModeExec
		if direct.Port == 25061 {
			direct.Port = 25060
		}
	}
	// The managed cluster has about 22 connections for every app on it, and
	// vUpload is light traffic. Hold few, and give idle ones back quickly so a
	// burst here can't starve the other apps. pool_max_conns in the URL wins.
	if !strings.Contains(url, "pool_max_conns") {
		cfg.MaxConns = 3
	}
	cfg.MinConns = 0
	// A span per query in the request's GlitchTip trace (none outside one).
	cfg.ConnConfig.Tracer = telemetry.QueryTracer{}
	cfg.MaxConnIdleTime = 2 * time.Minute
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, err
	}
	if err := pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, err
	}
	return &DB{Pool: pool, direct: direct}, nil
}

func (d *DB) Close() { d.Pool.Close() }

// migrateLock is a fixed advisory lock id so two containers booting during a
// deploy don't migrate at once.
const migrateLock = 7_461_002

// Migrate applies every embedded migration that hasn't run yet. It runs on a
// direct connection of its own: the advisory lock belongs to a session, which
// PgBouncer's transaction mode doesn't keep.
func (d *DB) Migrate(ctx context.Context) error {
	conn, err := pgx.ConnectConfig(ctx, d.direct)
	if err != nil {
		return err
	}
	defer conn.Close(context.WithoutCancel(ctx))
	if _, err := conn.Exec(ctx, `SELECT pg_advisory_lock($1)`, migrateLock); err != nil {
		return err
	}
	defer conn.Exec(context.WithoutCancel(ctx), `SELECT pg_advisory_unlock($1)`, migrateLock)

	if _, err := conn.Exec(ctx, `CREATE TABLE IF NOT EXISTS schema_migrations (
		version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())`); err != nil {
		return err
	}
	names, err := fs.Glob(migrations, "migrations/*.sql")
	if err != nil {
		return err
	}
	sort.Strings(names)
	for _, name := range names {
		version := strings.TrimSuffix(strings.TrimPrefix(name, "migrations/"), ".sql")
		var done bool
		if err := conn.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE version = $1)`, version).Scan(&done); err != nil {
			return err
		}
		if done {
			continue
		}
		sql, err := migrations.ReadFile(name)
		if err != nil {
			return err
		}
		err = pgx.BeginFunc(ctx, conn, func(tx pgx.Tx) error {
			if _, err := tx.Exec(ctx, string(sql)); err != nil {
				return fmt.Errorf("migration %s: %w", version, err)
			}
			_, err := tx.Exec(ctx, `INSERT INTO schema_migrations (version) VALUES ($1)`, version)
			return err
		})
		if err != nil {
			return err
		}
	}
	return nil
}

// App is a calling application.
type App struct {
	ID            int64
	Name          string
	MaxFileBytes  int64
	MaxOwnerBytes int64
	AllowedTypes  []string
	CreatedAt     time.Time
	KeyRotatedAt  time.Time
}

func (a *App) Allows(contentType string) bool {
	for _, t := range a.AllowedTypes {
		if t == contentType {
			return true
		}
	}
	return false
}

// HashKey is how keys are looked up. Keys are 32 random bytes, so a plain
// sha256 is enough; there is nothing to brute-force.
func HashKey(key string) []byte {
	h := sha256.Sum256([]byte(key))
	return h[:]
}

func newKey(app string) (string, error) {
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return "vu_" + app + "_" + base64.RawURLEncoding.EncodeToString(b), nil
}

const appCols = `id, name, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at`

func scanApp(row pgx.Row) (*App, error) {
	var a App
	err := row.Scan(&a.ID, &a.Name, &a.MaxFileBytes, &a.MaxOwnerBytes, &a.AllowedTypes, &a.CreatedAt, &a.KeyRotatedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	return &a, err
}

// AppByKey finds the app a bearer key belongs to.
func (d *DB) AppByKey(ctx context.Context, key string) (*App, error) {
	return scanApp(d.Pool.QueryRow(ctx, `SELECT `+appCols+` FROM apps WHERE key_hash = $1`, HashKey(key)))
}

func (d *DB) AppByName(ctx context.Context, name string) (*App, error) {
	return scanApp(d.Pool.QueryRow(ctx, `SELECT `+appCols+` FROM apps WHERE name = $1`, name))
}

func (d *DB) ListApps(ctx context.Context) ([]*App, error) {
	rows, err := d.Pool.Query(ctx, `SELECT `+appCols+` FROM apps ORDER BY name`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var apps []*App
	for rows.Next() {
		a, err := scanApp(rows)
		if err != nil {
			return nil, err
		}
		apps = append(apps, a)
	}
	return apps, rows.Err()
}

// CreateApp registers an app and returns its key. The key is shown once.
func (d *DB) CreateApp(ctx context.Context, a App) (*App, string, error) {
	key, err := newKey(a.Name)
	if err != nil {
		return nil, "", err
	}
	created, err := scanApp(d.Pool.QueryRow(ctx, `
		INSERT INTO apps (name, key_hash, max_file_bytes, max_owner_bytes, allowed_types)
		VALUES ($1, $2, $3, $4, $5) RETURNING `+appCols,
		a.Name, HashKey(key), a.MaxFileBytes, a.MaxOwnerBytes, a.AllowedTypes))
	var pgErr *pgconn.PgError
	if errors.As(err, &pgErr) && pgErr.Code == "23505" {
		return nil, "", ErrExists
	}
	if err != nil {
		return nil, "", err
	}
	return created, key, nil
}

// UpdateApp changes limits and the allowlist.
func (d *DB) UpdateApp(ctx context.Context, a *App) error {
	tag, err := d.Pool.Exec(ctx, `UPDATE apps SET max_file_bytes = $2, max_owner_bytes = $3, allowed_types = $4 WHERE id = $1`,
		a.ID, a.MaxFileBytes, a.MaxOwnerBytes, a.AllowedTypes)
	if err == nil && tag.RowsAffected() == 0 {
		return ErrNotFound
	}
	return err
}

// RotateKey replaces an app's key. The old one stops working immediately.
func (d *DB) RotateKey(ctx context.Context, name string) (string, error) {
	key, err := newKey(name)
	if err != nil {
		return "", err
	}
	tag, err := d.Pool.Exec(ctx, `UPDATE apps SET key_hash = $2, key_rotated_at = now() WHERE name = $1`, name, HashKey(key))
	if err != nil {
		return "", err
	}
	if tag.RowsAffected() == 0 {
		return "", ErrNotFound
	}
	return key, nil
}

// File is one stored object.
type File struct {
	ID          string     `json:"id"`
	AppID       int64      `json:"-"`
	AppName     string     `json:"-"`
	Owner       string     `json:"owner"`
	Filename    string     `json:"filename"`
	ContentType string     `json:"content_type"`
	Size        int64      `json:"size"`
	Status      string     `json:"status"`
	CreatedAt   time.Time  `json:"created_at"`
	CompletedAt *time.Time `json:"completed_at"`
}

// Key is the object key. Never derived from anything a user typed.
func (f *File) Key() string { return f.AppName + "/" + f.ID }

const fileCols = `f.id::text, f.app_id, a.name, f.owner, f.filename, f.content_type, f.size, f.status, f.created_at, f.completed_at`

func scanFile(row pgx.Row) (*File, error) {
	var f File
	err := row.Scan(&f.ID, &f.AppID, &f.AppName, &f.Owner, &f.Filename, &f.ContentType, &f.Size, &f.Status, &f.CreatedAt, &f.CompletedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrNotFound
	}
	return &f, err
}

// CreatePending reserves size bytes for owner and returns a pending file.
// An advisory lock per (app, owner) makes the check-then-insert atomic, so two
// uploads at once can't both slip under the limit.
func (d *DB) CreatePending(ctx context.Context, app *App, owner, filename, contentType string, size int64) (*File, error) {
	var f *File
	err := pgx.BeginFunc(ctx, d.Pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock($1::int, hashtext($2))`, int32(app.ID), owner); err != nil {
			return err
		}
		var used int64
		if err := tx.QueryRow(ctx, `SELECT COALESCE(SUM(size), 0) FROM files WHERE app_id = $1 AND owner = $2`, app.ID, owner).Scan(&used); err != nil {
			return err
		}
		if used+size > app.MaxOwnerBytes {
			return ErrQuotaExceeded
		}
		var err error
		f, err = scanFile(tx.QueryRow(ctx, `
			WITH f AS (
				INSERT INTO files (app_id, owner, filename, content_type, size)
				VALUES ($1, $2, $3, $4, $5) RETURNING *
			)
			SELECT `+fileCols+` FROM f JOIN apps a ON a.id = f.app_id`,
			app.ID, owner, filename, contentType, size))
		return err
	})
	return f, err
}

// GetFile returns a file only if it belongs to app.
func (d *DB) GetFile(ctx context.Context, app *App, id string) (*File, error) {
	return scanFile(d.Pool.QueryRow(ctx, `SELECT `+fileCols+` FROM files f JOIN apps a ON a.id = f.app_id
		WHERE f.id = $1::uuid AND f.app_id = $2`, id, app.ID))
}

// LockFile is GetFile inside tx, holding the row until tx ends.
func LockFile(ctx context.Context, tx pgx.Tx, app *App, id string) (*File, error) {
	return scanFile(tx.QueryRow(ctx, `SELECT `+fileCols+` FROM files f JOIN apps a ON a.id = f.app_id
		WHERE f.id = $1::uuid AND f.app_id = $2 FOR UPDATE OF f`, id, app.ID))
}

func MarkReady(ctx context.Context, tx pgx.Tx, f *File) error {
	return tx.QueryRow(ctx, `UPDATE files SET status = 'ready', completed_at = now() WHERE id = $1::uuid
		RETURNING status, completed_at`, f.ID).Scan(&f.Status, &f.CompletedAt)
}

func DeleteFileTx(ctx context.Context, tx pgx.Tx, id string) error {
	_, err := tx.Exec(ctx, `DELETE FROM files WHERE id = $1::uuid`, id)
	return err
}

func (d *DB) DeleteFileRow(ctx context.Context, id string) error {
	_, err := d.Pool.Exec(ctx, `DELETE FROM files WHERE id = $1::uuid`, id)
	return err
}

// Usage is what an owner has stored for one app. Bytes counts pending
// uploads too, since they're reserved against the limit.
type Usage struct {
	Bytes      int64 `json:"bytes"`
	Files      int64 `json:"files"`
	LimitBytes int64 `json:"limit_bytes"`
}

func (d *DB) Usage(ctx context.Context, app *App, owner string) (Usage, error) {
	u := Usage{LimitBytes: app.MaxOwnerBytes}
	err := d.Pool.QueryRow(ctx, `SELECT COALESCE(SUM(size), 0), COUNT(*) FILTER (WHERE status = 'ready')
		FROM files WHERE app_id = $1 AND owner = $2`, app.ID, owner).Scan(&u.Bytes, &u.Files)
	return u, err
}

// OwnerFiles returns up to limit of an owner's files, any status.
func (d *DB) OwnerFiles(ctx context.Context, app *App, owner string, limit int) ([]*File, error) {
	return d.files(ctx, `SELECT `+fileCols+` FROM files f JOIN apps a ON a.id = f.app_id
		WHERE f.app_id = $1 AND f.owner = $2 ORDER BY f.created_at LIMIT $3`, app.ID, owner, limit)
}

// StalePending returns up to limit pending files created before cutoff, any app.
func (d *DB) StalePending(ctx context.Context, cutoff time.Time, limit int) ([]*File, error) {
	return d.files(ctx, `SELECT `+fileCols+` FROM files f JOIN apps a ON a.id = f.app_id
		WHERE f.status = 'pending' AND f.created_at < $1 ORDER BY f.created_at LIMIT $2`, cutoff, limit)
}

func (d *DB) files(ctx context.Context, sql string, args ...any) ([]*File, error) {
	rows, err := d.Pool.Query(ctx, sql, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []*File
	for rows.Next() {
		f, err := scanFile(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, f)
	}
	return out, rows.Err()
}

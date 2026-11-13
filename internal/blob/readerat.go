package blob

import (
	"context"
	"errors"
	"io"
)

// ErrTooManyReads stops a check that keeps asking for more of the object
// (say, a ZIP with a huge central directory) from fetching the whole file
// in small pieces.
var ErrTooManyReads = errors.New("object needs too many reads to check")

const blockSize = 64 << 10

// ReaderAt reads an object with ranged GETs, in 64 KiB blocks it keeps, so
// archive/zip can walk an Office file's directory without downloading it.
type ReaderAt struct {
	ctx      context.Context
	store    Store
	key      string
	size     int64
	maxReads int
	reads    int
	blocks   map[int64][]byte
}

// NewReaderAt reads key, whose size is already known from HEAD, with at most
// maxReads ranged GETs.
func NewReaderAt(ctx context.Context, store Store, key string, size int64, maxReads int) *ReaderAt {
	return &ReaderAt{ctx: ctx, store: store, key: key, size: size, maxReads: maxReads, blocks: map[int64][]byte{}}
}

func (r *ReaderAt) Size() int64 { return r.size }

func (r *ReaderAt) ReadAt(p []byte, off int64) (int, error) {
	if off < 0 {
		return 0, errors.New("negative offset")
	}
	n := 0
	for n < len(p) {
		pos := off + int64(n)
		if pos >= r.size {
			return n, io.EOF
		}
		b, err := r.block(pos / blockSize)
		if err != nil {
			return n, err
		}
		inBlock := pos % blockSize
		if inBlock >= int64(len(b)) {
			return n, io.ErrUnexpectedEOF
		}
		n += copy(p[n:], b[inBlock:])
	}
	return n, nil
}

func (r *ReaderAt) block(i int64) ([]byte, error) {
	if b, ok := r.blocks[i]; ok {
		return b, nil
	}
	if r.reads >= r.maxReads {
		return nil, ErrTooManyReads
	}
	r.reads++
	b, err := r.store.ReadRange(r.ctx, r.key, i*blockSize, blockSize)
	if err != nil {
		return nil, err
	}
	r.blocks[i] = b
	return b, nil
}

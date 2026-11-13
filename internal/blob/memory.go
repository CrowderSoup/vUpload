package blob

import (
	"context"
	"fmt"
	"net/url"
	"sync"
	"time"
)

// Memory is an in-process Store for tests. Put stands in for the device's PUT.
type Memory struct {
	mu      sync.Mutex
	objects map[string]memObject
	// Reads counts ReadRange calls, so tests can see how much a check fetched.
	Reads int
}

type memObject struct {
	data        []byte
	contentType string
}

func NewMemory() *Memory { return &Memory{objects: map[string]memObject{}} }

// Put stores an object as if a device had uploaded it.
func (m *Memory) Put(key, contentType string, data []byte) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.objects[key] = memObject{data: append([]byte(nil), data...), contentType: contentType}
}

// Has reports whether key exists.
func (m *Memory) Has(key string) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	_, ok := m.objects[key]
	return ok
}

// Len is the number of stored objects.
func (m *Memory) Len() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.objects)
}

func (m *Memory) PresignPut(_ context.Context, key, contentType string, size int64, ttl time.Duration) (string, error) {
	return fmt.Sprintf("https://bucket.test/%s?op=put&type=%s&size=%d&ttl=%d", key, url.QueryEscape(contentType), size, int(ttl.Seconds())), nil
}

func (m *Memory) PresignGet(_ context.Context, key string, ttl time.Duration, contentType, disposition string) (string, error) {
	return fmt.Sprintf("https://bucket.test/%s?op=get&type=%s&disposition=%s&ttl=%d", key, url.QueryEscape(contentType), url.QueryEscape(disposition), int(ttl.Seconds())), nil
}

func (m *Memory) Head(_ context.Context, key string) (Object, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	o, ok := m.objects[key]
	if !ok {
		return Object{}, ErrNotFound
	}
	return Object{Size: int64(len(o.data)), ContentType: o.contentType}, nil
}

func (m *Memory) ReadRange(_ context.Context, key string, off, n int64) ([]byte, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.Reads++
	o, ok := m.objects[key]
	if !ok {
		return nil, ErrNotFound
	}
	size := int64(len(o.data))
	if off >= size {
		return nil, nil
	}
	end := min(off+n, size)
	return append([]byte(nil), o.data[off:end]...), nil
}

func (m *Memory) Delete(_ context.Context, key string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.objects, key)
	return nil
}

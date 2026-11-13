// Package filetype knows every content type vUpload can verify, and checks
// that an uploaded object's bytes really are what the device declared.
//
// The Content-Type a device sends is only a claim (Spaces pins it to the
// signed value, nothing more). Check reads the first bytes, or for Office
// documents the ZIP directory and one small part, so a renamed executable or
// a plain zip can't pass as a PDF or a .docx.
package filetype

import (
	"archive/zip"
	"bytes"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"unicode/utf8"
)

// ErrMismatch means the bytes aren't the declared type.
var ErrMismatch = errors.New("content does not match its declared type")

const (
	docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
	xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
	pptx = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
	odt  = "application/vnd.oasis.opendocument.text"
	ods  = "application/vnd.oasis.opendocument.spreadsheet"
	odp  = "application/vnd.oasis.opendocument.presentation"
)

// Known is every type vUpload can check. An app's allowlist is a subset.
var Known = []string{
	"image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif",
	"application/pdf",
	"text/plain", "text/markdown", "text/csv",
	docx, xlsx, pptx,
	odt, ods, odp,
}

// IsKnown reports whether vUpload can check t.
func IsKnown(t string) bool { return slices.Contains(Known, t) }

// Inline is the only set served with Content-Disposition: inline. Raster
// images only: never SVG, HTML, PDF or text, which a browser would render
// or run. HEIC is left out because most browsers can't show it.
func Inline(t string) bool {
	switch t {
	case "image/jpeg", "image/png", "image/webp", "image/gif":
		return true
	}
	return false
}

// IsText reports whether t is served with charset=utf-8.
func IsText(t string) bool { return strings.HasPrefix(t, "text/") }

// Normalize lowercases a declared type and drops parameters
// ("Text/Plain; charset=utf-8" → "text/plain").
func Normalize(t string) string {
	if i := strings.IndexByte(t, ';'); i >= 0 {
		t = t[:i]
	}
	return strings.ToLower(strings.TrimSpace(t))
}

// textPrefix is how much of a text file is checked. Enough to catch a binary
// renamed .txt; the rest is never interpreted by vUpload or served inline.
const textPrefix = 64 << 10

// Check reads r (size bytes) and returns ErrMismatch (wrapped, with a reason)
// unless it is a valid file of type t. Other errors are read failures.
func Check(t string, r io.ReaderAt, size int64) error {
	switch t {
	case docx:
		return checkOOXML(r, size, "word/document.xml", "wordprocessingml.document.main+xml")
	case xlsx:
		return checkOOXML(r, size, "xl/workbook.xml", "spreadsheetml.sheet.main+xml")
	case pptx:
		return checkOOXML(r, size, "ppt/presentation.xml", "presentationml.presentation.main+xml")
	case odt, ods, odp:
		return checkODF(r, size, t)
	}

	head, err := readHead(r, size, min(size, textPrefix))
	if err != nil {
		return err
	}
	switch t {
	case "image/png":
		return want(bytes.HasPrefix(head, []byte("\x89PNG\r\n\x1a\n")), "not a PNG")
	case "image/jpeg":
		return want(bytes.HasPrefix(head, []byte{0xFF, 0xD8, 0xFF}), "not a JPEG")
	case "image/gif":
		return want(bytes.HasPrefix(head, []byte("GIF87a")) || bytes.HasPrefix(head, []byte("GIF89a")), "not a GIF")
	case "image/webp":
		return want(len(head) >= 12 && string(head[:4]) == "RIFF" && string(head[8:12]) == "WEBP", "not a WebP image")
	case "image/heic", "image/heif":
		return want(isHEIF(head), "not a HEIC/HEIF image")
	case "application/pdf":
		// The spec allows the header anywhere in the first 1024 bytes.
		return want(bytes.Contains(head[:min(len(head), 1024)], []byte("%PDF-")), "not a PDF")
	case "text/plain", "text/markdown", "text/csv":
		return checkText(head, size > int64(len(head)))
	}
	return fmt.Errorf("%w: vUpload can't check %s", ErrMismatch, t)
}

func want(ok bool, reason string) error {
	if ok {
		return nil
	}
	return fmt.Errorf("%w: %s", ErrMismatch, reason)
}

func readHead(r io.ReaderAt, size, n int64) ([]byte, error) {
	buf := make([]byte, n)
	got, err := r.ReadAt(buf, 0)
	if err != nil && !(errors.Is(err, io.EOF) && int64(got) == n) {
		if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
			return nil, fmt.Errorf("%w: file is shorter than its size (%d of %d bytes)", ErrMismatch, got, size)
		}
		return nil, err
	}
	return buf[:got], nil
}

// HEIF: an ISO-BMFF "ftyp" box whose major or a compatible brand is HEIF.
func isHEIF(b []byte) bool {
	if len(b) < 12 || string(b[4:8]) != "ftyp" {
		return false
	}
	boxLen := int(b[0])<<24 | int(b[1])<<16 | int(b[2])<<8 | int(b[3])
	if boxLen < 16 || boxLen > len(b) {
		boxLen = min(len(b), 64)
	}
	brands := map[string]bool{"heic": true, "heix": true, "hevc": true, "hevx": true, "heim": true, "heis": true, "mif1": true, "msf1": true}
	if brands[string(b[8:12])] {
		return true
	}
	for i := 16; i+4 <= boxLen; i += 4 {
		if brands[string(b[i:i+4])] {
			return true
		}
	}
	return false
}

// Text must be UTF-8 (a BOM is fine) with no NUL bytes. truncated means b is
// a prefix, so a character cut off at the end isn't an error.
func checkText(b []byte, truncated bool) error {
	if bytes.IndexByte(b, 0) >= 0 {
		return fmt.Errorf("%w: text contains NUL bytes", ErrMismatch)
	}
	if truncated {
		// Drop a trailing partial character (at most 3 bytes).
		for i := 1; i <= 3 && i <= len(b); i++ {
			if utf8.RuneStart(b[len(b)-i]) {
				if !utf8.FullRune(b[len(b)-i:]) {
					b = b[:len(b)-i]
				}
				break
			}
		}
	}
	return want(utf8.Valid(b), "text is not UTF-8")
}

// maxPart caps how much of one ZIP member is decompressed.
const maxPart = 1 << 20

func openZip(r io.ReaderAt, size int64) (*zip.Reader, error) {
	zr, err := zip.NewReader(r, size)
	if err != nil {
		if errors.Is(err, zip.ErrFormat) || errors.Is(err, zip.ErrInsecurePath) || errors.Is(err, io.ErrUnexpectedEOF) {
			return nil, fmt.Errorf("%w: not a valid document archive (%v)", ErrMismatch, err)
		}
		return nil, err
	}
	return zr, nil
}

func readPart(f *zip.File) ([]byte, error) {
	rc, err := f.Open()
	if err != nil {
		return nil, fmt.Errorf("%w: unreadable %s (%v)", ErrMismatch, f.Name, err)
	}
	defer rc.Close()
	b, err := io.ReadAll(io.LimitReader(rc, maxPart+1))
	if err != nil {
		return nil, fmt.Errorf("%w: unreadable %s (%v)", ErrMismatch, f.Name, err)
	}
	if len(b) > maxPart {
		return nil, fmt.Errorf("%w: %s is too large", ErrMismatch, f.Name)
	}
	return b, nil
}

// OOXML (docx/xlsx/pptx): a ZIP with [Content_Types].xml naming the expected
// main part, that part present, and no VBA project (macro-enabled formats are
// refused even when renamed).
func checkOOXML(r io.ReaderAt, size int64, mainPart, mainType string) error {
	zr, err := openZip(r, size)
	if err != nil {
		return err
	}
	var types *zip.File
	hasMain := false
	for _, f := range zr.File {
		name := strings.ToLower(f.Name)
		switch {
		case f.Name == "[Content_Types].xml":
			types = f
		case f.Name == mainPart:
			hasMain = true
		case strings.HasSuffix(name, "vbaproject.bin"), strings.HasSuffix(name, "vbadata.xml"):
			return fmt.Errorf("%w: document contains macros", ErrMismatch)
		}
	}
	if types == nil || !hasMain {
		return fmt.Errorf("%w: not an Office document of this type", ErrMismatch)
	}
	ct, err := readPart(types)
	if err != nil {
		return err
	}
	s := strings.ToLower(string(ct))
	if strings.Contains(s, "macroenabled") || strings.Contains(s, "vbaproject") {
		return fmt.Errorf("%w: document contains macros", ErrMismatch)
	}
	return want(strings.Contains(s, mainType), "not an Office document of this type")
}

// ODF (odt/ods/odp): a ZIP whose "mimetype" member is exactly the declared
// type, with no Basic or script macros.
func checkODF(r io.ReaderAt, size int64, t string) error {
	zr, err := openZip(r, size)
	if err != nil {
		return err
	}
	var mt *zip.File
	for _, f := range zr.File {
		if f.Name == "mimetype" {
			mt = f
		}
		if strings.HasPrefix(f.Name, "Basic/") || strings.HasPrefix(f.Name, "Scripts/") {
			return fmt.Errorf("%w: document contains macros", ErrMismatch)
		}
	}
	if mt == nil {
		return fmt.Errorf("%w: not an OpenDocument file", ErrMismatch)
	}
	b, err := readPart(mt)
	if err != nil {
		return err
	}
	return want(strings.TrimSpace(string(b)) == t, "not an OpenDocument file of this type")
}

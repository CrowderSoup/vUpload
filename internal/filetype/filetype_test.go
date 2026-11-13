package filetype

import (
	"archive/zip"
	"bytes"
	"errors"
	"strings"
	"testing"
)

func zipOf(t *testing.T, files map[string]string, order ...string) []byte {
	t.Helper()
	var buf bytes.Buffer
	w := zip.NewWriter(&buf)
	if len(order) == 0 {
		for name := range files {
			order = append(order, name)
		}
	}
	for _, name := range order {
		f, err := w.Create(name)
		if err != nil {
			t.Fatal(err)
		}
		f.Write([]byte(files[name]))
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

// docxFile builds a minimal .docx.
func docxFile(t *testing.T, extra map[string]string) []byte {
	files := map[string]string{
		"[Content_Types].xml": `<Types><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>`,
		"word/document.xml":   "<w:document/>",
	}
	for k, v := range extra {
		files[k] = v
	}
	return zipOf(t, files)
}

func check(t string, b []byte) error { return Check(t, bytes.NewReader(b), int64(len(b))) }

func TestCheck(t *testing.T) {
	png := append([]byte("\x89PNG\r\n\x1a\n"), make([]byte, 20)...)
	heic := append([]byte{0, 0, 0, 24}, []byte("ftypheic\x00\x00\x00\x00mif1heic")...)
	heicCompat := append([]byte{0, 0, 0, 20}, []byte("ftypavif\x00\x00\x00\x00mif1")...)
	webp := []byte("RIFF\x10\x00\x00\x00WEBPVP8 ")
	xlsxFile := zipOf(t, map[string]string{
		"[Content_Types].xml": `spreadsheetml.sheet.main+xml`,
		"xl/workbook.xml":     "<workbook/>",
	})
	odtFile := zipOf(t, map[string]string{"mimetype": odt, "content.xml": "<x/>"}, "mimetype", "content.xml")

	cases := []struct {
		name, typ string
		data      []byte
		ok        bool
	}{
		{"png", "image/png", png, true},
		{"png declared jpeg", "image/jpeg", png, false},
		{"jpeg", "image/jpeg", []byte{0xFF, 0xD8, 0xFF, 0xE0, 0, 0}, true},
		{"gif", "image/gif", []byte("GIF89a....."), true},
		{"webp", "image/webp", webp, true},
		{"webp truncated", "image/webp", []byte("RIFF"), false},
		{"heic", "image/heic", heic, true},
		{"heif compatible brand", "image/heif", heicCompat, true},
		{"png as heic", "image/heic", png, false},
		{"pdf", "application/pdf", []byte("%PDF-1.7\n..."), true},
		{"pdf with junk before header", "application/pdf", []byte("junk\n%PDF-1.4"), true},
		{"exe as pdf", "application/pdf", []byte("MZ\x90\x00"), false},
		{"text", "text/plain", []byte("hello, wörld\n"), true},
		{"empty text", "text/plain", nil, true},
		{"text with BOM", "text/markdown", []byte("\xEF\xBB\xBF# hi"), true},
		{"csv with NUL", "text/csv", []byte("a,b\x00"), false},
		{"latin-1 text", "text/plain", []byte("caf\xe9"), false},
		{"docx", docx, docxFile(t, nil), true},
		{"docx with macros", docx, docxFile(t, map[string]string{"word/vbaProject.bin": "x"}), false},
		{"docx declared xlsx", xlsx, docxFile(t, nil), false},
		{"xlsx", xlsx, xlsxFile, true},
		{"macro-enabled content type", xlsx, zipOf(t, map[string]string{
			"[Content_Types].xml": `application/vnd.ms-excel.sheet.macroEnabled.main+xml spreadsheetml.sheet.main+xml`,
			"xl/workbook.xml":     "<workbook/>",
		}), false},
		{"plain zip as docx", docx, zipOf(t, map[string]string{"a.txt": "hi"}), false},
		{"not a zip as docx", docx, []byte("PK\x03\x04garbage"), false},
		{"odt", odt, odtFile, true},
		{"odt declared ods", ods, odtFile, false},
		{"odt with basic macros", odt, zipOf(t, map[string]string{"mimetype": odt, "Basic/Standard/Module1.xml": "x"}, "mimetype", "Basic/Standard/Module1.xml"), false},
		{"unknown type", "application/zip", []byte("PK"), false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			err := check(c.typ, c.data)
			if c.ok && err != nil {
				t.Fatalf("want ok, got %v", err)
			}
			if !c.ok && !errors.Is(err, ErrMismatch) {
				t.Fatalf("want ErrMismatch, got %v", err)
			}
		})
	}
}

func TestCheckTextPrefixCutsCharacter(t *testing.T) {
	// A long text file whose 64 KiB prefix ends mid-character is still valid.
	b := []byte(strings.Repeat("a", textPrefix-1) + "é" + "tail")
	if err := check("text/plain", b); err != nil {
		t.Fatal(err)
	}
}

func TestCheckShortRead(t *testing.T) {
	// HEAD said 100 bytes, but only 10 exist.
	err := Check("image/png", bytes.NewReader([]byte("\x89PNG\r\n\x1a\nxx")), 100)
	if !errors.Is(err, ErrMismatch) {
		t.Fatalf("want ErrMismatch, got %v", err)
	}
}

func TestNormalize(t *testing.T) {
	if got := Normalize(" Text/Plain; charset=UTF-8"); got != "text/plain" {
		t.Fatal(got)
	}
}

func TestInline(t *testing.T) {
	for _, typ := range []string{"image/svg+xml", "text/html", "application/pdf", "image/heic", "text/plain"} {
		if Inline(typ) {
			t.Fatalf("%s must never be inline", typ)
		}
	}
	if !Inline("image/png") {
		t.Fatal("png should be inline")
	}
}

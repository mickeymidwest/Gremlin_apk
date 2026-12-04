package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func write(t *testing.T, dir, name, content string) string {
	t.Helper()
	p := filepath.Join(dir, name)
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	return p
}

func runCLI(t *testing.T, args ...string) (int, string, string) {
	t.Helper()
	var out, errb bytes.Buffer
	code := run(args, &out, &errb)
	return code, out.String(), errb.String()
}

type report struct {
	Scanned       int                 `json:"scanned"`
	Healthy       bool                `json:"healthy"`
	EmptyStrm     []string            `json:"empty_strm"`
	MalformedStrm []string            `json:"malformed_strm"`
	MissingNfo    []string            `json:"missing_nfo"`
	Duplicates    map[string][]string `json:"duplicates"`
}

func scanJSON(t *testing.T, dir string) (int, report, string) {
	t.Helper()
	code, out, _ := runCLI(t, dir, "--json")
	var r report
	if err := json.Unmarshal([]byte(out), &r); err != nil {
		t.Fatalf("invalid JSON (%v):\n%s", err, out)
	}
	return code, r, out
}

func TestHealthyDirectoryExitsZero(t *testing.T) {
	d := t.TempDir()
	write(t, d, "movie1.strm", "http://example.com/movie1.mp4")
	write(t, d, "movie1.nfo", "metadata")
	write(t, d, "movie2.strm", "https://example.com/movie2.mp4\n")
	write(t, d, "movie2.nfo", "metadata")

	code, r, _ := scanJSON(t, d)
	if code != 0 || !r.Healthy || r.Scanned != 2 {
		t.Fatalf("code=%d report=%+v", code, r)
	}
	code, out, _ := runCLI(t, d)
	if code != 0 || out != "Scan complete. Scanned: 2 files.\nLibrary is healthy!\n" {
		t.Fatalf("code=%d out=%q", code, out)
	}
}

func TestMissingOrInvalidDirectoryExitsTwo(t *testing.T) {
	code, _, stderr := runCLI(t, "/non/existent/path/random/12345")
	if code != 2 || !strings.Contains(stderr, "does not exist or is not a directory") {
		t.Fatalf("code=%d stderr=%q", code, stderr)
	}
	f := write(t, t.TempDir(), "file.txt", "x")
	if code, _, _ := runCLI(t, f, "--json"); code != 2 {
		t.Fatalf("file target: code=%d", code)
	}
}

func TestUsageErrorsExitTwo(t *testing.T) {
	if code, _, stderr := runCLI(t); code != 2 || !strings.Contains(stderr, "required: target_dir") {
		t.Fatalf("no args: %d %q", code, stderr)
	}
	d := t.TempDir()
	if code, _, _ := runCLI(t, d, "--bogus"); code != 2 {
		t.Fatalf("unknown flag: %d", code)
	}
	if code, _, _ := runCLI(t, d, "extra"); code != 2 {
		t.Fatalf("extra positional: %d", code)
	}
	if code, out, _ := runCLI(t, "--help"); code != 0 || !strings.Contains(out, "target_dir") {
		t.Fatalf("help: %d %q", code, out)
	}
	// argparse-style abbreviation and flag-before-positional
	if code, out, _ := runCLI(t, "--js", d); code != 0 || !strings.HasPrefix(out, "{") {
		t.Fatalf("--js abbreviation: %d %q", code, out)
	}
}

func TestEachIssueIsDetected(t *testing.T) {
	cases := []struct {
		name, content, key string
	}{
		{"empty.strm", "", "empty_strm"},
		{"whitespace.strm", "   \n  \t", "empty_strm"},
		{"malformed.strm", "ftp://example.com", "malformed_strm"},
		{"malformed_space.strm", "http:// example.com", "malformed_strm"},
		{"garbage.strm", "\n\nnot a url\nhttp://late.example", "malformed_strm"},
		{"missing_nfo.strm", "http://example.com/file.mp4", "missing_nfo"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			d := t.TempDir()
			write(t, d, "valid.strm", "http://valid.com")
			write(t, d, "valid.nfo", "data")
			p := write(t, d, c.name, c.content)
			if c.key != "missing_nfo" {
				write(t, d, strings.TrimSuffix(c.name, ".strm")+".nfo", "data")
			}
			code, r, _ := scanJSON(t, d)
			if code != 1 || r.Healthy {
				t.Fatalf("code=%d report=%+v", code, r)
			}
			got := map[string][]string{"empty_strm": r.EmptyStrm, "malformed_strm": r.MalformedStrm, "missing_nfo": r.MissingNfo}[c.key]
			if !reflect.DeepEqual(got, []string{p}) {
				t.Fatalf("%s = %v, want [%s]", c.key, got, p)
			}
		})
	}
}

func TestEmptyStrmSkipsOtherChecks(t *testing.T) {
	d := t.TempDir()
	write(t, d, "empty.strm", "  ")
	_, r, _ := scanJSON(t, d)
	if len(r.EmptyStrm) != 1 || len(r.MissingNfo) != 0 || len(r.MalformedStrm) != 0 {
		t.Fatalf("%+v", r)
	}
}

func TestMalformedStillChecksNfo(t *testing.T) {
	d := t.TempDir()
	p := write(t, d, "bad.strm", "not-a-url")
	_, r, _ := scanJSON(t, d)
	if !reflect.DeepEqual(r.MalformedStrm, []string{p}) || !reflect.DeepEqual(r.MissingNfo, []string{p}) {
		t.Fatalf("%+v", r)
	}
}

func TestDoubleExtensionNfo(t *testing.T) {
	d := t.TempDir()
	write(t, d, "Show S01E01.mkv.strm", "http://a/1")
	write(t, d, "Show S01E01.mkv.nfo", "x")
	write(t, d, "Show S01E02.mp4.strm", "http://a/2")
	write(t, d, "Show S01E02.nfo", "x") // wrong sibling: .mp4.nfo expected
	_, r, _ := scanJSON(t, d)
	want := []string{filepath.Join(d, "Show S01E02.mp4.strm")}
	if !reflect.DeepEqual(r.MissingNfo, want) {
		t.Fatalf("missing_nfo = %v, want %v", r.MissingNfo, want)
	}
}

func TestDuplicates(t *testing.T) {
	d := t.TempDir()
	for _, n := range []string{"Movie (2023)", "movie", "Movie! 2023", "Other [1999]"} {
		write(t, d, n+".strm", "http://a.com/"+n)
		write(t, d, n+".nfo", "...")
	}
	write(t, d, "sub/Other.strm", "http://a.com/o")
	write(t, d, "sub/Other.nfo", "...")
	code, r, _ := scanJSON(t, d)
	if code != 1 || len(r.Duplicates) != 2 || len(r.Duplicates["movie"]) != 3 || len(r.Duplicates["other"]) != 2 {
		t.Fatalf("code=%d dups=%v", code, r.Duplicates)
	}
}

func TestNormalizeNameMatchesPython(t *testing.T) {
	cases := map[string]string{
		"Movie (2023)":          "movie",
		"Movie! 2023":           "movie",
		"Movie [2023]":          "movie",
		"The Matrix":            "thematrix",
		"Episode 12345":         "episode1",
		"black-ish S07E01 Pt 1": "blackishs07e01pt1",
		"Café Society (2016)":   "cafsociety",
		"":                      "",
	}
	for in, want := range cases {
		if got := NormalizeName(in); got != want {
			t.Errorf("NormalizeName(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestJSONSchemaKeyOrderAndPythonFormatting(t *testing.T) {
	d := t.TempDir()
	write(t, d, "a.strm", "")
	_, _, out := scanJSON(t, d)
	keys := []string{`"scanned"`, `"healthy"`, `"empty_strm"`, `"malformed_strm"`, `"missing_nfo"`, `"duplicates"`}
	last := -1
	for _, k := range keys {
		i := strings.Index(out, k)
		if i <= last {
			t.Fatalf("key %s out of order in:\n%s", k, out)
		}
		last = i
	}
	want := "{\n  \"scanned\": 1,\n  \"healthy\": false,\n  \"empty_strm\": [\n    " +
		pyQuote(filepath.Join(d, "a.strm")) + "\n  ],\n  \"malformed_strm\": [],\n  \"missing_nfo\": [],\n  \"duplicates\": {}\n}\n"
	if out != want {
		t.Fatalf("got:\n%s\nwant:\n%s", out, want)
	}
}

func TestPyQuoteEnsureASCII(t *testing.T) {
	cases := map[string]string{
		"plain/path":        `"plain/path"`,
		"Caf\u00e9":         "\"Caf\\u00e9\"",
		"emoji \U0001F600":  "\"emoji \\ud83d\\ude00\"",
		"q\"b\\":            `"q\"b\\"`,
		"tab\tnl\n\x01\x7f": `"tab\tnl\n\u0001\u007f"`,
		"bad\xe9byte":       `"bad\udce9byte"`,
	}
	for in, want := range cases {
		if got := pyQuote(in); got != want {
			t.Errorf("pyQuote(%q) = %s, want %s", in, got, want)
		}
	}
}

func TestTextReportSections(t *testing.T) {
	d := t.TempDir()
	write(t, d, "bad.strm", "not-a-url")
	code, out, _ := runCLI(t, d)
	if code != 1 || !strings.Contains(out, "Malformed .strm files (1):") || !strings.Contains(out, "Missing .nfo files (1):") {
		t.Fatalf("code=%d out=%q", code, out)
	}
}

func TestInvalidUTF8AbortsWithExitOne(t *testing.T) {
	d := t.TempDir()
	write(t, d, "bin.strm", "http://a\xff")
	code, _, stderr := runCLI(t, d, "--json")
	if code != 1 || !strings.Contains(stderr, "can't decode byte 0xff") {
		t.Fatalf("code=%d stderr=%q", code, stderr)
	}
}

func TestDirectoryNamedStrmAbortsLikePython(t *testing.T) {
	d := t.TempDir()
	if err := os.Mkdir(filepath.Join(d, "weird.strm"), 0o755); err != nil {
		t.Fatal(err)
	}
	if code, _, _ := runCLI(t, d, "--json"); code != 1 {
		t.Fatalf("code=%d", code)
	}
}

func TestHiddenFilesAndSymlinkedDirs(t *testing.T) {
	d := t.TempDir()
	write(t, d, ".hidden.strm", "http://a/h")
	write(t, d, ".hidden.nfo", "x")
	other := t.TempDir()
	write(t, other, "linked.strm", "http://a/l")
	if err := os.Symlink(other, filepath.Join(d, "link")); err != nil {
		t.Skip("symlinks unavailable")
	}
	_, r, _ := scanJSON(t, d)
	if r.Scanned != 1 {
		t.Fatalf("hidden file counted, symlinked dir not entered: scanned=%d", r.Scanned)
	}
}

func TestPathDisplayMatchesPathlib(t *testing.T) {
	cases := map[string]string{
		"media/":       "media",
		"./media//tv/": "media/tv",
		"/srv/./media": "/srv/media",
		"a/../b":       "a/../b",
		"":             ".",
		".":            ".",
	}
	for in, want := range cases {
		if got := pyPathStr(in); got != want {
			t.Errorf("pyPathStr(%q) = %q, want %q", in, got, want)
		}
	}
	d := t.TempDir()
	write(t, d, "x.strm", "http://a")
	_, r, _ := scanJSON(t, d+"/")
	if len(r.MissingNfo) != 1 || strings.Contains(r.MissingNfo[0], "//") {
		t.Fatalf("%v", r.MissingNfo)
	}
}

func TestSplitLines(t *testing.T) {
	got := pySplitLines("a\r\nb\rc\x0bd\x1ce f\n")
	want := []string{"a", "b", "c", "d", "e", "f"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("%q", got)
	}
}

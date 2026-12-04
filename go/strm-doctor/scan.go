// Package main implements strm-doctor, a byte-for-byte port of the Python
// `strm_doctor` package (strm_doctor/scanner.py + __main__.py).
//
// Parity notes (deliberately mirroring CPython 3.14 pathlib/str semantics):
//   - traversal follows pathlib's rglob('*.strm'): depth-first with a stack,
//     entries in directory (readdir) order, symlinked directories not entered,
//     hidden files included, and directories whose name ends in `.strm`
//     matched too (Python then fails reading them -> exit 1);
//   - "empty" uses str.strip() whitespace, "first line" uses str.splitlines();
//   - the .nfo sibling is Path.with_suffix('.nfo') (last suffix replaced, so
//     `x.mkv.strm` -> `x.mkv.nfo`);
//   - duplicate keys use normalize_name() on Path.stem;
//   - paths are printed the way str(Path(target) / ...) prints them.
package main

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

// ErrInvalidDir mirrors the Python ValueError (exit code 2).
var ErrInvalidDir = errors.New("Target directory does not exist or is not a directory")

// Result is the scan report; field order matches the Python dict.
type Result struct {
	Scanned       int
	Healthy       bool
	EmptyStrm     []string
	MalformedStrm []string
	MissingNfo    []string
	// Duplicates keeps first-seen insertion order like a Python dict.
	Duplicates []DupGroup
}

// DupGroup is one `normalized_name: [paths]` entry.
type DupGroup struct {
	Name  string
	Paths []string
}

// pySpace reports whether r is whitespace for Python's str.strip()/isspace().
func pySpace(r rune) bool {
	return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f)
}

func pyStrip(s string) string { return strings.TrimFunc(s, pySpace) }

// pySplitLines mirrors str.splitlines() (keepends=False).
func pySplitLines(s string) []string {
	var out []string
	start := 0
	rs := []rune(s)
	b := make([]int, 0, len(rs)+1) // byte offset of each rune
	off := 0
	for _, r := range rs {
		b = append(b, off)
		off += utf8.RuneLen(r)
	}
	b = append(b, off)
	for i := 0; i < len(rs); i++ {
		r := rs[i]
		switch r {
		case '\n', '\v', '\f', 0x1c, 0x1d, 0x1e, 0x85, 0x2028, 0x2029:
			out = append(out, s[b[start]:b[i]])
			start = i + 1
		case '\r':
			out = append(out, s[b[start]:b[i]])
			if i+1 < len(rs) && rs[i+1] == '\n' {
				i++
			}
			start = i + 1
		}
	}
	if start < len(rs) {
		out = append(out, s[b[start]:])
	}
	return out
}

// splitSuffix mirrors PurePath.stem / PurePath.suffix for a file name.
func splitSuffix(name string) (stem, suffix string) {
	i := strings.LastIndex(name, ".")
	if i > 0 && i < len(name)-1 {
		return name[:i], name[i:]
	}
	return name, ""
}

var yearSuffix = regexp.MustCompile(`[\s\x{1c}-\x{1f}\x{85}\p{Z}]*[\(\[]?\p{Nd}{4}[\)\]]?\n?$`)

// NormalizeName mirrors scanner.normalize_name.
func NormalizeName(name string) string {
	name = yearSuffix.ReplaceAllString(name, "")
	var sb strings.Builder
	for _, r := range strings.ToLower(name) {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') {
			sb.WriteRune(r)
		}
	}
	return sb.String()
}

// pyPathStr mirrors str(Path(p)) on POSIX: collapse repeated slashes and
// `.` components, drop a trailing slash, keep `..` and a leading `//`.
func pyPathStr(p string) string {
	if p == "" {
		return "."
	}
	lead := ""
	switch {
	case strings.HasPrefix(p, "//") && !strings.HasPrefix(p, "///"):
		lead = "//"
	case strings.HasPrefix(p, "/"):
		lead = "/"
	}
	var parts []string
	for _, seg := range strings.Split(p, "/") {
		if seg == "" || seg == "." {
			continue
		}
		parts = append(parts, seg)
	}
	out := lead + strings.Join(parts, "/")
	if out == "" {
		return "."
	}
	return out
}

func joinPy(dir, name string) string {
	if dir == "." {
		return name
	}
	if strings.HasSuffix(dir, "/") {
		return dir + name
	}
	return dir + "/" + name
}

func matchesStrm(name string) bool { return strings.HasSuffix(name, ".strm") }

// scandir lists a directory in readdir order (os.scandir order); errors are
// swallowed like pathlib does.
func scandir(dir string) []fs.DirEntry {
	f, err := os.Open(dir)
	if err != nil {
		return nil
	}
	defer f.Close()
	entries, _ := f.ReadDir(-1)
	return entries
}

// walkStrm yields `*.strm` entries in exactly the order CPython 3.14's
// Path.rglob('*.strm') does: rglob compiles to `**` + `*.strm` with
// dir_only=True, so it first lists the root's matches, then pops directories
// from a LIFO stack, and for every subdirectory found (scandir order, symlinked
// directories excluded) immediately lists that subdirectory's matches before
// pushing it.
func walkStrm(root string, yield func(path string) error) error {
	listMatches := func(dir string) error {
		for _, e := range scandir(dir) {
			if matchesStrm(e.Name()) {
				if err := yield(joinPy(dir, e.Name())); err != nil {
					return err
				}
			}
		}
		return nil
	}
	if err := listMatches(root); err != nil {
		return err
	}
	stack := []string{root}
	for len(stack) > 0 {
		dir := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		for _, e := range scandir(dir) {
			if e.Type()&fs.ModeDir == 0 {
				continue
			}
			sub := joinPy(dir, e.Name())
			if err := listMatches(sub); err != nil {
				return err
			}
			stack = append(stack, sub)
		}
	}
	return nil
}

// readText mirrors Path.read_text(): strict UTF-8 plus universal newlines.
func readText(path string) (string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		var pe *fs.PathError
		if errors.As(err, &pe) {
			return "", fmt.Errorf("[Errno] %s: '%s'", describeErr(pe.Err), path)
		}
		return "", err
	}
	if !utf8.Valid(data) {
		i := 0
		for i < len(data) {
			r, size := utf8.DecodeRune(data[i:])
			if r == utf8.RuneError && size <= 1 {
				break
			}
			i += size
		}
		return "", fmt.Errorf("'utf-8' codec can't decode byte 0x%02x in position %d: invalid start byte", data[i], i)
	}
	s := strings.ReplaceAll(string(data), "\r\n", "\n")
	return strings.ReplaceAll(s, "\r", "\n"), nil
}

func describeErr(err error) string {
	switch {
	case errors.Is(err, fs.ErrNotExist):
		return "No such file or directory"
	case errors.Is(err, fs.ErrPermission):
		return "Permission denied"
	default:
		if strings.Contains(err.Error(), "is a directory") {
			return "Is a directory"
		}
		return err.Error()
	}
}

// Scan mirrors scanner.scan_directory.
func Scan(target string) (*Result, error) {
	st, err := os.Stat(target)
	if err != nil || !st.IsDir() {
		return nil, ErrInvalidDir
	}
	res := &Result{EmptyStrm: []string{}, MalformedStrm: []string{}, MissingNfo: []string{}}
	index := map[string]int{}
	root := pyPathStr(target)

	err = walkStrm(root, func(p string) error {
		res.Scanned++
		text, err := readText(p)
		if err != nil {
			return err
		}
		// 1. empty_strm
		if pyStrip(text) == "" {
			res.EmptyStrm = append(res.EmptyStrm, p)
			return nil
		}
		// 2. malformed_strm: first non-blank line must be an http(s) URL without spaces
		first := ""
		for _, line := range pySplitLines(text) {
			if s := pyStrip(line); s != "" {
				first = s
				break
			}
		}
		if !(strings.HasPrefix(first, "http://") || strings.HasPrefix(first, "https://")) {
			res.MalformedStrm = append(res.MalformedStrm, p)
		} else if strings.Contains(first, " ") {
			res.MalformedStrm = append(res.MalformedStrm, p)
		}
		// 3. missing_nfo: Path.with_suffix('.nfo')
		dir, name := "", p
		if i := strings.LastIndex(p, "/"); i >= 0 {
			dir, name = p[:i+1], p[i+1:]
		}
		stem, _ := splitSuffix(name)
		if _, err := os.Stat(dir + stem + ".nfo"); err != nil {
			res.MissingNfo = append(res.MissingNfo, p)
		}
		// 4. duplicates
		if norm := NormalizeName(stem); norm != "" {
			if i, ok := index[norm]; ok {
				res.Duplicates[i].Paths = append(res.Duplicates[i].Paths, p)
			} else {
				index[norm] = len(res.Duplicates)
				res.Duplicates = append(res.Duplicates, DupGroup{Name: norm, Paths: []string{p}})
			}
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	dups := res.Duplicates[:0]
	for _, g := range res.Duplicates {
		if len(g.Paths) > 1 {
			dups = append(dups, g)
		}
	}
	res.Duplicates = dups
	res.Healthy = len(res.EmptyStrm) == 0 && len(res.MalformedStrm) == 0 && len(res.MissingNfo) == 0 && len(res.Duplicates) == 0
	return res, nil
}

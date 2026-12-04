package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"
	"unicode/utf8"
)

const usage = "usage: strm-doctor [-h] [--json] target_dir\n"

const help = usage + `
Scan media directory for .strm and .nfo health issues.

positional arguments:
  target_dir  Directory to scan

options:
  -h, --help  show this help message and exit
  --json      Output results in JSON format
`

// pyQuote encodes s the way json.dumps(ensure_ascii=True) does. Bytes that
// are not valid UTF-8 (POSIX file names) are emitted as the lone surrogates
// Python's surrogateescape produces (\udc80-\udcff).
func pyQuote(s string) string {
	var b strings.Builder
	b.WriteByte('"')
	for i := 0; i < len(s); {
		r, size := utf8.DecodeRuneInString(s[i:])
		if r == utf8.RuneError && size <= 1 {
			fmt.Fprintf(&b, `\u%04x`, 0xdc00+int(s[i]))
			i++
			continue
		}
		i += size
		switch r {
		case '"':
			b.WriteString(`\"`)
		case '\\':
			b.WriteString(`\\`)
		case '\n':
			b.WriteString(`\n`)
		case '\r':
			b.WriteString(`\r`)
		case '\t':
			b.WriteString(`\t`)
		case '\b':
			b.WriteString(`\b`)
		case '\f':
			b.WriteString(`\f`)
		default:
			switch {
			case r >= 0x20 && r <= 0x7e:
				b.WriteRune(r)
			case r > 0xffff:
				r -= 0x10000
				fmt.Fprintf(&b, `\u%04x\u%04x`, 0xd800+(r>>10), 0xdc00+(r&0x3ff))
			default:
				fmt.Fprintf(&b, `\u%04x`, r)
			}
		}
	}
	b.WriteByte('"')
	return b.String()
}

func writeList(w *strings.Builder, items []string, indent string) {
	if len(items) == 0 {
		w.WriteString("[]")
		return
	}
	w.WriteString("[\n")
	for i, it := range items {
		w.WriteString(indent + "  " + pyQuote(it))
		if i < len(items)-1 {
			w.WriteByte(',')
		}
		w.WriteByte('\n')
	}
	w.WriteString(indent + "]")
}

// JSON renders r exactly like Python's json.dumps(results, indent=2).
func (r *Result) JSON() string {
	var w strings.Builder
	w.WriteString("{\n")
	w.WriteString(`  "scanned": ` + strconv.Itoa(r.Scanned) + ",\n")
	w.WriteString(`  "healthy": ` + strconv.FormatBool(r.Healthy) + ",\n")
	w.WriteString(`  "empty_strm": `)
	writeList(&w, r.EmptyStrm, "  ")
	w.WriteString(",\n  \"malformed_strm\": ")
	writeList(&w, r.MalformedStrm, "  ")
	w.WriteString(",\n  \"missing_nfo\": ")
	writeList(&w, r.MissingNfo, "  ")
	w.WriteString(",\n  \"duplicates\": ")
	if len(r.Duplicates) == 0 {
		w.WriteString("{}")
	} else {
		w.WriteString("{\n")
		for i, g := range r.Duplicates {
			w.WriteString("    " + pyQuote(g.Name) + ": ")
			writeList(&w, g.Paths, "    ")
			if i < len(r.Duplicates)-1 {
				w.WriteByte(',')
			}
			w.WriteByte('\n')
		}
		w.WriteString("  }")
	}
	w.WriteString("\n}")
	return w.String()
}

// Text renders the human-readable report of strm_doctor/__main__.py.
func (r *Result) Text() string {
	var w strings.Builder
	fmt.Fprintf(&w, "Scan complete. Scanned: %d files.\n", r.Scanned)
	if r.Healthy {
		w.WriteString("Library is healthy!\n")
		return w.String()
	}
	section := func(title string, items []string) {
		if len(items) == 0 {
			return
		}
		fmt.Fprintf(&w, "\n%s (%d):\n", title, len(items))
		for _, f := range items {
			fmt.Fprintf(&w, "  - %s\n", f)
		}
	}
	section("Empty .strm files", r.EmptyStrm)
	section("Malformed .strm files", r.MalformedStrm)
	section("Missing .nfo files", r.MissingNfo)
	if len(r.Duplicates) > 0 {
		fmt.Fprintf(&w, "\nDuplicate titles found (%d):\n", len(r.Duplicates))
		for _, g := range r.Duplicates {
			fmt.Fprintf(&w, "  - %s:\n", g.Name)
			for _, p := range g.Paths {
				fmt.Fprintf(&w, "    - %s\n", p)
			}
		}
	}
	return w.String()
}

// isPrefixOpt reports whether arg is an unambiguous argparse abbreviation of long.
func isPrefixOpt(arg, long string) bool {
	return len(arg) >= 3 && strings.HasPrefix(long, arg)
}

// run is main() minus os.Exit, for tests. Exit codes: 0 healthy, 1 issues
// (or an unexpected error), 2 usage error / missing or invalid directory.
func run(args []string, stdout, stderr io.Writer) int {
	asJSON := false
	target := ""
	haveTarget := false
	var extra []string
	onlyPositional := false
	for _, a := range args {
		switch {
		case onlyPositional || a == "-" || !strings.HasPrefix(a, "-"):
			if !haveTarget {
				target, haveTarget = a, true
			} else {
				extra = append(extra, a)
			}
		case a == "--":
			onlyPositional = true
		case a == "-h" || isPrefixOpt(a, "--help"):
			io.WriteString(stdout, help)
			return 0
		case isPrefixOpt(a, "--json"):
			asJSON = true
		default:
			extra = append(extra, a)
		}
	}
	if !haveTarget {
		io.WriteString(stderr, usage+"strm-doctor: error: the following arguments are required: target_dir\n")
		return 2
	}
	if len(extra) > 0 {
		io.WriteString(stderr, usage+"strm-doctor: error: unrecognized arguments: "+strings.Join(extra, " ")+"\n")
		return 2
	}

	res, err := Scan(target)
	if errors.Is(err, ErrInvalidDir) {
		fmt.Fprintf(stderr, "Error: %v\n", err)
		return 2
	}
	if err != nil {
		fmt.Fprintf(stderr, "An unexpected error occurred: %v\n", err)
		return 1
	}
	if asJSON {
		io.WriteString(stdout, res.JSON()+"\n")
	} else {
		io.WriteString(stdout, res.Text())
	}
	if !res.Healthy {
		return 1
	}
	return 0
}

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

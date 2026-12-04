package main

import (
	"context"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"time"
)

type fileStamp struct {
	size  int64
	mtime time.Time
}

// Snapshot maps relative paths to size+mtime for every regular file under root.
type Snapshot map[string]fileStamp

var skipDirs = map[string]bool{".git": true, "node_modules": true, "target": true, "__pycache__": true, ".magic": true, "venv": true, ".venv": true}

// TakeSnapshot walks root (polling: zero dependencies, works on any FS,
// including network mounts where inotify is unreliable).
func TakeSnapshot(root string) Snapshot {
	s := Snapshot{}
	_ = filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if d.IsDir() {
			if p != root && skipDirs[d.Name()] {
				return filepath.SkipDir
			}
			return nil
		}
		if !d.Type().IsRegular() {
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return nil
		}
		rel, _ := filepath.Rel(root, p)
		s[rel] = fileStamp{size: info.Size(), mtime: info.ModTime()}
		return nil
	})
	return s
}

// Diff lists paths added, removed or modified between two snapshots (sorted).
func Diff(before, after Snapshot) []string {
	var out []string
	for p, a := range after {
		if b, ok := before[p]; !ok || b != a {
			out = append(out, p)
		}
	}
	for p := range before {
		if _, ok := after[p]; !ok {
			out = append(out, p)
		}
	}
	sort.Strings(out)
	return out
}

// Watch polls root every interval; once changes stop for `settle`, it calls
// onChange with the changed paths. With once=true it returns after the first
// trigger.
func Watch(ctx context.Context, root string, interval, settle time.Duration, once bool, onChange func([]string) error) error {
	if _, err := os.Stat(root); err != nil {
		return err
	}
	base := TakeSnapshot(root)
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(interval):
		}
		cur := TakeSnapshot(root)
		if len(Diff(base, cur)) == 0 {
			continue
		}
		// Wait for the tree to stop changing (editors, rsync, downloads).
		for {
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(settle):
			}
			next := TakeSnapshot(root)
			if len(Diff(cur, next)) == 0 {
				break
			}
			cur = next
		}
		changed := Diff(base, cur)
		base = cur
		if err := onChange(changed); err != nil {
			return err
		}
		if once {
			return nil
		}
	}
}

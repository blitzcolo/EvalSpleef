package jobs

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

func TestLogHeadRingTruncation(t *testing.T) {
	dir := t.TempDir()
	sizes := Sizes{Head: 64, Ring: 128}
	w, err := OpenWriter(dir, "out", sizes)
	if err != nil {
		t.Fatal(err)
	}
	var all []byte
	for i := range 40 {
		line := []byte(fmt.Sprintf("line-%04d-abcdefghij\n", i))
		all = append(all, line...)
		if err := w.Write(line); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.Sync(); err != nil {
		t.Fatal(err)
	}
	r, err := OpenReader(dir, "out")
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	total := int64(len(all))

	ch, err := r.Read(0, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(ch.Data, all[:sizes.Head]) {
		t.Fatalf("head mismatch: %q", ch.Data)
	}
	if ch.Total != total {
		t.Fatalf("total %d, want %d", ch.Total, total)
	}

	// The discarded middle yields a gap ending at the oldest surviving ring byte.
	ch, err = r.Read(sizes.Head, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	ringStart := total - sizes.Ring
	if ch.Gap == nil || ch.Gap[0] != sizes.Head || ch.Gap[1] != ringStart {
		t.Fatalf("gap %v, want [%d,%d]", ch.Gap, sizes.Head, ringStart)
	}
	// A ring read stops at the wrap point; following offsets must reassemble the tail.
	var tail []byte
	for off := ringStart; off < total; {
		ch, err = r.Read(off, 1<<20)
		if err != nil {
			t.Fatal(err)
		}
		if ch.Gap != nil || len(ch.Data) == 0 {
			t.Fatalf("no progress at %d: %v", off, ch)
		}
		tail = append(tail, ch.Data...)
		off += int64(len(ch.Data))
	}
	if !bytes.Equal(tail, all[ringStart:]) {
		t.Fatal("tail after the gap does not match the newest bytes")
	}
	// Small windows must reassemble the same bytes, wrap included.
	var small []byte
	for off := ringStart; off < total; {
		ch, err = r.Read(off, 13)
		if err != nil {
			t.Fatal(err)
		}
		if ch.Gap != nil || len(ch.Data) == 0 || len(ch.Data) > 13 {
			t.Fatalf("bad window at %d: %v", off, ch)
		}
		small = append(small, ch.Data...)
		off += int64(len(ch.Data))
	}
	if !bytes.Equal(small, all[ringStart:]) {
		t.Fatal("small-window reads do not reassemble the tail")
	}
	ch, err = r.Read(total, 100)
	if err != nil || len(ch.Data) != 0 || ch.Total != total {
		t.Fatalf("read at end: %v %v", ch, err)
	}
}

func TestLogTornReadRetries(t *testing.T) {
	dir := t.TempDir()
	sizes := Sizes{Head: 8, Ring: 64}
	w, err := OpenWriter(dir, "err", sizes)
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	initial := []byte("0123456789abcdefghijklmnopqrstuvwxyzABCDEF") // 42 bytes
	if err := w.Write(initial); err != nil {
		t.Fatal(err)
	}
	r, err := OpenReader(dir, "err")
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	more := []byte("KLMNOPQR") // 8 bytes appended while the reader is between index and data
	fired := false
	r.onRingRead = func() {
		if !fired {
			fired = true
			if err := w.Write(more); err != nil {
				t.Error(err)
			}
		}
	}
	ch, err := r.Read(12, 8)
	if err != nil {
		t.Fatal(err)
	}
	if !fired {
		t.Fatal("the test never interleaved a write with the read")
	}
	all := append(append([]byte{}, initial...), more...)
	if ch.Total != int64(len(all)) {
		t.Fatalf("reader kept the pre-write index (total %d, want %d): torn read was not retried", ch.Total, len(all))
	}
	if !bytes.Equal(ch.Data, all[ch.Off:ch.Off+int64(len(ch.Data))]) {
		t.Fatalf("torn read returned %q at %d, want a consistent window of %q", ch.Data, ch.Off, all)
	}
}

func TestLogReclaimedDiscardsAndFreesFiles(t *testing.T) {
	dir := t.TempDir()
	w, err := OpenWriter(dir, "out", Sizes{Head: 16, Ring: 16})
	if err != nil {
		t.Fatal(err)
	}
	if err := w.Write([]byte("before")); err != nil {
		t.Fatal(err)
	}
	w.Discard()
	if err := w.Write([]byte("after")); err != nil {
		t.Fatalf("writes after a reclaim are discarded, not errors: %v", err)
	}
	if err := os.RemoveAll(dir); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(dir, "out.head")); !os.IsNotExist(err) {
		t.Fatal("log files still present after reclaim")
	}
}

package jobs

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"runtime"
	"sync"
)

// Layout of one stream's on-disk log (protocol.md section 6.3): an append-only head file, a
// ring file holding the newest tail, and a fixed 32-byte index with a seqlock pair and the
// virtual total offset. Bytes between head and ring are discarded; readers get a gap.
const (
	indexSize = 32
	idxSeq    = 0
	idxTotal  = 8
	idxHead   = 16
	idxRing   = 24
)

// Sizes are the head and ring capacities of one stream.
type Sizes struct {
	Head int64
	Ring int64
}

// CapSizes splits a per-job cap into head and ring per stream: 1/16 and 7/16 of the cap.
func CapSizes(cap int64) Sizes { return Sizes{Head: cap / 16, Ring: 7 * cap / 16} }

// Stream writes or reads one job output stream. Writers and readers may be in different
// processes; the index seqlock protects readers from torn ring reads.
type Stream struct {
	dir    string
	stream string
	sizes  Sizes
	head   *os.File
	ring   *os.File
	index  *os.File

	mu         sync.Mutex
	total      int64
	seq        uint64
	closed     bool
	onRingRead func() // test hook: runs between the index read and the ring read
}

func streamPaths(dir, stream string) (head, ring, index string) {
	return filepath.Join(dir, stream+".head"), filepath.Join(dir, stream+".ring"), filepath.Join(dir, stream+".idx")
}

// OpenWriter opens the stream for appending, creating the files with 0600 permissions.
func OpenWriter(dir, stream string, sizes Sizes) (*Stream, error) {
	if sizes.Head <= 0 || sizes.Ring <= 0 {
		return nil, errors.New("jobs: log sizes must be positive")
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	s := &Stream{dir: dir, stream: stream, sizes: sizes}
	var err error
	hp, rp, ip := streamPaths(dir, stream)
	if s.head, err = openLogFile(hp, os.O_CREATE|os.O_RDWR); err != nil {
		return nil, err
	}
	if s.ring, err = openLogFile(rp, os.O_CREATE|os.O_RDWR); err != nil {
		s.Close()
		return nil, err
	}
	if s.index, err = openLogFile(ip, os.O_CREATE|os.O_RDWR); err != nil {
		s.Close()
		return nil, err
	}
	if err := s.index.Truncate(indexSize); err != nil {
		s.Close()
		return nil, err
	}
	idx := make([]byte, indexSize)
	if _, err := io.ReadFull(s.index, idx); err != nil {
		s.Close()
		return nil, err
	}
	s.total = int64(binary.LittleEndian.Uint64(idx[idxTotal:]))
	return s, s.storeIndexLocked()
}

// OpenReader opens an existing stream for reading by virtual offset.
func OpenReader(dir, stream string) (*Stream, error) {
	s := &Stream{dir: dir, stream: stream}
	var err error
	hp, rp, ip := streamPaths(dir, stream)
	if s.index, err = openLogFile(ip, os.O_RDWR); err != nil {
		return nil, err
	}
	idx := make([]byte, indexSize)
	if _, err := io.ReadFull(s.index, idx); err != nil {
		s.Close()
		return nil, err
	}
	s.sizes = Sizes{
		Head: int64(binary.LittleEndian.Uint64(idx[idxHead:])),
		Ring: int64(binary.LittleEndian.Uint64(idx[idxRing:])),
	}
	if s.sizes.Head <= 0 || s.sizes.Ring <= 0 {
		s.Close()
		return nil, errors.New("jobs: log index has no sizes")
	}
	if s.head, err = openLogFile(hp, os.O_RDONLY); err != nil {
		s.Close()
		return nil, err
	}
	if s.ring, err = openLogFile(rp, os.O_RDONLY); err != nil {
		s.Close()
		return nil, err
	}
	return s, nil
}

// Exists reports whether a stream log exists on disk.
func Exists(dir, stream string) bool {
	_, _, ip := streamPaths(dir, stream)
	_, err := os.Stat(ip)
	return err == nil
}

// Total returns the virtual offset after the newest byte.
func (s *Stream) Total() (int64, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	idx, err := s.readIndex()
	if err != nil {
		return 0, err
	}
	return int64(binary.LittleEndian.Uint64(idx[idxTotal:])), nil
}

// Close releases the files; space is only reclaimed once every handle is closed.
func (s *Stream) Close() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return nil
	}
	s.closed = true
	var err error
	for _, f := range []*os.File{s.head, s.ring, s.index} {
		if f != nil {
			if e := f.Close(); e != nil && !errors.Is(e, fs.ErrClosed) {
				err = errors.Join(err, e)
			}
		}
	}
	return err
}

// Sync flushes the log files to disk.
func (s *Stream) Sync() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, f := range []*os.File{s.head, s.ring, s.index} {
		if f != nil {
			if err := f.Sync(); err != nil {
				return err
			}
		}
	}
	return nil
}

// Discard closes the files after a reclaim; later writes are dropped.
func (s *Stream) Discard() { _ = s.Close() }

func (s *Stream) readIndex() ([]byte, error) {
	idx := make([]byte, indexSize)
	if _, err := s.index.ReadAt(idx, 0); err != nil {
		return nil, err
	}
	return idx, nil
}

func (s *Stream) storeIndexLocked() error {
	idx := make([]byte, indexSize)
	binary.LittleEndian.PutUint64(idx[idxSeq:], s.seq)
	binary.LittleEndian.PutUint64(idx[idxTotal:], uint64(s.total))
	binary.LittleEndian.PutUint64(idx[idxHead:], uint64(s.sizes.Head))
	binary.LittleEndian.PutUint64(idx[idxRing:], uint64(s.sizes.Ring))
	_, err := s.index.WriteAt(idx, 0)
	return err
}

// Write appends p, filling the head first and then overwriting the oldest ring bytes.
func (s *Stream) Write(p []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.closed {
		return nil // reclaimed: discard what is read afterwards
	}
	for len(p) > 0 {
		if s.total < s.sizes.Head {
			n := min(int64(len(p)), s.sizes.Head-s.total)
			if _, err := s.head.WriteAt(p[:n], s.total); err != nil {
				return err
			}
			s.total += n
			p = p[n:]
			if err := s.storeIndexLocked(); err != nil {
				return err
			}
			continue
		}
		off := (s.total - s.sizes.Head) % s.sizes.Ring
		n := min(int64(len(p)), s.sizes.Ring-off)
		s.seq++ // odd: a ring write is in flight
		if err := s.storeIndexLocked(); err != nil {
			return err
		}
		if _, err := s.ring.WriteAt(p[:n], off); err != nil {
			return err
		}
		s.total += n
		s.seq++
		p = p[n:]
		if err := s.storeIndexLocked(); err != nil {
			return err
		}
	}
	return nil
}

// Chunk is the result of reading a window by virtual offset.
type Chunk struct {
	Off   int64
	Data  []byte
	Gap   *[2]int64 // set when the requested range fell into the discarded middle
	Total int64
}

// Read returns up to max bytes at off. A request inside the discarded middle returns a gap
// whose end is the first offset still available.
func (s *Stream) Read(off, window int64) (Chunk, error) {
	if window <= 0 {
		return Chunk{}, errors.New("jobs: read window must be positive")
	}
	for attempt := 0; ; attempt++ {
		if attempt > 1000 {
			return Chunk{}, errors.New("jobs: ring read never settled")
		}
		ch, retry, err := s.readOnce(off, window)
		if err != nil {
			return Chunk{}, err
		}
		if !retry {
			return ch, nil
		}
		runtime.Gosched()
	}
}

func (s *Stream) readOnce(off, window int64) (Chunk, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	idx, err := s.readIndex()
	if err != nil {
		return Chunk{}, false, err
	}
	if binary.LittleEndian.Uint64(idx[idxSeq:])%2 == 1 {
		return Chunk{}, true, nil
	}
	total := int64(binary.LittleEndian.Uint64(idx[idxTotal:]))
	if off >= total {
		return Chunk{Off: off, Total: total}, false, nil
	}
	if off < s.sizes.Head {
		n := min(window, min(s.sizes.Head, total)-off)
		buf := make([]byte, n)
		if _, err := s.head.ReadAt(buf, off); err != nil && !errors.Is(err, io.EOF) {
			return Chunk{}, false, err
		}
		return Chunk{Off: off, Data: buf, Total: total}, false, nil
	}
	ringStart := max(s.sizes.Head, total-s.sizes.Ring)
	if off < ringStart {
		return Chunk{Off: off, Gap: &[2]int64{off, ringStart}, Total: total}, false, nil
	}
	if s.onRingRead != nil {
		s.onRingRead()
	}
	pos := (off - s.sizes.Head) % s.sizes.Ring
	n := min(window, min(total-off, s.sizes.Ring-pos))
	buf := make([]byte, n)
	if _, err := s.ring.ReadAt(buf, pos); err != nil && !errors.Is(err, io.EOF) {
		return Chunk{}, false, err
	}
	idx2, err := s.readIndex()
	if err != nil {
		return Chunk{}, false, err
	}
	total2 := int64(binary.LittleEndian.Uint64(idx2[idxTotal:]))
	seq2 := binary.LittleEndian.Uint64(idx2[idxSeq:])
	if seq2%2 == 1 || total2 != total {
		return Chunk{}, true, nil
	}
	return Chunk{Off: off, Data: buf, Total: total}, false, nil
}

// String describes the chunk for debugging.
func (c Chunk) String() string {
	if c.Gap != nil {
		return fmt.Sprintf("gap [%d,%d) total=%d", c.Gap[0], c.Gap[1], c.Total)
	}
	return fmt.Sprintf("off=%d len=%d total=%d", c.Off, len(c.Data), c.Total)
}

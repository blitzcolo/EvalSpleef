// Package frame implements the envlink wire frame (protocol.md section 2): a big-endian u16
// header length, a canonical UTF-8 JSON header object and a raw payload.
package frame

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"unicode/utf8"
)

// Limits from protocol.md sections 1, 2 and 4.4.
const (
	MaxFrame  = 32768 // a whole frame, including everything nested in it
	MaxHeader = 4096  // the JSON header
	MaxInner  = 32000 // an end-to-end frame carried in a fwd payload
)

// ErrTooLarge reports a frame or header beyond its limit.
var ErrTooLarge = errors.New("frame: too large")

// ErrBadFrame reports a frame that does not follow section 2.
var ErrBadFrame = errors.New("frame: malformed")

// Header is a decoded frame header. Decoded numbers are json.Number.
type Header map[string]any

// Frame is one decoded frame.
type Frame struct {
	H       Header
	Payload []byte
}

// T returns the frame type.
func (h Header) T() string { s, _ := h["t"].(string); return s }

// Str returns a string field, or "" when absent or not a string.
func (h Header) Str(k string) string { s, _ := h[k].(string); return s }

// Bool returns a boolean field, false when absent or not a boolean.
func (h Header) Bool(k string) bool { b, _ := h[k].(bool); return b }

// Int returns an integer field and whether it was present as an integer.
func (h Header) Int(k string) (int64, bool) { return AsInt(h[k]) }

// Obj returns a nested object field, nil when absent or not an object.
func (h Header) Obj(k string) Header {
	switch m := h[k].(type) {
	case map[string]any:
		return Header(m)
	case Header:
		return m
	case map[string]int64:
		out := Header{}
		for kk, v := range m {
			out[kk] = v
		}
		return out
	}
	return nil
}

// AsInt converts a decoded or constructed JSON number to int64.
func AsInt(v any) (int64, bool) {
	switch n := v.(type) {
	case json.Number:
		i, err := n.Int64()
		return i, err == nil
	case int:
		return int64(n), true
	case int64:
		return n, true
	case float64:
		if n == float64(int64(n)) {
			return int64(n), true
		}
	}
	return 0, false
}

// Encode writes h and payload as one frame. It fails when a limit is exceeded or a header
// value has a type the canonical encoder does not know.
func Encode(h Header, payload []byte) ([]byte, error) {
	var hb bytes.Buffer
	if err := writeValue(&hb, map[string]any(h)); err != nil {
		return nil, err
	}
	if hb.Len() > MaxHeader {
		return nil, fmt.Errorf("%w: header %d bytes", ErrTooLarge, hb.Len())
	}
	n := 2 + hb.Len() + len(payload)
	if n > MaxFrame {
		return nil, fmt.Errorf("%w: frame %d bytes", ErrTooLarge, n)
	}
	out := make([]byte, 2, n)
	binary.BigEndian.PutUint16(out, uint16(hb.Len()))
	out = append(out, hb.Bytes()...)
	return append(out, payload...), nil
}

// MustEncode is Encode for frames whose size is known to fit; it panics otherwise.
func MustEncode(h Header, payload []byte) []byte {
	b, err := Encode(h, payload)
	if err != nil {
		panic(err)
	}
	return b
}

// Decode parses one frame. The returned payload aliases b.
func Decode(b []byte) (Frame, error) {
	if len(b) > MaxFrame {
		return Frame{}, fmt.Errorf("%w: frame %d bytes", ErrTooLarge, len(b))
	}
	if len(b) < 2 {
		return Frame{}, fmt.Errorf("%w: %d bytes", ErrBadFrame, len(b))
	}
	hl := int(binary.BigEndian.Uint16(b))
	if hl > MaxHeader {
		return Frame{}, fmt.Errorf("%w: header %d bytes", ErrTooLarge, hl)
	}
	if hl > len(b)-2 {
		return Frame{}, fmt.Errorf("%w: header_len %d beyond frame", ErrBadFrame, hl)
	}
	raw := b[2 : 2+hl]
	if !utf8.Valid(raw) {
		return Frame{}, fmt.Errorf("%w: header not UTF-8", ErrBadFrame)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var h map[string]any
	if err := dec.Decode(&h); err != nil || h == nil {
		return Frame{}, fmt.Errorf("%w: header is not a JSON object", ErrBadFrame)
	}
	if _, err := dec.Token(); err != io.EOF {
		return Frame{}, fmt.Errorf("%w: trailing data after header", ErrBadFrame)
	}
	if _, ok := h["t"].(string); !ok {
		return Frame{}, fmt.Errorf("%w: header has no string t", ErrBadFrame)
	}
	return Frame{H: Header(h), Payload: b[2+hl:]}, nil
}

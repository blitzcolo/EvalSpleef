package frame

import (
	"bytes"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"reflect"
	"testing"
)

type vector struct {
	Name       string         `json:"name"`
	Header     map[string]any `json:"header"`
	PayloadHex string         `json:"payload_hex"`
	FrameHex   string         `json:"frame_hex"`
	Reason     string         `json:"reason"`
}

func loadVectors(t *testing.T, file, key string) []vector {
	t.Helper()
	raw, err := os.ReadFile("../../spec/vectors/" + file)
	if err != nil {
		t.Fatal(err)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var doc map[string]json.RawMessage
	if err := dec.Decode(&doc); err != nil {
		t.Fatal(err)
	}
	var vs []vector
	d2 := json.NewDecoder(bytes.NewReader(doc[key]))
	d2.UseNumber()
	if err := d2.Decode(&vs); err != nil {
		t.Fatal(err)
	}
	if len(vs) == 0 {
		t.Fatalf("no vectors in %s", file)
	}
	return vs
}

func mustHex(t *testing.T, s string) []byte {
	t.Helper()
	b, err := hex.DecodeString(s)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func TestFrameVectors(t *testing.T) {
	for _, v := range loadVectors(t, "frames.json", "frames") {
		t.Run(v.Name, func(t *testing.T) {
			payload := mustHex(t, v.PayloadHex)
			want := mustHex(t, v.FrameHex)
			got, err := Encode(Header(v.Header), payload)
			if err != nil {
				t.Fatalf("encode: %v", err)
			}
			if !bytes.Equal(got, want) {
				t.Fatalf("encode mismatch\n got %s\nwant %s", got, want)
			}
			f, err := Decode(want)
			if err != nil {
				t.Fatalf("decode: %v", err)
			}
			if !reflect.DeepEqual(map[string]any(f.H), v.Header) {
				t.Fatalf("decoded header %v, want %v", f.H, v.Header)
			}
			if !bytes.Equal(f.Payload, payload) {
				t.Fatalf("decoded payload %x, want %x", f.Payload, payload)
			}
		})
	}
}

func TestInvalidVectors(t *testing.T) {
	for _, v := range loadVectors(t, "invalid.json", "invalid") {
		t.Run(v.Name, func(t *testing.T) {
			_, err := Decode(mustHex(t, v.FrameHex))
			if err == nil {
				t.Fatalf("decoder accepted a frame that must be rejected (%s)", v.Reason)
			}
			if !errors.Is(err, ErrBadFrame) && !errors.Is(err, ErrTooLarge) {
				t.Fatalf("unexpected error class %v", err)
			}
		})
	}
}

func TestEncodeRejectsOversize(t *testing.T) {
	if _, err := Encode(Header{"t": "data"}, make([]byte, MaxFrame)); !errors.Is(err, ErrTooLarge) {
		t.Fatalf("oversize frame: %v", err)
	}
	big := string(make([]byte, MaxHeader))
	if _, err := Encode(Header{"t": "x", "pad": big}, nil); !errors.Is(err, ErrTooLarge) {
		t.Fatalf("oversize header: %v", err)
	}
}

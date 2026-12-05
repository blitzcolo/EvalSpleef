package hop

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/frame"
)

// TestASlowFrameKeepsTheHopAlive: a frame that takes longer to arrive than the whole dead
// window, but keeps arriving, is life (spec 4.5: any received byte counts). On a lossy path
// a 32 KB frame trickles in for tens of seconds; counting only whole frames declared live
// peers dead.
func TestASlowFrameKeepsTheHopAlive(t *testing.T) {
	got := make(chan error, 1)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ws, err := websocket.Accept(w, r, nil)
		if err != nil {
			got <- err
			return
		}
		c := New(ws, Options{
			Liveness:  Liveness{Idle: 100 * time.Millisecond, PongTimeout: 100 * time.Millisecond, Failures: 2},
			TickEvery: 10 * time.Millisecond,
		})
		_, err = c.Read(context.Background())
		got <- err
	}))
	defer srv.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	ws, _, err := websocket.Dial(ctx, "ws"+strings.TrimPrefix(srv.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer ws.CloseNow()
	b, err := frame.Encode(frame.Header{"t": "data", "rid": "r-1", "off": 0}, make([]byte, 30000))
	if err != nil {
		t.Fatal(err)
	}
	w, err := ws.Writer(ctx, websocket.MessageBinary)
	if err != nil {
		t.Fatal(err)
	}
	// About 0.9 s for one frame against a 300 ms dead window: the trickle rate is what is under
	// test, so the pauses are the fault, not synchronisation. Pieces larger than the writer's
	// buffer go out as they are written.
	for len(b) > 0 {
		n := min(5000, len(b))
		if _, err := w.Write(b[:n]); err != nil {
			t.Fatal(err)
		}
		b = b[n:]
		time.Sleep(150 * time.Millisecond)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-got:
		if err != nil {
			t.Fatalf("the hop died while the frame was still arriving: %v", err)
		}
	case <-ctx.Done():
		t.Fatal("the frame never reached the reader")
	}
}

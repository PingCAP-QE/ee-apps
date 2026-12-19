package worker

import (
	"context"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/rs/zerolog"
	"github.com/stretchr/testify/require"
)

func TestRunnerConsumesUntilContextCancelled(t *testing.T) {
	var calls atomic.Int32
	consumed := make(chan struct{}, 1)

	r := &Runner{
		PollInterval: 5 * time.Millisecond,
		Consume: func(ctx context.Context) {
			calls.Add(1)
			select {
			case consumed <- struct{}{}:
			default:
			}
		},
	}

	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		r.Run(ctx)
	}()

	select {
	case <-consumed:
	case <-time.After(2 * time.Second):
		t.Fatal("consumer was not called before timeout")
	}

	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("runner did not return after context cancellation")
	}

	// No consumption may happen after Run returned.
	after := calls.Load()
	time.Sleep(20 * time.Millisecond)
	require.Equal(t, after, calls.Load(), "consumer called after runner stopped")
}

func TestRunnerDefaultsPollingInterval(t *testing.T) {
	var calls atomic.Int32
	r := &Runner{
		Logger: newTestLogger(),
		Consume: func(context.Context) {
			calls.Add(1)
		},
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() {
		defer close(done)
		r.Run(ctx)
	}()

	time.Sleep(30 * time.Millisecond)
	require.Zero(t, calls.Load(), "consumer must wait for one default interval before the first poll")
	cancel()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("runner did not return after context cancellation")
	}
}

func TestRunnerWithoutConsumerReturnsOnCancel(t *testing.T) {
	r := &Runner{Logger: newTestLogger(), PollInterval: time.Millisecond}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	done := make(chan struct{})
	go func() {
		defer close(done)
		r.Run(ctx)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("runner did not return for a cancelled context")
	}
}

func newTestLogger() *zerolog.Logger {
	logger := zerolog.Nop()
	return &logger
}

func TestRunnerStaggersSlotsAndKeepsEachPollInterval(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		start := time.Now()
		const slots = 4
		type poll struct {
			slot int
			at   time.Duration
		}
		polls := make(chan poll, 2*slots)
		for slot := range slots {
			r := &Runner{
				PollInterval: 8 * time.Second,
				Consume: func(context.Context) {
					polls <- poll{slot, time.Since(start)}
				},
			}
			go r.RunSlot(ctx, slot, slots)
		}
		time.Sleep(23 * time.Second)
		synctest.Wait()
		require.Len(t, polls, 2*slots)
		for i := range 2 * slots {
			require.Equal(t, poll{i % slots, time.Duration(8+2*i) * time.Second}, <-polls)
		}
	})
}

func TestRunnerCanStopDuringInitialDelay(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		r := &Runner{Consume: func(context.Context) { t.Error("unexpected poll") }}
		done := make(chan struct{})
		go func() {
			defer close(done)
			r.RunSlot(ctx, 3, 4)
		}()
		synctest.Wait()
		cancel()
		synctest.Wait()
		select {
		case <-done:
		default:
			t.Fatal("runner did not stop during its initial delay")
		}
	})
}

func TestRunnerSlowPollDoesNotBlockOtherSlots(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		var active atomic.Int32
		r := &Runner{Consume: func(ctx context.Context) {
			active.Add(1)
			defer active.Add(-1)
			<-ctx.Done()
		}}
		for slot := range 4 {
			go r.RunSlot(ctx, slot, 4)
		}
		time.Sleep(DefaultPollInterval + time.Millisecond)
		require.EqualValues(t, 1, active.Load())
		time.Sleep(DefaultPollInterval)
		require.EqualValues(t, 4, active.Load())
	})
}

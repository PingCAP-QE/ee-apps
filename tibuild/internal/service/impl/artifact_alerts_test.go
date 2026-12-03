package impl

import (
	"context"
	"sync"
	"testing"
	"time"

	"github.com/rs/zerolog"
	"github.com/stretchr/testify/require"
)

type recordingNotifier struct {
	mu   sync.Mutex
	sent []string
}

func (n *recordingNotifier) SendAlert(_ context.Context, title, body string) error {
	n.mu.Lock()
	defer n.mu.Unlock()
	n.sent = append(n.sent, title+" "+body)
	return nil
}

func (n *recordingNotifier) messages() []string {
	n.mu.Lock()
	defer n.mu.Unlock()
	return append([]string(nil), n.sent...)
}

func backlogStats(backlog int) map[string]taskStats {
	return map[string]taskStats{"gcr.io": {Backlog: backlog}}
}

// A target that drains completely disappears from the stats map. Its backlog
// timer must go with it, otherwise the next backlog is timed from the old one
// and alerts at once with a pending_for it never had.
func TestBacklogAlertTimesFromTheCurrentBacklog(t *testing.T) {
	tracker := newAlertTracker(alertSettings{
		enabled:      true,
		backlogAfter: 10 * time.Minute,
		dedupe:       time.Hour,
	})
	logger := zerolog.Nop()
	notifier := &recordingNotifier{}
	ctx := context.Background()
	start := time.Date(2026, 12, 3, 3, 47, 30, 0, time.UTC)

	// A backlog of a few seconds: recorded, not alerted on.
	tracker.evaluate(ctx, notifier, backlogStats(1), start, &logger)
	require.Empty(t, notifier.messages())

	// The queue drains; there is no pending or processing task, so the target is
	// absent from the next stats map.
	tracker.evaluate(ctx, notifier, map[string]taskStats{}, start.Add(time.Minute), &logger)

	// Two and a half hours later a new backlog starts. It must be timed from
	// itself, so it is still below the threshold and stays quiet.
	later := start.Add(2*time.Hour + 30*time.Minute)
	tracker.evaluate(ctx, notifier, backlogStats(1), later, &logger)
	require.Empty(t, notifier.messages())

	// Ten minutes after the new backlog started is the first alert.
	tracker.evaluate(ctx, notifier, backlogStats(1), later.Add(10*time.Minute), &logger)
	messages := notifier.messages()
	require.Len(t, messages, 1)
	require.Contains(t, messages[0], "target=gcr.io backlog=1 pending_for=10m0s")
}

// A backlog that appears and disappears between two ticks never gets an entry.
func TestBacklogAlertSurvivesAShortBacklogAndReArms(t *testing.T) {
	tracker := newAlertTracker(alertSettings{
		enabled:      true,
		backlogAfter: 10 * time.Minute,
		dedupe:       time.Hour,
	})
	logger := zerolog.Nop()
	notifier := &recordingNotifier{}
	ctx := context.Background()
	now := time.Date(2026, 12, 3, 6, 0, 0, 0, time.UTC)

	// The backlog lasts long enough to alert.
	tracker.evaluate(ctx, notifier, backlogStats(1), now, &logger)
	tracker.evaluate(ctx, notifier, backlogStats(1), now.Add(10*time.Minute), &logger)
	require.Len(t, notifier.messages(), 1)

	// It drains, then returns: the dedupe window still applies, but the timer is
	// re-armed from the new backlog rather than the old one.
	tracker.evaluate(ctx, notifier, map[string]taskStats{}, now.Add(11*time.Minute), &logger)
	tracker.evaluate(ctx, notifier, backlogStats(1), now.Add(30*time.Minute), &logger)
	tracker.evaluate(ctx, notifier, backlogStats(1), now.Add(40*time.Minute), &logger)
	require.Len(t, notifier.messages(), 1, "repeat alerts stay inside the dedupe window")

	// An unrelated target keeps its own timer.
	tracker.evaluate(ctx, notifier, map[string]taskStats{
		"gcr.io":    {Backlog: 0},
		"docker.io": {Backlog: 1},
	}, now.Add(41*time.Minute), &logger)
	tracker.evaluate(ctx, notifier, map[string]taskStats{
		"docker.io": {Backlog: 1},
	}, now.Add(52*time.Minute), &logger)
	messages := notifier.messages()
	require.Len(t, messages, 2)
	require.Contains(t, messages[1], "target=docker.io")
}
